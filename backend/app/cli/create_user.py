"""Create the platform's single user.

Run from the backend folder:  python -m app.cli.create_user

The password is typed hidden and never passed on the command line,
so it doesn't end up in your terminal history.
"""

import getpass
import sys

from app.core.db import get_sessionmaker
from app.services.users import UserAlreadyExistsError, create_user, normalize_email


def main() -> int:
    try:
        email = normalize_email(input("Email: "))
    except ValueError as exc:
        print(f"Error: {exc}")
        return 1

    password = getpass.getpass("Password (typing is hidden): ")
    if password != getpass.getpass("Repeat password: "):
        print("Error: the passwords don't match")
        return 1

    with get_sessionmaker()() as session:
        try:
            user = create_user(session, email, password)
            session.commit()
        except (UserAlreadyExistsError, ValueError) as exc:
            session.rollback()
            print(f"Error: {exc}")
            return 1

    print(f"Created user {user.id} ({user.email}). Next, turn on 2FA:")
    print("  python -m app.cli.setup_2fa")
    return 0


if __name__ == "__main__":
    sys.exit(main())