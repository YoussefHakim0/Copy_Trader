"""From one trade in the dashboard to one queued order per account."""

from __future__ import annotations

import logging
import secrets
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal

from redis import Redis, RedisError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.copier.quotes import Quote
from app.copier.risk import RiskContext, RiskEngine, is_kill_switch_on
from app.copier.sizing import SizingResult, check_stop_loss_side, size_order
from app.copier.status import update_master_status
from app.copier.steps import MAX_REASON
from app.core.audit import record
from app.models import (
    Account,
    AuditResult,
    ChildOrder,
    ChildOrderStatus,
    MasterOrder,
    OrderSide,
    SizingMode,
    User,
)

logger = logging.getLogger(__name__)

CENT = Decimal("0.01")

GetQuotes = Callable[[Sequence[Account], str], dict[int, Quote | str]]


class NoAccountsError(Exception):
    """There is no account to copy the trade to."""


@dataclass(frozen=True, kw_only=True)
class TradeRequest:
    request_key: str  # made up by the dashboard for each new trade
    symbol: str
    side: OrderSide
    sl: Decimal
    tp: Decimal | None = None
    volume: Decimal | None = None  # only for MULTIPLIER
    # Replaces the setting of every account, for this trade only
    sizing_mode: SizingMode | None = None
    sizing_value: Decimal | None = None


def queue_key(account_id: int) -> str:
    return f"orders:queue:{account_id}"


def processing_key(account_id: int) -> str:
    return f"orders:processing:{account_id}"


ACTION_PREFIX = "action:"  # orders are only a number in the queue


def action_item(action_id: int) -> str:
    return f"{ACTION_PREFIX}{action_id}"


def parse_item(raw: bytes | str) -> tuple[bool, int]:
    """(is it an action?, id)"""
    text = raw.decode() if isinstance(raw, bytes) else raw
    return text.startswith(ACTION_PREFIX), int(text.removeprefix(ACTION_PREFIX))


def _find_master(session: Session, user_id: int, request_key: str) -> MasterOrder | None:
    return session.scalar(
        select(MasterOrder).where(
            MasterOrder.user_id == user_id, MasterOrder.request_key == request_key
        )
    )


def _size(
    request: TradeRequest, mode: SizingMode, value: Decimal, quote: Quote | str
) -> tuple[SizingResult | None, str | None]:
    """The size, or the reason why there is none."""
    if isinstance(quote, str):
        return None, quote
    entry = quote.price.ask if request.side is OrderSide.BUY else quote.price.bid
    try:
        check_stop_loss_side(request.side, entry, request.sl)
        result = size_order(
            mode, value, quote.balance, quote.spec, entry, request.sl, request.volume
        )
    except ValueError as exc:
        return None, str(exc)
    return (None, result.reason) if result.skipped else (result, None)


def create_master_order(
    session: Session,
    user: User,
    request: TradeRequest,
    *,
    redis: Redis,
    get_quotes: GetQuotes,
    engine: RiskEngine | None = None,
    ip: str | None = None,
) -> tuple[MasterOrder, bool]:
    """Save the trade with one copy per account, then queue the allowed ones. Commits.

    Returns the master order, and False if this request_key was used before: then the
    first order is returned and nothing new happens.
    """
    engine = engine or RiskEngine()
    user_id = user.id
    if existing := _find_master(session, user_id, request.request_key):
        return existing, False

    accounts = session.scalars(select(Account).order_by(Account.id)).all()
    if not accounts:
        raise NoAccountsError("there are no accounts yet")
    # Both of these can fail, so they come before anything is saved
    kill_switch = is_kill_switch_on(redis)
    quotes = get_quotes(accounts, request.symbol)

    now = datetime.now(UTC)
    master = MasterOrder(
        user_id=user_id,
        request_key=request.request_key,
        symbol=request.symbol,
        side=request.side,
        sl=request.sl,
        tp=request.tp,
        volume=request.volume,
        sizing_mode=request.sizing_mode,
        sizing_value=request.sizing_value,
        created_at=now,
    )
    session.add(master)
    try:
        session.flush()
    except IntegrityError:
        # A double-click: the same request was saved a moment ago
        session.rollback()
        if existing := _find_master(session, user_id, request.request_key):
            return existing, False
        raise

    actor = f"user:{user_id}"
    record(
        session,
        actor=actor,
        action="order.place",
        target=f"master_order:{master.id}",
        ip=ip,
        details={
            "symbol": request.symbol,
            "side": request.side,
            "sl": request.sl,
            "tp": request.tp,
            "accounts": len(accounts),
        },
    )

    for account in accounts:
        mode = request.sizing_mode or account.sizing_mode
        value = request.sizing_value or account.sizing_value
        size, problem = _size(request, mode, value, quotes[account.id])
        child = ChildOrder(
            master_id=master.id,
            account_id=account.id,
            client_order_id=secrets.token_hex(12),  # short enough for a broker's comment field
            sizing_mode=mode,
            sizing_value=value,
            volume=size.volume if size else None,
            sl=request.sl,
            tp=request.tp,
            risk_amount=size.risk_amount.quantize(CENT, ROUND_HALF_UP) if size else None,
            reason=(size.reason or None) if size else None,  # e.g. "capped at ..."
            created_at=now,
        )
        ctx = RiskContext(master=master, kill_switch=kill_switch, now=now, sizing_problem=problem)
        decision = engine.check(child, account, ctx)
        if decision.ok:
            child.status = ChildOrderStatus.QUEUED
        else:
            child.status = ChildOrderStatus.BLOCKED
            child.reason = decision.reason[:MAX_REASON]
        session.add(child)
        session.flush()
        if not decision.ok:
            record(
                session,
                actor=actor,
                action="order.blocked",
                result=AuditResult.DENIED,
                target=f"child_order:{child.id}",
                ip=ip,
                details={"account": account.id, "reason": child.reason},
            )

    update_master_status(session, master.id)
    session.commit()
    _push(session, redis, master)
    session.refresh(master)
    return master, True


def _push(session: Session, redis: Redis, master: MasterOrder) -> None:
    """Hand the queued copies to the workers. The database is already saved at this point."""
    queued = [c for c in master.children if c.status is ChildOrderStatus.QUEUED]
    if not queued:
        return
    try:
        with redis.pipeline(transaction=True) as pipe:
            for child in queued:
                pipe.lpush(queue_key(child.account_id), child.id)
            pipe.execute()
    except RedisError:
        logger.exception("Could not queue master order %s", master.id)
        # Give up on these, so they can't be sent much later by surprise. A worker that
        # got one anyway has already changed the status, and is left alone.
        for child in queued:
            session.refresh(child, with_for_update=True)
            if child.status is ChildOrderStatus.QUEUED:
                child.status = ChildOrderStatus.FAILED
                child.reason = "could not be queued"
                record(
                    session,
                    actor="system",
                    action="order.failed",
                    result=AuditResult.ERROR,
                    target=f"child_order:{child.id}",
                    details={"account": child.account_id, "reason": child.reason},
                )
        update_master_status(session, master.id)
        session.commit()
