"""Symmetric encryption for secrets stored in the database (ADR 0017).

Keys come from ``settings.JEEVES_ENCRYPTION_KEYS``: the first key encrypts, all keys decrypt, so
a key can be rotated without losing existing secrets.
"""

from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured


class SecretUnreadable(Exception):
    """A stored secret cannot be decrypted with any configured key."""


def _fernet() -> MultiFernet:
    keys = [k for k in settings.JEEVES_ENCRYPTION_KEYS if k]
    if not keys:
        raise ImproperlyConfigured("JEEVES_ENCRYPTION_KEYS is not set.")
    return MultiFernet([Fernet(k.encode() if isinstance(k, str) else k) for k in keys])


def encrypt(plaintext: str) -> str:
    return _fernet().encrypt(plaintext.encode()).decode()


def decrypt(token: str) -> str:
    try:
        return _fernet().decrypt(token.encode()).decode()
    except InvalidToken as exc:
        raise SecretUnreadable("Secret cannot be decrypted with the configured keys.") from exc
