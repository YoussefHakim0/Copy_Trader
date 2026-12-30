"""The login rules: password AND 2FA code AND 2FA switched on, with a lockout.

Confirming a 2FA code and changing the password use the same lockout counter.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import NoReturn

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.audit import record
from app.core.config import Settings
from app.core.crypto import DecryptionError, KeyRing
from app.core.passwords import (
    WeakPasswordError,
    check_password_strength,
    hash_password,
    needs_rehash,
    spend_verify_time,
    verify_password,
)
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


def _lock_row(session: Session, user_id: int) -> User:
    """Load the user fresh from the database, and make other attempts wait."""
    query = select(User).where(User.id == user_id).with_for_update()
    return session.scalars(query.execution_options(populate_existing=True)).one()


def _refuse_if_locked(session: Session, user: User, password: str | None = None) -> None:
    if user.locked_until is None:
        return
    if _as_utc(user.locked_until) > datetime.now(UTC):
        user_id = user.id
        session.rollback()
        if password is not None:
            spend_verify_time(password)  # a locked user must not answer faster
        raise LoginDenied("locked", user_id)
    user.locked_until = None  # the lock is over: start counting again
    user.failed_login_count = 0


def _fail(session: Session, user: User, reason: str, settings: Settings) -> NoReturn:
    """Count the failure, lock the user if there were too many, and refuse."""
    user_id = user.id
    user.failed_login_count += 1
    if user.failed_login_count >= settings.login_max_attempts:
        user.locked_until = datetime.now(UTC) + timedelta(minutes=settings.login_lockout_minutes)
    session.commit()
    raise LoginDenied(reason, user_id)


def _record_ok(session: Session, user: User, action: str, ip: str | None) -> None:
    name = f"user:{user.id}"
    record(session, actor=name, action=action, target=name, ip=ip)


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
    user = _find_user(session, email)
    if user is None:
        session.rollback()
        spend_verify_time(password)
        raise LoginDenied("unknown_user")

    _refuse_if_locked(session, user, password)
    if not verify_password(user.password_hash, password):
        _fail(session, user, "bad_password", settings)
    if not _code_ok(session, user, code, ring):
        _fail(session, user, "bad_totp", settings)

    user.failed_login_count = 0
    user.last_login_at = datetime.now(UTC)
    if needs_rehash(user.password_hash):
        user.password_hash = hash_password(password)
    _record_ok(session, user, "auth.login", ip)
    session.commit()
    return user


def confirm_2fa(
    session: Session, user_id: int, *, code: str, ip: str | None, ring: KeyRing, settings: Settings
) -> None:
    """Check a fresh 2FA code for someone who is logged in, or raise LoginDenied."""
    user = _lock_row(session, user_id)
    _refuse_if_locked(session, user)
    if not _code_ok(session, user, code, ring):
        _fail(session, user, "bad_totp", settings)
    user.failed_login_count = 0
    _record_ok(session, user, "auth.2fa_confirm", ip)
    session.commit()


def change_password(
    session: Session,
    user_id: int,
    *,
    current: str,
    new: str,
    ip: str | None,
    settings: Settings,
) -> User:
    """Save a new password. Raises LoginDenied, or WeakPasswordError with an explanation.

    A wrong current password counts toward the lockout, so it can't be guessed here.
    """
    user = _lock_row(session, user_id)
    _refuse_if_locked(session, user, current)
    if not verify_password(user.password_hash, current):
        _fail(session, user, "bad_password", settings)
    try:
        if new == current:
            raise WeakPasswordError("The new password must be different from the current one")
        check_password_strength(new, user.email)
    except WeakPasswordError:
        session.rollback()
        raise
    user.password_hash = hash_password(new)
    _record_ok(session, user, "auth.password_change", ip)
    session.commit()
    return user
