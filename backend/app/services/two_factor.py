"""Two-factor authentication (2FA) with 6-digit codes from an authenticator app (TOTP).

Setup has two halves, so you can't lock yourself out with a badly scanned QR code:
  1. begin_setup() creates a random secret and stores it encrypted; 2FA is still off
  2. confirm_setup() switches 2FA on, but only after a correct code from the phone

Never log or return the secret, except once during setup, to show the QR code.
"""

from __future__ import annotations

import hmac
import re
import time

import pyotp
from sqlalchemy.orm import Session

from app.core.audit import record
from app.core.crypto import EncryptedSecret, KeyRing
from app.core.logging_setup import register_secret
from app.models import User

ISSUER = "Trade Copier"  # the name shown in the authenticator app
STEP_SECONDS = 30
DRIFT_STEPS = 1  # also accept the previous and next code, for clocks that are slightly off
CODE_RE = re.compile(r"[0-9]{6}")


class TwoFactorError(Exception):
    """2FA is in the wrong state for this action."""


def _context(user: User) -> str:
    if user.id is None:
        raise ValueError("save the user first: its id is part of the encryption context")
    return f"user:{user.id}:totp"


def _load_secret(user: User, ring: KeyRing) -> str:
    if (
        user.totp_ciphertext is None
        or user.totp_wrapped_key is None
        or user.totp_key_version is None
    ):
        raise TwoFactorError("2FA has not been set up")
    stored = EncryptedSecret(user.totp_ciphertext, user.totp_wrapped_key, user.totp_key_version)
    return ring.decrypt(stored, _context(user))


def _matching_step(secret: str, code: str, now: float | None) -> int | None:
    code = code.replace(" ", "")  # apps often show "123 456"
    if not CODE_RE.fullmatch(code):
        return None
    current = int(time.time() if now is None else now) // STEP_SECONDS
    totp = pyotp.TOTP(secret, interval=STEP_SECONDS)
    matched = None
    for step in range(current - DRIFT_STEPS, current + DRIFT_STEPS + 1):
        if hmac.compare_digest(totp.generate_otp(step), code):
            matched = step
    return matched


def begin_setup(session: Session, user: User, ring: KeyRing) -> str:
    """Store a new encrypted secret and return it, to show once. The caller commits."""
    if user.totp_enabled:
        raise TwoFactorError("2FA is already on")
    context = _context(user)
    secret = pyotp.random_base32()  # 160 random bits
    register_secret(secret)  # masked in all logs from now on
    encrypted = ring.encrypt(secret, context)
    user.totp_ciphertext = encrypted.ciphertext
    user.totp_wrapped_key = encrypted.wrapped_data_key
    user.totp_key_version = encrypted.key_version
    record(session, actor=f"user:{user.id}", action="auth.2fa_setup", target=f"user:{user.id}")
    return secret


def provisioning_uri(user: User, secret: str) -> str:
    """The otpauth:// link inside the QR code. It contains the secret: never log it."""
    return pyotp.TOTP(secret, interval=STEP_SECONDS).provisioning_uri(
        name=user.email, issuer_name=ISSUER
    )


def confirm_setup(
    session: Session, user: User, code: str, ring: KeyRing, *, now: float | None = None
) -> bool:
    """Switch 2FA on if the code is correct. The caller commits."""
    if user.totp_enabled:
        raise TwoFactorError("2FA is already on")
    if _matching_step(_load_secret(user, ring), code, now) is None:
        return False
    user.totp_enabled = True
    record(session, actor=f"user:{user.id}", action="auth.2fa_enable", target=f"user:{user.id}")
    return True


def verify_code(user: User, code: str, ring: KeyRing, *, now: float | None = None) -> int | None:
    """Return the 30-second time step the code belongs to, or None if it is wrong.

    A code stays valid for up to 90 seconds. The login API (step 13) must remember
    the returned step and refuse it a second time, so a stolen code can't be reused.
    """
    if not user.totp_enabled:
        raise TwoFactorError("2FA is not on")
    return _matching_step(_load_secret(user, ring), code, now)
