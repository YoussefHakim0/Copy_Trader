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
from dataclasses import asdict, dataclass, replace

from redis import Redis

ABSOLUTE_MAX_SECONDS = 12 * 60 * 60
KEY_PREFIX = "session:"


def _now() -> float:
    return time.time()


def session_key(token: str) -> str:
    return KEY_PREFIX + hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class SessionData:
    user_id: int
    expires_at: float  # the 12-hour limit
    totp_confirmed_at: float  # when a 2FA code was last accepted in this session
    credential: str  # see credential_tag()

    def confirmed_within(self, seconds: float) -> bool:
        return _now() - self.totp_confirmed_at <= seconds


def credential_tag(password_hash: str) -> str:
    """A fingerprint of the stored password hash, saved in each session.

    A session is only valid while it matches the user's current hash, so changing the
    password ends every older session at once.
    """
    return hashlib.sha256(password_hash.encode("utf-8")).hexdigest()


def _start(redis: Redis, data: SessionData, idle_seconds: int) -> str:
    token = secrets.token_urlsafe(32)  # 32 bytes = 256 random bits
    lifetime = min(idle_seconds, max(int(data.expires_at - _now()), 1))
    redis.set(session_key(token), json.dumps(asdict(data)), ex=lifetime)
    return token


def create_session(redis: Redis, user_id: int, credential: str, idle_seconds: int) -> str:
    """Start a session after a login (with a 2FA code). Returns the token for the cookie."""
    now = _now()
    data = SessionData(user_id, now + ABSOLUTE_MAX_SECONDS, now, credential)
    return _start(redis, data, idle_seconds)


def load_session(redis: Redis, token: str, idle_seconds: int) -> SessionData | None:
    """Return the session and restart the idle timer, or None if the session is over."""
    key = session_key(token)
    raw = redis.get(key)
    if raw is None:
        return None
    try:
        data = SessionData(**json.loads(raw))
    except TypeError:  # saved by an older version of the app: log in again
        redis.delete(key)
        return None
    remaining = int(data.expires_at - _now())
    if remaining <= 0:
        redis.delete(key)
        return None
    # expire() does nothing if the key is gone, so it can't revive a logged-out session
    if not redis.expire(key, min(idle_seconds, remaining)):
        return None
    return data


def mark_2fa_confirmed(redis: Redis, token: str, data: SessionData) -> None:
    updated = replace(data, totp_confirmed_at=_now())
    # xx: only if the session still exists. keepttl: leave the idle timer alone
    redis.set(session_key(token), json.dumps(asdict(updated)), xx=True, keepttl=True)


def renew_session(
    redis: Redis, token: str, data: SessionData, credential: str, idle_seconds: int
) -> str:
    """Swap the token after a password change. The 12-hour limit does not start again."""
    redis.delete(session_key(token))
    return _start(redis, replace(data, credential=credential), idle_seconds)


def delete_session(redis: Redis, token: str) -> int | None:
    """End the session. Returns its user id, or None if there was no such session."""
    raw = redis.getdel(session_key(token))
    return None if raw is None else json.loads(raw)["user_id"]
