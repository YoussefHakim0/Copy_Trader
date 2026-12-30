from functools import lru_cache

import redis
import redis.asyncio

from app.core.config import get_settings


@lru_cache
def get_redis() -> redis.Redis:
    return redis.Redis.from_url(
        get_settings().redis_url.get_secret_value(),
        socket_timeout=2,
        socket_connect_timeout=2,
    )


def create_async_redis() -> redis.asyncio.Redis:
    """For the workers. Not shared: it belongs to the event loop it is created in."""
    return redis.asyncio.Redis.from_url(
        get_settings().redis_url.get_secret_value(),
        socket_timeout=5,  # must be longer than the workers wait for a new order
        socket_connect_timeout=2,
    )
