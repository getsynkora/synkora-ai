"""Unit tests for the MySQL and SQL Server connectors (drivers mocked)."""

import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.database.mysql_connector import MySQLConnector, _disable_multi_statements
from src.services.database.sqlserver_connector import SQLServerConnector, _odbc_attr, _odbc_braced

MYSQL = "src.services.database.mysql_connector"
MSSQL = "src.services.database.sqlserver_connector"


def _db(**overrides):
    conn = MagicMock()
    conn.host = "db.internal"
    conn.port = 3307
    conn.database_name = "shop"
    conn.username = "reader"
    conn.password_encrypted = "enc"
    conn.connection_params = None
    for key, value in overrides.items():
        setattr(conn, key, value)
    return conn


def _failed(error):
    return {"success": False, "rows": [], "row_count": 0, "columns": [], "error": error}


def _async_ctx(value):
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=value)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return ctx


def _pool(rows=(), description=None):
    """Return (pool, conn, cursor) shaped like an aiomysql / aioodbc pool."""
    cursor = MagicMock(name="cursor")
    cursor.execute = AsyncMock()
    cursor.fetchall = AsyncMock(return_value=list(rows))
    cursor.nextset = AsyncMock(return_value=False)
    cursor.description = description
    conn = MagicMock(name="conn")
    conn.cursor.return_value = _async_ctx(cursor)
    conn.rollback = AsyncMock()
    pool = MagicMock(name="pool")
    pool.acquire.return_value = _async_ctx(conn)
    pool.wait_closed = AsyncMock()
    return pool, conn, cursor


# ---------------------------------------------------------------------------
# MySQL
# ---------------------------------------------------------------------------


class TestDisableMultiStatements:
    def _conn(self, eof=False, ok=False):
        conn = MagicMock()
        conn._execute_command = AsyncMock()
        packet = MagicMock()
        packet.is_eof_packet.return_value = eof
        packet.is_ok_packet.return_value = ok
        conn._read_packet = AsyncMock(return_value=packet)
        return conn

    @pytest.mark.parametrize(("eof", "ok"), [(True, False), (False, True)])
    async def test_accepts_ok_or_eof(self, eof, ok):
        conn = self._conn(eof=eof, ok=ok)
        await _disable_multi_statements(conn)
        conn._execute_command.assert_awaited_once_with(0x1B, b"\x01\x00")

    async def test_unexpected_reply_raises(self):
        with pytest.raises(RuntimeError, match="Unexpected reply to COM_SET_OPTION"):
            await _disable_multi_statements(self._conn())


class TestMySQLConnect:
    async def test_success(self):
        c = MySQLConnector(_db(), pool_size=3, timeout=7.0)
        pool = MagicMock()
        with (
            patch(f"{MYSQL}.decrypt_value", return_value="pw"),
            patch("aiomysql.create_pool", new=AsyncMock(return_value=pool)) as create_pool,
        ):
            assert await c.connect() is True
        assert c._pool is pool
        create_pool.assert_awaited_once_with(
            host="db.internal",
            port=3307,
            db="shop",
            user="reader",
            password="pw",
            maxsize=3,
            connect_timeout=7.0,
            autocommit=True,
        )

    async def test_default_port(self):
        c = MySQLConnector(_db(port=None))
        with (
            patch(f"{MYSQL}.decrypt_value", return_value="pw"),
            patch("aiomysql.create_pool", new=AsyncMock()) as create_pool,
        ):
            assert await c.connect() is True
        assert create_pool.await_args.kwargs["port"] == 3306

    async def test_missing_driver(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "aiomysql", None)
        c = MySQLConnector(_db())
        assert await c.connect() is False
        assert c._pool is None

    async def test_failure(self):
        c = MySQLConnector(_db())
        with (
            patch(f"{MYSQL}.decrypt_value", return_value="pw"),
            patch("aiomysql.create_pool", new=AsyncMock(side_effect=RuntimeError("access denied"))),
        ):
            assert await c.connect() is False
        assert c._pool is None

    async def test_disconnect(self):
        c = MySQLConnector(_db())
        pool, _, _ = _pool()
        c._pool = pool
        await c.disconnect()
        pool.close.assert_called_once_with()
        pool.wait_closed.assert_awaited_once()
        assert c._pool is None

    async def test_disconnect_noop(self):
        c = MySQLConnector(_db())
        await c.disconnect()
        assert c._pool is None


class TestMySQLExecuteQuery:
    async def test_not_connected(self):
        assert await MySQLConnector(_db()).execute_query("SELECT 1") == _failed("Not connected")

    async def test_plain_query(self):
        import aiomysql

        c = MySQLConnector(_db())
        pool, conn, cursor = _pool(rows=[{"id": 1, "name": "a"}], description=[("id",), ("name",)])
        c._pool = pool
        result = await c.execute_query("SELECT id, name FROM t WHERE id = %s", [1])
        assert result == {"success": True, "rows": [{"id": 1, "name": "a"}], "row_count": 1, "columns": ["id", "name"]}
        conn.cursor.assert_called_once_with(aiomysql.DictCursor)
        cursor.execute.assert_awaited_once_with("SELECT id, name FROM t WHERE id = %s", [1])
        conn.rollback.assert_not_awaited()

    async def test_no_description_and_default_params(self):
        c = MySQLConnector(_db())
        pool, _, cursor = _pool()
        c._pool = pool
        result = await c.execute_query("DO 1")
        assert result == {"success": True, "rows": [], "row_count": 0, "columns": []}
        cursor.execute.assert_awaited_once_with("DO 1", ())

    async def test_read_only_rolls_back_even_on_error(self):
        c = MySQLConnector(_db(), read_only=True)
        pool, conn, cursor = _pool()
        cursor.execute.side_effect = [None, RuntimeError("write refused")]
        c._pool = pool
        with patch(f"{MYSQL}._disable_multi_statements", new=AsyncMock()) as disable:
            result = await c.execute_query("DELETE FROM t")
        assert result == _failed("write refused")
        disable.assert_awaited_once_with(conn)
        assert cursor.execute.await_args_list[0].args == ("START TRANSACTION READ ONLY",)
        conn.rollback.assert_awaited_once()

    async def test_error(self):
        c = MySQLConnector(_db())
        pool, _, cursor = _pool()
        cursor.execute.side_effect = RuntimeError("syntax")
        c._pool = pool
        assert await c.execute_query("SELEC") == _failed("syntax")


class TestMySQLHelpers:
    def _connector(self):
        c = MySQLConnector(_db())
        c.connect = AsyncMock(return_value=True)
        c.disconnect = AsyncMock()
        return c

    async def test_test_connection_connect_fails(self):
        c = self._connector()
        c.connect.return_value = False
        assert await c.test_connection() == {"success": False, "message": "Failed to connect", "details": {}}

    async def test_test_connection_success(self):
        c = self._connector()
        c.execute_query = AsyncMock(return_value={"success": True, "rows": [{"version": "8.0.36"}]})
        assert await c.test_connection() == {
            "success": True,
            "message": "Connection successful",
            "details": {"version": "8.0.36", "database": "shop", "host": "db.internal", "port": 3307},
        }
        c.disconnect.assert_awaited_once()

    async def test_test_connection_query_fails(self):
        c = self._connector()
        c.execute_query = AsyncMock(return_value=_failed("x"))
        assert await c.test_connection() == {"success": False, "message": "Connection test failed", "details": {}}
        c.disconnect.assert_awaited_once()

    async def test_get_tables(self):
        c = self._connector()
        c.execute_query = AsyncMock(return_value={"success": True, "rows": [{"Tables_in_shop": "a"}, {}, {"t": "b"}]})
        assert await c.get_tables() == ["a", "b"]
        c.execute_query.assert_awaited_once_with("SHOW TABLES")

    async def test_get_tables_error(self):
        c = self._connector()
        c.execute_query = AsyncMock(return_value=_failed("x"))
        assert await c.get_tables() == []

    async def test_get_schema(self):
        c = self._connector()
        c.get_tables = AsyncMock(return_value=["a", "b"])
        c.execute_query = AsyncMock(side_effect=[{"success": True, "rows": [{"COLUMN_NAME": "id"}]}, _failed("x")])
        assert await c.get_schema() == {
            "success": True,
            "tables": [{"name": "a", "columns": [{"COLUMN_NAME": "id"}]}, {"name": "b", "columns": []}],
        }
        assert c.execute_query.await_args_list[0].args[1] == ["a"]

    async def test_get_table_info(self):
        c = self._connector()
        c.execute_query = AsyncMock(return_value={"success": True, "rows": [{"COLUMN_NAME": "id"}]})
        assert await c.get_table_info("orders") == {
            "success": True,
            "table_name": "orders",
            "columns": [{"COLUMN_NAME": "id"}],
        }
        assert c.execute_query.await_args.args[1] == ["orders"]


# ---------------------------------------------------------------------------
# SQL Server
# ---------------------------------------------------------------------------


@pytest.fixture
def aioodbc(monkeypatch):
    """Stand-in for the aioodbc module (the real one needs the unixODBC shared library)."""
    module = SimpleNamespace(create_pool=AsyncMock(return_value=MagicMock(name="pool")))
    monkeypatch.setitem(sys.modules, "aioodbc", module)
    return module


class TestOdbcHelpers:
    def test_attr_passthrough(self):
        assert _odbc_attr("database name", "sales_db") == "sales_db"

    @pytest.mark.parametrize("value", ["a;b", "a=b", "{x}", "a\nb"])
    def test_attr_rejects_separators(self, value):
        with pytest.raises(ValueError, match="Invalid characters in SQL Server username"):
            _odbc_attr("username", value)

    def test_braced_doubles_closing_brace(self):
        assert _odbc_braced("p}w;d") == "{p}}w;d}"

    def test_braced_rejects_control_characters(self):
        with pytest.raises(ValueError, match="control characters"):
            _odbc_braced("pw\x00")


class TestBuildDsn:
    def test_defaults(self):
        c = SQLServerConnector(_db(host=None, port=None, database_name=None, username=None))
        assert c._build_dsn("pw") == (
            "DRIVER={ODBC Driver 18 for SQL Server};SERVER=localhost,1433;DATABASE={};UID={};PWD={pw};"
            "TrustServerCertificate=yes;"
        )

    @pytest.mark.parametrize(
        ("trust", "expected"), [(True, "yes"), ("TRUE", "yes"), (1, "yes"), ("no", "no"), (False, "no")]
    )
    def test_trust_certificate_coerced(self, trust, expected):
        c = SQLServerConnector(_db(connection_params={"driver": "FreeTDS", "trust_server_certificate": trust}))
        dsn = c._build_dsn("pw")
        assert dsn.startswith("DRIVER={FreeTDS};SERVER=db.internal,3307;DATABASE={shop};UID={reader};")
        assert dsn.endswith(f"TrustServerCertificate={expected};")

    def test_rejects_unknown_driver(self):
        c = SQLServerConnector(_db(connection_params={"driver": "/tmp/evil.so"}))
        with pytest.raises(ValueError, match="Unsupported SQL Server ODBC driver"):
            c._build_dsn("pw")

    def test_rejects_bad_host(self):
        c = SQLServerConnector(_db(host="db;Trusted_Connection=yes"))
        with pytest.raises(ValueError, match="Invalid SQL Server host"):
            c._build_dsn("pw")


class TestSQLServerConnect:
    async def test_missing_driver(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "aioodbc", None)
        c = SQLServerConnector(_db())
        assert await c.connect() is False
        assert c._pool is None

    @pytest.mark.parametrize(("read_only", "autocommit"), [(False, True), (True, False)])
    async def test_success(self, aioodbc, read_only, autocommit):
        c = SQLServerConnector(_db(connection_params={"pool_maxsize": "4"}), read_only=read_only)
        with patch(f"{MSSQL}.decrypt_value", return_value="pw"):
            assert await c.connect() is True
        assert c._pool is aioodbc.create_pool.return_value
        kwargs = aioodbc.create_pool.await_args.kwargs
        assert kwargs["minsize"] == 1
        assert kwargs["maxsize"] == 4
        assert kwargs["autocommit"] is autocommit
        assert "PWD={pw};" in kwargs["dsn"]

    async def test_failure(self, aioodbc):
        aioodbc.create_pool.side_effect = RuntimeError("login failed")
        c = SQLServerConnector(_db())
        with patch(f"{MSSQL}.decrypt_value", return_value="pw"):
            assert await c.connect() is False
        assert c._pool is None

    async def test_disconnect(self):
        c = SQLServerConnector(_db())
        pool, _, _ = _pool()
        c._pool = pool
        await c.disconnect()
        pool.close.assert_called_once_with()
        pool.wait_closed.assert_awaited_once()
        assert c._pool is None

    async def test_disconnect_error_still_clears_pool(self):
        c = SQLServerConnector(_db())
        pool, _, _ = _pool()
        pool.wait_closed.side_effect = RuntimeError("busy")
        c._pool = pool
        await c.disconnect()
        assert c._pool is None

    async def test_disconnect_noop(self):
        c = SQLServerConnector(_db())
        await c.disconnect()
        assert c._pool is None


class TestSQLServerExecuteQuery:
    async def test_not_connected(self):
        assert await SQLServerConnector(_db()).execute_query("SELECT 1") == _failed(
            "Not connected. Call connect() first."
        )

    async def test_with_params(self):
        c = SQLServerConnector(_db())
        pool, conn, cursor = _pool(rows=[(1, "a")], description=[("id",), ("name",)])
        c._pool = pool
        result = await c.execute_query("SELECT id, name FROM t WHERE id = ?", (1,))
        assert result == {"success": True, "rows": [{"id": 1, "name": "a"}], "row_count": 1, "columns": ["id", "name"]}
        cursor.execute.assert_awaited_once_with("SELECT id, name FROM t WHERE id = ?", (1,))
        cursor.nextset.assert_not_awaited()
        conn.rollback.assert_not_awaited()

    async def test_without_params_or_description(self):
        c = SQLServerConnector(_db())
        pool, _, cursor = _pool()
        c._pool = pool
        result = await c.execute_query("SET NOCOUNT ON")
        assert result == {"success": True, "rows": [], "row_count": 0, "columns": []}
        cursor.execute.assert_awaited_once_with("SET NOCOUNT ON")

    async def test_read_only_single_statement_rolls_back(self):
        c = SQLServerConnector(_db(), read_only=True)
        pool, conn, cursor = _pool(rows=[(1,)], description=[("n",)])
        c._pool = pool
        result = await c.execute_query("SELECT 1 AS n")
        assert result["rows"] == [{"n": 1}]
        cursor.nextset.assert_awaited_once()
        conn.rollback.assert_awaited_once()

    async def test_read_only_rejects_multiple_result_sets(self):
        c = SQLServerConnector(_db(), read_only=True)
        pool, conn, cursor = _pool(rows=[(1,)], description=[("n",)])
        cursor.nextset.return_value = True
        c._pool = pool
        assert await c.execute_query("SELECT 1; SELECT 2") == _failed("Only a single SQL statement is allowed")
        conn.rollback.assert_awaited_once()

    async def test_error(self):
        c = SQLServerConnector(_db())
        pool, _, cursor = _pool()
        cursor.execute.side_effect = RuntimeError("Invalid object name")
        c._pool = pool
        assert await c.execute_query("SELECT * FROM nope") == _failed("Invalid object name")


class TestSQLServerHelpers:
    def _connector(self):
        c = SQLServerConnector(_db())
        c.connect = AsyncMock(return_value=True)
        c.disconnect = AsyncMock()
        return c

    async def test_test_connection_connect_fails(self):
        c = self._connector()
        c.connect.return_value = False
        assert await c.test_connection() == {
            "success": False,
            "message": "Failed to establish SQL Server connection",
            "details": {},
        }
        c.disconnect.assert_not_awaited()

    async def test_test_connection_success(self):
        c = self._connector()
        c.execute_query = AsyncMock(
            return_value={
                "success": True,
                "rows": [{"version": "SQL Server 2022", "database_name": "shop", "server_name": "SRV1"}],
            }
        )
        assert await c.test_connection() == {
            "success": True,
            "message": "Connection successful",
            "details": {
                "version": "SQL Server 2022",
                "database_name": "shop",
                "server_name": "SRV1",
                "host": "db.internal",
                "port": 3307,
            },
        }
        c.disconnect.assert_awaited_once()

    async def test_test_connection_empty_rows_uses_fallbacks(self):
        c = self._connector()
        c.execute_query = AsyncMock(return_value={"success": True, "rows": []})
        details = (await c.test_connection())["details"]
        assert details["version"] == "unknown"
        assert details["database_name"] == "shop"
        assert details["server_name"] == "unknown"

    async def test_test_connection_query_fails(self):
        c = self._connector()
        c.execute_query = AsyncMock(return_value=_failed("permission denied"))
        assert await c.test_connection() == {
            "success": False,
            "message": "Test query failed: permission denied",
            "details": {},
        }
        c.disconnect.assert_awaited_once()

    async def test_test_connection_exception(self):
        c = self._connector()
        c.execute_query = AsyncMock(side_effect=RuntimeError("reset"))
        assert await c.test_connection() == {
            "success": False,
            "message": "Connection test failed: reset",
            "details": {},
        }
        c.disconnect.assert_awaited_once()

    async def test_get_tables(self):
        c = self._connector()
        c.execute_query = AsyncMock(
            return_value={"success": True, "rows": [{"TABLE_NAME": "a"}, {"TABLE_NAME": None}, {"TABLE_NAME": "b"}]}
        )
        assert await c.get_tables() == ["a", "b"]

    async def test_get_tables_error(self):
        c = self._connector()
        c.execute_query = AsyncMock(return_value=_failed("x"))
        assert await c.get_tables() == []

    async def test_get_schema(self):
        c = self._connector()
        c.get_tables = AsyncMock(return_value=["a", "b"])
        c.execute_query = AsyncMock(side_effect=[{"success": True, "rows": [{"COLUMN_NAME": "id"}]}, _failed("x")])
        assert await c.get_schema() == {
            "success": True,
            "tables": [{"name": "a", "columns": [{"COLUMN_NAME": "id"}]}, {"name": "b", "columns": []}],
        }
        assert c.execute_query.await_args_list[1].args[1] == ("b",)

    async def test_get_schema_error(self):
        c = self._connector()
        c.get_tables = AsyncMock(side_effect=RuntimeError("bad"))
        assert await c.get_schema() == {"success": False, "tables": [], "error": "bad"}

    async def test_get_table_info_success(self):
        c = self._connector()
        c.execute_query = AsyncMock(return_value={"success": True, "rows": [{"COLUMN_NAME": "id"}]})
        assert await c.get_table_info("orders") == {
            "success": True,
            "table_name": "orders",
            "columns": [{"COLUMN_NAME": "id"}],
        }
        assert c.execute_query.await_args.args[1] == ("orders",)

    async def test_get_table_info_failure_includes_error(self):
        c = self._connector()
        c.execute_query = AsyncMock(return_value=_failed("denied"))
        assert await c.get_table_info("orders") == {
            "success": False,
            "table_name": "orders",
            "columns": [],
            "error": "denied",
        }
