"""Shared building blocks for the API routes."""

import ipaddress
from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from redis import Redis
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings, get_settings
from app.core.crypto import KeyRing, get_keyring
from app.core.db import get_sessionmaker
from app.core.redis_client import get_redis
from app.core.sessions import load_session
from app.models import User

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


def get_current_user(
    request: Request, redis: RedisDep, db: DbDep, settings: SettingsDep
) -> User:
    """Use this on every route that needs a login. Answers 401 without a valid session."""
    token = request.cookies.get(SESSION_COOKIE)
    user_id = load_session(redis, token, settings.session_idle_minutes * 60) if token else None
    user = db.get(User, user_id) if user_id is not None else None
    if user is None:
        raise HTTPException(status_code=401, detail="not logged in")
    return user


CurrentUserDep = Annotated[User, Depends(get_current_user)]
