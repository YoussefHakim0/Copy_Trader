"""Password hashing with Argon2id (OWASP-recommended).

Only the hash is stored. verify_password() never raises on a wrong password:
it returns False, so callers can't accidentally leak why a login failed.
"""

from __future__ import annotations

from functools import lru_cache
from threading import BoundedSemaphore

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

# Argon2id with the RFC 9106 "low memory" profile: 64 MiB, 3 passes, 4 lanes
_hasher = PasswordHasher()

# Each check uses 64 MiB, so many logins at once could fill the memory: the rest must wait
MAX_PARALLEL_CHECKS = 4
_slots = BoundedSemaphore(MAX_PARALLEL_CHECKS)

MIN_LENGTH = 12
MAX_LENGTH = 128  # an upper limit stops huge inputs from being used to slow the server

COMMON_PASSWORDS = frozenset(
    {
        "password1234", "password12345", "123456789012", "qwertyuiopas",
        "qwerty123456", "iloveyou1234", "letmein12345", "welcome12345",
        "trading12345", "forextrader1", "passwordpassword", "aaaaaaaaaaaa",
    }
)


class WeakPasswordError(ValueError):
    """The password does not meet the rules."""


def check_password_strength(password: str, email: str | None = None) -> None:
    problems: list[str] = []
    if len(password) < MIN_LENGTH:
        problems.append(f"use at least {MIN_LENGTH} characters")
    if len(password) > MAX_LENGTH:
        problems.append(f"use at most {MAX_LENGTH} characters")
    if len(set(password)) < 5:
        problems.append("use at least 5 different characters")
    if password.lower() in COMMON_PASSWORDS:
        problems.append("don't use a common password")
    if email:
        name = email.split("@", 1)[0].lower()
        if len(name) >= 3 and name in password.lower():
            problems.append("don't include your email name")
    if problems:
        raise WeakPasswordError("Password too weak: " + "; ".join(problems))


def hash_password(password: str) -> str:
    if not password or len(password) > MAX_LENGTH:
        raise ValueError(f"password must be 1-{MAX_LENGTH} characters")
    with _slots:
        return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    if not password or len(password) > MAX_LENGTH:
        return False
    try:
        with _slots:
            return _hasher.verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


def needs_rehash(password_hash: str) -> bool:
    """True if the hash was made with older, weaker settings (rehash at next login)."""
    return _hasher.check_needs_rehash(password_hash)


@lru_cache
def _dummy_hash() -> str:
    return _hasher.hash("dummy-password-used-only-for-timing")


def warm_up() -> None:
    """Prepare the dummy hash at startup, so the first unknown email isn't slower."""
    _dummy_hash()


def spend_verify_time(password: str) -> None:
    """Do the same work as a real check, for logins with an unknown email (step 13).

    Without this, "unknown email" answers faster than "wrong password",
    which would tell an attacker which emails exist.
    """
    verify_password(_dummy_hash(), password)