"""Coverage tests for src/tasks/database_tasks.py."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from src.models.database_connection import DatabaseConnectionType
from src.tasks import database_tasks as dbt

CONN_ID = str(uuid.uuid4())
TENANT_ID = str(uuid.uuid4())


def _db(connection):
    db = MagicMock()
    db.execute.return_value.scalar_one_or_none.return_value = connection
    return db


def _connector(results=None, error=None):
    connector = MagicMock()
    connector.connect = AsyncMock()
    connector.disconnect = AsyncMock()
    connector.execute_query = AsyncMock(return_value=results, side_effect=error)
    return connector


def _run(db, query="SELECT 1"):
    with patch.object(dbt, "get_db", return_value=iter([db])):
        return dbt.execute_database_query.run(CONN_ID, query, task_id="t-1", tenant_id=TENANT_ID)


def test_connection_not_found():
    db = _db(None)
    out = _run(db)
    assert out == {
        "success": False,
        "error": f"Database connection {CONN_ID} not found",
        "data": None,
        "row_count": 0,
    }
    db.close.assert_called_once()


def test_postgresql_query_returns_rows():
    conn = SimpleNamespace(database_type=DatabaseConnectionType.POSTGRESQL)
    db = _db(conn)
    connector = _connector(results=[{"a": 1}, {"a": 2}])
    with patch.object(dbt, "PostgreSQLConnector", return_value=connector) as cls:
        out = _run(db, "SELECT a FROM t")
    cls.assert_called_once_with(conn, read_only=True)
    connector.connect.assert_awaited_once()
    connector.execute_query.assert_awaited_once_with("SELECT a FROM t")
    connector.disconnect.assert_awaited_once()
    assert out == {"success": True, "data": [{"a": 1}, {"a": 2}], "row_count": 2}
    db.close.assert_called_once()


def test_elasticsearch_non_list_result_has_zero_row_count():
    conn = SimpleNamespace(database_type=DatabaseConnectionType.ELASTICSEARCH)
    connector = _connector(results={"hits": 3})
    with patch.object(dbt, "ElasticsearchConnector", return_value=connector) as cls:
        out = _run(_db(conn))
    cls.assert_called_once_with(conn)
    assert out == {"success": True, "data": {"hits": 3}, "row_count": 0}


def test_unsupported_database_type():
    out = _run(_db(SimpleNamespace(database_type="ORACLE")))
    assert out["success"] is False
    assert out["error"] == "Unsupported database type: ORACLE"


def test_query_error_still_disconnects():
    conn = SimpleNamespace(database_type=DatabaseConnectionType.POSTGRESQL)
    db = _db(conn)
    connector = _connector(error=RuntimeError("syntax error"))
    with patch.object(dbt, "PostgreSQLConnector", return_value=connector):
        out = _run(db)
    assert out == {"success": False, "error": "syntax error", "data": None, "row_count": 0}
    connector.disconnect.assert_awaited_once()
    db.close.assert_called_once()
