import base64
import secrets

import pytest
from pydantic import ValidationError

from app.core.config import Settings

GOOD_MASTER_KEY = base64.b64encode(secrets.token_bytes(32)).decode()
GOOD_SESSION_SECRET = secrets.token_urlsafe(48)


def make(drop: str | None = None, **overrides: str) -> Settings:
    values = {
        "app_env": "test",
        "database_url": "postgresql+psycopg://copier:pw-abc123@127.0.0.1:5432/copier",
        "redis_url": "redis://:pw-abc123@127.0.0.1:6379/0",
        "session_secret": GOOD_SESSION_SECRET,
        "master_key": GOOD_MASTER_KEY,
    }
    values.update(overrides)
    if drop:
        values.pop(drop)
    return Settings(_env_file=None, **values)  # ignore the real .env in tests


def test_valid_settings_load():
    s = make()
    assert len(s.master_key_bytes()) == 32


@pytest.mark.parametrize(
    "field", ["app_env", "database_url", "redis_url", "session_secret", "master_key"]
)
def test_missing_required_field_fails(field, monkeypatch):
    monkeypatch.delenv(field.upper(), raising=False)
    with pytest.raises(ValidationError):
        make(drop=field)


def test_live_trading_is_off_by_default(monkeypatch):
    monkeypatch.delenv("ALLOW_LIVE_TRADING", raising=False)
    assert make().allow_live_trading is False
    assert make(allow_live_trading="true").allow_live_trading is True
    with pytest.raises(ValidationError):
        make(allow_live_trading="maybe")


def test_placeholder_is_rejected():
    with pytest.raises(ValidationError):
        make(session_secret="change-me-change-me-change-me-change-me")


def test_short_session_secret_is_rejected():
    with pytest.raises(ValidationError):
        make(session_secret="a" * 20)


def test_master_key_must_be_base64():
    with pytest.raises(ValidationError):
        make(master_key="this is not base64!!")


def test_master_key_must_be_32_bytes():
    short_key = base64.b64encode(secrets.token_bytes(16)).decode()
    with pytest.raises(ValidationError):
        make(master_key=short_key)


def test_wrong_database_scheme_is_rejected():
    with pytest.raises(ValidationError):
        make(database_url="mysql://user:pw@127.0.0.1/db")


def test_secrets_are_hidden_in_repr():
    s = make()
    assert GOOD_MASTER_KEY not in repr(s)
    assert GOOD_SESSION_SECRET not in str(s)


def test_secrets_are_hidden_in_errors():
    leaked = base64.b64encode(b"my-secret-value!").decode()  # valid base64, wrong length
    with pytest.raises(ValidationError) as err:
        make(master_key=leaked)
    assert leaked not in str(err.value)