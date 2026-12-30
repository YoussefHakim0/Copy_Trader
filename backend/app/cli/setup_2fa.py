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
from app.core.passwords import verify_password
from app.models import AuditResult, User
from app.services.two_factor import begin_setup, confirm_setup, provisioning_uri

MAX_CODE_ATTEMPTS = 3


def main() -> int:
    ring = get_keyring()
    with get_sessionmaker()() as session:
        user = session.scalars(select(User)).one_or_none()
        if user is None:
            print("Error: no user yet. First run: python -m app.cli.create_user")
            return 1
        if user.totp_enabled:
            print("2FA is already on. Nothing changed.")
            return 1

        actor = f"user:{user.id}"
        if not verify_password(user.password_hash, getpass.getpass("Password (hidden): ")):
            record(
                session,
                actor=actor,
                action="auth.2fa_setup",
                result=AuditResult.DENIED,
                details={"reason": "wrong password"},
            )
            session.commit()
            print("Error: wrong password")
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
            actor=actor,
            action="auth.2fa_enable",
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
