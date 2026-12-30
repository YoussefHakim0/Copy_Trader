"""The login rules: password AND 2FA code AND 2FA switched on, with a lockout."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.audit import record
from app.core.config import Settings
from app.core.crypto import DecryptionError, KeyRing
from app.core.passwords import hash_password, needs_rehash, spend_verify_time, verify_password
from app.core.totp import TwoFactorError, use_code
from app.models import User
from app.services.users import normalize_email

logger = logging.getLogger(__name__)


class LoginDenied(Exception):  # noqa: N818
    """The reason is for the audit log only. Never send it to the browser."""

    def __init__(self, reason: str, user_id: int | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.user_id = user_id


def _as_utc(value: datetime) -> datetime:
    # SQLite (used in tests) drops the time zone; PostgreSQL keeps it
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _find_user(session: Session, email: str) -> User | None:
    try:
        email = normalize_email(email)
    except ValueError:
        return None
    # FOR UPDATE: attempts for one user are handled one by one, so sending many
    # guesses at the same moment can't get past the failure counter
    return session.scalar(select(User).where(User.email == email).with_for_update())


def _code_ok(session: Session, user: User, code: str, ring: KeyRing) -> bool:
    try:
        return use_code(session, user, code, ring)
    except TwoFactorError:
        logger.warning("Login refused: 2FA is not on. Run: python -m app.cli.setup_2fa")
    except DecryptionError:
        logger.error("Login refused: the 2FA secret can't be decrypted. Is MASTER_KEY correct?")
    return False


def log_in(
    session: Session,
    *,
    email: str,
    password: str,
    code: str,
    ip: str | None,
    ring: KeyRing,
    settings: Settings,
) -> User:
    """Return the user, or raise LoginDenied. Commits in both cases."""
    now = datetime.now(UTC)
    user = _find_user(session, email)
    if user is None:
        session.rollback()
        spend_verify_time(password)
        raise LoginDenied("unknown_user")

    user_id = user.id
    if user.locked_until is not None:
        if _as_utc(user.locked_until) > now:
            session.rollback()
            spend_verify_time(password)  # a locked user must not answer faster
            raise LoginDenied("locked", user_id)
        user.locked_until = None  # the lock is over: start counting again
        user.failed_login_count = 0

    reason = None
    if not verify_password(user.password_hash, password):
        reason = "bad_password"
    elif not _code_ok(session, user, code, ring):
        reason = "bad_totp"

    if reason:
        user.failed_login_count += 1
        if user.failed_login_count >= settings.login_max_attempts:
            user.locked_until = now + timedelta(minutes=settings.login_lockout_minutes)
        session.commit()
        raise LoginDenied(reason, user_id)

    user.failed_login_count = 0
    user.last_login_at = now
    if needs_rehash(user.password_hash):
        user.password_hash = hash_password(password)
    record(session, actor=f"user:{user_id}", action="auth.login", target=f"user:{user_id}", ip=ip)
    session.commit()
    return user
