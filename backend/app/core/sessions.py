"""Login sessions, stored server-side in Redis.

The browser gets a random 256-bit token in a cookie. Redis only stores the token's
SHA-256 hash, so someone who can read Redis still can't log in with what they find.

A session ends after SESSION_IDLE_MINUTES without activity, and always after 12 hours.
Never log a token.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time

from redis import Redis

ABSOLUTE_MAX_SECONDS = 12 * 60 * 60
KEY_PREFIX = "session:"


def _now() -> float:
    return time.time()


def session_key(token: str) -> str:
    return KEY_PREFIX + hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_session(redis: Redis, user_id: int, idle_seconds: int) -> str:
    """Start a session and return its token, to put in the cookie."""
    token = secrets.token_urlsafe(32)  # 32 bytes = 256 random bits
    data = json.dumps({"user_id": user_id, "expires_at": _now() + ABSOLUTE_MAX_SECONDS})
    redis.set(session_key(token), data, ex=min(idle_seconds, ABSOLUTE_MAX_SECONDS))
    return token


def load_session(redis: Redis, token: str, idle_seconds: int) -> int | None:
    """Return the user id and restart the idle timer, or None if the session is over."""
    key = session_key(token)
    raw = redis.get(key)
    if raw is None:
        return None
    data = json.loads(raw)
    remaining = int(data["expires_at"] - _now())
    if remaining <= 0:
        redis.delete(key)
        return None
    # expire() does nothing if the key is gone, so it can't revive a logged-out session
    if not redis.expire(key, min(idle_seconds, remaining)):
        return None
    return data["user_id"]


def delete_session(redis: Redis, token: str) -> int | None:
    """End the session. Returns its user id, or None if there was no such session."""
    raw = redis.getdel(session_key(token))
    return None if raw is None else json.loads(raw)["user_id"]
