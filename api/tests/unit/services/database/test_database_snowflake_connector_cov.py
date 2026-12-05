"""Unit tests for SnowflakeConnector (snowflake.connector mocked)."""

import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.database.snowflake_connector import SnowflakeConnector

MODULE = "src.services.database.snowflake_connector"


def _db(params=None, host="acct-host"):
    conn = MagicMock()
    conn.host = host
    conn.username = "user"
    conn.password_encrypted = "enc"
    conn.database_name = "DB"
    conn.connection_params = params
    return conn


def _failed(error):
    return {"success": False, "rows": [], "row_count": 0, "columns": [], "error": error}


@pytest.fixture
def connector():
    c = SnowflakeConnector(_db())
    c._conn = MagicMock(name="sf_conn")
    c._conn.is_still_running.return_value = False
    return c


def _cursor(connector, rows=(), description=None, sfqid="q-1"):
    cursor = connector._conn.cursor.return_value
    cursor.sfqid = sfqid
    cursor.fetchall.return_value = list(rows)
    cursor.description = description
    return cursor


class TestHelpers:
    def test_account_prefers_connection_params(self):
        assert SnowflakeConnector(_db({"account": "explicit"}))._get_account() == "explicit"

    def test_account_falls_back_to_host_then_empty(self):
        assert SnowflakeConnector(_db())._get_account() == "acct-host"
        assert SnowflakeConnector(_db(host=None))._get_account() == ""

    def test_schema_warehouse_role(self):
        c = SnowflakeConnector(_db({"schema_name": "ANALYTICS", "warehouse": "WH", "role": "R"}))
        assert (c._get_schema(), c._get_warehouse(), c._get_role()) == ("ANALYTICS", "WH", "R")

    def test_defaults(self):
        c = SnowflakeConnector(_db())
        assert (c._get_schema(), c._get_warehouse(), c._get_role()) == ("PUBLIC", None, None)

    async def test_run_sync(self):
        fn = MagicMock(return_value=7)
        assert await SnowflakeConnector(_db())._run_sync(fn, 1, k=2) == 7
        fn.assert_called_once_with(1, k=2)


class TestConnect:
    async def test_missing_driver(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "snowflake.connector", None)
        c = SnowflakeConnector(_db())
        assert await c.connect() is False
        assert c._conn is None

    async def test_success_with_warehouse_and_role(self):
        c = SnowflakeConnector(_db({"warehouse": "WH", "role": "ANALYST", "schema_name": "S"}))
        with (
            patch(f"{MODULE}.decrypt_value", return_value="pw"),
            patch("snowflake.connector.connect") as sf_connect,
        ):
            assert await c.connect() is True
        assert c._conn is sf_connect.return_value
        sf_connect.assert_called_once_with(
            session_parameters={"MULTI_STATEMENT_COUNT": 1},
            account="acct-host",
            user="user",
            password="pw",
            database="DB",
            schema="S",
            warehouse="WH",
            role="ANALYST",
        )

    async def test_success_without_optional_settings(self):
        c = SnowflakeConnector(_db())
        with (
            patch(f"{MODULE}.decrypt_value", return_value="pw"),
            patch("snowflake.connector.connect") as sf_connect,
        ):
            assert await c.connect() is True
        kwargs = sf_connect.call_args.kwargs
        assert "warehouse" not in kwargs
        assert "role" not in kwargs
        assert kwargs["schema"] == "PUBLIC"

    async def test_invalid_account_rejected(self):
        c = SnowflakeConnector(_db({"account": "evil.example/path"}))
        with (
            patch(f"{MODULE}.decrypt_value", return_value="pw"),
            patch("snowflake.connector.connect") as sf_connect,
        ):
            assert await c.connect() is False
        sf_connect.assert_not_called()

    async def test_driver_error(self):
        c = SnowflakeConnector(_db())
        with (
            patch(f"{MODULE}.decrypt_value", return_value="pw"),
            patch("snowflake.connector.connect", side_effect=RuntimeError("auth")),
        ):
            assert await c.connect() is False
        assert c._conn is None


class TestDisconnect:
    async def test_closes_connection(self, connector):
        conn = connector._conn
        await connector.disconnect()
        conn.close.assert_called_once_with()
        assert connector._conn is None

    async def test_close_error_is_swallowed(self, connector):
        conn = connector._conn
        conn.close.side_effect = RuntimeError("already closed")
        await connector.disconnect()
        conn.close.assert_called_once_with()
        assert connector._conn is None

    async def test_noop_when_not_connected(self):
        c = SnowflakeConnector(_db())
        await c.disconnect()
        assert c._conn is None


class TestExecuteQuery:
    async def test_not_connected(self):
        result = await SnowflakeConnector(_db()).execute_query("SELECT 1")
        assert result == _failed("Not connected. Call connect() first.")

    async def test_success_without_params(self, connector):
        cursor = _cursor(connector, rows=[(1, "a"), (2, "b")], description=[("ID",), ("NAME",)])
        result = await connector.execute_query("SELECT ID, NAME FROM T")
        assert result == {
            "success": True,
            "rows": [{"ID": 1, "NAME": "a"}, {"ID": 2, "NAME": "b"}],
            "row_count": 2,
            "columns": ["ID", "NAME"],
        }
        cursor.execute_async.assert_called_once_with("SELECT ID, NAME FROM T")
        connector._conn.get_query_status_throw_if_error.assert_called_once_with("q-1")
        cursor.get_results_from_sfqid.assert_called_once_with("q-1")
        cursor.close.assert_called_once_with()

    async def test_success_with_params_and_no_description(self, connector):
        cursor = _cursor(connector)
        result = await connector.execute_query("SELECT %s", ("x",))
        assert result == {"success": True, "rows": [], "row_count": 0, "columns": []}
        cursor.execute_async.assert_called_once_with("SELECT %s", ("x",))

    async def test_waits_while_running(self, connector):
        _cursor(connector, rows=[(1,)], description=[("N",)])
        connector._conn.is_still_running.side_effect = [True, True, False]
        with patch(f"{MODULE}.asyncio.sleep", new=AsyncMock()) as sleep:
            result = await connector.execute_query("SELECT N")
        assert result["rows"] == [{"N": 1}]
        assert sleep.await_count == 2
        sleep.assert_awaited_with(1)

    async def test_times_out(self, connector):
        cursor = _cursor(connector)
        connector._conn.is_still_running.return_value = True
        with patch(f"{MODULE}.asyncio.sleep", new=AsyncMock()) as sleep:
            result = await connector.execute_query("SELECT slow")
        assert result == _failed("Query timed out after 300s")
        assert sleep.await_count == 300
        cursor.get_results_from_sfqid.assert_not_called()

    async def test_submission_error(self, connector):
        connector._conn.cursor.return_value.execute_async.side_effect = RuntimeError("syntax error")
        assert await connector.execute_query("SELEC") == _failed("syntax error")

    async def test_status_error(self, connector):
        _cursor(connector)
        connector._conn.get_query_status_throw_if_error.side_effect = RuntimeError("query failed")
        assert await connector.execute_query("SELECT 1") == _failed("query failed")

    async def test_fetch_error(self, connector):
        cursor = _cursor(connector)
        cursor.fetchall.side_effect = RuntimeError("result expired")
        assert await connector.execute_query("SELECT 1") == _failed("result expired")


class TestTestConnection:
    async def test_connect_fails(self):
        c = SnowflakeConnector(_db())
        c.connect = AsyncMock(return_value=False)
        assert await c.test_connection() == {
            "success": False,
            "message": "Failed to establish Snowflake connection",
            "details": {},
        }

    async def test_success(self):
        c = SnowflakeConnector(_db())
        c.connect = AsyncMock(return_value=True)
        c.disconnect = AsyncMock()
        c.execute_query = AsyncMock(
            side_effect=[
                {"success": True, "rows": [{"VERSION": "8.1"}]},
                {"success": True, "rows": [{"DATABASE_NAME": "PROD"}]},
                {"success": True, "rows": [{"WAREHOUSE": "WH"}]},
            ]
        )
        assert await c.test_connection() == {
            "success": True,
            "message": "Connection successful",
            "details": {"version": "8.1", "database": "PROD", "warehouse": "WH", "account": "acct-host"},
        }
        c.disconnect.assert_awaited_once()

    async def test_falls_back_when_queries_fail(self):
        c = SnowflakeConnector(_db())
        c.connect = AsyncMock(return_value=True)
        c.disconnect = AsyncMock()
        c.execute_query = AsyncMock(return_value={"success": False, "rows": []})
        result = await c.test_connection()
        assert result["success"] is True
        assert result["details"] == {"version": "unknown", "database": "DB", "warehouse": None, "account": "acct-host"}

    async def test_exception(self):
        c = SnowflakeConnector(_db())
        c.connect = AsyncMock(return_value=True)
        c.disconnect = AsyncMock()
        c.execute_query = AsyncMock(side_effect=RuntimeError("lost"))
        assert await c.test_connection() == {"success": False, "message": "Connection test failed: lost", "details": {}}
        c.disconnect.assert_awaited_once()


class TestSchema:
    async def test_get_tables(self):
        c = SnowflakeConnector(_db({"schema_name": "S"}))
        c.execute_query = AsyncMock(
            return_value={"success": True, "rows": [{"TABLE_NAME": "A"}, {"TABLE_NAME": ""}, {"TABLE_NAME": "B"}]}
        )
        assert await c.get_tables() == ["A", "B"]
        assert c.execute_query.await_args.args[1] == ("S",)

    async def test_get_tables_error(self):
        c = SnowflakeConnector(_db())
        c.execute_query = AsyncMock(return_value={"success": False, "error": "x"})
        assert await c.get_tables() == []

    async def test_get_schema(self):
        c = SnowflakeConnector(_db())
        c.get_tables = AsyncMock(return_value=["A", "B"])
        c.execute_query = AsyncMock(
            side_effect=[{"success": True, "rows": [{"COLUMN_NAME": "ID"}]}, {"success": False, "rows": [{"x": 1}]}]
        )
        assert await c.get_schema() == {
            "success": True,
            "tables": [{"name": "A", "columns": [{"COLUMN_NAME": "ID"}]}, {"name": "B", "columns": []}],
        }
        assert c.execute_query.await_args_list[0].args[1] == ("PUBLIC", "A")

    async def test_get_schema_error(self):
        c = SnowflakeConnector(_db())
        c.get_tables = AsyncMock(side_effect=RuntimeError("bad"))
        assert await c.get_schema() == {"success": False, "tables": [], "error": "bad"}

    async def test_get_table_info_success(self):
        c = SnowflakeConnector(_db())
        c.execute_query = AsyncMock(return_value={"success": True, "rows": [{"COLUMN_NAME": "ID"}]})
        assert await c.get_table_info("T") == {"success": True, "table_name": "T", "columns": [{"COLUMN_NAME": "ID"}]}
        assert c.execute_query.await_args.args[1] == ("PUBLIC", "T")

    async def test_get_table_info_failure_includes_error(self):
        c = SnowflakeConnector(_db())
        c.execute_query = AsyncMock(return_value=_failed("no access"))
        assert await c.get_table_info("T") == {
            "success": False,
            "table_name": "T",
            "columns": [],
            "error": "no access",
        }
