"""Fixtures shared by the API tests: the real app, an in-memory database and a fake Redis."""

import os
import time

import fakeredis
import pyotp
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.core import sessions
from app.core.config import get_settings
from app.core.crypto import KeyRing, get_keyring
from app.core.db import get_sessionmaker
from app.core.redis_client import get_redis
from app.core.sessions import SessionStore
from app.core.totp import begin_setup, confirm_setup
from app.main import app
from app.models import Base
from app.services.users import create_user
from tests.helpers import CSRF, EMAIL, GOOD, forget_used_codes, good_code, login, make_settings


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        yield s
    engine.dispose()


@pytest.fixture
def ring():
    return KeyRing({1: os.urandom(32)}, current_version=1)


@pytest.fixture
def redis_server():
    return fakeredis.FakeServer()


@pytest.fixture
def redis(redis_server):
    return fakeredis.FakeRedis(server=redis_server)


@pytest.fixture
def settings():
    return make_settings()


@pytest.fixture
def store(redis, settings):
    """The same session store as the app uses in these tests."""
    return SessionStore(redis, settings.session_secret.get_secret_value(), 30 * 60)


@pytest.fixture
def client(db, ring, redis, settings):
    app.dependency_overrides = {
        get_settings: lambda: settings,
        get_keyring: lambda: ring,
        get_redis: lambda: redis,
        get_sessionmaker: lambda: sessionmaker(db.get_bind(), expire_on_commit=False),
    }
    yield TestClient(app, headers=CSRF, client=("203.0.113.7", 50000))
    app.dependency_overrides = {}


@pytest.fixture
def secret(db, ring):
    """Creates the user with 2FA on, and returns the 2FA secret."""
    user = create_user(db, EMAIL, GOOD)
    secret = begin_setup(db, user, ring)
    earlier = time.time() - 300
    assert confirm_setup(db, user, pyotp.TOTP(secret).at(int(earlier)), ring, now=earlier)
    db.commit()
    return secret


@pytest.fixture
def logged_in(client, db, secret):
    """A logged-in browser that may use the current 2FA code again."""
    assert login(client, good_code(secret)).status_code == 200
    forget_used_codes(db)
    return client


@pytest.fixture
def later(monkeypatch):
    """Moves the session clock forward."""

    def move(seconds):
        now = time.time() + seconds
        monkeypatch.setattr(sessions, "_now", lambda: now)

    return move
