"""Unit tests for OAuth redirect validation and redirect-URL building."""

from unittest.mock import patch

import pytest

from src.services.security import oauth_security
from src.services.security.oauth_security import (
    build_oauth_redirect_url,
    sanitize_redirect_url,
    url_encode_error_message,
    validate_redirect_url,
)

BASE = "https://example.com"


@pytest.fixture(autouse=True)
def _no_env_base_url(monkeypatch):
    monkeypatch.delenv("APP_BASE_URL", raising=False)


class TestValidateRedirectUrl:
    def test_empty_url(self):
        assert validate_redirect_url("", BASE) == (False, "Redirect URL is required")

    def test_missing_scheme_or_host(self):
        assert validate_redirect_url("/relative/path", BASE) == (False, "Invalid redirect URL format")

    def test_non_http_scheme(self):
        assert validate_redirect_url("ftp://example.com/x", BASE) == (False, "Redirect URL must use HTTP or HTTPS")

    def test_exact_match_ignores_port_and_case(self):
        assert validate_redirect_url("https://EXAMPLE.com:8443/cb", BASE) == (True, None)

    def test_single_level_subdomain_allowed(self):
        assert validate_redirect_url("https://app.example.com/cb", BASE) == (True, None)

    def test_nested_subdomain_rejected(self):
        valid, error = validate_redirect_url("https://a.b.example.com/cb", BASE)
        assert valid is False
        assert error == "Redirect URL domain 'a.b.example.com' is not allowed"

    @pytest.mark.parametrize("host", ["localhost:3005", "127.0.0.1", "0.0.0.0:8000"])
    def test_localhost_allowed(self, host):
        assert validate_redirect_url(f"http://{host}/cb", BASE) == (True, None)

    def test_foreign_domain_rejected(self):
        valid, error = validate_redirect_url("https://evil.test/cb", BASE)
        assert valid is False
        assert "evil.test" in error

    def test_env_base_url_exact_match(self, monkeypatch):
        monkeypatch.setenv("APP_BASE_URL", "https://tunnel.dev:9000/")
        assert validate_redirect_url("https://tunnel.dev/cb", BASE) == (True, None)

    def test_env_base_url_single_subdomain(self, monkeypatch):
        monkeypatch.setenv("APP_BASE_URL", "https://tunnel.dev")
        assert validate_redirect_url("https://app.tunnel.dev/cb", BASE) == (True, None)

    def test_env_base_url_nested_subdomain_and_other_rejected(self, monkeypatch):
        monkeypatch.setenv("APP_BASE_URL", "https://tunnel.dev")
        assert validate_redirect_url("https://a.b.tunnel.dev/cb", BASE)[0] is False
        assert validate_redirect_url("https://evil.test/cb", BASE)[0] is False

    def test_parser_error_is_reported_as_invalid(self):
        with patch.object(oauth_security, "urlparse", side_effect=ValueError("boom")):
            assert validate_redirect_url("https://example.com", BASE) == (False, "Invalid redirect URL")


class TestSanitizeRedirectUrl:
    def test_none_returns_default(self):
        assert sanitize_redirect_url(None, "/default", BASE) == "/default"

    def test_valid_is_kept(self):
        assert sanitize_redirect_url("https://example.com/next", "/default", BASE) == "https://example.com/next"

    def test_invalid_falls_back(self):
        assert sanitize_redirect_url("https://evil.test/next", "/default", BASE) == "/default"


class TestEncodeAndBuild:
    def test_empty_message(self):
        assert url_encode_error_message("") == ""

    def test_message_is_fully_encoded(self):
        assert url_encode_error_message("a b&c=d/e") == "a%20b%26c%3Dd%2Fe"

    def test_long_message_truncated(self):
        assert url_encode_error_message("x" * 300) == "x" * 200 + "..."

    def test_build_success_url(self):
        url = build_oauth_redirect_url("https://example.com/cb", True, "git hub", agent_id=7, skipped=None)
        assert url == "https://example.com/cb?oauth=success&provider=git%20hub&agent_id=7"

    def test_build_error_url_with_existing_query(self):
        url = build_oauth_redirect_url("https://example.com/cb?tab=1", False, "slack", error_message="bad & worse")
        assert url == "https://example.com/cb?tab=1&oauth=error&provider=slack&message=bad%20%26%20worse"
