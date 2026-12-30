"""Login sessions, stored server-side in Redis.

The browser gets a random 256-bit token in a cookie. Redis only stores the token's
SHA-256 fingerprint, so someone who can read Redis still can't log in with what they find.

A session ends after SESSION_IDLE_MINUTES without activity, and always after 12 hours.
Never log a token.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from dataclasses import asdict, dataclass, replace

from redis import Redis

ABSOLUTE_MAX_SECONDS = 12 * 60 * 60
KEY_PREFIX = "session:"


def _now() -> float:
    return time.time()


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


class SessionStore:
    def __init__(self, redis: Redis, secret: str, idle_seconds: int) -> None:
        self._redis = redis
        self._secret = secret.encode("utf-8")
        self._idle_seconds = idle_seconds

    def key(self, token: str) -> str:
        """The Redis key: a SHA-256 fingerprint of the token, keyed with SESSION_SECRET.

        Without the secret, someone who can write to Redis can't make up a session.
        """
        return KEY_PREFIX + hmac.new(self._secret, token.encode("utf-8"), "sha256").hexdigest()

    def _start(self, data: SessionData) -> str:
        token = secrets.token_urlsafe(32)  # 32 bytes = 256 random bits
        lifetime = min(self._idle_seconds, max(int(data.expires_at - _now()), 1))
        self._redis.set(self.key(token), json.dumps(asdict(data)), ex=lifetime)
        return token

    def create(self, user_id: int, credential: str) -> str:
        """Start a session after a login (with a 2FA code). Returns the token for the cookie."""
        now = _now()
        return self._start(SessionData(user_id, now + ABSOLUTE_MAX_SECONDS, now, credential))

    def load(self, token: str) -> SessionData | None:
        """Return the session and restart the idle timer, or None if the session is over."""
        key = self.key(token)
        raw = self._redis.get(key)
        if raw is None:
            return None
        try:
            data = SessionData(**json.loads(raw))
        except TypeError:  # saved by an older version of the app: log in again
            self._redis.delete(key)
            return None
        remaining = int(data.expires_at - _now())
        if remaining <= 0:
            self._redis.delete(key)
            return None
        # expire() does nothing if the key is gone, so it can't revive a logged-out session
        if not self._redis.expire(key, min(self._idle_seconds, remaining)):
            return None
        return data

    def mark_2fa_confirmed(self, token: str, data: SessionData) -> None:
        updated = replace(data, totp_confirmed_at=_now())
        # xx: only if the session still exists. keepttl: leave the idle timer alone
        self._redis.set(self.key(token), json.dumps(asdict(updated)), xx=True, keepttl=True)

    def renew(self, token: str, data: SessionData, credential: str) -> str:
        """Swap the token after a password change. The 12-hour limit does not start again."""
        self.delete(token)
        return self._start(replace(data, credential=credential))

    def delete(self, token: str) -> None:
        self._redis.delete(self.key(token))
