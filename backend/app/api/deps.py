"""Shared building blocks for the API routes."""

import ipaddress
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from redis import Redis
from sqlalchemy.orm import Session, sessionmaker

from app.core.audit import record_independent
from app.core.config import Settings, get_settings
from app.core.crypto import KeyRing, get_keyring
from app.core.db import get_sessionmaker
from app.core.rate_limit import count_attempt, undo_attempt
from app.core.redis_client import get_redis
from app.core.sessions import SessionData, SessionStore, credential_tag
from app.models import AuditResult, User

SESSION_COOKIE = "copier_session"

SettingsDep = Annotated[Settings, Depends(get_settings)]
RedisDep = Annotated[Redis, Depends(get_redis)]
KeyRingDep = Annotated[KeyRing, Depends(get_keyring)]
SessionFactoryDep = Annotated[sessionmaker[Session], Depends(get_sessionmaker)]


def get_db(factory: SessionFactoryDep) -> Iterator[Session]:
    with factory() as session:
        yield session


DbDep = Annotated[Session, Depends(get_db)]


def get_client_ip(request: Request) -> str | None:
    """The address of whoever connected to us.

    X-Forwarded-For is not read here, because anyone can fake that header. Behind Caddy,
    uvicorn must be told to trust only Caddy (deployment step).
    """
    try:
        return str(ipaddress.ip_address(request.client.host)) if request.client else None
    except ValueError:
        return None


ClientIpDep = Annotated[str | None, Depends(get_client_ip)]


def get_session_store(redis: RedisDep, settings: SettingsDep) -> SessionStore:
    return SessionStore(
        redis, settings.session_secret.get_secret_value(), settings.session_idle_minutes * 60
    )


SessionStoreDep = Annotated[SessionStore, Depends(get_session_store)]


@dataclass(frozen=True)
class CurrentLogin:
    user: User
    session: SessionData
    token: str = field(repr=False)  # never print it


def get_current_login(request: Request, sessions: SessionStoreDep, db: DbDep) -> CurrentLogin:
    """The user plus their session. Answers 401 without a valid session."""
    token = request.cookies.get(SESSION_COOKIE)
    data = sessions.load(token) if token else None
    user = db.get(User, data.user_id) if data else None
    if user is None or data.credential != credential_tag(user.password_hash):
        if data:
            sessions.delete(token)  # the password was changed since this login
        raise HTTPException(status_code=401, detail="not logged in")
    return CurrentLogin(user=user, session=data, token=token)


CurrentLoginDep = Annotated[CurrentLogin, Depends(get_current_login)]


def get_current_user(login: CurrentLoginDep) -> User:
    """Use this on every route that needs a login."""
    return login.user


CurrentUserDep = Annotated[User, Depends(get_current_user)]


def require_recent_2fa(max_age_minutes: int = 5) -> Callable[..., CurrentLogin]:
    """Use this on every sensitive route: Depends(require_recent_2fa()).

    Answers 403 "2fa_required" if the last 2FA code is too old. The dashboard then asks
    for a code, sends it to POST /auth/confirm-2fa, and tries again.
    """

    def dependency(login: CurrentLoginDep) -> CurrentLogin:
        if not login.session.confirmed_within(max_age_minutes * 60):
            raise HTTPException(status_code=403, detail="2fa_required")
        return login

    return dependency


@dataclass
class AttemptGuard:
    """The per-IP limit and the audit entries for failed password and code checks."""

    session_factory: SessionFactoryDep
    redis: RedisDep
    settings: SettingsDep
    ip: ClientIpDep

    @property
    def _key(self) -> str:
        return f"login-attempts:{self.ip or 'unknown'}"

    @property
    def _window(self) -> int:
        return self.settings.login_ip_window_minutes * 60

    def denied(self, action: str, reason: str, *, actor: str, user_id: int | None = None) -> None:
        record_independent(
            self.session_factory,
            actor=actor,
            action=action,
            result=AuditResult.DENIED,
            target=None if user_id is None else f"user:{user_id}",
            ip=self.ip,
            details={"reason": reason},
        )

    def count(self, action: str, *, actor: str) -> None:
        """Count this attempt. Answers 429 if this IP address made too many."""
        limit = count_attempt(
            self.redis, self._key, self.settings.login_ip_max_attempts, self._window
        )
        if not limit.exceeded:
            return
        if limit.just_exceeded:  # once per window, so an attacker can't flood the audit log
            self.denied(action, "rate_limited", actor=actor)
        raise HTTPException(
            status_code=429,
            detail="too many attempts, try again later",
            headers={"Retry-After": str(limit.retry_after)},
        )

    def uncount(self) -> None:
        """The attempt was correct: only failures should count."""
        undo_attempt(self.redis, self._key, self._window)


AttemptGuardDep = Annotated[AttemptGuard, Depends()]
