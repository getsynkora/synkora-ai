"""Unit tests for exact HTTP origin matching."""

from unittest.mock import MagicMock, patch

import pytest

from src.services.security.origins import allowed_dashboard_origin, dashboard_origins, http_origin


def test_http_origin_normalises_host_and_default_ports():
    assert http_origin("https://App.Example.com") == ("https", "app.example.com", 443)
    assert http_origin("http://example.com/") == ("http", "example.com", 80)
    assert http_origin("http://example.com:8080") == ("http", "example.com", 8080)


@pytest.mark.parametrize(
    "value",
    [None, "https://exa mple.com", "https://example.com\\@evil", "ftp://example.com", "https://", "https://u:p@x.com"],
)
def test_http_origin_rejects_invalid_values(value):
    with pytest.raises(ValueError, match="Invalid HTTP origin"):
        http_origin(value)


@pytest.mark.parametrize("value", ["https://example.com/path", "https://example.com?q=1", "https://example.com#f"])
def test_http_origin_rejects_non_origin_urls(value):
    with pytest.raises(ValueError, match="without a path, query or fragment"):
        http_origin(value)


def test_allowed_dashboard_origin_skips_invalid_configured_entries():
    configured = ["not a url", "*", "https://app.example.com"]
    assert allowed_dashboard_origin("https://app.example.com:443", configured) is True
    assert allowed_dashboard_origin("https://evil.example.com", configured) is False
    assert allowed_dashboard_origin("http://app.example.com", configured) is False
    assert allowed_dashboard_origin("javascript:alert(1)", configured) is False


@pytest.mark.parametrize("configured", [[], ["*"]])
def test_dashboard_origins_development_defaults(configured):
    with patch("src.config.settings", MagicMock(cors_origins=configured, is_development=True)):
        origins = dashboard_origins()
    assert len(origins) == 6
    assert "http://localhost:3005" in origins
    assert "http://127.0.0.1:3000" in origins


def test_dashboard_origins_uses_configured_values():
    with patch("src.config.settings", MagicMock(cors_origins=["https://a.example"], is_development=True)):
        assert dashboard_origins() == ["https://a.example"]
    with patch("src.config.settings", MagicMock(cors_origins=["*"], is_development=False)):
        assert dashboard_origins() == ["*"]
