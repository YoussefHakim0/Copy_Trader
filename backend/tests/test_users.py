import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from app.core.passwords import WeakPasswordError, verify_password
from app.models import AuditLog, Base, User
from app.services.users import UserAlreadyExistsError, create_user

GOOD = "correct-Horse-battery-42"


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        yield s
    engine.dispose()


def test_create_user_stores_only_a_hash(session):
    user = create_user(session, "me@example.com", GOOD)
    session.commit()
    assert user.password_hash != GOOD
    assert verify_password(user.password_hash, GOOD)


def test_create_user_writes_audit_entry(session):
    user = create_user(session, "me@example.com", GOOD)
    session.commit()
    entry = session.scalars(select(AuditLog)).one()
    assert (entry.action, entry.target) == ("user.create", f"user:{user.id}")


def test_email_is_normalized(session):
    user = create_user(session, "  Me@Example.COM ", GOOD)
    assert user.email == "me@example.com"


def test_second_user_is_refused(session):
    create_user(session, "me@example.com", GOOD)
    session.commit()
    with pytest.raises(UserAlreadyExistsError):
        create_user(session, "friend@example.com", GOOD)


def test_weak_password_creates_no_user(session):
    with pytest.raises(WeakPasswordError):
        create_user(session, "me@example.com", "short")
    assert session.scalar(select(func.count()).select_from(User)) == 0


def test_invalid_email_is_refused(session):
    with pytest.raises(ValueError):
        create_user(session, "not-an-email", GOOD)