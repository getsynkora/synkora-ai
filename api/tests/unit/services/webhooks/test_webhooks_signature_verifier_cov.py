"""Unit tests for the remaining branches of src/services/webhooks/signature_verifier.py."""

import hashlib
import hmac
import time
from unittest.mock import patch

import pytest
from fastapi import HTTPException

from src.services.webhooks.signature_verifier import SignatureVerifier

SECRET = "whsec_test"
PAYLOAD = b'{"hello": "world"}'


def _sha256(payload: bytes = PAYLOAD, secret: str = SECRET) -> str:
    return hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()


class TestVerifySlackTimestamp:
    @pytest.mark.parametrize("timestamp", ["not-a-number", "12.5", "1e400x"])
    def test_non_integer_timestamp_rejected(self, timestamp):
        assert SignatureVerifier.verify_slack(timestamp, "v0=abc", PAYLOAD, SECRET) is False

    def test_valid_signature_with_fresh_timestamp(self):
        timestamp = str(int(time.time()))
        base = f"v0:{timestamp}:".encode() + PAYLOAD
        signature = "v0=" + hmac.new(SECRET.encode(), base, hashlib.sha256).hexdigest()

        assert SignatureVerifier.verify_slack(timestamp, signature, PAYLOAD, SECRET) is True


class TestVerifyGitlab:
    def test_matching_token(self):
        assert SignatureVerifier.verify_gitlab(SECRET, SECRET) is True

    def test_wrong_token(self):
        assert SignatureVerifier.verify_gitlab("other", SECRET) is False

    def test_missing_token(self):
        assert SignatureVerifier.verify_gitlab("", SECRET) is False


class TestVerifyCustom:
    def test_internal_error_returns_false(self):
        # A missing secret cannot be encoded; verification must fail closed rather than raise.
        assert SignatureVerifier.verify_custom(PAYLOAD, "sha256=abc", None) is False

    def test_sha512_with_prefix(self):
        signature = "sha512=" + hmac.new(SECRET.encode(), PAYLOAD, hashlib.sha512).hexdigest()
        assert SignatureVerifier.verify_custom(PAYLOAD, signature, SECRET, "sha512") is True


class TestVerifyDispatch:
    def test_gitlab_uses_token_header(self):
        assert SignatureVerifier.verify("gitlab", PAYLOAD, {"x-gitlab-token": SECRET}, SECRET) is True
        assert SignatureVerifier.verify("gitlab", PAYLOAD, {"x-gitlab-token": "bad"}, SECRET) is False
        assert SignatureVerifier.verify("gitlab", PAYLOAD, {}, SECRET) is False

    def test_sentry_valid_signature(self):
        headers = {"sentry-hook-signature": _sha256()}
        assert SignatureVerifier.verify("sentry", PAYLOAD, headers, SECRET) is True

    def test_sentry_invalid_signature(self):
        headers = {"sentry-hook-signature": _sha256(secret="other")}
        assert SignatureVerifier.verify("sentry", PAYLOAD, headers, SECRET) is False

    def test_sentry_missing_signature(self):
        assert SignatureVerifier.verify("sentry", PAYLOAD, {}, SECRET) is False

    def test_custom_uses_configured_header_and_algorithm(self):
        signature = hmac.new(SECRET.encode(), PAYLOAD, hashlib.sha512).hexdigest()
        config = {"signature_header": "X-My-Sig", "algorithm": "sha512"}

        assert SignatureVerifier.verify("custom", PAYLOAD, {"x-my-sig": signature}, SECRET, config) is True
        assert SignatureVerifier.verify("custom", PAYLOAD, {"x-signature": signature}, SECRET, config) is False

    def test_unknown_provider_rejected(self):
        assert SignatureVerifier.verify("mystery", PAYLOAD, {"x-signature": _sha256()}, SECRET) is False

    def test_unexpected_error_becomes_401(self):
        with patch.object(SignatureVerifier, "verify_github", side_effect=RuntimeError("kaboom")):
            with pytest.raises(HTTPException) as exc_info:
                SignatureVerifier.verify("github", PAYLOAD, {"x-hub-signature-256": "sha256=abc"}, SECRET)

        assert exc_info.value.status_code == 401
        assert "Signature verification failed: kaboom" in exc_info.value.detail
