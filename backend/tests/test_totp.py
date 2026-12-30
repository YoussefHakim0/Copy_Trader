import os

import pyotp
import pytest
from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.cli import setup_2fa
from app.core.crypto import DecryptionError, KeyRing
from app.core.logging_setup import redactor
from app.core.totp import (
    TwoFactorError,
    begin_setup,
    confirm_setup,
    provisioning_uri,
    use_code,
)
from app.models import AuditLog, AuditResult, Base, User
from app.services.users import create_user

GOOD = "correct-Horse-battery-42"
NOW = 1_800_000_000  # a fixed time, exactly at the start of a 30-second step
SETUP = NOW - 300  # 2FA was switched on five minutes earlier


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        yield s
    engine.dispose()


@pytest.fixture
def ring():
    return KeyRing({1: os.urandom(32)}, current_version=1)


@pytest.fixture
def user(session):
    user = create_user(session, "me@example.com", GOOD)
    session.commit()
    return user


@pytest.fixture
def secret(session, user, ring):
    """The secret of a user with 2FA switched on."""
    secret = begin_setup(session, user, ring)
    assert confirm_setup(session, user, code_at(secret, SETUP), ring, now=SETUP)
    session.commit()
    return secret


def code_at(secret, when=NOW):
    return pyotp.TOTP(secret).at(when)


def wrong_code(secret):
    valid = {code_at(secret, NOW + d) for d in (-30, 0, 30)}
    return next(c for c in ("000000", "111111", "222222", "333333") if c not in valid)


def test_matches_official_rfc6238_example(session, user, ring, monkeypatch):
    rfc_secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    monkeypatch.setattr(pyotp, "random_base32", lambda: rfc_secret)
    begin_setup(session, user, ring)
    assert confirm_setup(session, user, "287082", ring, now=59)


def test_setup_stays_off_until_confirmed(session, user, ring):
    secret = begin_setup(session, user, ring)
    assert not user.totp_enabled
    with pytest.raises(TwoFactorError):
        use_code(session, user, code_at(secret), ring, now=NOW)


def test_wrong_code_does_not_enable(session, user, ring):
    secret = begin_setup(session, user, ring)
    assert not confirm_setup(session, user, wrong_code(secret), ring, now=NOW)
    assert not user.totp_enabled


def test_secret_is_encrypted_and_masked(user, secret):
    assert secret.encode() not in user.totp_ciphertext + user.totp_wrapped_key
    assert secret not in redactor.redact(provisioning_uri(user, secret))


def test_secret_is_bound_to_the_user(session, user, secret, ring):
    other = User(
        id=user.id + 1,
        totp_enabled=True,
        totp_ciphertext=user.totp_ciphertext,
        totp_wrapped_key=user.totp_wrapped_key,
        totp_key_version=user.totp_key_version,
    )
    with pytest.raises(DecryptionError):
        use_code(session, other, code_at(secret), ring, now=NOW)


@pytest.mark.parametrize("offset", [-30, 0, 30])
def test_code_is_accepted_with_small_clock_drift(session, user, secret, ring, offset):
    assert use_code(session, user, code_at(secret, NOW + offset), ring, now=NOW)
    assert user.totp_last_used_step == (NOW + offset) // 30


def test_wrong_code_is_refused(session, user, secret, ring):
    before = user.totp_last_used_step
    assert not use_code(session, user, wrong_code(secret), ring, now=NOW)
    assert user.totp_last_used_step == before


def test_reused_code_is_refused(session, user, secret, ring):
    code = code_at(secret)
    assert use_code(session, user, code, ring, now=NOW)
    session.commit()
    assert not use_code(session, user, code, ring, now=NOW)
    assert not use_code(session, user, code, ring, now=NOW + 30)  # still in the time window


def test_code_older_than_the_last_used_one_is_refused(session, user, secret, ring):
    assert use_code(session, user, code_at(secret), ring, now=NOW)
    assert not use_code(session, user, code_at(secret, NOW - 30), ring, now=NOW)


def test_next_code_works_after_a_used_one(session, user, secret, ring):
    assert use_code(session, user, code_at(secret), ring, now=NOW)
    assert use_code(session, user, code_at(secret, NOW + 30), ring, now=NOW + 30)


def test_setup_code_cannot_be_reused_to_log_in(session, user, secret, ring):
    assert not use_code(session, user, code_at(secret, SETUP), ring, now=SETUP)


def test_code_used_by_another_login_is_refused(session, user, secret, ring):
    """This login still has the old value in memory; the database must decide."""
    assert user.totp_last_used_step == SETUP // 30
    session.connection().execute(
        update(User.__table__).values(totp_last_used_step=NOW // 30)
    )
    assert not use_code(session, user, code_at(secret), ring, now=NOW)


def test_old_and_future_codes_are_refused(session, user, ring, monkeypatch):
    # Fixed secret, so these codes can't match a valid one by chance
    monkeypatch.setattr(pyotp, "random_base32", lambda: "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ")
    begin_setup(session, user, ring)
    assert not confirm_setup(session, user, "287082", ring, now=59 + 60)
    assert not confirm_setup(session, user, "081804", ring, now=1111111109 - 60)


def test_code_with_a_space_is_accepted(session, user, secret, ring):
    code = code_at(secret)
    assert use_code(session, user, f"{code[:3]} {code[3:]}", ring, now=NOW)


@pytest.mark.parametrize("bad", ["", "12345", "1234567", "abcdef", "١٢٣٤٥٦"])
def test_malformed_codes_are_refused(session, user, secret, ring, bad):
    assert not use_code(session, user, bad, ring, now=NOW)


def test_setup_cannot_replace_active_2fa(session, user, secret, ring):
    before = user.totp_ciphertext
    with pytest.raises(TwoFactorError):
        begin_setup(session, user, ring)
    with pytest.raises(TwoFactorError):
        confirm_setup(session, user, code_at(secret), ring, now=NOW)
    assert user.totp_ciphertext == before


def test_confirm_without_setup_is_refused(session, user, ring):
    with pytest.raises(TwoFactorError):
        confirm_setup(session, user, "123456", ring, now=NOW)


def test_audit_log_never_contains_the_secret(session, user, secret):
    entries = session.scalars(select(AuditLog)).all()
    assert [e.action for e in entries] == ["user.create", "auth.2fa_setup", "auth.2fa_enable"]
    assert all(secret not in f"{e.target} {e.details}" for e in entries)


# --- the command line tool ---


@pytest.fixture
def cli(session, ring, monkeypatch):
    """Run the CLI with typed answers, against the in-memory database."""
    monkeypatch.setattr(setup_2fa, "get_keyring", lambda: ring)
    monkeypatch.setattr(setup_2fa, "get_sessionmaker", lambda: sessionmaker(session.get_bind()))

    def run(password, code, email="me@example.com"):
        monkeypatch.setattr("getpass.getpass", lambda _prompt: password)
        monkeypatch.setattr("builtins.input", lambda prompt: email if "Email" in prompt else code())
        result = setup_2fa.main()
        session.expire_all()
        return result

    return run


def test_cli_turns_2fa_on(cli, user, monkeypatch):
    fixed = pyotp.random_base32()
    monkeypatch.setattr(pyotp, "random_base32", lambda: fixed)
    assert cli(GOOD, lambda: pyotp.TOTP(fixed).now()) == 0
    assert user.totp_enabled


def test_cli_refuses_wrong_password(cli, session, user):
    assert cli("wrong-password", lambda: pytest.fail("must not ask for a code")) == 1
    assert user.totp_ciphertext is None
    assert session.scalars(select(AuditLog)).all()[-1].result == AuditResult.DENIED


@pytest.mark.parametrize("email", ["other@example.com", "not-an-email"])
def test_cli_wrong_email_looks_like_wrong_password(cli, user, capsys, email):
    def no_code():
        pytest.fail("must not ask for a code")

    assert cli(GOOD, no_code, email=email) == 1
    wrong_email = capsys.readouterr().out
    assert cli("wrong-password", no_code) == 1
    assert capsys.readouterr().out == wrong_email
    assert user.totp_ciphertext is None


def test_cli_saves_nothing_after_wrong_codes(cli, session, user):
    assert cli(GOOD, lambda: "not a code") == 1
    assert user.totp_ciphertext is None
    assert not user.totp_enabled
    assert session.scalars(select(AuditLog)).all()[-1].result == AuditResult.DENIED


def test_cli_without_a_user(cli):
    assert cli(GOOD, lambda: "") == 1
