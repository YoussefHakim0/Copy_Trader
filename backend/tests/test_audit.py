import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.core.audit import record
from app.core.logging_setup import MASK, register_secret
from app.models import AppendOnlyError, AuditLog, AuditResult, Base


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        yield s
    engine.dispose()


def test_record_saves_all_fields(session):
    record(session, actor="user:1", action="auth.login", target="account:3",
           ip="127.0.0.1", result=AuditResult.OK, details={"method": "password+totp"})
    session.commit()
    row = session.scalars(select(AuditLog)).one()
    expected = ("user:1", "auth.login", "account:3", "127.0.0.1")
    assert (row.actor, row.action, row.target, row.ip) == expected
    assert row.details == {"method": "password+totp"}


def test_sensitive_detail_keys_are_masked(session):
    record(session, actor="user:1", action="account.update",
           details={"mt5_password": "hunter2", "api_key": "abc", "symbol": "EURUSD"})
    assert session.new and next(iter(session.new)).details == {
        "mt5_password": MASK, "api_key": MASK, "symbol": "EURUSD"
    }


def test_known_secret_values_are_masked(session):
    register_secret("leaky-secret-xyz")
    entry = record(session, actor="system", action="test.event",
                   details={"note": "used leaky-secret-xyz here"})
    assert entry.details == {"note": f"used {MASK} here"}


def test_nested_details_are_cleaned(session):
    entry = record(session, actor="system", action="test.event",
                   details={"order": {"symbol": "XAUUSD", "token": "t-123"}})
    assert entry.details == {"order": {"symbol": "XAUUSD", "token": MASK}}


def test_deeply_nested_lists_do_not_crash(session):
    deep = []
    for _ in range(3000):
        deep = [deep]
    entry = record(session, actor="system", action="test.event", details={"list": deep})
    assert "nested too deep" in str(entry.details)


def test_long_strings_are_truncated(session):
    entry = record(session, actor="system", action="test.event", details={"text": "x" * 2000})
    assert len(entry.details["text"]) < 600
    assert entry.details["text"].endswith("[truncated]")


@pytest.mark.parametrize("bad_action", ["Login!", "", "auth login", "x" * 100])
def test_invalid_action_is_rejected(session, bad_action):
    with pytest.raises(ValueError):
        record(session, actor="user:1", action=bad_action)


def test_invalid_ip_is_rejected(session):
    with pytest.raises(ValueError):
        record(session, actor="user:1", action="auth.login", ip="not-an-ip")


def test_python_blocks_updating_an_entry(session):
    entry = record(session, actor="user:1", action="auth.login")
    session.commit()
    entry.actor = "user:2"
    with pytest.raises(AppendOnlyError):
        session.commit()


def test_python_blocks_deleting_an_entry(session):
    entry = record(session, actor="user:1", action="auth.login")
    session.commit()
    session.delete(entry)
    with pytest.raises(AppendOnlyError):
        session.commit()