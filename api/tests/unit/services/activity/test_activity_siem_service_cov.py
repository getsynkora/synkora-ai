"""Unit tests for src/services/activity/siem_service.py."""

import hashlib
import hmac
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.activity import siem_service as mod
from src.services.activity.siem_service import SIEMWebhookService, get_siem_service


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv("SIEM_WEBHOOK_URL", "https://siem.example/hook")
    monkeypatch.setenv("SIEM_WEBHOOK_SECRET", "s3cret")
    return SIEMWebhookService()


def _client(status_code=200, error=None):
    client = MagicMock()
    client.post = AsyncMock(return_value=MagicMock(status_code=status_code), side_effect=error)
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=client)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return client, ctx


def test_singleton_is_created_once(monkeypatch):
    monkeypatch.setattr(mod, "_siem_service", None)
    first = get_siem_service()
    assert isinstance(first, SIEMWebhookService)
    assert get_siem_service() is first


async def test_unconfigured_service_is_a_noop(monkeypatch):
    monkeypatch.delenv("SIEM_WEBHOOK_URL", raising=False)
    with patch("httpx.AsyncClient") as client_cls:
        await SIEMWebhookService().stream_event({"event_type": "login"})
    client_cls.assert_not_called()


async def test_stream_event_posts_signed_payload(configured):
    client, ctx = _client()
    event = {"event_type": "login", "tenant_id": "t1", "action": "signin", "timestamp": "2026-01-01T00:00:00+00:00"}
    with patch("httpx.AsyncClient", return_value=ctx) as client_cls:
        await configured.stream_event(event)
    client_cls.assert_called_once_with(timeout=5.0)
    url = client.post.await_args.args[0]
    body = client.post.await_args.kwargs["content"]
    headers = client.post.await_args.kwargs["headers"]
    assert url == "https://siem.example/hook"
    payload = json.loads(body)
    assert payload["event_type"] == "login"
    assert payload["tenant_id"] == "t1"
    assert payload["timestamp"] == "2026-01-01T00:00:00+00:00"
    assert payload["metadata"] == {}
    expected_sig = hmac.new(b"s3cret", body.encode(), hashlib.sha256).hexdigest()
    assert headers["X-SIEM-Signature"] == f"sha256={expected_sig}"
    assert headers["Content-Type"] == "application/json"


async def test_http_error_status_is_logged_not_raised(configured, caplog):
    _, ctx = _client(status_code=503)
    with patch("httpx.AsyncClient", return_value=ctx), caplog.at_level("WARNING", logger=mod.__name__):
        await configured.stream_event({"event_type": "export"})
    assert any("HTTP 503" in r.getMessage() and "export" in r.getMessage() for r in caplog.records)


async def test_delivery_failure_is_swallowed(configured, caplog):
    _, ctx = _client(error=ConnectionError("siem down"))
    with patch("httpx.AsyncClient", return_value=ctx), caplog.at_level("WARNING", logger=mod.__name__):
        assert await configured.stream_event({}) is None
    assert any("suppressed" in r.getMessage() for r in caplog.records)


def test_build_payload_defaults():
    payload = SIEMWebhookService._build_payload({"ip": "1.2.3.4", "extra": "dropped"})
    assert payload["event_type"] == "audit"
    assert payload["ip"] == "1.2.3.4"
    assert payload["timestamp"]
    assert "extra" not in payload


def test_headers_without_secret(monkeypatch):
    monkeypatch.setenv("SIEM_WEBHOOK_URL", "https://siem.example/hook")
    monkeypatch.delenv("SIEM_WEBHOOK_SECRET", raising=False)
    headers = SIEMWebhookService()._build_headers("{}")
    assert "X-SIEM-Signature" not in headers
    assert headers["User-Agent"] == "SynkoraSIEM/1.0"
