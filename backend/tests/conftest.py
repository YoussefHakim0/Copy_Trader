"""Fixtures shared by the API tests: the real app, an in-memory database and a fake Redis."""

import os
import time
import uuid

import fakeredis
import pyotp
import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import CreateSchema, DropSchema

from app.connectors.registry import SimulatedRegistry
from app.copier.dispatch import TradeRequest, create_master_order
from app.copier.quotes import fetch_quotes
from app.copier.steps import DbThread
from app.copier.worker import AccountWorker
from app.core import sessions
from app.core.config import get_settings
from app.core.crypto import KeyRing, get_keyring
from app.core.db import get_sessionmaker
from app.core.redis_client import get_redis
from app.core.sessions import SessionStore
from app.core.totp import begin_setup, confirm_setup
from app.main import app
from app.models import Account, Base, MasterOrder, OrderSide, User
from app.services.users import create_user
from tests.copier_helpers import SL
from tests.helpers import CSRF, EMAIL, GOOD, forget_used_codes, good_code, login, make_settings
from tests.test_migrations import ENGINE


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


@pytest.fixture
def pg_engine():
    """The real PostgreSQL, but in a temporary schema with its own empty tables, which is
    removed afterwards. The real tables are never touched. Skips if it isn't running."""
    if ENGINE is None:
        pytest.skip("PostgreSQL is not running")
    schema = f"test_{uuid.uuid4().hex}"
    with ENGINE.begin() as conn:
        conn.execute(CreateSchema(schema))
    engine = create_engine(
        ENGINE.url,
        pool_size=10,
        # only this schema is visible, so "users" can't mean the real table
        connect_args={"options": f"-csearch_path={schema}"},
    )
    try:
        Base.metadata.create_all(engine)
        yield engine
    finally:
        engine.dispose()
        with ENGINE.begin() as conn:
            conn.execute(DropSchema(schema, cascade=True))


# --- copier ---


@pytest.fixture
def file_db(tmp_path):
    """A database file instead of memory: the workers use their own thread, and every
    thread needs its own connection."""
    engine = create_engine(f"sqlite:///{tmp_path / 'test.db'}", connect_args={"timeout": 15})
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        yield s
    engine.dispose()


@pytest.fixture
def registry():
    return SimulatedRegistry()


@pytest.fixture
def owner(db):
    user = User(email="me@example.com", password_hash="x")
    db.add(user)
    db.commit()
    return user


class WaitingFakeRedis(fakeredis.FakeAsyncRedis):
    """fakeredis 2.42 doesn't wait in blmove when the list is empty, real Redis does.
    A waiting worker would then block everything else. brpoplpush is the same move."""

    async def blmove(self, first_list, second_list, timeout, src="LEFT", dest="RIGHT"):  # noqa: ASYNC109
        assert (src, dest) == ("RIGHT", "LEFT")
        return await self.brpoplpush(first_list, second_list, timeout)


@pytest_asyncio.fixture
async def async_redis(redis_server):
    client = WaitingFakeRedis(server=redis_server)
    yield client
    await client.aclose()


@pytest.fixture
def factory(db):
    return sessionmaker(db.get_bind(), expire_on_commit=False)


@pytest.fixture
def db_thread(factory):
    thread = DbThread(factory)
    yield thread
    thread.close()


@pytest.fixture
def make_worker(db_thread, async_redis, registry):
    def make(account, **options):
        return AccountWorker(
            account.id, registry.get(account), async_redis, db_thread, **options
        )

    return make


@pytest.fixture
def place(db, redis, registry, owner):
    """Place a trade: by default a EURUSD buy with 20 pips stop loss."""

    async def run(**overrides) -> MasterOrder:
        values = {"symbol": "EURUSD", "side": OrderSide.BUY, "sl": SL}
        values["request_key"] = uuid.uuid4().hex
        request = TradeRequest(**(values | overrides))
        accounts = db.scalars(select(Account).order_by(Account.id)).all()
        quotes = await fetch_quotes(registry, accounts, request.symbol)
        master, _ = create_master_order(
            db, owner, request, redis=redis, get_quotes=lambda _accounts, _symbol: quotes
        )
        return master

    return run
