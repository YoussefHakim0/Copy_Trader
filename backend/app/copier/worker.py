"""Sends the queued orders and actions to the brokers: one worker per account, all in one
process, and everything for one account in the order it was asked for.

If the outcome isn't clear, the worker marks it "unknown" and goes on. It never
sends anything again itself: that is decided in recovery.py, after asking the broker.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from datetime import timedelta
from decimal import Decimal

from redis.asyncio import Redis as AsyncRedis

from app.connectors.base import BrokerConnector, OrderRejected
from app.connectors.registry import ConnectorRegistry
from app.copier.action_steps import (
    ActionJob,
    BrokerView,
    Command,
    Wait,
    find_action_job,
    mark_action_unknown,
    mark_unfinished_actions_as_unknown,
    save_action_done,
    save_action_refused,
    start_action,
)
from app.copier.dispatch import parse_item, processing_key, queue_key
from app.copier.recovery import UnknownResolver
from app.copier.risk import DEFAULT_MAX_AGE, KILL_SWITCH_KEY, RiskEngine, kill_switch_from
from app.copier.steps import (
    DbThread,
    SessionFactory,
    claim_child,
    find_accounts_to_serve,
    mark_unfinished_as_unknown,
    mark_unknown,
    save_result,
)

logger = logging.getLogger(__name__)

ORDER_TIMEOUT = 10.0  # seconds to wait for the broker's answer
RETRY_PAUSE = 1.0  # seconds to wait after a problem with Redis, the database or the broker
LOCK_KEY = "orders:workers-lock"
LOCK_SECONDS = 30
SUPERVISE_SECONDS = 5.0
TURN_PAUSE = 0.2  # seconds before asking again if it is this action's turn


class AccountWorker:
    def __init__(
        self,
        account_id: int,
        connector: BrokerConnector,
        redis: AsyncRedis,
        db: DbThread,
        *,
        engine: RiskEngine | None = None,
        max_age: timedelta = DEFAULT_MAX_AGE,
        order_timeout: float = ORDER_TIMEOUT,
    ) -> None:
        self.account_id = account_id
        self._connector = connector
        self._redis = redis
        self._db = db
        self._engine = engine or RiskEngine()
        self._max_age = max_age
        self._order_timeout = order_timeout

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
        """Handle the next order or action. False if none arrived in time."""
        processing = processing_key(self.account_id)
        raw = await self._redis.blmove(
            queue_key(self.account_id), processing, wait_seconds, "RIGHT", "LEFT"
        )
        if raw is None:
            return False
        is_action, item_id = parse_item(raw)
        if not is_action:
            await self.handle(item_id)
        elif await self.handle_action(item_id) is Wait.WAIT:
            await asyncio.sleep(TURN_PAUSE)
            await self._redis.lpush(queue_key(self.account_id), raw)  # back in line
        # Only now, after the result is saved: a crash before this line loses nothing
        await self._redis.lrem(processing, 1, raw)
        return True

    async def handle(self, child_id: int) -> None:
        kill_switch = kill_switch_from(await self._redis.get(KILL_SWITCH_KEY))
        request = await self._db.run(
            claim_child, child_id, self.account_id, self._engine, kill_switch, self._max_age
        )
        if request is None:
            return
        try:
            result = await asyncio.wait_for(
                self._connector.place_order(request), self._order_timeout
            )
        except Exception as exc:
            # Connection lost, no answer in time, or anything else we can't be sure about
            logger.error("Order %s: outcome unknown (%s)", child_id, type(exc).__name__)
            await self._db.run(mark_unknown, child_id, type(exc).__name__)
            return
        await self._db.run(save_result, child_id, result)

    async def handle_action(self, action_id: int) -> Wait | None:
        """WAIT means: not its turn yet, nothing was done."""
        job = await self._db.run(find_action_job, action_id, self.account_id)
        if not isinstance(job, ActionJob):
            return job
        try:
            view = await asyncio.wait_for(self._look(job), self._order_timeout)
            command = await self._db.run(
                start_action, action_id, self.account_id, view, self._max_age
            )
            if not isinstance(command, Command):
                return command
            price, order_id = await asyncio.wait_for(self._send(command), self._order_timeout)
        except OrderRejected as exc:
            still_open = await self._is_open(job.position_id)
            await self._db.run(save_action_refused, action_id, exc.reason, still_open)
        except Exception as exc:
            logger.error("Action %s: outcome unknown (%s)", action_id, type(exc).__name__)
            await self._db.run(mark_action_unknown, action_id, type(exc).__name__)
        else:
            await self._db.run(save_action_done, action_id, price, order_id)
        return None

    async def _look(self, job: ActionJob) -> BrokerView:
        positions = await self._connector.get_positions()
        return BrokerView(
            position=next((p for p in positions if p.position_id == job.position_id), None),
            spec=await self._connector.get_symbol_spec(job.symbol),
            price=await self._connector.get_price(job.symbol),
        )

    async def _send(self, command: Command) -> tuple[Decimal | None, str | None]:
        if command.sl is not None:
            await self._connector.modify_position(
                command.position_id, sl=command.sl, tp=command.tp
            )
            return None, None
        answer = await self._connector.close_position(command.position_id, command.volume)
        return answer.fill_price, answer.broker_order_id

    async def _is_open(self, position_id: str) -> bool:
        """In doubt yes: then the copy keeps counting as open."""
        try:
            positions = await asyncio.wait_for(
                self._connector.get_positions(), self._order_timeout
            )
        except Exception:
            return True
        return any(p.position_id == position_id for p in positions)

    async def recover(self) -> None:
        """After a crash: whatever isn't waiting in the queue any more counts as unknown.

        The database knows the truth, not the Redis lists. This also finds orders that
        Redis has lost. Nothing is sent here: the UnknownResolver asks the broker first.
        """
        items = await self._redis.lrange(queue_key(self.account_id), 0, -1)
        orders: set[int] = set()
        actions: set[int] = set()
        for is_action, item_id in map(parse_item, items):
            (actions if is_action else orders).add(item_id)
        await self._db.run(mark_unfinished_as_unknown, self.account_id, orders)
        await self._db.run(mark_unfinished_actions_as_unknown, self.account_id, actions)
        await self._redis.delete(processing_key(self.account_id))


class AlreadyRunningError(Exception):
    """Another process is running the workers."""


class WorkerPool:
    """Runs a worker for every enabled account, also for accounts enabled later, plus the
    background loop that settles unknown orders and actions."""

    def __init__(
        self,
        registry: ConnectorRegistry,
        redis: AsyncRedis,
        factory: SessionFactory,
        *,
        max_age: timedelta = DEFAULT_MAX_AGE,
        supervise_seconds: float = SUPERVISE_SECONDS,
    ) -> None:
        self._registry = registry
        self._redis = redis
        self._db = DbThread(factory)
        self._max_age = max_age
        self._resolver = UnknownResolver(registry, redis, self._db, max_age=max_age)
        self._supervise_seconds = supervise_seconds
        self._token = secrets.token_hex(16)
        self._stop = asyncio.Event()
        self._tasks: dict[int, asyncio.Task[None]] = {}

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        """Work until stop() is called or this is cancelled, then finish what was started."""
        if not await self._redis.set(LOCK_KEY, self._token, nx=True, ex=LOCK_SECONDS):
            raise AlreadyRunningError
        resolver = asyncio.create_task(self._resolver.run(self._stop))
        try:
            while not self._stop.is_set():
                await self._supervise()
                try:
                    await asyncio.wait_for(self._stop.wait(), self._supervise_seconds)
                except TimeoutError:
                    continue
        finally:
            self._stop.set()
            await asyncio.gather(resolver, *self._tasks.values(), return_exceptions=True)
            self._db.close()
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
            accounts = await self._db.run(find_accounts_to_serve)
        except Exception:
            logger.exception("Could not check the accounts, will try again")
            return
        for account in accounts:
            if account.id not in self._tasks:
                worker = AccountWorker(
                    account.id,
                    self._registry.get(account),
                    self._redis,
                    self._db,
                    max_age=self._max_age,
                )
                self._tasks[account.id] = asyncio.create_task(worker.run(self._stop))
                logger.info("Worker started for account %s", account.id)
