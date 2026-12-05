"""Unit tests for the Datadog data source connector (httpx fully faked)."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from src.services.data_sources.datadog_connector import DatadogConnector


def _resp(status=200, payload=None, text=""):
    resp = MagicMock()
    resp.status_code = status
    resp.json.return_value = payload or {}
    resp.text = text
    return resp


class FakeHttp:
    """Replaces httpx.AsyncClient; returns `result` (or raises it) and records calls."""

    def __init__(self, result):
        self.result = result
        self.calls = []

    def __call__(self, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def _send(self, method, url, kwargs):
        self.calls.append((method, url, kwargs))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    async def get(self, url, **kwargs):
        return await self._send("GET", url, kwargs)

    async def post(self, url, **kwargs):
        return await self._send("POST", url, kwargs)


@pytest.fixture
def fake_http(monkeypatch):
    def install(result):
        fake = FakeHttp(result)
        monkeypatch.setattr(httpx, "AsyncClient", fake)
        return fake

    return install


def _connector(config=None):
    ds = MagicMock()
    ds.config = {"api_key": "api", "app_key": "app"} if config is None else config
    return DatadogConnector(ds, AsyncMock())


FROM = datetime(2024, 1, 1, tzinfo=UTC)
TO = datetime(2024, 1, 2, tzinfo=UTC)


class TestInit:
    def test_defaults(self):
        connector = _connector()
        assert connector.api_key == "api"
        assert connector.app_key == "app"
        assert connector.base_url == "https://api.datadoghq.com"

    def test_custom_site_and_missing_config(self):
        assert _connector({"site": "datadoghq.eu"}).base_url == "https://api.datadoghq.eu"
        ds = MagicMock()
        ds.config = None
        assert DatadogConnector(ds, AsyncMock()).api_key is None


class TestTestConnection:
    async def test_missing_keys(self, fake_http):
        http = fake_http(_resp())
        result = await _connector({"api_key": "api"}).test_connection()
        assert result == {"success": False, "message": "API key and App key are required", "details": {}}
        assert http.calls == []

    async def test_valid_credentials(self, fake_http):
        http = fake_http(_resp(payload={"valid": True}))
        result = await _connector().test_connection()

        assert result == {"success": True, "message": "Connection successful", "details": {"site": "datadoghq.com"}}
        method, url, kwargs = http.calls[0]
        assert (method, url) == ("GET", "https://api.datadoghq.com/api/v1/validate")
        assert kwargs["headers"] == {"DD-API-KEY": "api", "DD-APPLICATION-KEY": "app"}

    async def test_invalid_credentials(self, fake_http):
        fake_http(_resp(payload={"valid": False}))
        result = await _connector().test_connection()
        assert result["success"] is False
        assert result["message"] == "Invalid credentials"

    async def test_http_error_status(self, fake_http):
        fake_http(_resp(status=403))
        assert await _connector().test_connection() == {
            "success": False,
            "message": "Connection failed: HTTP 403",
            "details": {"status_code": 403},
        }

    async def test_exception(self, fake_http):
        fake_http(RuntimeError("dns"))
        assert await _connector().test_connection() == {
            "success": False,
            "message": "Connection failed: dns",
            "details": {"error": "dns"},
        }

    async def test_connect_reflects_test_connection(self, fake_http):
        fake_http(_resp(payload={"valid": True}))
        assert await _connector().connect() is True
        fake_http(_resp(status=500))
        assert await _connector().connect() is False


class TestFetchMetrics:
    async def test_success_with_explicit_range(self, fake_http):
        http = fake_http(_resp(payload={"series": [1]}))
        result = await _connector().fetch_metrics("avg:cpu{*}", FROM, TO)

        assert result == {
            "success": True,
            "data": {"series": [1]},
            "query": "avg:cpu{*}",
            "time_range": {"from": FROM.isoformat(), "to": TO.isoformat()},
        }
        _, url, kwargs = http.calls[0]
        assert url == "https://api.datadoghq.com/api/v1/query"
        assert kwargs["params"] == {"query": "avg:cpu{*}", "from": int(FROM.timestamp()), "to": int(TO.timestamp())}

    async def test_default_range_is_last_hour(self, fake_http):
        http = fake_http(_resp())
        result = await _connector().fetch_metrics("q")
        params = http.calls[0][2]["params"]
        assert result["success"] is True
        assert params["to"] - params["from"] in (3599, 3600, 3601)

    async def test_http_error(self, fake_http):
        fake_http(_resp(status=400, text="bad query"))
        assert await _connector().fetch_metrics("q", FROM, TO) == {
            "success": False,
            "message": "Failed to fetch metrics: HTTP 400",
            "error": "bad query",
        }

    async def test_exception(self, fake_http):
        fake_http(RuntimeError("timeout"))
        result = await _connector().fetch_metrics("q", FROM, TO)
        assert result == {"success": False, "message": "Failed to fetch metrics: timeout", "error": "timeout"}


class TestFetchLogs:
    async def test_success(self, fake_http):
        http = fake_http(_resp(payload={"data": [{"id": 1}, {"id": 2}]}))
        result = await _connector().fetch_logs("status:error", FROM, TO, limit=50)

        assert result["success"] is True
        assert result["count"] == 2
        assert result["time_range"] == {"from": FROM.isoformat(), "to": TO.isoformat()}
        method, url, kwargs = http.calls[0]
        assert (method, url) == ("POST", "https://api.datadoghq.com/api/v2/logs/events/search")
        assert kwargs["json"] == {
            "filter": {"query": "status:error", "from": FROM.isoformat(), "to": TO.isoformat()},
            "page": {"limit": 50},
        }
        assert kwargs["headers"]["Content-Type"] == "application/json"

    async def test_default_range_and_limit(self, fake_http):
        http = fake_http(_resp())
        result = await _connector().fetch_logs("q")
        body = http.calls[0][2]["json"]
        assert result["count"] == 0
        assert body["page"] == {"limit": 1000}
        assert datetime.fromisoformat(body["filter"]["from"]) < datetime.fromisoformat(body["filter"]["to"])

    async def test_http_error(self, fake_http):
        fake_http(_resp(status=429, text="slow down"))
        assert await _connector().fetch_logs("q", FROM, TO) == {
            "success": False,
            "message": "Failed to fetch logs: HTTP 429",
            "error": "slow down",
        }

    async def test_exception(self, fake_http):
        fake_http(RuntimeError("timeout"))
        result = await _connector().fetch_logs("q", FROM, TO)
        assert result == {"success": False, "message": "Failed to fetch logs: timeout", "error": "timeout"}


class TestQueryBasedStubs:
    async def test_sync_is_a_noop(self):
        result = await _connector().sync()
        assert result["success"] is True
        assert result["documents_processed"] == 0
        assert "no sync needed" in result["message"]

    async def test_oauth_not_supported(self):
        connector = _connector()
        assert connector.get_oauth_url() is None
        assert await connector.handle_oauth_callback("code") == {
            "success": False,
            "message": "Datadog uses API keys, not OAuth",
        }

    async def test_document_stubs(self):
        connector = _connector()
        assert await connector.disconnect() is None
        assert await connector.fetch_documents() == []
        assert await connector.get_document_count() == 0
        assert connector.get_required_config_fields() == ["api_key", "app_key"]
