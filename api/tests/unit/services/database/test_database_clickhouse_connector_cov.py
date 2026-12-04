"""Unit tests for ClickHouseConnector (clickhouse-connect client mocked)."""

import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.database.clickhouse_connector import ClickHouseConnector

MODULE = "src.services.database.clickhouse_connector"


def _db(**overrides):
    conn = MagicMock()
    conn.host = "ch.internal"
    conn.port = 9000
    conn.database_name = "analytics"
    conn.username = "reader"
    conn.password_encrypted = "enc"
    conn.connection_params = None
    for key, value in overrides.items():
        setattr(conn, key, value)
    return conn


def _failed(error):
    return {"success": False, "rows": [], "row_count": 0, "columns": [], "error": error}


def _result(columns, rows):
    return SimpleNamespace(column_names=tuple(columns), result_rows=rows, row_count=len(rows))


@pytest.fixture
def connector():
    c = ClickHouseConnector(_db())
    c._client = MagicMock(name="ch_client")
    c._client.query = AsyncMock()
    c._client.close = AsyncMock()
    return c


class TestValidateIdentifier:
    @pytest.mark.parametrize("name", ["events", "_tmp", "Events_2024"])
    def test_accepts_plain_names(self, name):
        assert ClickHouseConnector(_db())._validate_identifier(name) is True

    @pytest.mark.parametrize("name", ["", "db.table", "bad-name", "1abc", "a b", "x`; DROP TABLE y"])
    def test_rejects_unsafe_names(self, name):
        assert ClickHouseConnector(_db())._validate_identifier(name) is False

    @pytest.mark.parametrize("name", ["select", "DROP", "Union"])
    def test_rejects_keywords(self, name):
        assert ClickHouseConnector(_db())._validate_identifier(name) is False


class TestConnect:
    async def test_missing_driver(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "clickhouse_connect", None)
        c = ClickHouseConnector(_db())
        assert await c.connect() is False
        assert c._client is None

    async def test_success(self):
        c = ClickHouseConnector(_db(connection_params={"secure": True, "verify": False}), timeout=12.9)
        client = MagicMock()
        with (
            patch(f"{MODULE}.decrypt_value", return_value="pw") as dec,
            patch("clickhouse_connect.get_async_client", new=AsyncMock(return_value=client)) as get_client,
        ):
            assert await c.connect() is True
        dec.assert_called_once_with("enc")
        assert c._client is client
        get_client.assert_awaited_once_with(
            host="ch.internal",
            port=9000,
            database="analytics",
            username="reader",
            password="pw",
            secure=True,
            verify=False,
            connect_timeout=12,
            query_limit=0,
        )

    @pytest.mark.parametrize(("params", "expected_port"), [(None, 8123), ({"secure": True}, 8443)])
    async def test_defaults(self, params, expected_port):
        c = ClickHouseConnector(
            _db(
                host=None,
                port=None,
                database_name=None,
                username=None,
                password_encrypted=None,
                connection_params=params,
            )
        )
        with (
            patch(f"{MODULE}.decrypt_value") as dec,
            patch("clickhouse_connect.get_async_client", new=AsyncMock()) as get_client,
        ):
            assert await c.connect() is True
        dec.assert_not_called()
        kwargs = get_client.await_args.kwargs
        assert kwargs["host"] == "localhost"
        assert kwargs["port"] == expected_port
        assert kwargs["database"] == "default"
        assert kwargs["username"] == "default"
        assert kwargs["password"] == ""
        assert kwargs["verify"] is True

    async def test_failure(self):
        c = ClickHouseConnector(_db())
        with (
            patch(f"{MODULE}.decrypt_value", return_value="pw"),
            patch("clickhouse_connect.get_async_client", new=AsyncMock(side_effect=RuntimeError("refused"))),
        ):
            assert await c.connect() is False
        assert c._client is None


class TestDisconnect:
    async def test_closes_client(self, connector):
        client = connector._client
        await connector.disconnect()
        client.close.assert_awaited_once()
        assert connector._client is None

    async def test_close_error_still_clears_client(self, connector):
        connector._client.close.side_effect = RuntimeError("io")
        await connector.disconnect()
        assert connector._client is None

    async def test_noop_when_not_connected(self):
        c = ClickHouseConnector(_db())
        await c.disconnect()
        assert c._client is None


class TestQuerySettings:
    def test_none_when_not_read_only(self, connector):
        assert connector._query_settings() is None

    def test_readonly_enforced_when_server_allows_writes(self, connector):
        connector.read_only = True
        connector._client.client.server_settings = {"readonly": SimpleNamespace(value="0")}
        assert connector._query_settings() == {"readonly": 2}

    def test_readonly_enforced_when_setting_unknown(self, connector):
        connector.read_only = True
        connector._client.client.server_settings = {}
        assert connector._query_settings() == {"readonly": 2}

    def test_skipped_when_profile_already_readonly(self, connector):
        connector.read_only = True
        connector._client.client.server_settings = {"readonly": SimpleNamespace(value=1)}
        assert connector._query_settings() is None

    def test_readonly_enforced_when_lookup_fails(self):
        c = ClickHouseConnector(_db(), read_only=True)
        assert c._client is None
        assert c._query_settings() == {"readonly": 2}


class TestExecuteQuery:
    async def test_not_connected(self):
        assert await ClickHouseConnector(_db()).execute_query("SELECT 1") == _failed(
            "Not connected. Call connect() first."
        )

    async def test_success(self, connector):
        connector._client.query.return_value = _result(["id", "name"], [(1, "a"), (2, "b")])
        result = await connector.execute_query("SELECT id, name FROM t", [5])
        assert result == {
            "success": True,
            "rows": [{"id": 1, "name": "a"}, {"id": 2, "name": "b"}],
            "row_count": 2,
            "columns": ["id", "name"],
        }
        connector._client.query.assert_awaited_once_with("SELECT id, name FROM t", parameters=[5], settings=None)

    async def test_error(self, connector):
        connector._client.query.side_effect = RuntimeError("Code: 62. Syntax error")
        assert await connector.execute_query("SELEC") == _failed("Code: 62. Syntax error")


class TestTestConnection:
    def _connector(self):
        c = ClickHouseConnector(_db())
        c.connect = AsyncMock(return_value=True)
        c.disconnect = AsyncMock()
        return c

    async def test_connect_fails(self):
        c = self._connector()
        c.connect.return_value = False
        assert await c.test_connection() == {
            "success": False,
            "message": "Failed to establish connection",
            "details": {},
        }
        c.disconnect.assert_not_awaited()

    async def test_success(self):
        c = self._connector()
        c.execute_query = AsyncMock(
            side_effect=[
                {"success": True, "rows": [{"version": "24.3"}]},
                {"success": True, "rows": [{"database": "analytics"}]},
            ]
        )
        assert await c.test_connection() == {
            "success": True,
            "message": "Connection successful",
            "details": {"version": "24.3", "database": "analytics", "host": "ch.internal", "port": 9000},
        }
        c.disconnect.assert_awaited_once()

    async def test_success_with_empty_rows(self):
        c = self._connector()
        c.execute_query = AsyncMock(return_value={"success": True, "rows": []})
        result = await c.test_connection()
        assert result["details"]["version"] == "unknown"
        assert result["details"]["database"] == "unknown"

    async def test_server_info_unavailable(self):
        c = self._connector()
        c.execute_query = AsyncMock(side_effect=[{"success": True, "rows": []}, {"success": False, "rows": []}])
        assert await c.test_connection() == {
            "success": False,
            "message": "Connected but could not retrieve server info",
            "details": {},
        }
        c.disconnect.assert_awaited_once()

    async def test_exception(self):
        c = self._connector()
        c.execute_query = AsyncMock(side_effect=RuntimeError("reset"))
        assert await c.test_connection() == {
            "success": False,
            "message": "Connection test failed: reset",
            "details": {},
        }
        c.disconnect.assert_awaited_once()


class TestSchema:
    async def test_get_tables(self):
        c = ClickHouseConnector(_db())
        c.execute_query = AsyncMock(return_value={"success": True, "rows": [{"name": "events"}, {}, {"name": "users"}]})
        assert await c.get_tables() == ["events", "users"]
        c.execute_query.assert_awaited_once_with("SHOW TABLES FROM `analytics`")

    async def test_get_tables_default_database_and_error(self):
        c = ClickHouseConnector(_db(database_name=None))
        c.execute_query = AsyncMock(return_value=_failed("x"))
        assert await c.get_tables() == []
        c.execute_query.assert_awaited_once_with("SHOW TABLES FROM `default`")

    async def test_get_schema_skips_unsafe_and_handles_describe_failure(self):
        c = ClickHouseConnector(_db())
        c.get_tables = AsyncMock(return_value=["events", "bad-name", "users"])
        c.execute_query = AsyncMock(
            side_effect=[{"success": True, "rows": [{"name": "id", "type": "UInt64"}, {}]}, _failed("gone")]
        )
        assert await c.get_schema() == {
            "success": True,
            "tables": [
                {"name": "events", "columns": [{"name": "id", "type": "UInt64"}, {"name": "", "type": ""}]},
                {"name": "users", "columns": []},
            ],
        }
        assert [call.args[0] for call in c.execute_query.await_args_list] == [
            "DESCRIBE TABLE `events`",
            "DESCRIBE TABLE `users`",
        ]

    async def test_get_schema_error(self):
        c = ClickHouseConnector(_db())
        c.get_tables = AsyncMock(side_effect=RuntimeError("boom"))
        assert await c.get_schema() == {"success": False, "tables": [], "error": "boom"}

    async def test_get_table_info_rejects_unsafe_name(self):
        c = ClickHouseConnector(_db())
        c.execute_query = AsyncMock()
        assert await c.get_table_info("t; DROP") == {
            "success": False,
            "table_name": "t; DROP",
            "columns": [],
            "error": "Invalid or unsafe table name: 't; DROP'",
        }
        c.execute_query.assert_not_awaited()

    async def test_get_table_info_query_failure(self):
        c = ClickHouseConnector(_db())
        c.execute_query = AsyncMock(return_value={"success": False})
        assert await c.get_table_info("events") == {
            "success": False,
            "table_name": "events",
            "columns": [],
            "error": "Unknown error",
        }

    async def test_get_table_info_success(self):
        c = ClickHouseConnector(_db())
        c.execute_query = AsyncMock(return_value={"success": True, "rows": [{"name": "id", "type": "UInt64"}]})
        assert await c.get_table_info("events") == {
            "success": True,
            "table_name": "events",
            "columns": [{"name": "id", "type": "UInt64"}],
        }
