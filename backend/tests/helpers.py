"""Helpers shared by the API tests."""

import base64
import secrets
import time

import pyotp
from sqlalchemy import select

from app.core.config import Settings
from app.models import AuditLog, AuditResult, User

EMAIL = "me@example.com"
GOOD = "correct-Horse-battery-42"
CSRF = {"X-Requested-With": "copier"}
INVALID = {"detail": "invalid login"}
NEW = "another-Good-passphrase-77"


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


def confirm(client, code, **kwargs):
    return client.post("/auth/confirm-2fa", json={"totp_code": code}, **kwargs)


def change(client, current=GOOD, new=NEW, **kwargs):
    body = {"current_password": current, "new_password": new}
    return client.post("/auth/change-password", json=body, **kwargs)


def audit(db, action="auth.login"):
    db.expire_all()
    query = select(AuditLog).where(AuditLog.action == action).order_by(AuditLog.id)
    return db.scalars(query).all()


def denied_reasons(db):
    return [e.details["reason"] for e in audit(db) if e.result == AuditResult.DENIED]
