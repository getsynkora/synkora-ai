"""Unit tests for BigQueryConnector (gcloud-aio Job and aiohttp session mocked)."""

import json
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import src.services.database.bigquery_connector as bq
from src.services.database.bigquery_connector import BigQueryConnector, _parse_bq_response

MODULE = "src.services.database.bigquery_connector"

SERVICE_ACCOUNT = {
    "type": "service_account",
    "project_id": "proj",
    "private_key": "KEY",
    "client_email": "sa@proj.iam.gserviceaccount.com",
    "token_uri": "https://evil.example/token",
}

NOT_CONNECTED = {
    "success": False,
    "rows": [],
    "row_count": 0,
    "columns": [],
    "error": "Not connected. Call connect() first.",
}


def _db(params=None, database_name="fallback-proj"):
    conn = MagicMock()
    conn.connection_params = params
    conn.database_name = database_name
    return conn


def _connected(params=None):
    params = {"service_account_json": SERVICE_ACCOUNT, "project_id": "proj", "dataset": "ds"} | (params or {})
    connector = BigQueryConnector(_db(params))
    connector._connected = True
    connector._session = MagicMock(closed=False)
    connector._session.close = AsyncMock()
    connector._service_account_json = dict(SERVICE_ACCOUNT)
    return connector


def _session():
    session = MagicMock(closed=False)
    session.close = AsyncMock()
    return session


def _complete(rows, total=None):
    resp = {
        "jobComplete": True,
        "schema": {"fields": [{"name": "table_name"}]},
        "rows": [{"f": [{"v": r}]} for r in rows],
    }
    if total is not None:
        resp["totalRows"] = total
    return resp


class TestParseResponse:
    def test_rows_and_total(self):
        result = _parse_bq_response(
            {
                "schema": {"fields": [{"name": "id"}, {"name": "name"}]},
                "rows": [{"f": [{"v": "1"}, {"v": "a"}]}, {"f": [{"v": "2"}, {}]}],
                "totalRows": "10",
            }
        )
        assert result == {
            "success": True,
            "rows": [{"id": "1", "name": "a"}, {"id": "2", "name": None}],
            "row_count": 10,
            "columns": ["id", "name"],
        }

    def test_empty_response(self):
        assert _parse_bq_response({}) == {"success": True, "rows": [], "row_count": 0, "columns": []}


class TestInit:
    def test_project_falls_back_to_database_name(self):
        connector = BigQueryConnector(_db(None))
        assert connector._project_id == "fallback-proj"
        assert connector._dataset is None
        assert connector._location is None

    def test_params_take_precedence(self):
        connector = BigQueryConnector(_db({"project_id": "p", "dataset": "d", "location": "EU"}))
        assert (connector._project_id, connector._dataset, connector._location) == ("p", "d", "EU")


class TestConnect:
    async def test_missing_driver(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "gcloud.aio.bigquery", None)
        connector = BigQueryConnector(_db({"service_account_json": SERVICE_ACCOUNT}))
        assert await connector.connect() is False
        assert connector._connected is False

    async def test_requires_service_account(self):
        assert await BigQueryConnector(_db({"project_id": "p"})).connect() is False

    async def test_requires_project(self):
        connector = BigQueryConnector(_db({"service_account_json": SERVICE_ACCOUNT}, database_name=None))
        assert await connector.connect() is False

    async def test_success_pins_token_uri(self):
        connector = BigQueryConnector(_db({"service_account_json": json.dumps(SERVICE_ACCOUNT), "project_id": "p"}))
        session = _session()
        with patch(f"{MODULE}.aiohttp.ClientSession", return_value=session):
            assert await connector.connect() is True
        assert connector._connected is True
        assert connector._session is session
        assert connector._service_account_json["token_uri"] == "https://oauth2.googleapis.com/token"
        assert connector._service_account_json["client_email"] == SERVICE_ACCOUNT["client_email"]

    async def test_invalid_key_closes_session(self):
        connector = BigQueryConnector(_db({"service_account_json": {"type": "external_account"}, "project_id": "p"}))
        session = _session()
        with patch(f"{MODULE}.aiohttp.ClientSession", return_value=session):
            assert await connector.connect() is False
        session.close.assert_awaited_once()
        assert connector._session is None
        assert connector._connected is False

    async def test_disconnect_closes_session(self):
        connector = _connected()
        session = connector._session
        await connector.disconnect()
        session.close.assert_awaited_once()
        assert connector._session is None
        assert connector._connected is False
        assert connector._service_account_json is None

    async def test_disconnect_without_session(self):
        connector = BigQueryConnector(_db({"project_id": "p"}))
        await connector.disconnect()
        assert connector._session is None

    def test_make_job_uses_fresh_service_file(self):
        connector = _connected({"location": "EU"})
        with patch("gcloud.aio.bigquery.Job") as job_cls:
            job = connector._make_job()
        assert job is job_cls.return_value
        kwargs = job_cls.call_args.kwargs
        assert kwargs["project"] == "proj"
        assert kwargs["session"] is connector._session
        assert kwargs["location"] == "EU"
        assert json.loads(kwargs["service_file"].read()) == SERVICE_ACCOUNT


class TestExecuteQuery:
    async def test_not_connected(self):
        assert await BigQueryConnector(_db({"project_id": "p"})).execute_query("SELECT 1") == NOT_CONNECTED

    async def test_fast_path(self):
        connector = _connected({"location": "EU"})
        job = MagicMock()
        job.query = AsyncMock(return_value=_complete(["users"]))
        connector._make_job = MagicMock(return_value=job)
        result = await connector.execute_query("SELECT 1")
        assert result == {"success": True, "rows": [{"table_name": "users"}], "row_count": 1, "columns": ["table_name"]}
        job.query.assert_awaited_once_with({"query": "SELECT 1", "useLegacySql": False, "location": "EU"}, timeout=60)

    async def test_polls_until_complete(self):
        connector = _connected()
        job = MagicMock()
        job.query = AsyncMock(return_value={"jobComplete": False})
        job.get_query_results = AsyncMock(side_effect=[{"jobComplete": False}, _complete(["a"], total="1")])
        connector._make_job = MagicMock(return_value=job)
        with patch(f"{MODULE}.asyncio.sleep", new=AsyncMock()) as sleep:
            result = await connector.execute_query("SELECT slow")
        assert result["success"] is True
        assert result["rows"] == [{"table_name": "a"}]
        assert sleep.await_count == 2
        job.query.assert_awaited_once_with({"query": "SELECT slow", "useLegacySql": False}, timeout=60)

    async def test_times_out(self, monkeypatch):
        monkeypatch.setattr(bq, "_MAX_POLL_TIME", 4)
        connector = _connected()
        job = MagicMock()
        job.query = AsyncMock(return_value={})
        job.get_query_results = AsyncMock(return_value={"jobComplete": False})
        connector._make_job = MagicMock(return_value=job)
        with patch(f"{MODULE}.asyncio.sleep", new=AsyncMock()):
            result = await connector.execute_query("SELECT forever")
        assert result["success"] is False
        assert result["error"] == "Query timed out after 4s"
        assert job.get_query_results.await_count == 2

    async def test_error(self):
        connector = _connected()
        job = MagicMock()
        job.query = AsyncMock(side_effect=RuntimeError("403 access denied"))
        connector._make_job = MagicMock(return_value=job)
        result = await connector.execute_query("SELECT 1")
        assert result == {"success": False, "rows": [], "row_count": 0, "columns": [], "error": "403 access denied"}


class TestTestConnection:
    DETAILS = {"project": "proj", "dataset": "ds", "location": None}

    def _connector(self):
        connector = BigQueryConnector(_db({"project_id": "proj", "dataset": "ds"}))
        connector.disconnect = AsyncMock()
        return connector

    async def test_connect_fails(self):
        connector = self._connector()
        connector.connect = AsyncMock(return_value=False)
        result = await connector.test_connection()
        assert result == {
            "success": False,
            "message": "Failed to establish BigQuery connection",
            "details": self.DETAILS,
        }
        connector.disconnect.assert_awaited_once()

    async def test_query_fails(self):
        connector = self._connector()
        connector.connect = AsyncMock(return_value=True)
        connector.execute_query = AsyncMock(return_value={"success": False, "error": "denied"})
        result = await connector.test_connection()
        assert result == {"success": False, "message": "denied", "details": self.DETAILS}

    async def test_success(self):
        connector = self._connector()
        connector.connect = AsyncMock(return_value=True)
        connector.execute_query = AsyncMock(return_value={"success": True})
        result = await connector.test_connection()
        assert result == {"success": True, "message": "Connection successful", "details": self.DETAILS}
        connector.execute_query.assert_awaited_once_with("SELECT 1 AS alive")
        connector.disconnect.assert_awaited_once()

    async def test_exception(self):
        connector = self._connector()
        connector.connect = AsyncMock(side_effect=RuntimeError("kaboom"))
        result = await connector.test_connection()
        assert result == {"success": False, "message": "Connection test failed: kaboom", "details": self.DETAILS}
        connector.disconnect.assert_awaited_once()


class TestSchema:
    async def test_get_tables_without_dataset(self):
        connector = BigQueryConnector(_db({"project_id": "p"}))
        connector.execute_query = AsyncMock()
        assert await connector.get_tables() == []
        connector.execute_query.assert_not_awaited()

    async def test_get_tables(self):
        connector = _connected()
        connector.execute_query = AsyncMock(
            return_value={"success": True, "rows": [{"table_name": "a"}, {"table_name": ""}, {"table_name": "b"}]}
        )
        assert await connector.get_tables() == ["a", "b"]
        assert "`proj.ds.INFORMATION_SCHEMA.TABLES`" in connector.execute_query.await_args.args[0]

    async def test_get_tables_error(self):
        connector = _connected()
        connector.execute_query = AsyncMock(return_value={"success": False, "error": "x"})
        assert await connector.get_tables() == []

    async def test_get_schema(self):
        connector = _connected()
        connector.get_tables = AsyncMock(return_value=["a", "b"])
        connector.get_table_info = AsyncMock(side_effect=[{"columns": [{"name": "id"}]}, {"success": False}])
        assert await connector.get_schema() == {
            "success": True,
            "tables": [{"name": "a", "columns": [{"name": "id"}]}, {"name": "b", "columns": []}],
        }

    async def test_get_schema_limits_tables(self):
        connector = _connected()
        connector.get_tables = AsyncMock(return_value=[f"t{i}" for i in range(30)])
        connector.get_table_info = AsyncMock(return_value={"columns": []})
        result = await connector.get_schema()
        assert len(result["tables"]) == 20

    async def test_get_schema_error(self):
        connector = _connected()
        connector.get_tables = AsyncMock(side_effect=RuntimeError("nope"))
        assert await connector.get_schema() == {"success": False, "tables": [], "error": "nope"}

    async def test_get_table_info_without_dataset(self):
        connector = BigQueryConnector(_db({"project_id": "p"}))
        assert await connector.get_table_info("t") == {
            "success": False,
            "table_name": "t",
            "columns": [],
            "error": "No dataset configured",
        }

    async def test_get_table_info(self):
        connector = _connected()
        connector.execute_query = AsyncMock(
            return_value={
                "success": True,
                "rows": [
                    {"column_name": "id", "data_type": "INT64", "is_nullable": "NO"},
                    {"column_name": "name", "data_type": "STRING"},
                ],
            }
        )
        assert await connector.get_table_info("users") == {
            "success": True,
            "table_name": "users",
            "columns": [
                {"name": "id", "type": "INT64", "nullable": False},
                {"name": "name", "type": "STRING", "nullable": True},
            ],
        }

    async def test_get_table_info_query_failure(self):
        connector = _connected()
        connector.execute_query = AsyncMock(return_value={"success": False, "error": "bad"})
        assert await connector.get_table_info("t") == {
            "success": False,
            "table_name": "t",
            "columns": [],
            "error": "bad",
        }

    async def test_get_table_info_exception(self):
        connector = _connected()
        connector.execute_query = AsyncMock(side_effect=RuntimeError("crash"))
        result = await connector.get_table_info("t")
        assert result == {"success": False, "table_name": "t", "columns": [], "error": "crash"}


@pytest.mark.parametrize("payload", ["[]", {"type": "authorized_user"}])
def test_safe_service_account_rejects_non_service_keys(payload):
    with pytest.raises(ValueError, match="service account key"):
        bq._safe_service_account(payload)
