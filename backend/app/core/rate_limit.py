"""A simple counter per key in Redis, e.g. login attempts per IP address."""

from __future__ import annotations

from dataclasses import dataclass

from redis import Redis


@dataclass(frozen=True)
class RateLimit:
    count: int  # attempts in this window, including this one
    limit: int
    retry_after: int  # seconds until the counter starts again

    @property
    def exceeded(self) -> bool:
        return self.count > self.limit

    @property
    def just_exceeded(self) -> bool:
        """True only for the first blocked attempt in the window."""
        return self.count == self.limit + 1


def count_attempt(redis: Redis, key: str, limit: int, window_seconds: int) -> RateLimit:
    # One transaction, so a counter can never be left behind without an expiry time
    with redis.pipeline(transaction=True) as pipe:
        pipe.set(key, 0, ex=window_seconds, nx=True)
        pipe.incr(key)
        pipe.ttl(key)
        _, count, ttl = pipe.execute()
    return RateLimit(count=count, limit=limit, retry_after=max(ttl, 1))


def undo_attempt(redis: Redis, key: str, window_seconds: int) -> None:
    """Take one attempt off the counter, for actions where only failures should count."""
    with redis.pipeline(transaction=True) as pipe:
        pipe.set(key, 0, ex=window_seconds, nx=True)  # never create a key without expiry
        pipe.decr(key)
        pipe.execute()
