"""Sends the queued orders to the brokers: one worker per account, all in one process.

What the status of an order means after a crash:
  queued = surely not sent yet, so it is safe to send
  sent   = maybe at the broker, so it is never sent again without checking (step 27)
That is why "sent" is saved BEFORE the order goes out.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from functools import partial
from typing import Any

from redis.asyncio import Redis as AsyncRedis
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.connectors.base import BrokerConnector, OrderRequest, OrderResult, OrderStatus
from app.connectors.registry import ConnectorRegistry
from app.copier.dispatch import MAX_REASON, processing_key, queue_key
from app.copier.risk import KILL_SWITCH_KEY, RiskContext, RiskEngine, kill_switch_from
from app.copier.status import update_master_status
from app.core.audit import record
from app.models import Account, AuditResult, ChildOrder, ChildOrderStatus

logger = logging.getLogger(__name__)

UNKNOWN_OUTCOME = "unknown_outcome"
ORDER_TIMEOUT = 10.0  # seconds to wait for the broker's answer
RETRY_PAUSE = 1.0  # seconds to wait after a problem with Redis, the database or the broker
LOCK_KEY = "orders:workers-lock"
LOCK_SECONDS = 30
SUPERVISE_SECONDS = 5.0

SessionFactory = Callable[[], Session]


# --- database steps: each one is a short transaction ---


def _lock_child(session: Session, child_id: int) -> ChildOrder | None:
    return session.scalar(select(ChildOrder).where(ChildOrder.id == child_id).with_for_update())


def _finish(
    session: Session,
    child: ChildOrder,
    status: ChildOrderStatus,
    *,
    result: AuditResult = AuditResult.OK,
    reason: str | None = None,
    **details: Any,
) -> None:
    """Save the new status with its audit entry, update the master order, and commit."""
    child.status = status
    if reason is not None:
        child.reason = reason[:MAX_REASON]
        details["reason"] = child.reason
    record(
        session,
        actor=f"worker:{child.account_id}",
        action=f"order.{status.value}",
        result=result,
        target=f"child_order:{child.id}",
        details={"account": child.account_id, **details},
    )
    update_master_status(session, child.master_id)
    session.commit()


def claim_child(
    factory: SessionFactory, child_id: int, account_id: int, engine: RiskEngine, kill_switch: bool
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
        decision = engine.check(
            child, account, RiskContext(master=master, kill_switch=kill_switch, now=now)
        )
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


def save_result(factory: SessionFactory, child_id: int, result: OrderResult) -> None:
    with factory() as session:
        child = _lock_child(session, child_id)
        child.broker_order_id = result.broker_order_id
        child.position_id = result.position_id
        if result.status is OrderStatus.FILLED:
            child.fill_price = result.fill_price
            child.filled_at = datetime.now(UTC)
            _finish(
                session, child, ChildOrderStatus.FILLED,
                price=result.fill_price, position=result.position_id,
            )
        else:
            _finish(
                session, child, ChildOrderStatus.REJECTED,
                result=AuditResult.DENIED, reason=result.reject_reason,
            )


def save_unknown_outcome(factory: SessionFactory, child_id: int) -> None:
    """We don't know if the broker has the order. Never send it again without checking."""
    with factory() as session:
        child = _lock_child(session, child_id)
        if child.status is ChildOrderStatus.SENT:
            _finish(
                session, child, ChildOrderStatus.FAILED,
                result=AuditResult.ERROR, reason=UNKNOWN_OUTCOME,
            )


def find_unfinished(
    factory: SessionFactory, account_id: int
) -> list[tuple[int, ChildOrderStatus]]:
    with factory() as session:
        rows = session.execute(
            select(ChildOrder.id, ChildOrder.status)
            .where(
                ChildOrder.account_id == account_id,
                ChildOrder.status.in_([ChildOrderStatus.QUEUED, ChildOrderStatus.SENT]),
            )
            .order_by(ChildOrder.id)
        )
        return [(row.id, row.status) for row in rows]


def find_enabled_accounts(factory: SessionFactory) -> list[Account]:
    with factory() as session:
        accounts = session.scalars(select(Account).where(Account.enabled).order_by(Account.id))
        found = list(accounts)
        session.expunge_all()
        return found


# --- the worker ---


class AccountWorker:
    def __init__(
        self,
        account_id: int,
        connector: BrokerConnector,
        redis: AsyncRedis,
        factory: SessionFactory,
        *,
        db_thread: ThreadPoolExecutor,
        engine: RiskEngine | None = None,
        order_timeout: float = ORDER_TIMEOUT,
    ) -> None:
        self.account_id = account_id
        self._connector = connector
        self._redis = redis
        self._factory = factory
        self._db_thread = db_thread
        self._engine = engine or RiskEngine()
        self._order_timeout = order_timeout

    async def _db(self, step: Callable[..., Any], *args: Any) -> Any:
        """Run a database step in its own thread, so other workers don't have to wait."""
        call = partial(step, self._factory, *args)
        return await asyncio.get_running_loop().run_in_executor(self._db_thread, call)

    async def run(self, stop: asyncio.Event) -> None:
        """Work until stop is set. An order that has been started is always finished."""
        recovered = False
        while not stop.is_set():
            try:
                await asyncio.wait_for(self._connector.connect(), self._order_timeout)
                if not recovered:
                    await self.recover()
                    recovered = True
                await self.run_once()
            except Exception:
                logger.exception("Worker for account %s had a problem", self.account_id)
                recovered = False  # look for unfinished orders before going on
                await asyncio.sleep(RETRY_PAUSE)

    async def run_once(self, wait_seconds: float = 1.0) -> bool:
        """Handle the next order. False if none arrived in time."""
        processing = processing_key(self.account_id)
        raw = await self._redis.blmove(
            queue_key(self.account_id), processing, wait_seconds, "RIGHT", "LEFT"
        )
        if raw is None:
            return False
        await self.handle(int(raw))
        # Only now, after the result is saved: a crash before this line loses nothing
        await self._redis.lrem(processing, 1, raw)
        return True

    async def handle(self, child_id: int) -> None:
        kill_switch = kill_switch_from(await self._redis.get(KILL_SWITCH_KEY))
        request = await self._db(claim_child, child_id, self.account_id, self._engine, kill_switch)
        if request is None:
            return
        try:
            result = await asyncio.wait_for(
                self._connector.place_order(request), self._order_timeout
            )
        except Exception as exc:
            # Connection lost, no answer in time, or anything else we can't be sure about
            logger.error("Order %s: outcome unknown (%s)", child_id, type(exc).__name__)
            await self._db(save_unknown_outcome, child_id)
            return
        await self._db(save_result, child_id, result)

    async def recover(self) -> None:
        """Clean up after a crash. The database knows the truth, not the Redis lists."""
        for child_id, status in await self._db(find_unfinished, self.account_id):
            if status is ChildOrderStatus.SENT:
                await self._db(save_unknown_outcome, child_id)
            else:
                await self.handle(child_id)  # blocks it if it is too old by now
        await self._redis.delete(processing_key(self.account_id))


class AlreadyRunningError(Exception):
    """Another process is running the workers."""


class WorkerPool:
    """Runs a worker for every enabled account, also for accounts enabled later."""

    def __init__(
        self,
        registry: ConnectorRegistry,
        redis: AsyncRedis,
        factory: SessionFactory,
        *,
        supervise_seconds: float = SUPERVISE_SECONDS,
    ) -> None:
        self._registry = registry
        self._redis = redis
        self._factory = factory
        self._supervise_seconds = supervise_seconds
        self._token = secrets.token_hex(16)
        self._stop = asyncio.Event()
        self._tasks: dict[int, asyncio.Task[None]] = {}
        self._db_thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix="worker-db")

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        """Work until stop() is called or this is cancelled, then finish what was started."""
        if not await self._redis.set(LOCK_KEY, self._token, nx=True, ex=LOCK_SECONDS):
            raise AlreadyRunningError
        try:
            while not self._stop.is_set():
                await self._supervise()
                try:
                    await asyncio.wait_for(self._stop.wait(), self._supervise_seconds)
                except TimeoutError:
                    continue
        finally:
            self._stop.set()
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)
            self._db_thread.shutdown()
            if await self._has_lock():
                await self._redis.delete(LOCK_KEY)

    async def _has_lock(self) -> bool:
        return await self._redis.get(LOCK_KEY) in (self._token, self._token.encode())

    async def _supervise(self) -> None:
        try:
            if not await self._has_lock():
                logger.error("Lost the lock: other workers may be running. Stopping.")
                self._stop.set()
                return
            await self._redis.expire(LOCK_KEY, LOCK_SECONDS)
            accounts = await asyncio.get_running_loop().run_in_executor(
                self._db_thread, find_enabled_accounts, self._factory
            )
        except Exception:
            logger.exception("Could not check the accounts, will try again")
            return
        for account in accounts:
            if account.id not in self._tasks:
                worker = AccountWorker(
                    account.id,
                    self._registry.get(account),
                    self._redis,
                    self._factory,
                    db_thread=self._db_thread,
                )
                self._tasks[account.id] = asyncio.create_task(worker.run(self._stop))
                logger.info("Worker started for account %s", account.id)
