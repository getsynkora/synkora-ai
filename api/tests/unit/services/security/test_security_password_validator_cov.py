"""Unit tests for the password policy and the HaveIBeenPwned k-anonymity check (httpx is mocked)."""

import hashlib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.security import password_validator as module
from src.services.security.password_validator import PasswordValidator, check_hibp, validate_password

STRONG = "Correct-Horse-7-Battery"


@pytest.mark.parametrize(
    ("password", "message"),
    [
        ("Sh0rt!", "at least 12 characters"),
        ("Aa1!" * 40, "at most 128 characters"),
        ("lowercase-only-123", "uppercase letter"),
        ("UPPERCASE-ONLY-123", "lowercase letter"),
        ("No-Digits-In-Here", "at least one number"),
        ("NoSpecialChars123", "special character"),
        ("Password123!", "too common"),
    ],
)
def test_rejected_passwords(password, message):
    valid, error = PasswordValidator.validate(password)
    assert valid is False
    assert message in error


def test_password_must_not_contain_email_username():
    valid, error = validate_password("Xy-johnsmith-2024!", email="JohnSmith@example.com")
    assert valid is False
    assert error == "Password should not contain your email address"


def test_short_email_username_is_ignored():
    assert validate_password("Xy-abc-Strong-2024!", email="abc@example.com") == (True, None)


def test_strong_password_is_accepted():
    assert validate_password(STRONG) == (True, None)
    assert validate_password(STRONG, email="someone@example.com") == (True, None)


def test_requirements_text_mentions_minimum_length():
    text = PasswordValidator.get_requirements_text()
    assert "at least 12 characters" in text
    assert "special character" in text


def _client(response=None, error=None):
    client = MagicMock()
    client.get = AsyncMock(return_value=response, side_effect=error)
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=client)
    context.__aexit__ = AsyncMock(return_value=False)
    return client, context


def _sha1(password):
    digest = hashlib.sha1(password.encode()).hexdigest().upper()  # noqa: S324
    return digest[:5], digest[5:]


async def test_hibp_disabled_makes_no_request(monkeypatch):
    monkeypatch.setenv("HIBP_CHECK_ENABLED", "false")
    with patch.object(module.httpx, "AsyncClient") as factory:
        assert await check_hibp(STRONG) is False
    factory.assert_not_called()


async def test_hibp_reports_breached_password_using_only_hash_prefix(monkeypatch):
    monkeypatch.setenv("HIBP_CHECK_ENABLED", "true")
    prefix, suffix = _sha1(STRONG)
    body = f"0000000000000000000000000000000000A:3\r\n{suffix}:12\r\n"
    client, context = _client(MagicMock(status_code=200, text=body))
    with patch.object(module.httpx, "AsyncClient", return_value=context):
        assert await check_hibp(STRONG) is True
    url = client.get.call_args.args[0]
    assert url == f"https://api.pwnedpasswords.com/range/{prefix}"
    assert suffix not in url
    assert client.get.call_args.kwargs["headers"] == {"Add-Padding": "true"}


async def test_hibp_padding_and_missing_entries_are_not_breaches(monkeypatch):
    monkeypatch.setenv("HIBP_CHECK_ENABLED", "1")
    _, suffix = _sha1(STRONG)
    body = f"{suffix}:0\n1111111111111111111111111111111111B:9"
    _, context = _client(MagicMock(status_code=200, text=body))
    with patch.object(module.httpx, "AsyncClient", return_value=context):
        assert await check_hibp(STRONG) is False


async def test_hibp_fails_open_on_errors_and_non_200(monkeypatch):
    monkeypatch.setenv("HIBP_CHECK_ENABLED", "yes")
    _, context = _client(error=ConnectionError("offline"))
    with patch.object(module.httpx, "AsyncClient", return_value=context):
        assert await check_hibp(STRONG) is False
    _, context = _client(MagicMock(status_code=503, text=""))
    with patch.object(module.httpx, "AsyncClient", return_value=context):
        assert await check_hibp(STRONG) is False
