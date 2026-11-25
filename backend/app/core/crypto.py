"""Envelope encryption for broker secrets (API tokens, MT5 passwords).

Each secret gets its own random 256-bit data key (DEK):
  - the secret is encrypted with the DEK using AES-256-GCM
  - the DEK is encrypted ("wrapped") with the master key, also AES-256-GCM
Only the wrapped DEK is stored. The master key never touches the database.

A "context" string such as "account:7:ctrader_token" is bound into the encryption
as associated data, so a ciphertext moved to another account row will not decrypt.

Never log, print or return decrypted values in API responses.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.core.config import get_settings
from app.core.logging_setup import register_secret

NONCE_SIZE = 12  # bytes, standard for AES-GCM
TAG_SIZE = 16  # bytes, AES-GCM authentication tag
KEY_SIZE = 32  # bytes = 256 bits
MAX_CONTEXT_LEN = 200


class DecryptionError(Exception):
    """Wrong key, wrong context, or the data was tampered with."""


@dataclass(frozen=True)
class EncryptedSecret:
    ciphertext: bytes  # nonce + encrypted secret + tag
    wrapped_data_key: bytes  # nonce + encrypted DEK + tag
    key_version: int  # which master key wrapped the DEK

    def __repr__(self) -> str:
        return f"EncryptedSecret(key_version={self.key_version}, ...)"


def _check_context(context: str) -> bytes:
    if not context or len(context) > MAX_CONTEXT_LEN:
        raise ValueError("context must be 1-200 characters, e.g. 'account:7:ctrader_token'")
    return context.encode("utf-8")


def _data_aad(context: str) -> bytes:
    return b"data|" + _check_context(context)


def _key_aad(context: str, version: int) -> bytes:
    return f"dek|v{version}|".encode() + _check_context(context)


def _seal(aead: AESGCM, plaintext: bytes, aad: bytes) -> bytes:
    nonce = os.urandom(NONCE_SIZE)  # fresh random nonce every time, never reused
    return nonce + aead.encrypt(nonce, plaintext, aad)


def _open(aead: AESGCM, blob: bytes, aad: bytes) -> bytes:
    if len(blob) < NONCE_SIZE + TAG_SIZE:
        raise DecryptionError("ciphertext too short")
    try:
        return aead.decrypt(blob[:NONCE_SIZE], blob[NONCE_SIZE:], aad)
    except InvalidTag:
        raise DecryptionError("decryption failed") from None  # reveal nothing more


class KeyRing:
    """Holds the master key(s). Several versions allow rotating to a new master key."""

    def __init__(self, keys: dict[int, bytes], current_version: int) -> None:
        if current_version not in keys:
            raise ValueError("current_version must be one of the key versions")
        for version, key in keys.items():
            if len(key) != KEY_SIZE:
                raise ValueError(f"master key v{version} must be exactly 32 bytes")
        self._keys = dict(keys)
        self.current_version = current_version

    def __repr__(self) -> str:  # never show key bytes
        return f"KeyRing(versions={sorted(self._keys)}, current={self.current_version})"

    def _kek(self, version: int) -> AESGCM:
        key = self._keys.get(version)
        if key is None:
            raise DecryptionError(f"unknown master key version {version}")
        return AESGCM(key)

    def encrypt(self, plaintext: str, context: str) -> EncryptedSecret:
        if not plaintext:
            raise ValueError("refusing to encrypt an empty secret")
        dek = AESGCM.generate_key(bit_length=256)
        ciphertext = _seal(AESGCM(dek), plaintext.encode("utf-8"), _data_aad(context))
        version = self.current_version
        wrapped = _seal(self._kek(version), dek, _key_aad(context, version))
        return EncryptedSecret(ciphertext, wrapped, version)

    def decrypt(self, secret: EncryptedSecret, context: str) -> str:
        version = secret.key_version
        dek = _open(self._kek(version), secret.wrapped_data_key, _key_aad(context, version))
        plaintext = _open(AESGCM(dek), secret.ciphertext, _data_aad(context)).decode("utf-8")
        register_secret(plaintext)  # from now on, this value is masked in all logs
        return plaintext

    def rewrap(self, secret: EncryptedSecret, context: str) -> EncryptedSecret:
        """Key rotation: re-wrap the data key under the current master key.

        The secret itself is not re-encrypted, so this is fast and safe.
        """
        if secret.key_version == self.current_version:
            return secret
        old = secret.key_version
        dek = _open(self._kek(old), secret.wrapped_data_key, _key_aad(context, old))
        new = self.current_version
        wrapped = _seal(self._kek(new), dek, _key_aad(context, new))
        return EncryptedSecret(secret.ciphertext, wrapped, new)


@lru_cache
def get_keyring() -> KeyRing:
    return KeyRing({1: get_settings().master_key_bytes()}, current_version=1)