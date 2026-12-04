"""Unit tests for the Datadog database connector (SDK calls mocked)."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.database.datadog_connector import DatadogConnector

MODULE = "src.services.database.datadog_connector"
METRICS_API = "datadog_api_client.v1.api.metrics_api.MetricsApi"
LOGS_API = "datadog_api_client.v2.api.logs_api.LogsApi"
AUTH_API = "datadog_api_client.v1.api.authentication_api.AuthenticationApi"


def _db(password="enc", username="app-key", host="datadoghq.eu"):
    conn = MagicMock()
    conn.password_encrypted = password
    conn.username = username
    conn.host = host
    return conn


@pytest.fixture
def connector():
    c = DatadogConnector(_db())
    c._api_client = MagicMock(name="api_client")
    return c


@pytest.fixture(autouse=True)
def _decrypt():
    with patch(f"{MODULE}.decrypt_value", return_value="api-key") as dec:
        yield dec


class TestHelpers:
    def test_get_credentials(self):
        assert DatadogConnector(_db())._get_credentials() == ("api-key", "app-key", "datadoghq.eu")

    def test_get_credentials_defaults(self, _decrypt):
        creds = DatadogConnector(_db(password=None, username=None, host=None))._get_credentials()
        assert creds == ("", "", "datadoghq.com")
        _decrypt.assert_not_called()

    def test_build_configuration(self):
        config = DatadogConnector(_db())._build_configuration()
        assert config.api_key["apiKeyAuth"] == "api-key"
        assert config.api_key["appKeyAuth"] == "app-key"
        assert config.server_variables["site"] == "datadoghq.eu"

    def test_build_configuration_without_app_key(self):
        config = DatadogConnector(_db(username=None))._build_configuration()
        assert config.api_key["apiKeyAuth"] == "api-key"
        assert "appKeyAuth" not in config.api_key

    def test_ensure_client_is_created_once(self):
        c = DatadogConnector(_db())
        with patch("datadog_api_client.ApiClient") as api_client_cls:
            first = c._ensure_client()
            second = c._ensure_client()
        assert first is second is api_client_cls.return_value
        api_client_cls.assert_called_once()

    async def test_run_sync_passes_arguments(self, connector):
        fn = MagicMock(return_value="done")
        assert await connector._run_sync(fn, 1, key="v") == "done"
        fn.assert_called_once_with(1, key="v")

    def test_unix_to_iso(self):
        assert DatadogConnector._unix_to_iso(0) == "1970-01-01T00:00:00Z"
        assert DatadogConnector._unix_to_iso(1700000000.9) == "2023-11-14T22:13:20Z"


class TestConnection:
    async def test_test_connection_requires_api_key(self):
        result = await DatadogConnector(_db(password=None)).test_connection()
        assert result == {"success": False, "message": "API key is required"}

    async def test_test_connection_success(self, connector):
        with patch(AUTH_API) as auth_cls:
            auth_cls.return_value.validate.return_value = SimpleNamespace(valid=True)
            result = await connector.test_connection()
        auth_cls.assert_called_once_with(connector._api_client)
        assert result == {
            "success": True,
            "message": "Connected to Datadog (datadoghq.eu)",
            "details": {"site": "datadoghq.eu", "valid": True},
        }

    async def test_test_connection_failure(self, connector):
        with patch(AUTH_API) as auth_cls:
            auth_cls.return_value.validate.side_effect = RuntimeError("403 Forbidden")
            result = await connector.test_connection()
        assert result == {"success": False, "message": "Connection failed: 403 Forbidden"}

    async def test_disconnect_clears_state(self, connector):
        api_client = connector._api_client
        connector._schema_cache = {"success": True}
        connector._schema_cache_at = 12.0
        await connector.disconnect()
        api_client.rest_client.pool_manager.clear.assert_called_once_with()
        assert connector._api_client is None
        assert connector._schema_cache is None
        assert connector._schema_cache_at == 0.0

    async def test_disconnect_survives_pool_error(self, connector):
        connector._api_client.rest_client.pool_manager.clear.side_effect = RuntimeError("closed")
        await connector.disconnect()
        assert connector._api_client is None

    async def test_disconnect_without_client(self):
        c = DatadogConnector(_db())
        c._schema_cache = {"kept": True}
        await c.disconnect()
        assert c._schema_cache == {"kept": True}


class TestExecuteQueryRouting:
    async def test_json_logs_envelope(self, connector):
        connector._query_logs = AsyncMock(return_value={"success": True})
        query = json.dumps({"type": "logs", "query": "service:api", "from": "now-2h", "to": "now-1h", "limit": "5"})
        assert await connector.execute_query(query) == {"success": True}
        connector._query_logs.assert_awaited_once_with("service:api", from_time="now-2h", to_time="now-1h", limit=5)

    async def test_json_logs_envelope_defaults(self, connector):
        connector._query_logs = AsyncMock(return_value={"success": True})
        await connector.execute_query('{"type": "logs"}')
        connector._query_logs.assert_awaited_once_with("*", from_time="now-1h", to_time="now", limit=100)

    async def test_json_metrics_envelope_uses_query_key(self, connector):
        connector._query_metrics = AsyncMock(return_value={"success": True})
        await connector.execute_query('{"query": "avg:system.cpu.user{*}"}', {"from": 1})
        connector._query_metrics.assert_awaited_once_with("avg:system.cpu.user{*}", {"from": 1})

    async def test_invalid_json_falls_through_to_metrics(self, connector):
        connector._query_metrics = AsyncMock(return_value={"success": True})
        await connector.execute_query("{not json")
        connector._query_metrics.assert_awaited_once_with("{not json", None)

    async def test_logs_prefix_with_params(self, connector):
        connector._query_logs = AsyncMock(return_value={"success": True})
        await connector.execute_query("  LOGS: status:error ", {"from": "now-4h", "to": "now-2h", "limit": "7"})
        connector._query_logs.assert_awaited_once_with("status:error", "now-4h", "now-2h", 7)

    async def test_logs_prefix_without_params(self, connector):
        connector._query_logs = AsyncMock(return_value={"success": True})
        await connector.execute_query("logs:status:error")
        connector._query_logs.assert_awaited_once_with("status:error", "now-1h", "now", 100)


class TestMetrics:
    async def test_query_metrics_explicit_window(self, connector):
        with patch(METRICS_API) as api_cls:
            api_cls.return_value.query_metrics.return_value.to_dict.return_value = {
                "series": [
                    {"metric": "cpu", "display_name": "CPU", "scope": "host:a", "pointlist": [[1, 2.0]]},
                    {"metric": "mem"},
                ]
            }
            result = await connector.execute_query("avg:cpu{*}", {"from": 100, "to": 200})
        api_cls.return_value.query_metrics.assert_called_once_with(100, 200, "avg:cpu{*}")
        assert result["success"] is True
        assert result["type"] == "metrics"
        assert result["query"] == "avg:cpu{*}"
        assert result["row_count"] == 2
        assert result["rows"][0] == {"metric": "cpu", "display_name": "CPU", "scope": "host:a", "points": [[1, 2.0]]}
        assert result["rows"][1] == {"metric": "mem", "display_name": None, "scope": None, "points": []}

    async def test_query_metrics_defaults_to_last_hour(self, connector):
        with patch(METRICS_API) as api_cls, patch(f"{MODULE}.time.time", return_value=10_000.7):
            api_cls.return_value.query_metrics.return_value.to_dict.return_value = {"series": None}
            result = await connector._query_metrics("avg:cpu{*}")
        api_cls.return_value.query_metrics.assert_called_once_with(6400, 10_000, "avg:cpu{*}")
        assert result["rows"] == []
        assert result["row_count"] == 0

    async def test_query_metrics_error(self, connector):
        with patch(METRICS_API) as api_cls:
            api_cls.return_value.query_metrics.side_effect = RuntimeError("rate limited")
            result = await connector._query_metrics("avg:cpu{*}", {"from": 1, "to": 2})
        assert result == {"success": False, "error": "rate limited", "rows": [], "row_count": 0, "columns": []}


class TestLogs:
    async def test_query_logs_maps_events(self, connector):
        full = SimpleNamespace(
            id="log-1",
            attributes=SimpleNamespace(
                timestamp="2024-01-01T00:00:00Z",
                message="boom",
                service="api",
                status="error",
                host="h1",
                tags=["env:prod"],
                attributes={"ignored": True},
            ),
        )
        nested = SimpleNamespace(
            attributes=SimpleNamespace(
                attributes={"msg": "nested", "service": "worker", "status": "warn", "host": "h2"}
            )
        )
        bare = SimpleNamespace(id="log-3", attributes=SimpleNamespace(attributes="not-a-dict"))
        with patch(LOGS_API) as api_cls:
            api_cls.return_value.list_logs.return_value = SimpleNamespace(data=[full, nested, bare])
            result = await connector._query_logs("service:api", from_time=0, to_time=60.0, limit=5000)

        api_cls.assert_called_once_with(connector._api_client)
        body = api_cls.return_value.list_logs.call_args.kwargs["body"]
        assert body.filter.query == "service:api"
        assert body.filter._from == "1970-01-01T00:00:00Z"
        assert body.filter.to == "1970-01-01T00:01:00Z"
        assert body.page.limit == 1000

        assert result["success"] is True
        assert result["type"] == "logs"
        assert result["row_count"] == 3
        assert result["rows"][0] == {
            "id": "log-1",
            "timestamp": "2024-01-01T00:00:00Z",
            "message": "boom",
            "service": "api",
            "status": "error",
            "host": "h1",
            "tags": ["env:prod"],
        }
        assert result["rows"][1] == {
            "id": None,
            "timestamp": None,
            "message": "nested",
            "service": "worker",
            "status": "warn",
            "host": "h2",
            "tags": [],
        }
        assert result["rows"][2]["id"] == "log-3"
        assert result["rows"][2]["message"] is None

    async def test_query_logs_relative_times_and_no_data(self, connector):
        with patch(LOGS_API) as api_cls:
            api_cls.return_value.list_logs.return_value = SimpleNamespace(data=None)
            result = await connector._query_logs("*")
        body = api_cls.return_value.list_logs.call_args.kwargs["body"]
        assert body.filter._from == "now-1h"
        assert body.filter.to == "now"
        assert body.page.limit == 100
        assert result["rows"] == []
        assert result["columns"] == ["id", "timestamp", "message", "service", "status", "host", "tags"]

    async def test_query_logs_error(self, connector):
        with patch(LOGS_API) as api_cls:
            api_cls.return_value.list_logs.side_effect = RuntimeError("bad query")
            result = await connector._query_logs("((")
        assert result == {"success": False, "error": "bad query", "rows": [], "row_count": 0, "columns": []}


class TestSchema:
    async def test_get_schema_fetches_and_caches(self, connector):
        with patch(METRICS_API) as api_cls, patch(f"{MODULE}.time.time", return_value=5000):
            api_cls.return_value.list_active_metrics.return_value = SimpleNamespace(
                metrics=[f"m{i}" for i in range(250)]
            )
            first = await connector.get_schema()
            second = await connector.get_schema()

        api_cls.return_value.list_active_metrics.assert_called_once_with(1400)
        assert second is first
        assert first["success"] is True
        assert len(first["metrics"]) == 200
        assert [t["name"] for t in first["tables"]] == ["metrics", "logs"]
        assert "m29" in first["tables"][0]["description"]
        assert "m30" not in first["tables"][0]["description"]

    async def test_get_schema_refreshes_after_ttl(self, connector):
        connector._schema_cache = {"stale": True}
        connector._schema_cache_at = 0.0
        with patch(METRICS_API) as api_cls, patch(f"{MODULE}.time.monotonic", return_value=301.0):
            api_cls.return_value.list_active_metrics.return_value = SimpleNamespace(metrics=None)
            result = await connector.get_schema()
        assert result["metrics"] == []
        assert connector._schema_cache is result
        assert connector._schema_cache_at == 301.0

    async def test_get_schema_error_is_not_cached(self, connector):
        with patch(METRICS_API) as api_cls:
            api_cls.return_value.list_active_metrics.side_effect = RuntimeError("down")
            result = await connector.get_schema()
        assert result == {"success": False, "error": "down", "tables": []}
        assert connector._schema_cache is None
