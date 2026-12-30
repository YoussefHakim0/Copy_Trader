"""The database steps for actions on open trades, like steps.py for orders.

The plan ("from 5 to 2.5 lots") is saved BEFORE anything is sent. If the answer gets lost,
the real position shows if the plan was carried out, so nothing is ever closed twice.

Every step locks the child order first. That also protects its actions.
"""

from __future__ import annotations

import logging
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.connectors.base import Position, Price, SymbolSpec
from app.copier.risk import MODIFY_CHECKS, ModifyContext, RiskEngine
from app.copier.sizing import close_volume
from app.copier.status import (
    BUSY_ACTIONS,
    OPEN_SOON,
    change_action_status,
    change_status,
    update_action_status,
    update_master_status,
)
from app.copier.steps import MAX_ATTEMPTS, MAX_REASON, STALE, TOO_MANY_ATTEMPTS, SessionFactory
from app.core.audit import record
from app.models import (
    Account,
    ActionKind,
    AuditResult,
    ChildAction,
    ChildActionStatus,
    ChildOrder,
    ChildOrderStatus,
)
from app.models.base import as_utc

logger = logging.getLogger(__name__)

AUDIT_NAMES = {
    ActionKind.MODIFY_SL_TP: "order.modify",
    ActionKind.PARTIAL_CLOSE: "order.partial_close",
    ActionKind.CLOSE: "order.close",
}
ALREADY_CLOSED = "position is already closed"
# A partial close without an answer could still be on its way. Only believe that nothing
# happened if the position is still unchanged this long after sending.
SETTLE_TIME = timedelta(seconds=5)

_S = ChildActionStatus


class Wait(Enum):
    """The order itself, or an earlier action on the same trade, isn't finished yet."""

    WAIT = "wait"


@dataclass(frozen=True)
class ActionJob:
    """What the worker has to look up at the broker."""

    position_id: str
    symbol: str


@dataclass(frozen=True)
class BrokerView:
    """What the broker shows right now."""

    position: Position | None  # None: closed
    spec: SymbolSpec
    price: Price


@dataclass(frozen=True)
class Command:
    """What to send. With an SL it is a change, otherwise a close."""

    position_id: str
    sl: Decimal | None = None
    tp: Decimal | None = None
    volume: Decimal | None = None  # None: close everything


def number(value: Decimal | None) -> str | None:
    """As text without useless zeros: JSON numbers would lose digits."""
    return None if value is None else format(value.normalize(), "f")


def _decimal(value: str | None) -> Decimal | None:
    return None if value is None else Decimal(value)


def why_not_open(child: ChildOrder) -> str | None:
    if child.status is ChildOrderStatus.FILLED:
        return None
    if child.status is ChildOrderStatus.CLOSED:
        return ALREADY_CLOSED
    return f"no open position: the order was {child.status}"


def finish_action(
    session: Session,
    part: ChildAction,
    status: ChildActionStatus,
    *,
    actor: str | None = None,
    result: AuditResult = AuditResult.OK,
    reason: str | None = None,
    event: str | None = None,
    **details: Any,
) -> None:
    """Save the new status with its audit entry and update the master action. No commit."""
    change_action_status(part, status)
    if reason is not None:
        part.reason = reason[:MAX_REASON]
    if status is _S.DONE:
        part.done_at = datetime.now(UTC)
    if part.reason:
        details["reason"] = part.reason
    account_id = part.child.account_id
    record(
        session,
        actor=actor or f"worker:{account_id}",
        action=f"{AUDIT_NAMES[part.action.kind]}.{event or status.value}",
        result=result,
        target=f"child_order:{part.child_id}",
        details={
            "account": account_id, "action": part.action_id, "attempts": part.attempts, **details,
        },
    )
    update_action_status(session, part.action_id)


def _lock(session: Session, part_id: int) -> tuple[ChildOrder, ChildAction]:
    child_id = session.scalar(select(ChildAction.child_id).where(ChildAction.id == part_id))
    if child_id is None:
        raise LookupError(f"action {part_id} doesn't exist")
    child = session.scalars(
        select(ChildOrder).where(ChildOrder.id == child_id).with_for_update(key_share=True)
    ).one()
    return child, session.get_one(ChildAction, part_id)  # read after the lock, so it's up to date


def _close_child(session: Session, child: ChildOrder) -> None:
    if child.status is ChildOrderStatus.FILLED:
        change_status(child, ChildOrderStatus.CLOSED)
        child.closed_at = datetime.now(UTC)
        update_master_status(session, child.master_id)


def _find_ready(
    session: Session, part_id: int, account_id: int
) -> tuple[ChildOrder, ChildAction] | Wait | None:
    """The action if it is its turn, or None if there is nothing (more) to do."""
    child, part = _lock(session, part_id)
    if child.account_id != account_id:
        logger.error("Action %s doesn't belong to account %s", part_id, account_id)
        return None
    if part.status is not _S.QUEUED:
        return None  # already handled
    earlier = session.scalar(
        select(ChildAction.id)
        .where(
            ChildAction.child_id == child.id,
            ChildAction.id < part_id,
            ChildAction.status.in_(BUSY_ACTIONS),
        )
        .limit(1)
    )
    if earlier is not None or child.status in OPEN_SOON:
        return Wait.WAIT
    if reason := why_not_open(child):
        finish_action(session, part, _S.SKIPPED, reason=reason)
        session.commit()
        return None
    return child, part


def find_action_job(
    factory: SessionFactory, part_id: int, account_id: int
) -> ActionJob | Wait | None:
    with factory() as session:
        ready = _find_ready(session, part_id, account_id)
        if ready is None or isinstance(ready, Wait):
            return ready
        child, _part = ready
        return ActionJob(child.position_id, child.master.symbol)


def _carried_out(plan: dict[str, Any], position: Position) -> bool:
    if "volume_after" in plan:
        return position.volume <= Decimal(plan["volume_after"])
    return (position.sl, position.tp) == (_decimal(plan["sl"]), _decimal(plan["tp"]))


def _save_done(session: Session, child: ChildOrder, part: ChildAction, **answer: Any) -> None:
    """The plan was carried out: update the copy to match."""
    plan = part.result
    if "volume_after" not in plan:
        child.sl, child.tp = _decimal(plan["sl"]), _decimal(plan["tp"])
    elif Decimal(plan["volume_after"]) > 0:
        child.volume = Decimal(plan["volume_after"])
    else:
        _close_child(session, child)
    part.result = plan | answer
    finish_action(session, part, _S.DONE, **part.result)


def _save_gone(session: Session, child: ChildOrder, part: ChildAction) -> None:
    """The position doesn't exist any more: closed by us, by its SL or TP, or by hand."""
    _close_child(session, child)
    if part.result and "volume_after" in part.result:  # our close was sent before
        part.result = part.result | {"volume_after": "0"}
        finish_action(session, part, _S.DONE, **part.result)
    else:
        finish_action(session, part, _S.SKIPPED, reason=ALREADY_CLOSED)


def start_action(
    factory: SessionFactory,
    part_id: int,
    account_id: int,
    view: BrokerView,
    max_age: timedelta,
) -> Command | Wait | None:
    """Save the plan and mark the action as sent. Only a Command may be sent."""
    with factory() as session:
        ready = _find_ready(session, part_id, account_id)
        if ready is None or isinstance(ready, Wait):
            return ready
        child, part = ready
        position = view.position
        if position is None:
            _save_gone(session, child, part)
            session.commit()
            return None
        if part.result and _carried_out(part.result, position):
            # A second try, but the first one did arrive after all
            _save_done(session, child, part)
            session.commit()
            return None

        params, now = part.action.params, datetime.now(UTC)
        reason = None
        if part.action.kind is ActionKind.MODIFY_SL_TP:
            sl = Decimal(params["sl"])
            tp = _decimal(params["tp"]) if "tp" in params else position.tp
            ctx = ModifyContext(
                side=child.master.side, sl=sl, tp=tp, price=view.price,
                requested_at=as_utc(part.action.created_at), now=now, max_age=max_age,
            )
            account = session.get_one(Account, account_id)
            decision = RiskEngine(MODIFY_CHECKS).check(child, account, ctx)
            if not decision.ok:
                finish_action(
                    session, part, _S.FAILED, result=AuditResult.DENIED, reason=decision.reason
                )
                session.commit()
                return None
            plan = {"sl": number(sl), "tp": number(tp)}
            command = Command(child.position_id, sl=sl, tp=tp)
        else:
            if part.result:  # a second try keeps its goal, and never closes a further part
                after = Decimal(part.result["volume_after"])
            else:
                volume, reason = close_volume(
                    position.volume, Decimal(params["fraction"]), view.spec
                )
                after = position.volume - volume
            plan = {"volume_before": number(position.volume), "volume_after": number(after)}
            command = Command(
                child.position_id, volume=position.volume - after if after > 0 else None
            )
        part.result = plan
        part.attempts += 1
        part.sent_at = now
        finish_action(session, part, _S.SENT, reason=reason or None, **plan)
        session.commit()
        return command


def save_action_done(
    factory: SessionFactory, part_id: int, price: Decimal | None, broker_order_id: str | None
) -> None:
    with factory() as session:
        child, part = _lock(session, part_id)
        if part.status is not _S.SENT:
            return
        answer = {"price": number(price), "broker_order_id": broker_order_id}
        _save_done(session, child, part, **{k: v for k, v in answer.items() if v is not None})
        session.commit()


def save_action_refused(
    factory: SessionFactory, part_id: int, reason: str, still_open: bool
) -> None:
    """The broker said no. Often because the SL was hit a moment before."""
    with factory() as session:
        child, part = _lock(session, part_id)
        if part.status is not _S.SENT:
            return
        if still_open:
            finish_action(session, part, _S.FAILED, result=AuditResult.DENIED, reason=reason)
        else:
            _close_child(session, child)
            finish_action(session, part, _S.SKIPPED, reason=ALREADY_CLOSED)
        session.commit()


def mark_action_unknown(factory: SessionFactory, part_id: int, why: str) -> None:
    """We don't know if it was carried out. recovery.py finds out."""
    with factory() as session:
        _child, part = _lock(session, part_id)
        if part.status in (_S.QUEUED, _S.SENT):
            finish_action(session, part, _S.UNKNOWN, result=AuditResult.ERROR, cause=why)
            session.commit()


def mark_unfinished_actions_as_unknown(
    factory: SessionFactory, account_id: int, waiting: Collection[int]
) -> None:
    """After a crash. Actions that are still waiting in the queue are fine and stay there."""
    with factory() as session:
        rows = session.execute(
            select(ChildAction.id, ChildAction.status)
            .join(ChildOrder, ChildOrder.id == ChildAction.child_id)
            .where(
                ChildOrder.account_id == account_id,
                ChildAction.status.in_([_S.QUEUED, _S.SENT]),
            )
        ).all()
    for part_id, status in rows:
        if status is _S.SENT or part_id not in waiting:
            mark_action_unknown(factory, part_id, "found after a crash or restart")


def find_unknown_actions(factory: SessionFactory) -> list[tuple[int, str | None, Account]]:
    """(action id, position id, account) of every unknown action. No position id: the order
    isn't filled yet."""
    with factory() as session:
        rows = session.execute(
            select(ChildAction.id, ChildOrder.position_id, Account)
            .join(ChildOrder, ChildOrder.id == ChildAction.child_id)
            .join(Account, Account.id == ChildOrder.account_id)
            .where(ChildAction.status == _S.UNKNOWN)
            .order_by(ChildAction.id)
        ).all()
        session.expunge_all()
        return [tuple(row) for row in rows]


def settle_unknown_action(
    factory: SessionFactory,
    part_id: int,
    position: Position | None,
    max_age: timedelta,
    settle_time: timedelta,
) -> ChildActionStatus | Wait | None:
    """Compare the plan with the real position. Only if this returns QUEUED may the action
    be tried again. WAIT: too early to tell. None: someone else has settled it already."""
    with factory() as session:
        child, part = _lock(session, part_id)
        if part.status is not _S.UNKNOWN:
            return None
        now, kind = datetime.now(UTC), part.action.kind
        if part.attempts == 0:
            # Surely never sent, so there is nothing to compare. "No position" could also
            # mean that the order isn't filled yet: the worker looks again when it's its turn
            finish_action(session, part, _S.QUEUED, event="requeued")
        elif position is None:
            _save_gone(session, child, part)
        elif part.result and _carried_out(part.result, position):
            _save_done(session, child, part)
        elif (
            kind is ActionKind.PARTIAL_CLOSE
            and now - as_utc(part.sent_at) < settle_time
        ):
            return Wait.WAIT
        elif part.attempts >= MAX_ATTEMPTS:
            finish_action(
                session, part, _S.FAILED, result=AuditResult.ERROR, reason=TOO_MANY_ATTEMPTS
            )
        elif (
            # Closing only makes the risk smaller, so a close never gets too old
            kind is ActionKind.MODIFY_SL_TP and now - as_utc(part.action.created_at) >= max_age
        ):
            finish_action(session, part, _S.FAILED, result=AuditResult.ERROR, reason=STALE)
        else:
            finish_action(session, part, _S.QUEUED, event="requeued")
        session.commit()
        return part.status


def give_up_unqueued_action(factory: SessionFactory, part_id: int) -> None:
    with factory() as session:
        _child, part = _lock(session, part_id)
        if part.status is _S.QUEUED:
            finish_action(
                session, part, _S.FAILED, result=AuditResult.ERROR, reason="could not be queued"
            )
            session.commit()
