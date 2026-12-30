"""End a login lockout early.

Run from the backend folder:  python -m app.cli.unlock_user

Someone who knows your email can lock you out by typing wrong passwords. This command
only works on the server itself, so an attacker on the internet can't use it.
"""

import sys

from sqlalchemy import select

from app.core.audit import record
from app.core.db import get_sessionmaker
from app.models import User


def main() -> int:
    with get_sessionmaker()() as session:
        user = session.scalars(select(User).with_for_update()).one_or_none()
        if user is None:
            print("Error: no user yet. First run: python -m app.cli.create_user")
            return 1
        user.failed_login_count = 0
        user.locked_until = None
        record(session, actor="system", action="auth.unlock", target=f"user:{user.id}")
        session.commit()
    print("Unlocked. You can log in again.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
