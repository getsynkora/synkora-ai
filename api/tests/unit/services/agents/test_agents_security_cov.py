"""Additional coverage for APIKeyManager edge cases and PEM normalisation."""

import pytest
from cryptography.fernet import Fernet, InvalidToken

from src.services.agents.security import APIKeyManager, normalize_pem_private_key


class TestAPIKeyManagerEdges:
    def test_generates_key_when_none_given(self):
        manager = APIKeyManager()

        assert isinstance(manager.encryption_key, bytes)
        Fernet(manager.encryption_key)  # the generated key must be a valid Fernet key
        assert manager.decrypt_api_key(manager.encrypt_api_key("sk-secret")) == "sk-secret"

    def test_encrypt_failure_is_propagated(self):
        manager = APIKeyManager(Fernet.generate_key())

        with pytest.raises(AttributeError):
            manager.encrypt_api_key(12345)  # type: ignore[arg-type]

    def test_decrypt_with_wrong_key_raises(self):
        ciphertext = APIKeyManager(Fernet.generate_key()).encrypt_api_key("sk-secret")

        with pytest.raises(InvalidToken):
            APIKeyManager(Fernet.generate_key()).decrypt_api_key(ciphertext)

    def test_rotation_decrypts_values_written_with_old_key(self):
        old_key = Fernet.generate_key().decode()
        new_key = Fernet.generate_key().decode()
        ciphertext = APIKeyManager(old_key).encrypt_api_key("sk-secret")

        rotated = APIKeyManager(f"{new_key}, {old_key}")

        assert rotated.decrypt_api_key(ciphertext) == "sk-secret"
        # new values are written with the primary (first) key
        assert APIKeyManager(new_key).decrypt_api_key(rotated.encrypt_api_key("other")) == "other"


class TestNormalizePemPrivateKey:
    def test_escaped_newlines_are_restored(self):
        raw = "-----BEGIN RSA PRIVATE KEY-----\\nMIIE\\r\\nabc\\n-----END RSA PRIVATE KEY-----"

        assert (
            normalize_pem_private_key(raw)
            == "-----BEGIN RSA PRIVATE KEY-----\nMIIE\nabc\n-----END RSA PRIVATE KEY-----"
        )

    def test_real_newlines_are_left_untouched(self):
        raw = "-----BEGIN-----\nMIIE\\nliteral\n-----END-----"
        assert normalize_pem_private_key(raw) == raw

    def test_single_line_without_escapes_is_unchanged(self):
        assert normalize_pem_private_key("not-a-pem") == "not-a-pem"
