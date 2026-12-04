"""Agent SQL tools only run a single read-only statement, and PG/MySQL run it in a READ ONLY transaction."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from src.services.agents.internal_tools.database_tools import _read_only_sql_error, _write_guard_error

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "query",
    [
        "/**/DELETE FROM users",
        "--x\nDROP TABLE users",
        "-- c\nDROP TABLE users",
        "WITH d AS (DELETE FROM users RETURNING *) SELECT * FROM d",
        "COPY users TO '/tmp/x'",
        "SELECT 1; DELETE FROM users",
        "SELECT 1;DROP TABLE t;",
        "SELECT * INTO new_t FROM users",
        "SELECT pg_read_file('/etc/passwd')",
        "SELECT pg_terminate_backend(1)",
        "SELECT lo_import('/etc/passwd')",
        "SELECT * FROM dblink('host=x', 'select 1') AS t(a int)",
        "SELECT query_to_xml('delete from users', true, true, '')",
        "SELECT $$x$$; DELETE FROM t",
        "/*! DROP TABLE t */ SELECT 1",
        "SELECT 'a\\'; DELETE FROM t; --'",
        "UPDATE users SET a=1",
        "SELECT set_config('x','y',false)",
        "SELECT 1 FOR UPDATE",
        "CALL proc()",
        "SELECT 1 --1; DELETE FROM t",
    ],
)
def test_rejects_write_or_dangerous_sql(query):
    assert _read_only_sql_error(query) is not None


@pytest.mark.parametrize(
    "query",
    [
        "SELECT * FROM users",
        "select id, name from users where note = 'please delete me; drop table'",
        'SELECT "update", "comment" FROM t',
        "WITH x AS (SELECT 1 AS a) SELECT a FROM x;",
        "-- top 10\nSELECT REPLACE(name, 'a', 'b') FROM users ORDER BY id DESC LIMIT 10",
        "(SELECT 1) UNION ALL (SELECT 2)",
        "SELECT status, COUNT(*) FROM orders /* by status */ GROUP BY status",
        "SHOW TABLES",
        "SELECT pg_size_pretty(pg_total_relation_size('t'))",
        "SELECT 'it''s'",
    ],
)
def test_allows_read_queries(query):
    assert _read_only_sql_error(query) is None


def test_non_sql_engines_keep_leading_keyword_check():
    assert _write_guard_error("MONGODB", '{"collection": "c", "filter": {"$set": 1}}') is None
    assert _write_guard_error("SUPABASE", '{"table": "t", "select": "id"}') is None
    assert _write_guard_error("ELASTICSEARCH", "DELETE /index") is not None
    assert _write_guard_error("POSTGRESQL", "/**/DELETE FROM t") is not None


@pytest.mark.asyncio
async def test_internal_query_database_blocks_cte_delete():
    from src.services.agents.internal_tools import database_tools

    conn = MagicMock(id="c", status="active", database_type="POSTGRESQL")
    conn.name = "db"
    session = AsyncMock()
    session.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=conn)))
    result = await database_tools.internal_query_database(
        "00000000-0000-0000-0000-000000000001",
        "WITH d AS (DELETE FROM users RETURNING *) SELECT * FROM d",
        "00000000-0000-0000-0000-000000000002",
        session,
    )
    assert result["success"] is False


class _Tx:
    def __init__(self, log):
        self.log = log

    async def __aenter__(self):
        self.log.append("begin")

    async def __aexit__(self, *exc):
        self.log.append("end")


@pytest.mark.asyncio
async def test_postgres_connector_read_only_transaction():
    from contextlib import asynccontextmanager

    from src.services.database.postgresql_connector import PostgreSQLConnector

    log: list = []
    conn = MagicMock()
    conn.transaction = MagicMock(side_effect=lambda **kw: (log.append(kw), _Tx(log))[1])
    conn.fetch = AsyncMock(return_value=[])

    connector = PostgreSQLConnector(MagicMock(), read_only=True)

    @asynccontextmanager
    async def _get():
        yield conn

    connector.get_connection = _get
    result = await connector.execute_query("SELECT 1")
    assert result["success"] is True
    assert log == [{"readonly": True}, "begin", "end"]


@pytest.mark.asyncio
async def test_mysql_connector_read_only_transaction():
    from src.services.database.mysql_connector import MySQLConnector

    executed: list = []
    cur = MagicMock()
    cur.execute = AsyncMock(side_effect=lambda q, *a: executed.append(q))
    cur.fetchall = AsyncMock(return_value=[])
    cur.description = None
    cur_cm = MagicMock(__aenter__=AsyncMock(return_value=cur), __aexit__=AsyncMock(return_value=False))
    conn = MagicMock(cursor=MagicMock(return_value=cur_cm), rollback=AsyncMock())
    conn._execute_command = AsyncMock()
    conn._read_packet = AsyncMock(return_value=MagicMock(is_eof_packet=MagicMock(return_value=True)))
    pool = MagicMock()
    pool.acquire.return_value = MagicMock(
        __aenter__=AsyncMock(return_value=conn), __aexit__=AsyncMock(return_value=False)
    )

    connector = MySQLConnector(MagicMock(), read_only=True)
    connector._pool = pool
    import src.services.database.mysql_connector as m

    if not hasattr(m, "aiomysql"):
        m.aiomysql = MagicMock()
    result = await connector.execute_query("SELECT 1")
    assert result["success"] is True
    assert executed == ["START TRANSACTION READ ONLY", "SELECT 1"]
    conn.rollback.assert_awaited_once()
    # Multi-statement execution is switched off (COM_SET_OPTION, MYSQL_OPTION_MULTI_STATEMENTS_OFF) first.
    conn._execute_command.assert_awaited_once_with(0x1B, b"\x01\x00")
