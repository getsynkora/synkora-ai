"""Error-path and branch coverage for SQLiteConnector."""

import sqlite3
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.database.sqlite_connector import SQLiteConnector, _authorize, _sanitize_identifier


class FakeCursor:
    def __init__(self, rows=None, description=None):
        self._rows = rows or []
        self.description = description

    async def fetchall(self):
        return self._rows

    async def fetchmany(self, _size):
        return self._rows

    async def fetchone(self):
        return self._rows[0] if self._rows else None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _conn(*cursors, error=None):
    conn = MagicMock()
    conn.close = AsyncMock()
    if error is not None:
        conn.execute = MagicMock(side_effect=error)
    else:
        conn.execute = MagicMock(side_effect=list(cursors))
    return conn


@pytest.fixture
def connector():
    return SQLiteConnector(database_path="data.db")


class TestHelpers:
    def test_sanitize_identifier(self):
        assert _sanitize_identifier("users") == '"users"'
        assert _sanitize_identifier("users", quote=False) == "users"
        with pytest.raises(ValueError, match="Invalid identifier"):
            _sanitize_identifier("users; DROP TABLE x")

    def test_authorize(self):
        assert _authorize(sqlite3.SQLITE_SELECT, None, None, None, None) == sqlite3.SQLITE_OK
        assert _authorize(sqlite3.SQLITE_FUNCTION, None, "upper", None, None) == sqlite3.SQLITE_OK
        assert _authorize(sqlite3.SQLITE_FUNCTION, None, "load_extension", None, None) == sqlite3.SQLITE_DENY
        assert _authorize(sqlite3.SQLITE_PRAGMA, "table_info", None, None, None) == sqlite3.SQLITE_OK
        assert _authorize(sqlite3.SQLITE_PRAGMA, "writable_schema", None, None, None) == sqlite3.SQLITE_DENY
        assert _authorize(sqlite3.SQLITE_INSERT, "t", None, None, None) == sqlite3.SQLITE_DENY


class TestSQLiteConnectorBranches:
    async def test_get_connection_requires_connect(self, connector):
        with pytest.raises(RuntimeError, match="not initialized"):
            async with connector.get_connection():
                pass

    async def test_test_connection_when_connect_fails(self, connector):
        with patch.object(connector, "connect", AsyncMock(return_value=False)):
            result = await connector.test_connection()
        assert result == {"success": False, "message": "Failed to establish connection", "details": {}}

    async def test_test_connection_exception(self, connector):
        with patch.object(connector, "connect", AsyncMock(side_effect=OSError("disk gone"))):
            result = await connector.test_connection()
        assert result["success"] is False
        assert "disk gone" in result["message"]

    async def test_execute_query_without_params(self, connector):
        connector._connection = _conn(FakeCursor(rows=[{"a": 1}], description=[("a",)]))
        result = await connector.execute_query("SELECT a FROM t")
        assert result == {"success": True, "rows": [{"a": 1}], "row_count": 1, "columns": ["a"]}
        connector._connection.execute.assert_called_once_with("SELECT a FROM t")

    async def test_execute_query_without_description_has_no_columns(self, connector):
        connector._connection = _conn(FakeCursor(rows=[], description=None))
        result = await connector.execute_query("SELECT 1", [1])
        assert result["success"] is True
        assert result["columns"] == []

    async def test_execute_query_rejects_oversized_result(self, connector):
        rows = [{"a": i} for i in range(10001)]
        connector._connection = _conn(FakeCursor(rows=rows, description=[("a",)]))
        result = await connector.execute_query("SELECT a FROM t")
        assert result["success"] is False
        assert result["rows"] == []
        assert "exceeds the limit" in result["error"]

    async def test_execute_count_without_params_and_empty_row(self, connector):
        connector._connection = _conn(FakeCursor(rows=[(7,)]), FakeCursor(rows=[]))
        assert await connector.execute_count("SELECT COUNT(*) FROM t") == {"success": True, "count": 7}
        assert await connector.execute_count("SELECT COUNT(*) FROM t") == {"success": True, "count": 0}

    async def test_execute_count_with_params(self, connector):
        connector._connection = _conn(FakeCursor(rows=[(3,)]))
        assert await connector.execute_count("SELECT COUNT(*) FROM t WHERE a = ?", [1]) == {"success": True, "count": 3}
        connector._connection.execute.assert_called_once_with("SELECT COUNT(*) FROM t WHERE a = ?", [1])

    async def test_execute_count_error(self, connector):
        connector._connection = _conn(error=sqlite3.OperationalError("no such table"))
        result = await connector.execute_count("SELECT COUNT(*) FROM missing")
        assert result == {"success": False, "count": 0, "error": "no such table"}

    async def test_get_schema_skips_unsafe_table_names(self, connector):
        tables = [{"name": "bad name;", "type": "table"}, {"name": "users", "type": "table"}]
        columns = [{"name": "id", "type": "INTEGER", "notnull": 1, "dflt_value": None, "pk": 1}]
        connector._connection = _conn(FakeCursor(rows=tables), FakeCursor(rows=columns))
        result = await connector.get_schema()
        assert result["success"] is True
        assert [t["name"] for t in result["tables"]] == ["users"]
        assert result["tables"][0]["columns"] == [
            {"name": "id", "type": "INTEGER", "nullable": False, "default": None, "primary_key": True}
        ]
        assert connector._connection.execute.call_args_list[1].args == ("PRAGMA table_info(users)",)

    async def test_get_schema_error(self, connector):
        connector._connection = _conn(error=sqlite3.DatabaseError("corrupt"))
        assert await connector.get_schema() == {"success": False, "tables": [], "error": "corrupt"}

    async def test_get_table_info_rejects_invalid_name(self, connector):
        connector._connection = _conn()
        result = await connector.get_table_info("users; DROP TABLE x")
        assert result["success"] is False
        assert "Invalid table name" in result["error"]
        connector._connection.execute.assert_not_called()

    async def test_get_table_info_empty_count_row(self, connector):
        columns = [{"name": "id", "pk": 1}, {"name": "owner", "pk": 0}]
        fks = [{"from": "owner", "table": "users", "to": "id"}]
        connector._connection = _conn(FakeCursor(rows=columns), FakeCursor(rows=fks), FakeCursor(rows=[]))
        result = await connector.get_table_info("orders")
        assert result["success"] is True
        assert result["primary_keys"] == ["id"]
        assert result["foreign_keys"] == [
            {"column_name": "owner", "foreign_table_name": "users", "foreign_column_name": "id"}
        ]
        assert result["row_count"] == 0
        assert connector._connection.execute.call_args_list[2].args == ('SELECT COUNT(*) FROM "orders"',)

    async def test_get_sample_data_rejects_invalid_name(self, connector):
        with patch.object(connector, "execute_query", AsyncMock()) as execute:
            result = await connector.get_sample_data("bad-name!")
        assert result["success"] is False
        assert result["rows"] == []
        assert "Invalid identifier" in result["error"]
        execute.assert_not_awaited()

    async def test_get_tables_error_returns_empty_list(self, connector):
        connector._connection = _conn(error=sqlite3.OperationalError("locked"))
        assert await connector.get_tables() == []
