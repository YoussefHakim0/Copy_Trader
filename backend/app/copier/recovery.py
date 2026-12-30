"""Finds out what happened to orders and actions with the status "unknown".

The one rule: ask the broker first. An order is only sent again if the broker has surely
never received it, and always with the same client_order_id. An action (move the SL, close)
is only tried again if the real position shows that it wasn't carried out.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine
from datetime import timedelta

from redis import RedisError
from redis.asyncio import Redis as AsyncRedis

from app.connectors.base import BrokerConnector
from app.connectors.registry import ConnectorRegistry
from app.copier.action_steps import (
    SETTLE_TIME,
    Wait,
    find_unknown_actions,
    give_up_unqueued_action,
    settle_unknown_action,
)
from app.copier.dispatch import action_item, queue_key
from app.copier.risk import DEFAULT_MAX_AGE, KILL_SWITCH_KEY, RiskEngine, kill_switch_from
from app.copier.steps import DbThread, find_unknown, give_up_unqueued, settle_unknown
from app.models import ChildActionStatus, ChildOrderStatus

logger = logging.getLogger(__name__)

BROKER_TIMEOUT = 5.0  # seconds
MAX_DELAY = 15.0
POLL_SECONDS = 0.5


def retry_delay(failures: int) -> float:
    """Seconds to wait after this many failed tries in a row: 1, 2, 4, 8, 15, 15..."""
    return min(2.0 ** min(failures - 1, 10), MAX_DELAY)


async def resolve_unknown(
    child_id: int,
    client_order_id: str,
    account_id: int,
    connector: BrokerConnector,
    redis: AsyncRedis,
    db: DbThread,
    *,
    engine: RiskEngine | None = None,
    max_age: timedelta = DEFAULT_MAX_AGE,
    timeout: float = BROKER_TIMEOUT,  # noqa: ASYNC109 - passed on to asyncio.timeout
) -> bool:
    """Settle one unknown order. False if the broker gave no answer: try again later."""
    try:
        async with asyncio.timeout(timeout):
            await connector.connect()
            answer = await connector.find_by_client_order_id(client_order_id)
    except Exception as exc:
        logger.warning("Order %s is still unknown (%s)", child_id, type(exc).__name__)
        return False

    kill_switch = kill_switch_from(await redis.get(KILL_SWITCH_KEY))
    status = await db.run(
        settle_unknown, child_id, answer, engine or RiskEngine(), kill_switch, max_age
    )
    if status is ChildOrderStatus.QUEUED:
        try:
            await redis.lpush(queue_key(account_id), child_id)
        except RedisError:
            logger.exception("Could not queue order %s again", child_id)
            await db.run(give_up_unqueued, child_id)
    return True


async def resolve_unknown_action(
    action_id: int,
    position_id: str | None,
    account_id: int,
    connector: BrokerConnector,
    redis: AsyncRedis,
    db: DbThread,
    *,
    max_age: timedelta = DEFAULT_MAX_AGE,
    settle_time: timedelta = SETTLE_TIME,
    timeout: float = BROKER_TIMEOUT,  # noqa: ASYNC109 - passed on to asyncio.timeout
) -> bool:
    """Settle one unknown action by looking at the real position. False: try again later."""
    try:
        async with asyncio.timeout(timeout):
            await connector.connect()
            positions = await connector.get_positions()
    except Exception as exc:
        logger.warning("Action %s is still unknown (%s)", action_id, type(exc).__name__)
        return False

    position = next((p for p in positions if p.position_id == position_id), None)
    status = await db.run(settle_unknown_action, action_id, position, max_age, settle_time)
    if status is Wait.WAIT:
        return False
    if status is ChildActionStatus.QUEUED:
        # The worker checks everything again before it sends. Later actions on the same
        # trade wait for this one, so its place in the queue doesn't matter
        try:
            await redis.lpush(queue_key(account_id), action_item(action_id))
        except RedisError:
            logger.exception("Could not queue action %s again", action_id)
            await db.run(give_up_unqueued_action, action_id)
    return True


Key = tuple[str, int]  # ("order" or "action", id)


class UnknownResolver:
    """The background loop: looks for unknown orders and actions, and settles each of them."""

    def __init__(
        self,
        registry: ConnectorRegistry,
        redis: AsyncRedis,
        db: DbThread,
        *,
        max_age: timedelta = DEFAULT_MAX_AGE,
        poll_seconds: float = POLL_SECONDS,
    ) -> None:
        self._registry = registry
        self._redis = redis
        self._db = db
        self._max_age = max_age
        self._poll_seconds = poll_seconds
        self._busy: dict[Key, asyncio.Task[None]] = {}
        self._failures: dict[Key, int] = {}
        self._not_before: dict[Key, float] = {}

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.start_due()
            except Exception:
                logger.exception("Could not look for unknown orders and actions, will try again")
            try:
                await asyncio.wait_for(stop.wait(), self._poll_seconds)
            except TimeoutError:
                continue
        await asyncio.gather(*self._busy.values(), return_exceptions=True)

    async def start_due(self) -> None:
        """Start one task per order or action, so a slow broker doesn't hold up the others."""
        for kind, find, resolve in (
            ("order", find_unknown, resolve_unknown),
            ("action", find_unknown_actions, resolve_unknown_action),
        ):
            now = asyncio.get_running_loop().time()
            for item_id, broker_key, account in await self._db.run(find):
                key = (kind, item_id)
                if key in self._busy or self._not_before.get(key, 0) > now:
                    continue

                def settle(
                    resolve=resolve, item_id=item_id, broker_key=broker_key, account=account
                ) -> Coroutine[None, None, bool]:
                    return resolve(
                        item_id, broker_key, account.id, self._registry.get(account),
                        self._redis, self._db, max_age=self._max_age,
                    )

                self._busy[key] = asyncio.create_task(self._resolve(key, settle))

    async def _resolve(self, key: Key, settle: Callable[[], Coroutine[None, None, bool]]) -> None:
        settled = False
        try:
            settled = await settle()
        except Exception:
            logger.exception("Problem while settling %s %s", *key)
        finally:
            if settled:
                self._failures.pop(key, None)
                self._not_before.pop(key, None)
            else:
                failures = self._failures[key] = self._failures.get(key, 0) + 1
                self._not_before[key] = asyncio.get_running_loop().time() + retry_delay(failures)
            del self._busy[key]
