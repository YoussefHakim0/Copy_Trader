"""The database steps of the workers. Each one is a short transaction of its own.

What the status of an order means after a crash:
  queued  = surely not sent since it was queued
  sent    = maybe at the broker ("sent" is saved BEFORE the order goes out)
  unknown = maybe at the broker: ask it first (recovery.py), never just send again
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Collection
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.connectors.base import OrderRequest, OrderResult, OrderStatus
from app.copier.risk import RiskContext, RiskEngine
from app.copier.status import BUSY_ACTIONS, change_status, update_master_status
from app.core.audit import record
from app.models import Account, AuditResult, ChildAction, ChildOrder, ChildOrderStatus
from app.models.base import as_utc

logger = logging.getLogger(__name__)

MAX_REASON = 500  # size of the column
MAX_ATTEMPTS = 3
STALE = "stale"
TOO_MANY_ATTEMPTS = "max_attempts"

SessionFactory = Callable[[], Session]


class DbThread:
    """Runs database steps outside the event loop, so nobody has to wait for them."""

    def __init__(self, factory: SessionFactory) -> None:
        self._factory = factory
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="copier-db")

    async def run(self, step: Callable[..., Any], *args: Any) -> Any:
        call = partial(step, self._factory, *args)
        return await asyncio.get_running_loop().run_in_executor(self._pool, call)

    def close(self) -> None:
        self._pool.shutdown()


def _lock_child(session: Session, child_id: int) -> ChildOrder | None:
    # key_share: a new action that refers to this order doesn't have to wait for the lock
    return session.scalar(
        select(ChildOrder).where(ChildOrder.id == child_id).with_for_update(key_share=True)
    )


def _finish(
    session: Session,
    child: ChildOrder,
    status: ChildOrderStatus,
    *,
    action: str | None = None,
    result: AuditResult = AuditResult.OK,
    reason: str | None = None,
    **details: Any,
) -> None:
    """Save the new status with its audit entry, update the master order, and commit."""
    change_status(child, status)
    if reason is not None:
        child.reason = reason[:MAX_REASON]
        details["reason"] = child.reason
    record(
        session,
        actor=f"worker:{child.account_id}",
        action=action or f"order.{status.value}",
        result=result,
        target=f"child_order:{child.id}",
        details={"account": child.account_id, "attempts": child.attempts, **details},
    )
    update_master_status(session, child.master_id)
    session.commit()


def claim_child(
    factory: SessionFactory,
    child_id: int,
    account_id: int,
    engine: RiskEngine,
    kill_switch: bool,
    max_age: timedelta,
) -> OrderRequest | None:
    """Mark the order as sent and return it, or None if it must not be sent (any more)."""
    with factory() as session:
        child = _lock_child(session, child_id)
        if child is None or child.account_id != account_id:
            logger.error("Order %s doesn't belong to account %s", child_id, account_id)
            return None
        if child.status is not ChildOrderStatus.QUEUED:
            return None  # already handled

        master = child.master
        account = session.get_one(Account, account_id)
        now = datetime.now(UTC)
        # Check again: the kill switch or the account may have changed while it waited
        ctx = RiskContext(master=master, kill_switch=kill_switch, now=now, max_age=max_age)
        decision = engine.check(child, account, ctx)
        if not decision.ok:
            _finish(
                session, child, ChildOrderStatus.BLOCKED,
                result=AuditResult.DENIED, reason=decision.reason,
            )
            return None
        try:
            request = OrderRequest(
                client_order_id=child.client_order_id,
                symbol=master.symbol,
                side=master.side,
                volume=child.volume,
                sl=master.sl,
                tp=master.tp,
            )
        except (TypeError, ValueError) as exc:
            _finish(
                session, child, ChildOrderStatus.FAILED,
                result=AuditResult.ERROR, reason=f"invalid order: {exc}",
            )
            return None
        child.attempts += 1
        child.sent_at = now
        _finish(
            session, child, ChildOrderStatus.SENT,
            symbol=request.symbol, side=request.side, volume=request.volume,
        )
        return request


def _save_answer(session: Session, child: ChildOrder, answer: OrderResult) -> None:
    child.broker_order_id = answer.broker_order_id
    child.position_id = answer.position_id
    if answer.status is OrderStatus.FILLED:
        child.fill_price = answer.fill_price
        child.filled_at = datetime.now(UTC)
        _finish(
            session, child, ChildOrderStatus.FILLED,
            price=answer.fill_price, position=answer.position_id,
        )
    else:
        _finish(
            session, child, ChildOrderStatus.REJECTED,
            result=AuditResult.DENIED, reason=answer.reject_reason,
        )


def save_result(factory: SessionFactory, child_id: int, answer: OrderResult) -> None:
    with factory() as session:
        _save_answer(session, _lock_child(session, child_id), answer)


def mark_unknown(factory: SessionFactory, child_id: int, why: str) -> None:
    """We don't know if the broker has the order. recovery.py finds out."""
    with factory() as session:
        child = _lock_child(session, child_id)
        if child.status in (ChildOrderStatus.QUEUED, ChildOrderStatus.SENT):
            _finish(
                session, child, ChildOrderStatus.UNKNOWN, result=AuditResult.ERROR, cause=why
            )


def mark_unfinished_as_unknown(
    factory: SessionFactory, account_id: int, waiting: Collection[int]
) -> None:
    """After a crash. Orders that are still waiting in the queue are fine and stay there."""
    with factory() as session:
        rows = session.execute(
            select(ChildOrder.id, ChildOrder.status).where(
                ChildOrder.account_id == account_id,
                ChildOrder.status.in_([ChildOrderStatus.QUEUED, ChildOrderStatus.SENT]),
            )
        ).all()
    for child_id, status in rows:
        if status is ChildOrderStatus.SENT or child_id not in waiting:
            mark_unknown(factory, child_id, "found after a crash or restart")


def find_unknown(factory: SessionFactory) -> list[tuple[int, str, Account]]:
    """(child id, client_order_id, account) of every unknown order, also on disabled accounts."""
    with factory() as session:
        rows = session.execute(
            select(ChildOrder.id, ChildOrder.client_order_id, Account)
            .join(Account, Account.id == ChildOrder.account_id)
            .where(ChildOrder.status == ChildOrderStatus.UNKNOWN)
            .order_by(ChildOrder.id)
        ).all()
        session.expunge_all()
        return [tuple(row) for row in rows]


def settle_unknown(
    factory: SessionFactory,
    child_id: int,
    answer: OrderResult | None,
    engine: RiskEngine,
    kill_switch: bool,
    max_age: timedelta,
) -> ChildOrderStatus | None:
    """Save what the broker said about an unknown order; None means it never got it.

    Returns the new status, or None if someone else has settled the order already. Only if
    this returns QUEUED may the order be sent again.
    """
    with factory() as session:
        child = _lock_child(session, child_id)
        if child.status is not ChildOrderStatus.UNKNOWN:
            return None
        if answer is not None:
            _save_answer(session, child, answer)
            return child.status

        master = child.master
        now = datetime.now(UTC)
        if child.attempts >= MAX_ATTEMPTS:
            problem = TOO_MANY_ATTEMPTS
        elif now - as_utc(master.created_at) >= max_age:
            problem = STALE
        else:
            ctx = RiskContext(master=master, kill_switch=kill_switch, now=now, max_age=max_age)
            account = session.get_one(Account, child.account_id)
            problem = engine.check(child, account, ctx).reason
        if problem:
            _finish(
                session, child, ChildOrderStatus.FAILED, result=AuditResult.ERROR, reason=problem
            )
        else:
            _finish(session, child, ChildOrderStatus.QUEUED, action="order.requeued")
        return child.status


def give_up_unqueued(factory: SessionFactory, child_id: int) -> None:
    """Redis didn't take the order. Don't leave it waiting, it could be sent much later."""
    with factory() as session:
        child = _lock_child(session, child_id)
        if child.status is ChildOrderStatus.QUEUED:
            _finish(
                session, child, ChildOrderStatus.FAILED,
                result=AuditResult.ERROR, reason="could not be queued",
            )


def find_accounts_to_serve(factory: SessionFactory) -> list[Account]:
    """Enabled accounts, and disabled ones with an open trade or an unfinished action: it must
    be possible to close it. New orders for a disabled account are still blocked, in claim_child."""
    with factory() as session:
        has_open_trade = (
            select(ChildOrder.id)
            .where(
                ChildOrder.account_id == Account.id,
                ChildOrder.status == ChildOrderStatus.FILLED,
            )
            .exists()
        )
        has_action = (
            select(ChildAction.id)
            .join(ChildOrder, ChildOrder.id == ChildAction.child_id)
            .where(ChildOrder.account_id == Account.id, ChildAction.status.in_(BUSY_ACTIONS))
            .exists()
        )
        accounts = session.scalars(
            select(Account)
            .where(Account.enabled | has_open_trade | has_action)
            .order_by(Account.id)
        )
        found = list(accounts)
        session.expunge_all()
        return found
