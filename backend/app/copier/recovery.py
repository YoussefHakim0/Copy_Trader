"""Finds out what happened to orders with the status "unknown".

The one rule: ask the broker first. An order is only sent again if the broker has surely
never received it, and always with the same client_order_id.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from redis import RedisError
from redis.asyncio import Redis as AsyncRedis

from app.connectors.base import BrokerConnector
from app.connectors.registry import ConnectorRegistry
from app.copier.dispatch import queue_key
from app.copier.risk import DEFAULT_MAX_AGE, KILL_SWITCH_KEY, RiskEngine, kill_switch_from
from app.copier.steps import DbThread, find_unknown, give_up_unqueued, settle_unknown
from app.models import Account, ChildOrderStatus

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


class UnknownResolver:
    """The background loop: looks for unknown orders and settles each of them."""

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
        self._busy: dict[int, asyncio.Task[None]] = {}
        self._failures: dict[int, int] = {}
        self._not_before: dict[int, float] = {}

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.start_due()
            except Exception:
                logger.exception("Could not look for unknown orders, will try again")
            try:
                await asyncio.wait_for(stop.wait(), self._poll_seconds)
            except TimeoutError:
                continue
        await asyncio.gather(*self._busy.values(), return_exceptions=True)

    async def start_due(self) -> None:
        """Start one task per order, so a slow broker doesn't hold up the others."""
        now = asyncio.get_running_loop().time()
        for child_id, client_order_id, account in await self._db.run(find_unknown):
            if child_id not in self._busy and self._not_before.get(child_id, 0) <= now:
                self._busy[child_id] = asyncio.create_task(
                    self._resolve(child_id, client_order_id, account)
                )

    async def _resolve(self, child_id: int, client_order_id: str, account: Account) -> None:
        settled = False
        try:
            settled = await resolve_unknown(
                child_id,
                client_order_id,
                account.id,
                self._registry.get(account),
                self._redis,
                self._db,
                max_age=self._max_age,
            )
        except Exception:
            logger.exception("Problem while settling order %s", child_id)
        finally:
            if settled:
                self._failures.pop(child_id, None)
                self._not_before.pop(child_id, None)
            else:
                failures = self._failures[child_id] = self._failures.get(child_id, 0) + 1
                self._not_before[child_id] = (
                    asyncio.get_running_loop().time() + retry_delay(failures)
                )
            del self._busy[child_id]
