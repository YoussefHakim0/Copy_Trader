import pytest

from app.core.passwords import (
    WeakPasswordError,
    check_password_strength,
    hash_password,
    needs_rehash,
    verify_password,
)

GOOD = "correct-Horse-battery-42"


def test_hash_uses_argon2id():
    assert hash_password(GOOD).startswith("$argon2id$")


def test_plaintext_is_not_in_hash():
    assert GOOD not in hash_password(GOOD)


def test_correct_password_verifies():
    assert verify_password(hash_password(GOOD), GOOD) is True


def test_wrong_password_fails():
    assert verify_password(hash_password(GOOD), "wrong-password-123") is False


def test_same_password_gives_different_hashes():
    assert hash_password(GOOD) != hash_password(GOOD)


def test_broken_hash_returns_false_instead_of_crashing():
    assert verify_password("not-a-real-hash", GOOD) is False


def test_huge_password_is_rejected_quickly():
    assert verify_password(hash_password(GOOD), "x" * 10_000) is False


def test_fresh_hash_does_not_need_rehash():
    assert needs_rehash(hash_password(GOOD)) is False


@pytest.mark.parametrize(
    "weak",
    ["short1!", "password1234", "aaaaaaaaaaaab", "x" * 200],
)
def test_weak_passwords_are_rejected(weak):
    with pytest.raises(WeakPasswordError):
        check_password_strength(weak)


def test_password_containing_email_name_is_rejected():
    with pytest.raises(WeakPasswordError):
        check_password_strength("maxtrader-secure-99", email="maxtrader@example.com")


def test_good_password_is_accepted():
    check_password_strength(GOOD, email="me@example.com")  # no error