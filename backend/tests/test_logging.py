import base64
import io
import logging
import secrets
import time

import pytest

from app.core.config import Settings
from app.core.logging_setup import (
    MASK,
    MAX_LOG_CHARS,
    RedactingFormatter,
    Redactor,
    secrets_from_settings,
)
from tests.helpers import make_settings


@pytest.fixture
def redactor() -> Redactor:
    return Redactor()


def make_logger(redactor: Redactor) -> tuple[logging.Logger, io.StringIO]:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(RedactingFormatter("%(levelname)s %(message)s", redactor))
    logger = logging.getLogger(f"test-{id(stream)}")
    logger.handlers[:] = [handler]
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    return logger, stream


def test_registered_secret_is_masked(redactor):
    redactor.add_secret("my-broker-token-987")
    assert redactor.redact("using my-broker-token-987 now") == f"using {MASK} now"


def test_short_values_are_not_registered(redactor):
    redactor.add_secret("abc")
    assert redactor.redact("abc def") == "abc def"


def test_password_in_postgres_url_is_masked(redactor):
    url = "postgresql+psycopg://copier:S3cretPw99@127.0.0.1:5432/copier"
    assert redactor.redact(url) == f"postgresql+psycopg://copier:{MASK}@127.0.0.1:5432/copier"


def test_password_in_redis_url_is_masked(redactor):
    url = "redis://:S3cretPw99@127.0.0.1:6379/0"
    assert redactor.redact(url) == f"redis://:{MASK}@127.0.0.1:6379/0"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("password=hunter22", f"password={MASK}"),
        ('{"api_key": "abc123"}', f'{{"api_key": "{MASK}"}}'),
        ("ctrader_token='xyz789'", f"ctrader_token='{MASK}'"),
        ("?access_token=abc&x=1", f"?access_token={MASK}&x=1"),
        ('password="correct horse battery"', f'password="{MASK}"'),
        ("password: my secret phrase", f"password: {MASK}"),
        ("password=my phrase user=bob", f"password={MASK} user=bob"),
        ("totp_code=123456", f"totp_code={MASK}"),
        ('{"totp_code": "123456"}', f'{{"totp_code": "{MASK}"}}'),
        ("Cookie: copier_session=AbC123; a=b", f"Cookie: {MASK}; a=b"),
        ("password_hash=b'abc'", f"password_hash=b'{MASK}'"),
        ("postgresql://u:pa/ss@host/x", f"postgresql://u:{MASK}@host/x"),
    ],
)
def test_sensitive_key_values_are_masked(redactor, raw, expected):
    assert redactor.redact(raw) == expected


def test_bearer_token_is_masked(redactor):
    out = redactor.redact("Authorization: Bearer abc.def-123")
    assert "abc.def-123" not in out


def test_jwt_is_masked(redactor):
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJl"
    assert redactor.redact(f"jwt {jwt}") == f"jwt {MASK}"


def test_normal_text_is_unchanged(redactor):
    line = "Order 42 filled: buy 0.50 EURUSD at 1.0850 on account 3"
    assert redactor.redact(line) == line


def test_secret_in_log_args_is_masked(redactor):
    redactor.add_secret("S3cretPw-long")
    logger, stream = make_logger(redactor)
    logger.info("connecting with %s", "S3cretPw-long")
    assert "S3cretPw-long" not in stream.getvalue()
    assert MASK in stream.getvalue()


def test_secret_in_traceback_is_masked(redactor):
    redactor.add_secret("leaky-secret-123")
    logger, stream = make_logger(redactor)
    try:
        raise ValueError("bad key leaky-secret-123")
    except ValueError:
        logger.exception("operation failed")
    out = stream.getvalue()
    assert "leaky-secret-123" not in out
    assert "Traceback" in out


def test_settings_secrets_are_collected():
    master_key = base64.b64encode(secrets.token_bytes(32)).decode()
    settings = Settings(
        _env_file=None,
        app_env="test",
        database_url="postgresql+psycopg://copier:DbPass12345@127.0.0.1:5432/copier",
        redis_url="redis://:RedisPass123@127.0.0.1:6379/0",
        session_secret=secrets.token_urlsafe(48),
        master_key=master_key,
    )
    r = Redactor()
    for value in secrets_from_settings(settings):
        r.add_secret(value)
    assert r.redact(f"{master_key} DbPass12345 RedisPass123") == f"{MASK} {MASK} {MASK}"


def test_decoded_database_password_is_masked():
    settings = make_settings(
        database_url="postgresql+psycopg://copier:p%40ss-w0rd@127.0.0.1:5432/copier"
    )
    assert "p@ss-w0rd" in list(secrets_from_settings(settings))


@pytest.mark.parametrize(
    "piece",
    [
        "a-", "a", "eyJ-", "eyJa.", "://a:", "://", "token ", "token=", "token='", 'token="\\',
        "bearer ", "password: a ", "-", " ", "a:",
    ],
)
def test_long_hostile_text_cannot_freeze_the_log(redactor, piece):
    text = (piece * 100_000)[:100_000]  # before the fix, 16,000 characters took 22 seconds
    start = time.perf_counter()
    redactor.redact(text)
    assert time.perf_counter() - start < 2


def test_huge_log_entries_are_shortened(redactor):
    logger, stream = make_logger(redactor)
    logger.info("x" * (MAX_LOG_CHARS * 2))
    assert len(stream.getvalue()) < MAX_LOG_CHARS + 100
