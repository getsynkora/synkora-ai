"""Error-path coverage for DuckDBConnector (duckdb itself is not opened here)."""

import builtins
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.database.duckdb_connector import DuckDBConnector


@pytest.fixture
def connector():
    db = MagicMock()
    db.database_path = ":memory:"
    db.connection_params = {}
    return DuckDBConnector(db)


def _ok(rows):
    return {"success": True, "rows": rows, "row_count": len(rows), "columns": []}


FAILED = {"success": False, "rows": [], "row_count": 0, "columns": [], "error": "boom"}


class TestDuckDBConnectorBranches:
    async def test_connect_returns_false_when_duckdb_missing(self, connector):
        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "duckdb":
                raise ImportError("No module named 'duckdb'")
            return real_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=fake_import):
            assert await connector.connect() is False
        assert connector._conn is None

    async def test_disconnect_swallows_close_error_and_clears_connection(self, connector):
        conn = MagicMock()
        conn.close.side_effect = RuntimeError("already closed")
        connector._conn = conn
        await connector.disconnect()
        conn.close.assert_called_once()
        assert connector._conn is None

    async def test_execute_query_rejects_oversized_query(self, connector):
        connector._conn = MagicMock()
        result = await connector.execute_query("SELECT '" + "x" * 65536 + "'")
        assert result["success"] is False
        assert result["error"] == "Query is too large"
        connector._conn.execute.assert_not_called()

    async def test_execute_query_passes_params(self, connector):
        rel = MagicMock()
        rel.description = [("n",)]
        rel.fetchmany.return_value = [(5,)]
        connector._conn = MagicMock()
        connector._conn.execute.return_value = rel
        result = await connector.execute_query("SELECT ? AS n", [5])
        assert result == {"success": True, "rows": [{"n": 5}], "row_count": 1, "columns": ["n"]}
        connector._conn.execute.assert_called_once_with("SELECT ? AS n", [5])

    async def test_test_connection_when_connect_fails(self, connector):
        with patch.object(connector, "connect", AsyncMock(return_value=False)):
            result = await connector.test_connection()
        assert result == {"success": False, "message": "Failed to open DuckDB", "details": {}}

    async def test_test_connection_when_probe_query_fails(self, connector):
        with (
            patch.object(connector, "connect", AsyncMock(return_value=True)),
            patch.object(connector, "execute_query", AsyncMock(return_value=FAILED)),
            patch.object(connector, "disconnect", AsyncMock()) as disconnect,
        ):
            result = await connector.test_connection()
        assert result == {"success": False, "message": "Connected but test query failed", "details": {}}
        disconnect.assert_awaited_once()

    async def test_test_connection_exception_still_disconnects(self, connector):
        with (
            patch.object(connector, "connect", AsyncMock(return_value=True)),
            patch.object(connector, "execute_query", AsyncMock(side_effect=RuntimeError("kaput"))),
            patch.object(connector, "disconnect", AsyncMock()) as disconnect,
        ):
            result = await connector.test_connection()
        assert result["success"] is False
        assert result["message"] == "Connection test failed: kaput"
        disconnect.assert_awaited_once()

    async def test_get_tables_returns_empty_on_failure(self, connector):
        with patch.object(connector, "execute_query", AsyncMock(return_value=FAILED)):
            assert await connector.get_tables() == []

    async def test_get_schema_skips_unsafe_names_and_tolerates_describe_failure(self, connector):
        describe = AsyncMock(side_effect=[FAILED, _ok([{"column_name": "id", "column_type": "INTEGER"}])])
        with (
            patch.object(connector, "get_tables", AsyncMock(return_value=["bad name;", "broken", "users"])),
            patch.object(connector, "execute_query", describe),
        ):
            result = await connector.get_schema()
        assert result == {
            "success": True,
            "tables": [
                {"name": "broken", "columns": []},
                {"name": "users", "columns": [{"name": "id", "type": "INTEGER"}]},
            ],
        }
        assert [c.args[0] for c in describe.await_args_list] == ['DESCRIBE "broken"', 'DESCRIBE "users"']

    async def test_get_schema_error(self, connector):
        with patch.object(connector, "get_tables", AsyncMock(side_effect=RuntimeError("nope"))):
            assert await connector.get_schema() == {"success": False, "tables": [], "error": "nope"}

    async def test_get_table_info_describe_failure(self, connector):
        with patch.object(connector, "execute_query", AsyncMock(return_value=FAILED)):
            result = await connector.get_table_info("users")
        assert result["success"] is False
        assert result["table_name"] == "users"
        assert result["columns"] == []
        assert result["error"] == "boom"
