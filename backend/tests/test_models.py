import os
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.exc import IntegrityError, StatementError
from sqlalchemy.orm import Session

from app.core.crypto import DecryptionError, KeyRing
from app.models import (
    Account,
    AccountSecret,
    AccountStatus,
    AuditLog,
    AuditResult,
    Base,
    Platform,
    Program,
    SecretKind,
    User,
    secret_context,
)

# SQLite stores decimals as floats; fine for these structure tests, real DB is Postgres
pytestmark = pytest.mark.filterwarnings("ignore:Dialect sqlite:sqlalchemy.exc.SAWarning")


@pytest.fixture
def session():
    engine = create_engine("sqlite://")

    @event.listens_for(engine, "connect")
    def _enable_foreign_keys(dbapi_conn, _record):
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    with Session(engine) as s:
        yield s
    engine.dispose()


@pytest.fixture
def ring() -> KeyRing:
    return KeyRing({1: os.urandom(32)}, current_version=1)


def make_account(**overrides) -> Account:
    values = {
        "label": "HS 100K #1",
        "platform": Platform.MT5,
        "program": Program.HIGH_STAKES,
        "size_usd": Decimal("100000"),
        "broker_login": "1234567",
        "broker_server": "FivePercentOnline-Real",
        "sizing_value": Decimal("1.0"),
        "daily_loss_limit_pct": Decimal("5"),
        "max_loss_limit_pct": Decimal("10"),
    }
    values.update(overrides)
    return Account(**values)


def test_all_tables_are_defined():
    assert set(Base.metadata.tables) == {
        "users",
        "accounts",
        "account_secrets",
        "audit_log",
        "master_orders", "master_actions", "child_actions",
        "child_orders",
    }


def test_new_account_is_disabled_and_disconnected(session):
    acc = make_account()
    session.add(acc)
    session.commit()
    assert acc.enabled is False
    assert acc.status == AccountStatus.DISCONNECTED


def test_negative_size_is_rejected(session):
    session.add(make_account(size_usd=Decimal("-1")))
    with pytest.raises(IntegrityError):
        session.flush()


def test_loss_limit_over_100_percent_is_rejected(session):
    session.add(make_account(daily_loss_limit_pct=Decimal("150")))
    with pytest.raises(IntegrityError):
        session.flush()


def test_unknown_program_is_rejected(session):
    session.add(make_account(program="vip_program"))
    with pytest.raises((LookupError, StatementError)):
        session.flush()


def test_secret_roundtrip_through_database(session, ring):
    acc = make_account()
    session.add(acc)
    session.flush()

    secret = AccountSecret(account_id=acc.id, kind=SecretKind.MT5_PASSWORD)
    secret.store(ring.encrypt("mt5-pass-123", secret_context(acc.id, SecretKind.MT5_PASSWORD)))
    session.add(secret)
    session.commit()
    session.expire_all()

    loaded = session.scalars(select(AccountSecret)).one()
    assert b"mt5-pass-123" not in loaded.ciphertext
    assert ring.decrypt(loaded.load(), loaded.context) == "mt5-pass-123"


def test_secret_cannot_be_used_for_another_account(session, ring):
    acc1, acc2 = make_account(), make_account(label="HS 100K #2", broker_login="7654321")
    session.add_all([acc1, acc2])
    session.flush()
    enc = ring.encrypt("mt5-pass-123", secret_context(acc1.id, SecretKind.MT5_PASSWORD))
    with pytest.raises(DecryptionError):
        ring.decrypt(enc, secret_context(acc2.id, SecretKind.MT5_PASSWORD))


def test_only_one_secret_per_kind_per_account(session, ring):
    acc = make_account()
    session.add(acc)
    session.flush()
    ctx = secret_context(acc.id, SecretKind.MT5_PASSWORD)
    for _ in range(2):
        s = AccountSecret(account_id=acc.id, kind=SecretKind.MT5_PASSWORD)
        s.store(ring.encrypt("pw-123456", ctx))
        session.add(s)
    with pytest.raises(IntegrityError):
        session.flush()


def test_deleting_account_deletes_its_secrets(session, ring):
    acc = make_account()
    session.add(acc)
    session.flush()
    s = AccountSecret(account_id=acc.id, kind=SecretKind.MT5_PASSWORD)
    s.store(ring.encrypt("pw-123456", s.context))
    session.add(s)
    session.commit()

    session.delete(acc)
    session.commit()
    assert session.scalar(select(func.count()).select_from(AccountSecret)) == 0

def test_duplicate_email_is_rejected(session):
    session.add_all(
        [
            User(email="me@example.com", password_hash="h1"),
            User(email="me@example.com", password_hash="h2"),
        ]
    )
    with pytest.raises(IntegrityError):
        session.flush()

def test_reprs_hide_sensitive_fields(session, ring):
    user = User(email="me@example.com", password_hash="argon2-hash-value")
    assert "argon2-hash-value" not in repr(user)
    s = AccountSecret(account_id=1, kind=SecretKind.MT5_PASSWORD)
    s.store(ring.encrypt("pw-123456", s.context))
    assert "ciphertext" not in repr(s)


def test_audit_log_stores_details(session):
    session.add(
        AuditLog(actor="user:1", action="login", ip="127.0.0.1", result=AuditResult.OK,
                 details={"method": "password+totp"})
    )
    session.commit()
    row = session.scalars(select(AuditLog)).one()
    assert row.details == {"method": "password+totp"}
    assert row.at is not None