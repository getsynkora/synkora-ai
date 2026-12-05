"""Unit tests for SupabaseConnector (PostgREST over httpx, fully mocked)."""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.database.supabase_connector import SupabaseConnector

MODULE = "src.services.database.supabase_connector"


def _db(host="proj.supabase.co", username="anon-key", password="enc", params=None):
    conn = MagicMock()
    conn.host = host
    conn.username = username
    conn.password_encrypted = password
    conn.connection_params = params
    return conn


def _resp(status=200, json_data=None, text=""):
    resp = MagicMock()
    resp.status_code = status
    resp.json.return_value = json_data
    resp.text = text
    return resp


@pytest.fixture
def connector():
    return SupabaseConnector(_db())


@pytest.fixture
def client(connector):
    mock_client = MagicMock()
    mock_client.get = AsyncMock()
    mock_client.post = AsyncMock()
    mock_client.aclose = AsyncMock()
    connector._client = mock_client
    return mock_client


class TestHelpers:
    def test_base_url_adds_https(self):
        assert SupabaseConnector(_db(host="proj.supabase.co/"))._base_url() == "https://proj.supabase.co"

    def test_base_url_keeps_scheme(self):
        assert SupabaseConnector(_db(host="http://localhost:54321/"))._base_url() == "http://localhost:54321"

    def test_base_url_empty_host(self):
        assert SupabaseConnector(_db(host=None))._base_url() == "https:"

    def test_auth_headers_service_role_default(self):
        with patch(f"{MODULE}.decrypt_value", return_value="service-key") as dec:
            headers = SupabaseConnector(_db())._auth_headers()
        dec.assert_called_once_with("enc")
        assert headers["apikey"] == "service-key"
        assert headers["Authorization"] == "Bearer service-key"
        assert headers["Accept"] == "application/json"

    def test_auth_headers_anon_when_service_role_disabled(self):
        with patch(f"{MODULE}.decrypt_value", return_value="service-key"):
            headers = SupabaseConnector(_db(params={"use_service_role": False}))._auth_headers()
        assert headers["apikey"] == "anon-key"
        assert headers["Authorization"] == "Bearer anon-key"

    def test_auth_headers_anon_when_no_secret(self):
        with patch(f"{MODULE}.decrypt_value") as dec:
            headers = SupabaseConnector(_db(password=None, username=None))._auth_headers()
        dec.assert_not_called()
        assert headers["apikey"] == ""
        assert headers["Authorization"] == "Bearer "

    async def test_ensure_client_creates_once(self):
        connector = SupabaseConnector(_db(), timeout=5.0)
        with (
            patch(f"{MODULE}.decrypt_value", return_value="k"),
            patch(f"{MODULE}.httpx.AsyncClient") as client_cls,
        ):
            first = await connector._ensure_client()
            second = await connector._ensure_client()
        assert first is second is client_cls.return_value
        client_cls.assert_called_once()
        kwargs = client_cls.call_args.kwargs
        assert kwargs["base_url"] == "https://proj.supabase.co"
        assert kwargs["timeout"] == 5.0
        assert kwargs["follow_redirects"] is False


class TestLifecycle:
    async def test_connect_success(self, connector, client):
        client.get.return_value = _resp(200)
        assert await connector.connect() is True
        client.get.assert_awaited_once_with("/rest/v1/")

    async def test_connect_failure_disconnects(self, connector, client):
        client.get.side_effect = RuntimeError("boom")
        assert await connector.connect() is False
        client.aclose.assert_awaited_once()
        assert connector._client is None

    async def test_disconnect_noop_without_client(self, connector):
        await connector.disconnect()
        assert connector._client is None

    def _patched_async_client(self, get_mock):
        inner = MagicMock()
        inner.get = get_mock
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=inner)
        ctx.__aexit__ = AsyncMock(return_value=False)
        return patch(f"{MODULE}.httpx.AsyncClient", return_value=ctx)

    async def test_test_connection_success(self, connector):
        with (
            patch(f"{MODULE}.decrypt_value", return_value="k"),
            self._patched_async_client(AsyncMock(return_value=_resp(200))),
        ):
            result = await connector.test_connection()
        assert result["success"] is True
        assert result["details"] == {
            "url": "https://proj.supabase.co",
            "database_type": "supabase",
            "auth_method": "api_key",
        }

    async def test_test_connection_http_error(self, connector):
        with (
            patch(f"{MODULE}.decrypt_value", return_value="k"),
            self._patched_async_client(AsyncMock(return_value=_resp(401, text="bad key"))),
        ):
            result = await connector.test_connection()
        assert result == {"success": False, "message": "Connection failed: HTTP 401 — bad key"}

    async def test_test_connection_exception(self, connector):
        with (
            patch(f"{MODULE}.decrypt_value", return_value="k"),
            self._patched_async_client(AsyncMock(side_effect=RuntimeError("dns"))),
        ):
            result = await connector.test_connection()
        assert result == {"success": False, "message": "Connection failed: dns"}


class TestExecuteQuery:
    async def test_untranslatable_sql_returns_guidance(self, connector, client):
        result = await connector.execute_query("SELECT EXTRACT(day FROM ts) FROM logs")
        assert result["success"] is False
        assert "cannot execute this query" in result["error"]
        assert result["rows"] == []
        client.get.assert_not_awaited()

    async def test_missing_table_and_rpc(self, connector, client):
        result = await connector.execute_query(json.dumps({"select": "*"}))
        assert result["success"] is False
        assert result["error"] == "Query must have a 'table' or 'rpc' key."

    async def test_json_table_query(self, connector, client):
        client.get.return_value = _resp(200, [{"id": 1, "name": "a"}, {"id": 2, "name": "b"}])
        result = await connector.execute_query(
            json.dumps(
                {
                    "table": "users",
                    "select": "id,name",
                    "eq": {"status": "active"},
                    "gt": {"age": 18},
                    "limit": 5000,
                    "offset": 10,
                    "order": "id.desc",
                }
            )
        )
        assert result == {
            "success": True,
            "rows": [{"id": 1, "name": "a"}, {"id": 2, "name": "b"}],
            "row_count": 2,
            "columns": ["id", "name"],
        }
        client.get.assert_awaited_once_with(
            "/rest/v1/users",
            params={
                "select": "id,name",
                "limit": "1000",
                "offset": "10",
                "order": "id.desc",
                "status": "eq.active",
                "age": "gt.18",
            },
        )

    async def test_sql_is_translated_and_run(self, connector, client):
        client.get.return_value = _resp(206, [])
        result = await connector.execute_query("SELECT id FROM users LIMIT 3;")
        assert result == {"success": True, "rows": [], "row_count": 0, "columns": []}
        client.get.assert_awaited_once_with("/rest/v1/users", params={"select": "id", "limit": "3"})

    async def test_table_query_http_error(self, connector, client):
        client.get.return_value = _resp(404, text="relation not found")
        result = await connector.execute_query('{"table": "missing"}')
        assert result["success"] is False
        assert result["error"] == "HTTP 404: relation not found"

    async def test_table_query_single_object_wrapped(self, connector, client):
        client.get.return_value = _resp(200, {"id": 7})
        result = await connector.execute_query('{"table": "t"}')
        assert result["rows"] == [{"id": 7}]
        assert result["columns"] == ["id"]

    async def test_table_query_falsy_non_list(self, connector, client):
        client.get.return_value = _resp(200, None)
        result = await connector.execute_query('{"table": "t"}')
        assert result["rows"] == []
        assert result["row_count"] == 0

    async def test_rpc_list_result(self, connector, client):
        client.post.return_value = _resp(200, [{"total": 3}])
        result = await connector.execute_query('{"rpc": "totals", "params": {"x": 1}}')
        assert result == {"success": True, "rows": [{"total": 3}], "row_count": 1, "columns": ["total"]}
        client.post.assert_awaited_once_with("/rest/v1/rpc/totals", json={"x": 1})

    async def test_rpc_scalar_result(self, connector, client):
        client.post.return_value = _resp(201, 42)
        result = await connector.execute_query('{"rpc": "answer"}')
        assert result["rows"] == [{"result": 42}]
        assert result["columns"] == ["result"]
        client.post.assert_awaited_once_with("/rest/v1/rpc/answer", json={})

    async def test_rpc_empty_list(self, connector, client):
        client.post.return_value = _resp(200, [])
        result = await connector.execute_query('{"rpc": "nothing"}')
        assert result == {"success": True, "rows": [], "row_count": 0, "columns": []}

    async def test_rpc_http_error(self, connector, client):
        client.post.return_value = _resp(500, text="fn failed")
        result = await connector.execute_query('{"rpc": "broken"}')
        assert result["success"] is False
        assert result["error"] == "HTTP 500: fn failed"

    async def test_exception_is_reported(self, connector, client):
        client.get.side_effect = RuntimeError("network down")
        result = await connector.execute_query('{"table": "t"}')
        assert result == {"success": False, "error": "network down", "rows": [], "row_count": 0, "columns": []}


class TestSqlTranslation:
    def test_rejects_non_select(self, connector):
        assert connector._try_translate_sql("DELETE FROM users") is None

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT id::text FROM users",
            "SELECT CASE WHEN a THEN 1 END FROM users",
            "SELECT COALESCE(a, 1) FROM users",
            "SELECT DATE_TRUNC('day', ts) FROM logs",
        ],
    )
    def test_rejects_complex_expressions(self, connector, sql):
        assert connector._try_translate_sql(sql) is None

    def test_rejects_subquery(self, connector):
        assert connector._try_translate_sql("SELECT id FROM users WHERE id IN (SELECT id FROM admins)") is None

    def test_rejects_missing_from(self, connector):
        assert connector._try_translate_sql("SELECT 1") is None

    def test_rejects_when_select_list_empty(self, connector):
        assert connector._try_translate_sql("SELECT FROM users") is None

    def test_select_star(self, connector):
        assert connector._try_translate_sql("select * from users") == {"table": "users", "select": "*"}

    def test_full_statement(self, connector):
        q = connector._try_translate_sql(
            "SELECT status, COUNT(*) AS errors, MAX(completed_at) AS last_error FROM runs "
            "WHERE status = 'failed' AND retries >= 3 "
            "GROUP BY status ORDER BY errors DESC, last_error, status ASC LIMIT 25 OFFSET 50"
        )
        assert q == {
            "table": "runs",
            "select": "status,count(),completed_at.max()",
            "eq": {"status": "failed"},
            "gte": {"retries": "3"},
            "order": "count().desc,completed_at.max().asc,status.asc",
            "limit": 25,
            "offset": 50,
        }

    def test_now_interval_resolved(self, connector):
        before = datetime.now(UTC) - timedelta(hours=2)
        q = connector._try_translate_sql("SELECT id FROM logs WHERE created_at > NOW() - INTERVAL '2 hours'")
        after = datetime.now(UTC) - timedelta(hours=2)
        ts = datetime.fromisoformat(q["gt"]["created_at"])
        assert before <= ts <= after

    def test_now_interval_zero_left_untouched(self, connector):
        sql = "x > NOW() - INTERVAL '0 days'"
        assert connector._resolve_now_interval(sql) == sql

    def test_split_csv_respects_parentheses(self, connector):
        assert connector._split_csv("a, COUNT(b, c), d") == ["a", "COUNT(b, c)", "d"]
        assert connector._split_csv("") == []

    def test_convert_select_variants(self, connector):
        select, aliases = connector._convert_select(
            "name AS n, COUNT(*), COUNT(id) AS ids, COUNT(id), SUM(amount) AS total, AVG(score), a + b"
        )
        assert select == "name,count(),count(),count(),amount.sum(),score.avg(),a + b"
        assert aliases == {"ids": "count()", "total": "amount.sum()"}

    def test_convert_select_star(self, connector):
        assert connector._convert_select(" * ") == ("*", {})

    def test_apply_where_all_operators(self, connector):
        q: dict = {}
        connector._apply_where(
            q,
            "deleted_at IS NULL AND email IS NOT NULL AND name LIKE 'a%' AND title ILIKE '%b%' "
            "AND status != 'x' AND kind <> y "
            "AND age >= 18 AND age <= 65 AND score > 1 AND score < 9 AND city = 'New York' AND n = 5 "
            "AND  AND ???",
        )
        assert q == {
            "is": {"deleted_at": "null"},
            "neq": {"email": "null", "status": "x", "kind": "y"},
            "like": {"name": "a%"},
            "ilike": {"title": "%b%"},
            "gte": {"age": "18"},
            "lte": {"age": "65"},
            "gt": {"score": "1"},
            "lt": {"score": "9"},
            "eq": {"city": "New York", "n": "5"},
        }

    def test_convert_order_passthrough_for_expressions(self, connector):
        assert connector._convert_order("lower(name) DESC, id") == "lower(name) DESC,id.asc"


class TestSchema:
    SPEC = {
        "definitions": {
            "users": {
                "required": ["id"],
                "properties": {
                    "id": {"type": "integer", "description": "pk"},
                    "email": {"type": ["null", "string"]},
                    "meta": {"format": "jsonb"},
                    "odd": {"type": ["null"]},
                    "none": {},
                },
            },
            "accounts": {},
        }
    }

    def test_parse_openapi(self, connector):
        tables = connector._parse_openapi(self.SPEC)
        assert [t["name"] for t in tables] == ["accounts", "users"]
        assert tables[0] == {"name": "accounts", "columns": [], "column_count": 0}
        users = tables[1]
        assert users["column_count"] == 5
        assert users["columns"][0] == {"name": "id", "type": "integer", "nullable": False, "description": "pk"}
        assert [c["type"] for c in users["columns"]] == ["integer", "string", "jsonb", "unknown", "unknown"]
        assert users["columns"][1]["nullable"] is True

    def test_parse_openapi_without_definitions(self, connector):
        assert connector._parse_openapi({}) == []

    async def test_get_schema_success(self, connector, client):
        client.get.return_value = _resp(200, self.SPEC)
        result = await connector.get_schema()
        assert result["success"] is True
        assert [t["name"] for t in result["tables"]] == ["accounts", "users"]

    async def test_get_schema_http_error(self, connector, client):
        client.get.return_value = _resp(403, text="forbidden")
        assert await connector.get_schema() == {"success": False, "error": "HTTP 403: forbidden", "tables": []}

    async def test_get_schema_exception(self, connector, client):
        client.get.side_effect = RuntimeError("timeout")
        assert await connector.get_schema() == {"success": False, "error": "timeout", "tables": []}

    async def test_get_tables(self, connector, client):
        client.get.return_value = _resp(200, self.SPEC)
        assert await connector.get_tables() == ["accounts", "users"]

    async def test_get_table_info_found(self, connector, client):
        client.get.return_value = _resp(200, self.SPEC)
        info = await connector.get_table_info("users")
        assert info["name"] == "users"
        assert info["column_count"] == 5

    async def test_get_table_info_missing(self, connector, client):
        client.get.return_value = _resp(200, self.SPEC)
        assert await connector.get_table_info("nope") == {"name": "nope", "columns": [], "error": "Table not found"}
