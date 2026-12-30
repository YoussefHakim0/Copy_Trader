"""Run the workers that send queued orders to the brokers (only simulated ones for now).

Run from the backend folder:  python -m app.cli.run_workers
Stop with Ctrl+C: an order that has been started is finished first.
"""

import asyncio
import sys
from datetime import timedelta

from app.connectors.base import BrokerError
from app.connectors.registry import get_registry
from app.copier.worker import LOCK_SECONDS, AlreadyRunningError, WorkerPool
from app.core.config import get_settings
from app.core.db import get_sessionmaker
from app.core.logging_setup import setup_logging
from app.core.redis_client import create_async_redis


async def run() -> int:
    registry = get_registry()
    redis = create_async_redis()
    try:
        max_age = timedelta(seconds=get_settings().order_max_age_seconds)
        pool = WorkerPool(registry, redis, get_sessionmaker(), max_age=max_age)
        print("Workers are running (simulated broker). Press Ctrl+C to stop.", flush=True)
        try:
            await pool.run()
        except asyncio.CancelledError:
            print("Stopped cleanly.")  # Ctrl+C
            return 0
        print("Stopped: see the log above.")
        return 1
    except AlreadyRunningError:
        print(
            "Error: the workers are already running in another window. If they crashed,"
            f" wait {LOCK_SECONDS} seconds and try again."
        )
        return 1
    finally:
        await redis.aclose()


def main() -> int:
    setup_logging()
    try:
        return asyncio.run(run())
    except BrokerError as exc:
        print(f"Error: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
