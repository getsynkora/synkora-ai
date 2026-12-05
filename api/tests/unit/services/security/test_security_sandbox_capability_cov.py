"""Unit tests for short-lived sandbox capability tokens."""

import base64
import hashlib
import hmac
import json
import time

import pytest

from src.services.security.sandbox_capability import issue_capability, verify_capability

SECRET = "s" * 40


def _sign(claims, secret=SECRET):
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return payload + "." + hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


def _claims(**overrides):
    claims = {"aud": "sandbox-workspace", "tenant": "t1", "workspace": "w1", "exp": int(time.time()) + 30}
    claims.update(overrides)
    return claims


def test_issue_requires_strong_secret():
    with pytest.raises(ValueError, match="strong sandbox signing key"):
        issue_capability("short", "t1", "w1")
    with pytest.raises(ValueError):
        issue_capability("", "t1", "w1")


def test_issued_capability_verifies_for_same_scope_only():
    token = issue_capability(SECRET, "t1", "w1")
    assert verify_capability(token, SECRET, "t1", "w1") is True
    assert verify_capability(token, SECRET, "t2", "w1") is False
    assert verify_capability(token, SECRET, "t1", "w2") is False
    assert verify_capability(token, "x" * 40, "t1", "w1") is False


@pytest.mark.parametrize(
    ("token", "secret"),
    [
        ("", SECRET),
        ("a.b", "short"),
        ("a.b", ""),
        ("x" * 2049, SECRET),
        ("no-separator", SECRET),
        ("too.many.parts", SECRET),
    ],
)
def test_malformed_inputs_are_rejected(token, secret):
    assert verify_capability(token, secret, "t1", "w1") is False


def test_tampered_signature_is_rejected():
    payload, signature = issue_capability(SECRET, "t1", "w1").split(".")
    forged = ("0" if signature[0] != "0" else "1") + signature[1:]
    assert verify_capability(f"{payload}.{forged}", SECRET, "t1", "w1") is False


@pytest.mark.parametrize(
    "claims",
    [
        _claims(aud="other"),
        _claims(exp=int(time.time()) - 600),
        _claims(exp=int(time.time()) + 600),
        _claims(exp="soon"),
        _claims(exp=True),
        ["not", "a", "dict"],
    ],
)
def test_correctly_signed_but_invalid_claims_are_rejected(claims):
    assert verify_capability(_sign(claims), SECRET, "t1", "w1") is False


def test_correctly_signed_valid_claims_are_accepted():
    assert verify_capability(_sign(_claims()), SECRET, "t1", "w1") is True


def test_signed_non_json_payload_is_rejected():
    payload = base64.urlsafe_b64encode(b"not json").decode().rstrip("=")
    token = payload + "." + hmac.new(SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    assert verify_capability(token, SECRET, "t1", "w1") is False
