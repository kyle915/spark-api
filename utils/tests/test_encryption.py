"""Tests for MultiFernet token encryption, key rotation, and legacy fallback."""

from __future__ import annotations

import pytest
from cryptography.fernet import Fernet, InvalidToken
from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, override_settings

from utils.encryption import (
    _legacy_secret_encryption_key,
    decrypt_token,
    encrypt_token,
    get_encryption_key,
    rotate_token,
)


class MultiFernetEncryptionTests(SimpleTestCase):
    @override_settings(SECRET_KEY="legacy-secret-for-test", FIELD_ENCRYPTION_KEY="")
    def test_legacy_secret_key_only_round_trip(self):
        assert get_encryption_key() == _legacy_secret_encryption_key()
        token = "oauth-refresh-token-123"
        encrypted = encrypt_token(token)
        assert encrypted != token
        assert decrypt_token(encrypted) == token

    @override_settings(SECRET_KEY="legacy-secret-for-test")
    def test_primary_field_key_encrypts_and_falls_back_to_legacy_secret_key(self):
        # Encrypt under legacy SECRET_KEY first
        with override_settings(FIELD_ENCRYPTION_KEY=""):
            legacy_ciphertext = encrypt_token("legacy-token")

        primary_key = Fernet.generate_key().decode("utf-8")
        with override_settings(FIELD_ENCRYPTION_KEY=primary_key):
            assert get_encryption_key() == primary_key.encode("utf-8")
            # Legacy ciphertext still decrypts seamlessly
            assert decrypt_token(legacy_ciphertext) == "legacy-token"

            # New ciphertexts are encrypted with primary_key (not legacy key)
            new_ciphertext = encrypt_token("fresh-token")
            assert Fernet(primary_key.encode("utf-8")).decrypt(new_ciphertext.encode("utf-8")) == b"fresh-token"
            with pytest.raises(InvalidToken):
                Fernet(_legacy_secret_encryption_key()).decrypt(new_ciphertext.encode("utf-8"))
            assert decrypt_token(new_ciphertext) == "fresh-token"

    @override_settings(SECRET_KEY="legacy-secret-for-test")
    def test_multi_key_rotation(self):
        old_key = Fernet.generate_key().decode("utf-8")
        new_key = Fernet.generate_key().decode("utf-8")

        with override_settings(FIELD_ENCRYPTION_KEY=old_key):
            old_ciphertext = encrypt_token("rotate-me")

        with override_settings(FIELD_ENCRYPTION_KEY=f"{new_key}, {old_key}"):
            assert get_encryption_key() == new_key.encode("utf-8")
            assert decrypt_token(old_ciphertext) == "rotate-me"
            rotated = rotate_token(old_ciphertext)
            assert rotated != old_ciphertext

        # After dropping old_key, rotated ciphertext still decrypts under new_key alone
        with override_settings(FIELD_ENCRYPTION_KEY=new_key):
            assert decrypt_token(rotated) == "rotate-me"

    @override_settings(FIELD_ENCRYPTION_KEY="")
    def test_empty_strings_return_empty(self):
        assert encrypt_token("") == ""
        assert decrypt_token("") == ""
        assert rotate_token("") == ""

    def test_malformed_field_encryption_key_raises(self):
        with override_settings(FIELD_ENCRYPTION_KEY="not-a-valid-fernet-key"):
            with pytest.raises(ValueError, match="Invalid FIELD_ENCRYPTION_KEY"):
                encrypt_token("secret")

        with override_settings(FIELD_ENCRYPTION_KEY=" , , "):
            with pytest.raises(ImproperlyConfigured):
                get_encryption_key()
