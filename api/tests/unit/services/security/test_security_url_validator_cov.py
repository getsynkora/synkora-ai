"""Unit tests for remaining url_validator edge cases (DNS is mocked)."""

from unittest.mock import patch

from src.services.security import url_validator
from src.services.security.url_validator import check_database_target, check_network_target, validate_url


def test_network_target_requires_host():
    assert check_network_target("", 5432) == "Host is required"
    assert check_network_target("  [] ", None) == "Host is required"
    assert check_network_target(None, None) == "Host is required"


def test_network_target_must_resolve():
    with patch.object(url_validator, "resolve_hostname", return_value=[]) as resolve:
        assert check_network_target("Nowhere.Example", 443) == "Host 'Nowhere.Example' could not be resolved"
    resolve.assert_called_once_with("nowhere.example")


def test_network_target_metadata_names_are_refused_without_dns():
    with patch.object(url_validator, "resolve_hostname") as resolve:
        assert check_network_target("metadata.google.internal", 80) == "Cloud metadata endpoints are not allowed"
        assert check_network_target("169.254.169.254", 80) == "Cloud metadata endpoints are not allowed"
    resolve.assert_not_called()


def test_database_url_with_invalid_port_is_rejected():
    with patch.object(url_validator, "check_network_target") as check:
        assert check_database_target("SUPABASE", "https://project.supabase.co:99999", None) == "Invalid host"
    check.assert_not_called()


def test_database_url_host_and_port_are_extracted():
    with patch.object(url_validator, "check_network_target", return_value=None) as check:
        assert check_database_target("supabase", " https://project.supabase.co ", None) is None
    check.assert_called_once_with("project.supabase.co", 443)


def test_database_target_rejects_non_hostname():
    assert check_database_target("POSTGRESQL", "db.example.com/path", 5432) == (
        "Invalid host: expected a hostname or IP address"
    )


def test_validate_url_reports_unparseable_urls():
    valid, error = validate_url("http://[::1")
    assert valid is False
    assert error.startswith("Invalid URL: ")


def test_validate_url_blocks_hostname_resolving_to_private_address():
    with patch.object(url_validator, "resolve_hostname", return_value=["93.184.216.34", "10.0.0.5"]):
        assert validate_url("https://rebind.example/x") == (
            False,
            "Hostname resolves to a private/internal IP address",
        )
