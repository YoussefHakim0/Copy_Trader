import base64
import json
import os
import secrets
import time
from datetime import UTC, datetime, timedelta

import fakeredis
import pyotp
import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from pydantic import ValidationError
from redis import ConnectionError as RedisConnectionError
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import SESSION_COOKIE
from app.core import sessions
from app.core.config import Settings, get_settings
from app.core.crypto import KeyRing, get_keyring
from app.core.db import get_sessionmaker
from app.core.passwords import needs_rehash, verify_password
from app.core.redis_client import get_redis
from app.core.totp import begin_setup, confirm_setup
from app.main import app
from app.models import AuditLog, AuditResult, Base, User
from app.services import auth
from app.services.users import create_user

EMAIL = "me@example.com"
GOOD = "correct-Horse-battery-42"
CSRF = {"X-Requested-With": "copier"}
INVALID = {"detail": "invalid login"}


def make_settings(**overrides) -> Settings:
    values = {
        "database_url": "postgresql+psycopg://copier:pw-abc123@127.0.0.1:5432/copier",
        "redis_url": "redis://:pw-abc123@127.0.0.1:6379/0",
        "session_secret": secrets.token_urlsafe(48),
        "master_key": base64.b64encode(secrets.token_bytes(32)).decode(),
        "app_env": "test",
        "session_idle_minutes": 30,
        "login_max_attempts": 5,
        "login_lockout_minutes": 15,
        "login_ip_max_attempts": 10,
        "login_ip_window_minutes": 15,
        "cookie_secure": False,  # the test client talks plain HTTP
    }
    return Settings(_env_file=None, **(values | overrides))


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
def redis():
    return fakeredis.FakeRedis()


@pytest.fixture
def client(db, ring, redis):
    settings = make_settings()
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


def good_code(secret):
    return pyotp.TOTP(secret).now()


def wrong_code(secret):
    now = int(time.time())
    near = {pyotp.TOTP(secret).at(now + 30 * i) for i in range(-3, 4)}
    return next(c for c in (f"{n:06d}" for n in range(10)) if c not in near)


def login(client, code, email=EMAIL, password=GOOD, **kwargs):
    body = {"email": email, "password": password, "totp_code": code}
    return client.post("/auth/login", json=body, **kwargs)


def get_user(db) -> User:
    db.expire_all()
    return db.scalars(select(User)).one()


def forget_used_codes(db):
    """Lets a test log in twice without waiting 30 seconds for a new code."""
    get_user(db).totp_last_used_step = None
    db.commit()


def audit(db, action="auth.login"):
    db.expire_all()
    query = select(AuditLog).where(AuditLog.action == action).order_by(AuditLog.id)
    return db.scalars(query).all()


def denied_reasons(db):
    return [e.details["reason"] for e in audit(db) if e.result == AuditResult.DENIED]


# --- logging in ---


def test_login_success(client, db, secret):
    response = login(client, good_code(secret))
    assert response.status_code == 200
    assert response.json() == {"email": EMAIL}
    assert get_user(db).last_login_at is not None
    [entry] = audit(db)
    assert (entry.result, entry.actor, entry.ip) == (AuditResult.OK, "user:1", "203.0.113.7")


def test_wrong_password(client, db, secret):
    response = login(client, good_code(secret), password="wrong-password")
    assert (response.status_code, response.json()) == (401, INVALID)
    assert "set-cookie" not in response.headers
    assert denied_reasons(db) == ["bad_password"]
    assert get_user(db).failed_login_count == 1


def test_wrong_password_does_not_use_up_the_code(client, secret):
    code = good_code(secret)
    login(client, code, password="wrong-password")
    assert login(client, code).status_code == 200


def test_wrong_code(client, db, secret):
    response = login(client, wrong_code(secret))
    assert (response.status_code, response.json()) == (401, INVALID)
    assert denied_reasons(db) == ["bad_totp"]
    assert get_user(db).failed_login_count == 1


def test_reused_code(client, db, secret):
    code = good_code(secret)
    assert login(client, code).status_code == 200
    response = login(client, code)
    assert (response.status_code, response.json()) == (401, INVALID)
    assert denied_reasons(db) == ["bad_totp"]


def test_unknown_email_takes_as_long_as_a_real_check(client, db, secret, monkeypatch):
    spent = []
    monkeypatch.setattr(auth, "spend_verify_time", spent.append)
    response = login(client, good_code(secret), email="other@example.com")
    assert (response.status_code, response.json()) == (401, INVALID)
    assert spent == [GOOD]
    assert denied_reasons(db) == ["unknown_user"]


@pytest.mark.parametrize("email", ["", "not-an-email", "me\x00@example.com", "a" * 300 + "@b.co"])
def test_malformed_email_gets_the_same_answer(client, secret, email):
    response = login(client, good_code(secret), email=email)
    assert (response.status_code, response.json()) == (401, INVALID)


def test_login_is_refused_while_2fa_is_off(client, db, ring):
    user = create_user(db, EMAIL, GOOD)
    secret = begin_setup(db, user, ring)  # started, never confirmed
    db.commit()
    response = login(client, good_code(secret))
    assert (response.status_code, response.json()) == (401, INVALID)
    assert denied_reasons(db) == ["bad_totp"]


def test_old_password_hash_is_upgraded(client, db, secret):
    get_user(db).password_hash = PasswordHasher(time_cost=1, memory_cost=1024).hash(GOOD)
    db.commit()
    assert login(client, good_code(secret)).status_code == 200
    new_hash = get_user(db).password_hash
    assert not needs_rehash(new_hash)
    assert verify_password(new_hash, GOOD)


# --- lockout ---


def test_lockout_after_too_many_failures(client, db, secret):
    for _ in range(5):
        assert login(client, "", password="wrong-password").status_code == 401
    lock = get_user(db).locked_until.replace(tzinfo=UTC) - datetime.now(UTC)
    assert timedelta(minutes=14) < lock <= timedelta(minutes=15)

    response = login(client, good_code(secret))  # everything correct, but locked
    assert (response.status_code, response.json()) == (401, INVALID)
    assert denied_reasons(db) == ["bad_password"] * 5 + ["locked"]


def test_lock_expires_and_counting_starts_again(client, db, secret):
    user = get_user(db)
    user.failed_login_count = 5
    user.locked_until = datetime.now(UTC) - timedelta(seconds=1)
    db.commit()
    assert login(client, "", password="wrong-password").status_code == 401
    assert get_user(db).failed_login_count == 1  # not locked again straight away
    assert login(client, good_code(secret)).status_code == 200
    assert get_user(db).locked_until is None


def test_success_resets_the_failure_counter(client, db, secret):
    for _ in range(4):
        login(client, wrong_code(secret))
    assert get_user(db).failed_login_count == 4
    assert login(client, good_code(secret)).status_code == 200
    assert get_user(db).failed_login_count == 0


# --- rate limit per IP ---


def test_rate_limit_per_ip(client, db, redis, secret):
    for _ in range(10):
        assert login(client, "", email="other@example.com").status_code == 401
    for _ in range(3):
        response = login(client, good_code(secret))
        assert response.status_code == 429
        assert 0 < int(response.headers["retry-after"]) <= 15 * 60
    assert denied_reasons(db) == ["unknown_user"] * 10 + ["rate_limited"]  # logged once

    other_ip = TestClient(app, headers=CSRF, client=("203.0.113.8", 50000))
    assert login(other_ip, good_code(secret)).status_code == 200


def test_rate_limit_ends_with_the_window(client, redis, secret):
    for _ in range(11):
        login(client, "", email="other@example.com")
    [key] = redis.keys("login-attempts:*")
    redis.pexpire(key, 1)
    time.sleep(0.02)
    assert login(client, good_code(secret)).status_code == 200


# --- sessions ---


def test_me_with_and_without_session(client, secret):
    assert client.get("/auth/me").status_code == 401
    login(client, good_code(secret))
    response = client.get("/auth/me")
    assert (response.status_code, response.json()) == (200, {"email": EMAIL})


def test_me_with_a_made_up_token(client, secret):
    client.cookies.set(SESSION_COOKIE, secrets.token_urlsafe(32))
    assert client.get("/auth/me").status_code == 401


def test_logout_ends_the_session(client, db, redis, secret):
    login(client, good_code(secret))
    token = client.cookies[SESSION_COOKIE]
    assert client.post("/auth/logout").status_code == 204
    assert SESSION_COOKIE not in client.cookies
    assert redis.keys("session:*") == []
    assert [e.actor for e in audit(db, "auth.logout")] == ["user:1"]

    client.cookies.set(SESSION_COOKIE, token)  # a stolen copy of the cookie is useless too
    assert client.get("/auth/me").status_code == 401


def test_logout_without_session_is_harmless(client, db):
    assert client.post("/auth/logout").status_code == 204
    assert audit(db, "auth.logout") == []


def test_every_login_gets_a_new_token(client, db, redis, secret):
    login(client, good_code(secret))
    first = client.cookies[SESSION_COOKIE]
    forget_used_codes(db)
    login(client, good_code(secret))
    second = client.cookies[SESSION_COOKIE]
    assert first != second
    assert redis.keys("session:*") == [sessions.session_key(second).encode()]


def test_redis_never_holds_the_token(client, redis, secret):
    login(client, good_code(secret))
    token = client.cookies[SESSION_COOKIE]
    assert len(base64.urlsafe_b64decode(token + "=")) == 32  # 256 bits
    [key] = redis.keys("session:*")
    assert token.encode() not in key + redis.get(key)


def test_idle_timeout(client, redis, secret):
    login(client, good_code(secret))
    [key] = redis.keys("session:*")
    assert 29 * 60 < redis.ttl(key) <= 30 * 60

    redis.expire(key, 60)  # 29 minutes without activity
    assert client.get("/auth/me").status_code == 200
    assert redis.ttl(key) > 29 * 60  # activity restarts the timer

    redis.pexpire(key, 1)
    time.sleep(0.02)
    assert client.get("/auth/me").status_code == 401


def test_session_ends_after_12_hours_even_when_active(client, redis, secret, monkeypatch):
    login(client, good_code(secret))
    start = time.time()
    [key] = redis.keys("session:*")

    monkeypatch.setattr(sessions, "_now", lambda: start + 12 * 3600 - 60)
    assert client.get("/auth/me").status_code == 200
    assert redis.ttl(key) <= 61  # not a full 30 minutes any more

    monkeypatch.setattr(sessions, "_now", lambda: start + 12 * 3600 + 1)
    assert client.get("/auth/me").status_code == 401
    assert redis.keys("session:*") == []


# --- cookie, CSRF, leaks ---


@pytest.mark.parametrize("secure", [True, False])
def test_cookie_flags(client, secret, secure):
    app.dependency_overrides[get_settings] = lambda: make_settings(cookie_secure=secure)
    cookie = login(client, good_code(secret)).headers["set-cookie"].lower()
    flags = {part.strip() for part in cookie.split(";")[1:]}
    assert {"httponly", "samesite=strict", "path=/"} <= flags
    assert ("secure" in flags) is secure


def test_secure_cookie_is_the_default_and_required_in_prod():
    assert Settings.model_fields["cookie_secure"].default is True
    with pytest.raises(ValidationError):
        make_settings(app_env="prod", cookie_secure=False)


@pytest.mark.parametrize("header", [None, "XMLHttpRequest"])
def test_missing_or_wrong_csrf_header(client, db, secret, header):
    del client.headers["X-Requested-With"]
    headers = {"X-Requested-With": header} if header else {}
    assert login(client, good_code(secret), headers=headers).status_code == 403
    assert client.post("/auth/logout", headers=headers).status_code == 403
    assert audit(db) == []


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_csrf_check_covers_every_route(client, method):
    del client.headers["X-Requested-With"]
    assert client.request(method, "/any/future/route").status_code == 403


def test_input_errors_do_not_repeat_the_password(client):
    response = client.post("/auth/login", json={"email": EMAIL, "password": GOOD})
    assert response.status_code == 422
    assert GOOD not in response.text


def test_nobody_gets_in_when_redis_is_down(client, redis, secret, monkeypatch):
    def down(*_args, **_kwargs):
        raise RedisConnectionError("down")

    monkeypatch.setattr(redis, "pipeline", down)
    assert login(client, good_code(secret)).status_code == 503


def test_logs_and_audit_never_contain_secrets(client, db, secret, caplog):
    caplog.set_level("DEBUG")
    bad = wrong_code(secret)
    login(client, bad)
    login(client, "", password="my-wrong-password")
    code = good_code(secret)
    login(client, code)
    token = client.cookies[SESSION_COOKIE]
    client.post("/auth/logout")

    entries = db.scalars(select(AuditLog)).all()
    text = caplog.text + " ".join(f"{e.actor} {e.target} {e.details}" for e in entries)
    for value in (GOOD, "my-wrong-password", token, secret):
        assert value not in text
    details = " ".join(str(e.details) for e in entries)
    assert code not in details
    assert bad not in details


# --- step-up: a fresh 2FA code for sensitive actions ---

NEW = "another-Good-passphrase-77"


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


def confirm(client, code, **kwargs):
    return client.post("/auth/confirm-2fa", json={"totp_code": code}, **kwargs)


def change(client, current=GOOD, new=NEW, **kwargs):
    body = {"current_password": current, "new_password": new}
    return client.post("/auth/change-password", json=body, **kwargs)


def results(db, action):
    return [(e.result, e.details.get("reason")) for e in audit(db, action)]


def test_login_counts_as_a_recent_2fa(logged_in, later):
    later(4 * 60 + 50)
    assert change(logged_in).status_code == 204


def test_sensitive_route_is_blocked_after_5_minutes(logged_in, db, later):
    later(5 * 60 + 1)
    response = change(logged_in)
    assert (response.status_code, response.json()) == (403, {"detail": "2fa_required"})
    assert verify_password(get_user(db).password_hash, GOOD)
    assert logged_in.get("/auth/me").status_code == 200  # normal routes still work


def test_confirming_a_code_unblocks_the_route(logged_in, db, secret, later):
    later(10 * 60)
    assert change(logged_in).status_code == 403
    assert confirm(logged_in, good_code(secret)).status_code == 204
    assert results(db, "auth.2fa_confirm") == [(AuditResult.OK, None)]
    assert change(logged_in).status_code == 204


def test_confirming_does_not_extend_the_session(logged_in, redis, secret, later):
    [key] = redis.keys("session:*")
    before = json.loads(redis.get(key))
    later(60)
    confirm(logged_in, good_code(secret))
    after = json.loads(redis.get(key))
    assert after["totp_confirmed_at"] > before["totp_confirmed_at"]
    assert after["expires_at"] == before["expires_at"]
    assert 0 < redis.ttl(key) <= 30 * 60


def test_wrong_code_does_not_confirm(logged_in, db, secret, later):
    later(10 * 60)
    response = confirm(logged_in, wrong_code(secret))
    assert (response.status_code, response.json()) == (400, {"detail": "invalid code"})
    assert change(logged_in).status_code == 403
    assert results(db, "auth.2fa_confirm") == [(AuditResult.DENIED, "bad_totp")]
    assert get_user(db).failed_login_count == 1


def test_login_code_cannot_be_reused_to_confirm(client, db, secret):
    code = good_code(secret)
    assert login(client, code).status_code == 200
    assert confirm(client, code).status_code == 400
    assert results(db, "auth.2fa_confirm") == [(AuditResult.DENIED, "bad_totp")]


def test_wrong_codes_lock_the_user(logged_in, db, secret):
    for _ in range(5):
        assert confirm(logged_in, wrong_code(secret)).status_code == 400
    assert get_user(db).locked_until is not None
    assert confirm(logged_in, good_code(secret)).status_code == 400
    assert results(db, "auth.2fa_confirm")[-1] == (AuditResult.DENIED, "locked")
    assert login(logged_in, good_code(secret)).status_code == 401  # logging in is locked too


def test_only_wrong_codes_count_for_the_ip_limit(logged_in, db, redis, secret):
    [key] = redis.keys("login-attempts:*")
    redis.set(key, 9, ex=900)  # one attempt left
    for _ in range(3):
        assert confirm(logged_in, good_code(secret)).status_code == 204
        forget_used_codes(db)
    assert confirm(logged_in, wrong_code(secret)).status_code == 400
    assert confirm(logged_in, good_code(secret)).status_code == 429
    assert results(db, "auth.2fa_confirm")[-1] == (AuditResult.DENIED, "rate_limited")
    assert redis.ttl(key) > 0


def test_confirm_and_change_need_a_session(client, secret):
    assert confirm(client, good_code(secret)).status_code == 401
    assert change(client).status_code == 401


# --- changing the password ---


def test_password_change_ends_all_other_sessions(logged_in, db, redis, secret):
    other = TestClient(app, headers=CSRF, client=("203.0.113.7", 50001))
    assert login(other, good_code(secret)).status_code == 200
    old_token = logged_in.cookies[SESSION_COOKIE]
    old_tag = sessions.credential_tag(get_user(db).password_hash)

    assert change(logged_in).status_code == 204
    assert verify_password(get_user(db).password_hash, NEW)
    assert get_user(db).password_hash.startswith("$argon2id$")
    assert results(db, "auth.password_change") == [(AuditResult.OK, None)]

    assert logged_in.get("/auth/me").status_code == 200  # this browser stays logged in
    assert other.get("/auth/me").status_code == 401
    other.cookies.set(SESSION_COOKIE, old_token)  # a stolen copy of the old cookie
    assert other.get("/auth/me").status_code == 401
    # a login with the old password that was still being handled during the change
    late = sessions.create_session(redis, 1, old_tag, 1800)
    other.cookies.clear()
    other.cookies.set(SESSION_COOKIE, late)
    assert other.get("/auth/me").status_code == 401

    forget_used_codes(db)
    assert login(other, good_code(secret)).status_code == 401
    assert login(other, good_code(secret), password=NEW).status_code == 200


def test_password_change_keeps_the_12_hour_limit(logged_in, redis, later):
    [key] = redis.keys("session:*")
    limit = json.loads(redis.get(key))["expires_at"]
    later(60)
    assert change(logged_in).status_code == 204
    [new_key] = redis.keys("session:*")
    assert new_key != key
    assert json.loads(redis.get(new_key))["expires_at"] == limit


@pytest.mark.parametrize("weak", ["short", "password1234", GOOD])
def test_weak_or_unchanged_new_password_is_rejected(logged_in, db, weak):
    assert change(logged_in, new=weak).status_code == 400
    assert verify_password(get_user(db).password_hash, GOOD)
    assert results(db, "auth.password_change") == [(AuditResult.DENIED, "weak_password")]
    assert get_user(db).failed_login_count == 0


def test_wrong_current_password_is_rejected_and_counted(logged_in, db):
    response = change(logged_in, current="wrong-password")
    assert response.status_code == 400
    assert verify_password(get_user(db).password_hash, GOOD)
    assert results(db, "auth.password_change") == [(AuditResult.DENIED, "bad_password")]
    assert get_user(db).failed_login_count == 1


def test_step_up_routes_need_the_csrf_header(logged_in, db, secret):
    del logged_in.headers["X-Requested-With"]
    assert confirm(logged_in, good_code(secret)).status_code == 403
    assert change(logged_in).json() == {"detail": "missing X-Requested-With header"}
    assert verify_password(get_user(db).password_hash, GOOD)


def test_session_from_an_older_app_version_must_log_in_again(client, redis, secret):
    old = json.dumps({"user_id": 1, "expires_at": time.time() + 3600})
    redis.set(sessions.session_key("old-token"), old, ex=1800)
    client.cookies.set(SESSION_COOKIE, "old-token")
    assert client.get("/auth/me").status_code == 401


def test_step_up_never_logs_secrets(logged_in, db, secret, caplog):
    caplog.set_level("DEBUG")
    bad, code = wrong_code(secret), good_code(secret)
    confirm(logged_in, bad)
    confirm(logged_in, code)
    change(logged_in, current="my-wrong-password")
    change(logged_in)
    entries = db.scalars(select(AuditLog)).all()
    details = " ".join(f"{e.actor} {e.target} {e.details}" for e in entries)
    for value in (GOOD, NEW, "my-wrong-password", logged_in.cookies[SESSION_COOKIE]):
        assert value not in details + caplog.text
    assert bad not in details
    assert code not in details
