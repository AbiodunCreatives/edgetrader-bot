"""Fernet encryption at rest for user-supplied Bayse API credentials.

Keys are encrypted with ``KAIROS_ENCRYPTION_KEY`` before hitting SQLite and
decrypted in memory only for the duration of an authenticated Bayse API call.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

from cryptography.fernet import Fernet, InvalidToken


class KeyCipherError(RuntimeError):
    """Raised when encryption/decryption fails or the master key is missing."""


class KeyCipher:
    """Thin wrapper around ``cryptography.fernet.Fernet`` with safe repr."""

    def __init__(self, key: str | bytes) -> None:
        raw = key.encode("ascii") if isinstance(key, str) else key
        try:
            self._fernet = Fernet(raw)
        except Exception as exc:
            raise KeyCipherError("Invalid KAIROS_ENCRYPTION_KEY format") from exc

    def __repr__(self) -> str:
        return "KeyCipher([REDACTED])"

    @classmethod
    def generate_key(cls) -> str:
        return Fernet.generate_key().decode("ascii")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> KeyCipher | None:
        env = os.environ if env is None else env
        val = (env.get("KAIROS_ENCRYPTION_KEY") or "").strip()
        if not val:
            return None
        return cls(val)

    def encrypt(self, plaintext: str) -> str:
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")

    def decrypt(self, ciphertext: str) -> str:
        try:
            return self._fernet.decrypt(ciphertext.encode("ascii")).decode("utf-8")
        except (InvalidToken, ValueError) as exc:
            raise KeyCipherError("Failed to decrypt stored Bayse credentials") from exc
