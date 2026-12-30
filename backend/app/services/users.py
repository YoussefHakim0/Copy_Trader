"""Creating the platform's one and only user."""

from __future__ import annotations

import re

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.audit import record
from app.core.passwords import check_password_strength, hash_password
from app.models import User

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class UserAlreadyExistsError(Exception):
    """This platform is single-user: a second user is refused."""


def normalize_email(email: str) -> str:
    cleaned = email.strip().lower()
    if len(cleaned) > 254 or not cleaned.isprintable() or not EMAIL_RE.match(cleaned):
        raise ValueError("that doesn't look like a valid email address")
    return cleaned


def create_user(session: Session, email: str, password: str) -> User:
    """Create the single user. The caller commits."""
    email = normalize_email(email)
    if session.scalar(select(func.count()).select_from(User)):
        raise UserAlreadyExistsError("a user already exists: this platform is single-user")

    check_password_strength(password, email)
    user = User(email=email, password_hash=hash_password(password))
    session.add(user)
    session.flush()  # gives the user an id

    record(session, actor="system", action="user.create", target=f"user:{user.id}")
    return user