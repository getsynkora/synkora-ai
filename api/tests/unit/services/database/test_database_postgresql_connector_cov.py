"""Identifier validation and error-path coverage for PostgreSQLConnector."""

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.database_connection import DatabaseConnection
from src.services.database.postgresql_connector import PostgreSQLConnector


@pytest.fixture
def connector():
    conn = MagicMock(spec=DatabaseConnection)
    conn.host = "localhost"
    conn.port = 5432
    conn.database_name = "db"
    conn.username = "user"
    conn.password_encrypted = "enc"
    conn.connection_params = {}
    return PostgreSQLConnector(conn)


def _use_conn(connector, conn):
    @asynccontextmanager
    async def fake_get_connection():
        yield conn

    return patch.object(connector, "get_connection", fake_get_connection)


def _failing_conn():
    conn = MagicMock()
    conn.fetch = AsyncMock(side_effect=RuntimeError("db down"))
    conn.fetchval = AsyncMock(side_effect=RuntimeError("db down"))
    conn.fetchrow = AsyncMock(side_effect=RuntimeError("db down"))
    return conn


class TestIdentifiers:
    def test_validate_identifier(self, connector):
        assert connector._validate_identifier("users") is True
        assert connector._validate_identifier("") is False
        assert connector._validate_identifier("users; --") is False
        assert connector._validate_identifier("DROP") is False

    def test_quote_identifier(self, connector):
        assert connector._quote_identifier("users") == '"users"'
        with pytest.raises(ValueError, match="Invalid identifier"):
            connector._quote_identifier("select")

    async def test_valid_tables_are_cached_until_cleared(self, connector):
        with patch.object(connector, "get_tables", AsyncMock(return_value=["users", "orders"])) as get_tables:
            assert await connector._get_valid_tables() == {"users", "orders"}
            assert await connector._get_valid_tables() == {"users", "orders"}
            assert get_tables.await_count == 1
            connector.clear_table_cache()
            await connector._get_valid_tables()
            assert get_tables.await_count == 2

    async def test_validate_table_exists(self, connector):
        with patch.object(connector, "get_tables", AsyncMock(return_value=["users"])) as get_tables:
            assert await connector._validate_table_exists("bad name") is False
            get_tables.assert_not_awaited()
            assert await connector._validate_table_exists("missing") is False
            assert await connector._validate_table_exists("users") is True


class TestPostgreSQLConnectorBranches:
    async def test_get_connection_requires_pool(self, connector):
        with pytest.raises(RuntimeError, match="pool not initialized"):
            async with connector.get_connection():
                pass

    async def test_execute_count_without_params(self, connector):
        conn = MagicMock()
        conn.fetchval = AsyncMock(return_value=9)
        with _use_conn(connector, conn):
            assert await connector.execute_count("SELECT COUNT(*) FROM t") == {"success": True, "count": 9}
        conn.fetchval.assert_awaited_once_with("SELECT COUNT(*) FROM t")

    async def test_execute_count_error(self, connector):
        with _use_conn(connector, _failing_conn()):
            result = await connector.execute_count("SELECT COUNT(*) FROM t", [1])
        assert result == {"success": False, "count": 0, "error": "db down"}

    async def test_test_connection_when_connect_fails(self, connector):
        with patch.object(connector, "connect", AsyncMock(return_value=False)):
            result = await connector.test_connection()
        assert result == {"success": False, "message": "Failed to establish connection", "details": {}}

    async def test_test_connection_exception(self, connector):
        with patch.object(connector, "connect", AsyncMock(side_effect=OSError("no route"))):
            result = await connector.test_connection()
        assert result == {"success": False, "message": "Connection test failed: no route", "details": {}}

    async def test_get_tables_error_returns_empty(self, connector):
        with _use_conn(connector, _failing_conn()):
            assert await connector.get_tables() == []

    async def test_get_schema_error(self, connector):
        with _use_conn(connector, _failing_conn()):
            assert await connector.get_schema() == {"success": False, "tables": [], "error": "db down"}

    async def test_get_table_info_unknown_table(self, connector):
        with patch.object(connector, "get_tables", AsyncMock(return_value=["users"])):
            result = await connector.get_table_info("ghosts")
        assert result == {"success": False, "error": "Table 'ghosts' not found or invalid"}

    async def test_get_table_info_error(self, connector):
        connector._valid_tables_cache = {"users"}
        with _use_conn(connector, _failing_conn()):
            assert await connector.get_table_info("users") == {"success": False, "error": "db down"}

    async def test_get_sample_data_unknown_table(self, connector):
        connector._valid_tables_cache = {"users"}
        with patch.object(connector, "execute_query", AsyncMock()) as execute:
            result = await connector.get_sample_data("ghosts")
        assert result == {"success": False, "rows": [], "error": "Table 'ghosts' not found or invalid"}
        execute.assert_not_awaited()

    async def test_get_sample_data_caps_limit(self, connector):
        connector._valid_tables_cache = {"users"}
        expected = {"success": True, "rows": [], "row_count": 0, "columns": []}
        with patch.object(connector, "execute_query", AsyncMock(return_value=expected)) as execute:
            assert await connector.get_sample_data("users", limit=50000) == expected
        execute.assert_awaited_once_with('SELECT * FROM "users" LIMIT $1', [1000])

    async def test_get_sample_data_error(self, connector):
        connector._valid_tables_cache = {"users"}
        with patch.object(connector, "execute_query", AsyncMock(side_effect=RuntimeError("cancelled"))):
            result = await connector.get_sample_data("users")
        assert result == {"success": False, "rows": [], "error": "cancelled"}
