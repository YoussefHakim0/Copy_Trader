"""Logins at the same instant, against the real PostgreSQL from Docker.

SQLite can't test this. Everything happens in a temporary schema with its own tables,
which is removed afterwards, so the real tables are never touched. Skipped if
PostgreSQL isn't running.
"""

import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pyotp
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateSchema, DropSchema

from app.core.crypto import KeyRing
from app.core.totp import begin_setup, confirm_setup
from app.models import Base, User
from app.services.auth import LoginDenied, log_in
from app.services.users import create_user
from tests.test_auth_api import EMAIL, GOOD, make_settings
from tests.test_migrations import ENGINE

pytestmark = pytest.mark.skipif(ENGINE is None, reason="PostgreSQL is not running")

ATTEMPTS = 4


@pytest.fixture
def engine():
    schema = f"test_{uuid.uuid4().hex}"
    with ENGINE.begin() as conn:
        conn.execute(CreateSchema(schema))
    engine = create_engine(
        ENGINE.url,
        pool_size=ATTEMPTS + 1,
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


def test_logins_at_the_same_instant(engine):
    ring = KeyRing({1: os.urandom(32)}, current_version=1)
    settings = make_settings(login_max_attempts=3)
    with Session(engine) as db:
        user = create_user(db, EMAIL, GOOD)
        secret = begin_setup(db, user, ring)
        earlier = time.time() - 300
        assert confirm_setup(db, user, pyotp.TOTP(secret).at(int(earlier)), ring, now=earlier)
        db.commit()

    def all_at_once(password):
        code = pyotp.TOTP(secret).now()
        barrier = Barrier(ATTEMPTS)

        def attempt(_):
            with Session(engine) as db:
                barrier.wait(timeout=10)
                try:
                    log_in(
                        db, email=EMAIL, password=password, code=code,
                        ip=None, ring=ring, settings=settings,
                    )
                except LoginDenied as denied:
                    return denied.reason
                return "ok"

        with ThreadPoolExecutor(ATTEMPTS) as pool:
            return sorted(pool.map(attempt, range(ATTEMPTS)))

    # One code, four logins: exactly one gets in, and three failures lock the user
    assert all_at_once(GOOD) == ["bad_totp"] * 3 + ["ok"]

    with Session(engine) as db:
        user = db.scalars(select(User)).one()
        user.failed_login_count, user.locked_until = 0, None
        db.commit()

    # Four wrong guesses with a limit of three: none slips past the counter
    assert all_at_once("wrong-password") == ["bad_password"] * 3 + ["locked"]
