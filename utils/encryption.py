"""
Utility functions for encrypting and decrypting sensitive data.

Supports key rotation via ``MultiFernet``:
- Primary key(s): ``settings.FIELD_ENCRYPTION_KEY`` (single Fernet key or
  comma-separated keys ``"new,old"``; the first key encrypts new tokens).
- Fallback key: legacy key derived from ``settings.SECRET_KEY`` via SHA-256 so
  existing encrypted records (e.g. ``GoogleCalendarConnection``) keep decrypting
  seamlessly when ``FIELD_ENCRYPTION_KEY`` is rolled out or rotated.
"""

from __future__ import annotations

import base64
import hashlib

from cryptography.fernet import Fernet, MultiFernet
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured


def _legacy_secret_encryption_key() -> bytes:
    """Derive the legacy 32-byte URL-safe base64 Fernet key from ``SECRET_KEY``."""
    secret_key = settings.SECRET_KEY.encode("utf-8")
    key = hashlib.sha256(secret_key).digest()
    return base64.urlsafe_b64encode(key)


def _configured_fernet_keys() -> list[bytes]:
    """Parse and validate ``FIELD_ENCRYPTION_KEY`` entries (if configured)."""
    raw = getattr(settings, "FIELD_ENCRYPTION_KEY", "") or ""
    if isinstance(raw, (list, tuple)):
        parts = [str(item).strip() for item in raw]
    else:
        parts = [item.strip() for item in str(raw).split(",")]

    non_empty = [p for p in parts if p]
    if str(raw).strip() and not non_empty:
        raise ImproperlyConfigured(
            "FIELD_ENCRYPTION_KEY is set but contains no valid Fernet keys."
        )

    validated: list[bytes] = []
    for entry in non_empty:
        key_bytes = entry.encode("utf-8")
        try:
            Fernet(key_bytes)
        except Exception as exc:
            raise ValueError(
                "Invalid FIELD_ENCRYPTION_KEY entry: expected URL-safe base64-encoded 32-byte Fernet key."
            ) from exc
        validated.append(key_bytes)
    return validated


def _get_multi_fernet() -> MultiFernet:
    """Build a ``MultiFernet`` with configured keys first and legacy fallback last."""
    primary_keys = _configured_fernet_keys()
    fernets = [Fernet(k) for k in primary_keys]
    fernets.append(Fernet(_legacy_secret_encryption_key()))
    return MultiFernet(fernets)


def get_encryption_key() -> bytes:
    """Return the active primary Fernet key bytes."""
    primary_keys = _configured_fernet_keys()
    if primary_keys:
        return primary_keys[0]
    return _legacy_secret_encryption_key()


def encrypt_token(token: str) -> str:
    """Encrypt a token string using the primary key."""
    if not token:
        return ""
    mf = _get_multi_fernet()
    encrypted = mf.encrypt(token.encode("utf-8"))
    return encrypted.decode("utf-8")


def decrypt_token(encrypted_token: str) -> str:
    """Decrypt a token string using primary keys or the legacy fallback."""
    if not encrypted_token:
        return ""
    mf = _get_multi_fernet()
    decrypted = mf.decrypt(encrypted_token.encode("utf-8"))
    return decrypted.decode("utf-8")


def rotate_token(encrypted_token: str) -> str:
    """Re-encrypt an existing token under the active primary key."""
    if not encrypted_token:
        return ""
    mf = _get_multi_fernet()
    rotated = mf.rotate(encrypted_token.encode("utf-8"))
    return rotated.decode("utf-8")
