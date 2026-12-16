"""Connector tests use made-up hostnames: the egress guard's DNS / address check is stubbed to "allowed"."""

import pytest

from src.services.data_sources import endpoint_guard


@pytest.fixture(autouse=True)
def _allow_test_endpoints(monkeypatch):
    monkeypatch.setattr(endpoint_guard, "check_network_target", lambda host, port: None)
