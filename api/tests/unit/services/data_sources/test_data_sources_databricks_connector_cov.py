"""Unit tests for the Databricks data source connector (databricks.sql.connect mocked)."""

import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.data_sources.databricks_connector import (
    DatabricksConnector,
    _sanitize_identifier,
    _validate_identifier,
)


def _connector(config=None):
    ds = MagicMock()
    ds.config = {"host": "dbx.example.com", "token": "tok", "http_path": "/sql/1"} if config is None else config
    return DatabricksConnector(ds, AsyncMock())


def _connection(description=None, rows=None):
    cursor = MagicMock()
    cursor.description = description
    cursor.fetchall.return_value = rows or []
    connection = MagicMock()
    connection.cursor.return_value = cursor
    return connection, cursor


@pytest.fixture
def sql_connect():
    with patch("databricks.sql.connect") as connect:
        yield connect


class TestIdentifiers:
    @pytest.mark.parametrize("name", ["main", "_tmp", "Table_1"])
    def test_valid(self, name):
        assert _validate_identifier(name) is True
        assert _sanitize_identifier(name) == f"`{name}`"

    @pytest.mark.parametrize("name", ["1abc", "a-b", "x; DROP TABLE y", "a.b", ""])
    def test_invalid(self, name):
        assert _validate_identifier(name) is False
        with pytest.raises(ValueError, match="Invalid identifier"):
            _sanitize_identifier(name)


class TestInit:
    def test_defaults(self):
        connector = _connector()
        assert (connector.host, connector.token, connector.http_path) == ("dbx.example.com", "tok", "/sql/1")
        assert (connector.catalog, connector.schema) == ("main", "default")

    def test_none_config(self):
        ds = MagicMock()
        ds.config = None
        connector = DatabricksConnector(ds, AsyncMock())
        assert connector.host is None
        assert connector.config == {}


class TestTestConnection:
    async def test_missing_settings(self, sql_connect):
        result = await _connector({"host": "h"}).test_connection()
        assert result == {"success": False, "message": "Host, token, and HTTP path are required", "details": {}}
        sql_connect.assert_not_called()

    async def test_package_not_installed(self):
        with patch.dict(sys.modules, {"databricks": None}):
            result = await _connector().test_connection()
        assert result["success"] is False
        assert "databricks-sql-connector package not installed" in result["message"]

    async def test_success(self, sql_connect):
        connection, cursor = _connection()
        sql_connect.return_value = connection

        result = await _connector().test_connection()

        assert result == {
            "success": True,
            "message": "Connection successful",
            "details": {"host": "dbx.example.com", "catalog": "main", "schema": "default"},
        }
        sql_connect.assert_called_once_with(server_hostname="dbx.example.com", http_path="/sql/1", access_token="tok")
        cursor.execute.assert_called_once_with("SELECT 1")
        cursor.close.assert_called_once()
        connection.close.assert_called_once()

    async def test_failure(self, sql_connect):
        sql_connect.side_effect = RuntimeError("bad token")
        assert await _connector().test_connection() == {
            "success": False,
            "message": "Connection failed: bad token",
            "details": {"error": "bad token"},
        }

    async def test_connect_reflects_test_connection(self, sql_connect):
        sql_connect.return_value = _connection()[0]
        assert await _connector().connect() is True
        sql_connect.side_effect = RuntimeError("down")
        assert await _connector().connect() is False


class TestExecuteQuery:
    async def test_rows_are_mapped_and_limit_appended(self, sql_connect):
        connection, cursor = _connection(description=[("id",), ("name",)], rows=[(1, "a"), (2, "b")])
        sql_connect.return_value = connection

        result = await _connector(
            {"host": "h", "token": "t", "http_path": "p", "catalog": "c", "schema": "s"}
        ).execute_query("SELECT * FROM t", limit=5)

        assert result == {
            "success": True,
            "data": [{"id": 1, "name": "a"}, {"id": 2, "name": "b"}],
            "columns": ["id", "name"],
            "row_count": 2,
            "query": "SELECT * FROM t LIMIT 5",
        }
        sql_connect.assert_called_once_with(
            server_hostname="h", http_path="p", access_token="t", catalog="c", schema="s"
        )
        cursor.execute.assert_called_once_with("SELECT * FROM t LIMIT 5")
        connection.close.assert_called_once()

    @pytest.mark.parametrize("limit", [0, 10001, "5; DROP TABLE x"])
    async def test_out_of_range_or_non_int_limit_falls_back_to_default(self, sql_connect, limit):
        sql_connect.return_value = _connection()[0]
        result = await _connector().execute_query("SELECT 1", limit=limit)
        assert result["query"] == "SELECT 1 LIMIT 1000"

    async def test_existing_limit_is_kept_and_no_description(self, sql_connect):
        sql_connect.return_value = _connection(description=None)[0]
        result = await _connector().execute_query("select 1 limit 3", limit=50)
        assert result["query"] == "select 1 limit 3"
        assert result["columns"] == []
        assert result["row_count"] == 0

    async def test_error(self, sql_connect):
        sql_connect.side_effect = RuntimeError("syntax")
        assert await _connector().execute_query("SELEC") == {
            "success": False,
            "message": "Query execution failed: syntax",
            "error": "syntax",
        }


class TestListTables:
    async def test_success_supports_both_column_spellings(self):
        connector = _connector()
        connector.execute_query = AsyncMock(
            return_value={"success": True, "data": [{"tableName": "a"}, {"table_name": "b"}]}
        )

        result = await connector.list_tables(catalog="cat", schema="sch")

        assert result == {"success": True, "tables": ["a", "b"], "catalog": "cat", "schema": "sch"}
        connector.execute_query.assert_awaited_once_with("SHOW TABLES IN `cat`.`sch`")

    async def test_query_failure_is_passed_through(self):
        connector = _connector()
        failure = {"success": False, "message": "nope"}
        connector.execute_query = AsyncMock(return_value=failure)
        assert await connector.list_tables() is failure
        connector.execute_query.assert_awaited_once_with("SHOW TABLES IN `main`.`default`")

    async def test_invalid_identifier_never_reaches_database(self):
        connector = _connector()
        connector.execute_query = AsyncMock()
        result = await connector.list_tables(schema="x; DROP")
        assert result["success"] is False
        assert result["message"].startswith("Invalid catalog or schema name")
        connector.execute_query.assert_not_awaited()

    async def test_unexpected_error(self):
        connector = _connector()
        connector.execute_query = AsyncMock(side_effect=RuntimeError("boom"))
        assert await connector.list_tables() == {
            "success": False,
            "message": "Failed to list tables: boom",
            "error": "boom",
        }


class TestGetTableSchema:
    async def test_success(self):
        connector = _connector()
        connector.execute_query = AsyncMock(return_value={"success": True, "data": [{"col_name": "id"}]})

        result = await connector.get_table_schema("users")

        assert result == {"success": True, "schema": [{"col_name": "id"}], "table": "main.default.users"}
        connector.execute_query.assert_awaited_once_with("DESCRIBE TABLE `main`.`default`.`users`")

    async def test_query_failure_is_passed_through(self):
        connector = _connector()
        failure = {"success": False, "message": "nope"}
        connector.execute_query = AsyncMock(return_value=failure)
        assert await connector.get_table_schema("users", catalog="c", schema="s") is failure

    async def test_invalid_table_name(self):
        connector = _connector()
        connector.execute_query = AsyncMock()
        result = await connector.get_table_schema("users`; DROP")
        assert result["success"] is False
        assert result["message"].startswith("Invalid identifier")
        connector.execute_query.assert_not_awaited()

    async def test_unexpected_error(self):
        connector = _connector()
        connector.execute_query = AsyncMock(side_effect=RuntimeError("boom"))
        result = await connector.get_table_schema("users")
        assert result == {"success": False, "message": "Failed to get table schema: boom", "error": "boom"}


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
            "message": "Databricks uses token authentication, not OAuth",
        }

    async def test_document_stubs(self):
        connector = _connector()
        assert await connector.disconnect() is None
        assert await connector.fetch_documents() == []
        assert await connector.get_document_count() == 0
        assert connector.get_required_config_fields() == ["host", "token", "http_path"]
