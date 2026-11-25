import os

import pytest

from app.core.crypto import DecryptionError, EncryptedSecret, KeyRing

CTX = "account:1:ctrader_token"
SECRET = "super-secret-broker-token-123"


def make_ring(version: int = 1, key: bytes | None = None) -> KeyRing:
    return KeyRing({version: key or os.urandom(32)}, current_version=version)


def flip(data: bytes, index: int = -1) -> bytes:
    changed = bytearray(data)
    changed[index] ^= 0x01
    return bytes(changed)


def test_roundtrip():
    ring = make_ring()
    assert ring.decrypt(ring.encrypt(SECRET, CTX), CTX) == SECRET


def test_same_secret_encrypts_differently_each_time():
    ring = make_ring()
    a, b = ring.encrypt(SECRET, CTX), ring.encrypt(SECRET, CTX)
    assert a.ciphertext != b.ciphertext
    assert a.wrapped_data_key != b.wrapped_data_key


def test_plaintext_is_not_visible_in_ciphertext():
    ring = make_ring()
    enc = ring.encrypt(SECRET, CTX)
    assert SECRET.encode() not in enc.ciphertext


def test_wrong_context_fails():
    ring = make_ring()
    enc = ring.encrypt(SECRET, CTX)
    with pytest.raises(DecryptionError):
        ring.decrypt(enc, "account:2:ctrader_token")


def test_tampered_ciphertext_fails():
    ring = make_ring()
    enc = ring.encrypt(SECRET, CTX)
    bad = EncryptedSecret(flip(enc.ciphertext), enc.wrapped_data_key, enc.key_version)
    with pytest.raises(DecryptionError):
        ring.decrypt(bad, CTX)


def test_tampered_wrapped_key_fails():
    ring = make_ring()
    enc = ring.encrypt(SECRET, CTX)
    bad = EncryptedSecret(enc.ciphertext, flip(enc.wrapped_data_key), enc.key_version)
    with pytest.raises(DecryptionError):
        ring.decrypt(bad, CTX)


def test_wrong_master_key_fails():
    enc = make_ring().encrypt(SECRET, CTX)
    with pytest.raises(DecryptionError):
        make_ring().decrypt(enc, CTX)  # a different random master key


def test_unknown_key_version_fails():
    enc = make_ring(version=1).encrypt(SECRET, CTX)
    with pytest.raises(DecryptionError):
        make_ring(version=2).decrypt(enc, CTX)


def test_key_rotation():
    old_key, new_key = os.urandom(32), os.urandom(32)
    old_ring = KeyRing({1: old_key}, current_version=1)
    enc = old_ring.encrypt(SECRET, CTX)

    rotating = KeyRing({1: old_key, 2: new_key}, current_version=2)
    rotated = rotating.rewrap(enc, CTX)
    assert rotated.key_version == 2

    new_only = KeyRing({2: new_key}, current_version=2)  # old key can now be retired
    assert new_only.decrypt(rotated, CTX) == SECRET


def test_repr_never_shows_key_material():
    key = os.urandom(32)
    ring = KeyRing({1: key}, current_version=1)
    assert key.hex() not in repr(ring)
    assert "ciphertext" not in repr(ring.encrypt(SECRET, CTX))


def test_empty_context_is_rejected():
    with pytest.raises(ValueError):
        make_ring().encrypt(SECRET, "")


def test_empty_secret_is_rejected():
    with pytest.raises(ValueError):
        make_ring().encrypt("", CTX)


def test_master_key_must_be_32_bytes():
    with pytest.raises(ValueError):
        KeyRing({1: os.urandom(16)}, current_version=1)