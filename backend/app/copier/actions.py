"""From one click ("move the SL", "close half") to one queued action per open copy."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from redis import Redis, RedisError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.connectors.base import require_decimal
from app.copier.action_steps import AUDIT_NAMES, finish_action, number, why_not_open
from app.copier.dispatch import action_item, queue_key
from app.copier.quotes import Quote
from app.copier.risk import MODIFY_CHECKS, ModifyContext, RiskEngine
from app.copier.status import NOT_FILLED_YET, OPEN_SOON, update_action_status
from app.core.audit import record
from app.models import (
    Account,
    ActionKind,
    AuditResult,
    ChildAction,
    ChildActionStatus,
    ChildOrder,
    ChildOrderStatus,
    MasterAction,
    MasterOrder,
    User,
)

logger = logging.getLogger(__name__)

GetQuotes = Callable[[Sequence[Account], str], dict[int, Quote | str]]


class OrderNotFoundError(Exception):
    """This user has no such order."""


class RequestKeyReusedError(Exception):
    """The request_key belongs to a different kind of action, or to another order."""


@dataclass(frozen=True, kw_only=True)
class ModifyRequest:
    request_key: str
    sl: Decimal  # required: an SL can be moved, but never removed
    tp: Decimal | None = None  # None: every account keeps the TP it has...
    remove_tp: bool = False  # ...unless this is set

    def __post_init__(self) -> None:
        if self.sl is None:
            raise ValueError("a stop loss can't be removed")
        require_decimal("sl", self.sl, positive=True)
        if self.tp is not None:
            require_decimal("tp", self.tp, positive=True)
            if self.remove_tp:
                raise ValueError("send a new tp or remove it, not both")

    @property
    def kind(self) -> ActionKind:
        return ActionKind.MODIFY_SL_TP

    @property
    def params(self) -> dict[str, Any]:
        params: dict[str, Any] = {"sl": number(self.sl)}
        if self.tp is not None or self.remove_tp:
            params["tp"] = number(self.tp)
        return params


@dataclass(frozen=True, kw_only=True)
class CloseRequest:
    request_key: str
    fraction: Decimal = Decimal(1)  # 0.5 = half of what is open; 1 = everything

    def __post_init__(self) -> None:
        require_decimal("fraction", self.fraction, positive=True)
        if self.fraction > 1:
            raise ValueError("fraction must not be more than 1")

    @property
    def kind(self) -> ActionKind:
        return ActionKind.CLOSE if self.fraction == 1 else ActionKind.PARTIAL_CLOSE

    @property
    def params(self) -> dict[str, Any]:
        return {"fraction": number(self.fraction)}


def _find_action(
    session: Session, master_id: int, kind: ActionKind, request_key: str
) -> MasterAction | None:
    action = session.scalar(select(MasterAction).where(MasterAction.request_key == request_key))
    if action and (action.master_id, action.kind) != (master_id, kind):
        # Returning it would look as if the new click had worked
        raise RequestKeyReusedError("this request_key was used for a different action")
    return action


def _why_skip(child: ChildOrder, kind: ActionKind) -> str | None:
    if child.status in OPEN_SOON:
        # A close must never miss a position that opens a moment later: the worker lets it
        # wait for the order
        return NOT_FILLED_YET if kind is ActionKind.MODIFY_SL_TP else None
    return why_not_open(child)


def _why_not_modify(
    child: ChildOrder,
    account: Account,
    request: ModifyRequest,
    quote: Quote | str,
    engine: RiskEngine,
    now: datetime,
) -> str | None:
    if isinstance(quote, str):
        return quote
    ctx = ModifyContext(
        side=child.master.side, sl=request.sl, tp=request.tp, price=quote.price,
        requested_at=now, now=now,
    )
    return engine.check(child, account, ctx).reason


def create_master_action(
    session: Session,
    user: User,
    master_id: int,
    request: ModifyRequest | CloseRequest,
    *,
    redis: Redis,
    get_quotes: GetQuotes,
    engine: RiskEngine | None = None,
    ip: str | None = None,
) -> tuple[MasterAction, bool]:
    """Save the action with one part per copy, then queue the parts. Commits.

    The kill switch doesn't matter here: it stops new trades, but you must always be able
    to close a trade or to protect it. Returns the action, and False if this request_key
    was used before: then the first action is returned and nothing new happens.
    """
    engine = engine or RiskEngine(MODIFY_CHECKS)
    actor = f"user:{user.id}"
    master = session.get(MasterOrder, master_id)
    if master is None or master.user_id != user.id:
        raise OrderNotFoundError("order not found")
    if existing := _find_action(session, master_id, request.kind, request.request_key):
        return existing, False

    children = list(master.children)
    quotes: dict[int, Quote | str] = {}
    if isinstance(request, ModifyRequest):
        # Not for closing: that must also work if there is no price at the moment
        accounts = [c.account for c in children if c.status is ChildOrderStatus.FILLED]
        quotes = get_quotes(accounts, master.symbol) if accounts else {}

    now = datetime.now(UTC)
    action = MasterAction(
        master_id=master_id,
        kind=request.kind,
        params=request.params,
        request_key=request.request_key,
        created_at=now,
    )
    session.add(action)
    try:
        session.flush()
    except IntegrityError:
        # A double-click: the same request was saved a moment ago
        session.rollback()
        if existing := _find_action(session, master_id, request.kind, request.request_key):
            return existing, False
        raise

    record(
        session,
        actor=actor,
        action=AUDIT_NAMES[request.kind],
        target=f"master_order:{master_id}",
        ip=ip,
        details={"action": action.id, **request.params},
    )
    for child in children:
        part = ChildAction(
            action_id=action.id,
            child_id=child.id,
            idempotency_key=f"{action.id}:{child.id}",
            status=ChildActionStatus.PENDING,
            attempts=0,
            created_at=now,
        )
        session.add(part)
        session.flush()
        if reason := _why_skip(child, request.kind):
            finish_action(session, part, ChildActionStatus.SKIPPED, actor=actor, reason=reason)
        elif isinstance(request, ModifyRequest) and (
            reason := _why_not_modify(
                child, child.account, request, quotes[child.account_id], engine, now
            )
        ):
            finish_action(
                session, part, ChildActionStatus.FAILED,
                actor=actor, result=AuditResult.DENIED, reason=reason,
            )
        else:
            part.status = ChildActionStatus.QUEUED

    update_action_status(session, action.id)
    session.commit()
    _push(session, redis, action)
    session.refresh(action)
    return action, True


def _push(session: Session, redis: Redis, action: MasterAction) -> None:
    """Onto the same queues as the orders, so every account does things in the right order."""
    queued = [part for part in action.children if part.status is ChildActionStatus.QUEUED]
    if not queued:
        return
    try:
        with redis.pipeline(transaction=True) as pipe:
            for part in queued:
                pipe.lpush(queue_key(part.child.account_id), action_item(part.id))
            pipe.execute()
    except RedisError:
        logger.exception("Could not queue action %s", action.id)
        for part in queued:
            session.refresh(part, with_for_update=True)
            if part.status is ChildActionStatus.QUEUED:
                finish_action(
                    session, part, ChildActionStatus.FAILED,
                    actor="system", result=AuditResult.ERROR, reason="could not be queued",
                )
        session.commit()
