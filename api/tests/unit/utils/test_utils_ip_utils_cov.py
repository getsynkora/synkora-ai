"""Client IP resolution: operator-supplied trusted proxies and malformed forwarded chains."""

import importlib.util
import ipaddress

from src.utils import ip_utils


def _load_with_env(monkeypatch, value):
    """Run the module's import-time code on a private copy, so the real module's allowlist is untouched."""
    monkeypatch.setenv("TRUSTED_PROXIES", value)
    spec = importlib.util.spec_from_file_location("ip_utils_private_copy", ip_utils.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_trusted_proxies_env_extends_the_allowlist_and_skips_bad_entries(monkeypatch):
    module = _load_with_env(monkeypatch, "203.0.113.0/24, , not-a-cidr,198.51.100.7/32")

    assert ipaddress.ip_network("203.0.113.0/24") in module.TRUSTED_PROXY_NETWORKS
    assert ipaddress.ip_network("198.51.100.7/32") in module.TRUSTED_PROXY_NETWORKS
    assert len(module.TRUSTED_PROXY_NETWORKS) == len(ip_utils.TRUSTED_PROXY_NETWORKS) + 2
    assert module.is_trusted_proxy("203.0.113.9") is True
    assert ip_utils.is_trusted_proxy("203.0.113.9") is False
    # The client behind the operator's proxy is the one reported.
    assert module.get_client_ip("203.0.113.9", "8.8.8.8, 203.0.113.9") == "8.8.8.8"


def test_malformed_forwarded_entries_are_skipped():
    assert ip_utils.get_client_ip("10.0.0.1", "8.8.4.4, not-an-ip, 10.0.0.2") == "8.8.4.4"
