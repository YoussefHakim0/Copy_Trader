"""Turn on two-factor authentication for the platform's single user.

Run from the backend folder:  python -m app.cli.setup_2fa

Shows a QR code to scan with an authenticator app. Nothing is saved until you
type a correct code, so you can stop with Ctrl+C and start again.
"""

import getpass
import sys

import qrcode
from sqlalchemy import select

from app.core.audit import record
from app.core.crypto import get_keyring
from app.core.db import get_sessionmaker
from app.core.passwords import spend_verify_time, verify_password
from app.core.totp import begin_setup, confirm_setup, provisioning_uri
from app.models import AuditResult, User
from app.services.users import normalize_email

MAX_CODE_ATTEMPTS = 3


def _login_ok(user: User, email: str, password: str) -> bool:
    """Check email and password, without revealing which of the two was wrong."""
    try:
        email_ok = normalize_email(email) == user.email
    except ValueError:
        email_ok = False
    if not email_ok:
        spend_verify_time(password)  # so a wrong email takes as long as a wrong password
        return False
    return verify_password(user.password_hash, password)


def main() -> int:
    ring = get_keyring()
    with get_sessionmaker()() as session:
        user = session.scalars(select(User)).one_or_none()
        if user is None:
            print("Error: no user yet. First run: python -m app.cli.create_user")
            return 1

        email = input("Email: ")
        password = getpass.getpass("Password (typing is hidden): ")
        if not _login_ok(user, email, password):
            record(
                session,
                actor="system",  # we don't know who is typing
                action="auth.2fa_setup",
                target=f"user:{user.id}",
                result=AuditResult.DENIED,
                details={"reason": "wrong login"},
            )
            session.commit()
            print("Error: wrong email or password")
            return 1
        if user.totp_enabled:
            print("2FA is already on. Nothing changed.")
            return 1

        secret = begin_setup(session, user, ring)
        qr = qrcode.QRCode(border=2)
        qr.add_data(provisioning_uri(user, secret))
        print("\nScan this with your authenticator app:\n")
        qr.print_ascii(invert=True)
        print(f"Can't scan it? Type this key into the app instead: {secret}")
        print("Save the key in your password manager too: it is your backup if you lose")
        print("your phone. Never share it, and don't take a screenshot of this window.\n")

        for _ in range(MAX_CODE_ATTEMPTS):
            if confirm_setup(session, user, input("6-digit code from the app: "), ring):
                session.commit()
                print("2FA is on. Now clear this window with: cls")
                return 0
            print("That code is not correct. Wait for a new code and try again.")

        session.rollback()  # the unconfirmed secret is thrown away
        record(
            session,
            actor=f"user:{user.id}",
            action="auth.2fa_enable",
            target=f"user:{user.id}",
            result=AuditResult.DENIED,
            details={"reason": "wrong code"},
        )
        session.commit()
        print("Error: 2FA is still off. Delete the entry in your app and run this again.")
        return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyboardInterrupt, EOFError):
        print("\nCancelled. 2FA is still off.")
        sys.exit(1)
