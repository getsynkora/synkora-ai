"""Unit tests for DataAnalysisService (file processing and data-source / connection querying)."""

import io
import uuid
import zipfile
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.datastructures import UploadFile

import src.services.data_analysis_service as mod
from src.models.data_source import DataSourceType
from src.services.data_analysis_service import DataAnalysisService, _run_sync, _sanitize_formula

TENANT_ID = uuid.uuid4()
CONN_ID = uuid.uuid4()
CSV_BYTES = b"name,score\nann,1\nbob,3\ncid,\n"


def _upload(data: bytes, filename: str) -> UploadFile:
    return UploadFile(file=io.BytesIO(data), filename=filename, size=len(data))


def _zip_bytes(members: dict[str, bytes], compression=zipfile.ZIP_STORED) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _db_returning(row):
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = row
    db.execute = AsyncMock(return_value=result)
    return db


def _service(row=None):
    storage = MagicMock()
    storage.upload_file = AsyncMock(return_value="stored/path")
    with patch.object(mod, "get_storage_service", return_value=storage):
        return DataAnalysisService(_db_returning(row), TENANT_ID)


class TestModuleHelpers:
    async def test_run_sync_executes_function_with_args(self):
        assert await _run_sync(lambda a, b: a + b, 2, 3) == 5

    @pytest.mark.parametrize("value", ["=SUM(A1)", "+1", "-1", "@cmd"])
    def test_formula_prefixes_are_neutralised(self, value):
        assert _sanitize_formula(value) == "'" + value

    @pytest.mark.parametrize("value", ["plain", 5, None, ""])
    def test_safe_values_untouched(self, value):
        assert _sanitize_formula(value) == value


class TestUploadAndProcessFile:
    async def test_csv_detected_by_extension_and_stored(self):
        service = _service()
        upload = _upload(CSV_BYTES, "data.csv")

        result = await service.upload_and_process_file(upload)

        assert result["success"] is True
        assert result["file_type"] == "csv"
        assert result["delimiter"] == ","
        assert result["statistics"]["rows"] == 3
        assert result["statistics"]["column_names"] == ["name", "score"]
        assert result["statistics"]["missing_values"] == {"name": 0, "score": 1}
        assert result["numeric_statistics"]["score"]["min"] == 1.0
        assert result["numeric_statistics"]["score"]["max"] == 3.0
        assert result["numeric_statistics"]["score"]["mean"] == 2.0
        assert len(result["data_preview"]) == 3
        assert result["file_path"] == "stored/path"
        assert result["file_name"] == "data.csv"
        assert result["file_size"] == len(CSV_BYTES)

        stored_file, stored_path = service.storage.upload_file.await_args.args
        assert stored_file is upload.file
        assert stored_path.startswith(f"data-analysis/{TENANT_ID}/{datetime.now(UTC).year}/")
        assert stored_path.endswith("/data.csv")

    async def test_zip_detected_by_extension(self):
        service = _service()
        result = await service.upload_and_process_file(_upload(_zip_bytes({"a.csv": b"x,y\n1,2\n"}), "bundle.zip"))
        assert result["file_type"] == "zip"
        assert result["files"]["a.csv"]["rows"] == 1

    async def test_zip_detected_from_magic_bytes(self):
        service = _service()
        result = await service.upload_and_process_file(_upload(_zip_bytes({"a.csv": b"x,y\n1,2\n"}), "upload.bin"))
        assert result["success"] is True
        assert result["file_type"] == "zip"

    async def test_unknown_extension_defaults_to_csv(self):
        service = _service()
        result = await service.upload_and_process_file(_upload(b"a;b\n1;2\n3;4\n", "export.txt"))
        assert result["file_type"] == "csv"
        assert result["delimiter"] == ";"

    async def test_unsupported_explicit_type(self):
        service = _service()
        result = await service.upload_and_process_file(_upload(b"x", "a.xlsx"), file_type="xlsx")
        assert result == {"success": False, "message": "Unsupported file type: xlsx"}
        service.storage.upload_file.assert_not_awaited()

    async def test_storage_failure_is_reported(self):
        service = _service()
        service.storage.upload_file.side_effect = RuntimeError("s3 down")
        result = await service.upload_and_process_file(_upload(CSV_BYTES, "data.csv"))
        assert result == {"success": False, "message": "File processing failed: s3 down", "error": "s3 down"}

    async def test_unparseable_csv_reports_failure(self):
        result = await _service()._process_csv_file(_upload(b"", "empty.csv"))
        assert result["success"] is False
        assert result["message"].startswith("CSV processing failed:")


class TestZipSafety:
    @pytest.mark.parametrize("name", ["/etc/passwd", "\\windows\\x.csv", "a/../b.csv", "../x.csv", "a\x00.csv"])
    def test_unsafe_members(self, name):
        assert DataAnalysisService._is_safe_zip_member(name) is False

    @pytest.mark.parametrize("name", ["a.csv", "dir/sub/a.csv", "./a.csv"])
    def test_safe_members(self, name):
        assert DataAnalysisService._is_safe_zip_member(name) is True


class TestProcessZipFile:
    async def test_csv_members_are_summarised_and_unsafe_names_skipped(self):
        content = _zip_bytes(
            {
                "good.csv": b"a,b\n1,2\n3,4\n",
                "broken.csv": b"",
                "notes.txt": b"hello",
                "../evil.csv": b"a\n1\n",
            }
        )
        result = await _service()._process_zip_file(_upload(content, "bundle.zip"))

        assert result["success"] is True
        assert result["file_type"] == "zip"
        assert result["total_files"] == 4
        assert result["csv_files_count"] == 2
        assert result["processed_files"] == 2
        assert result["files"]["good.csv"] == {
            "rows": 2,
            "columns": 2,
            "column_names": ["a", "b"],
            "sample_data": [{"a": 1, "b": 2}, {"a": 3, "b": 4}],
        }
        assert "error" in result["files"]["broken.csv"]
        assert "../evil.csv" not in result["files"]
        assert result["security_warning"] == "1 file(s) with unsafe names were skipped"

    async def test_only_first_ten_csv_files_are_processed(self):
        content = _zip_bytes({f"f{i:02d}.csv": b"a,b\n1,2\n" for i in range(12)})
        result = await _service()._process_zip_file(_upload(content, "bundle.zip"))
        assert result["csv_files_count"] == 12
        assert result["processed_files"] == 10
        assert "security_warning" not in result

    async def test_too_many_files_rejected(self):
        content = _zip_bytes({f"f{i}.txt": b"" for i in range(201)})
        result = await _service()._process_zip_file(_upload(content, "bundle.zip"))
        assert result == {"success": False, "message": "ZIP archive contains too many files (201). Maximum is 200."}

    async def test_suspicious_compression_ratio_rejected(self):
        content = _zip_bytes({"zeros.csv": b"\x00" * 2_000_000}, compression=zipfile.ZIP_DEFLATED)
        result = await _service()._process_zip_file(_upload(content, "bomb.zip"))
        assert result == {
            "success": False,
            "message": "ZIP archive has suspicious compression ratio. Possible zip bomb.",
        }

    async def _run_with_fake_archive(self, member_size):
        info = MagicMock(file_size=member_size)
        archive = MagicMock()
        archive.namelist.return_value = ["big.csv"]
        archive.infolist.return_value = [info]
        archive.getinfo.return_value = info
        zip_cls = MagicMock()
        zip_cls.return_value.__enter__.return_value = archive
        with patch.object(mod.zipfile, "ZipFile", zip_cls):
            result = await _service()._process_zip_file(_upload(b"x" * (1024 * 1024), "big.zip"))
        return result, archive

    async def test_total_uncompressed_size_cap(self):
        result, archive = await self._run_with_fake_archive(513 * 1024 * 1024)
        assert result == {"success": False, "message": "ZIP archive exceeds maximum uncompressed size (512 MB)"}
        archive.open.assert_not_called()

    async def test_oversized_csv_member_is_not_read(self):
        result, archive = await self._run_with_fake_archive(65 * 1024 * 1024)
        assert result["success"] is True
        assert result["files"] == {"big.csv": {"error": "CSV exceeds maximum size (64 MB)"}}
        archive.open.assert_not_called()

    async def test_invalid_archive(self):
        result = await _service()._process_zip_file(_upload(b"not a zip", "bad.zip"))
        assert result["success"] is False
        assert result["message"].startswith("ZIP processing failed:")


def _data_source(ds_type):
    return MagicMock(type=ds_type)


class TestQueryDataSource:
    async def test_not_found(self):
        assert await _service(None).query_data_source(1, {}) == {"success": False, "message": "Data source not found"}

    async def test_datadog_metrics(self):
        data_source = _data_source(DataSourceType.DATADOG)
        service = _service(data_source)
        with patch.object(mod, "DatadogConnector") as connector_cls:
            connector_cls.return_value.fetch_metrics = AsyncMock(return_value={"success": True, "data": 1})
            result = await service.query_data_source(
                1, {"query_type": "metrics", "query": "avg:cpu", "from_time": "f", "to_time": "t"}
            )

        assert result == {"success": True, "data": 1}
        connector_cls.assert_called_once_with(data_source, service.db)
        connector_cls.return_value.fetch_metrics.assert_awaited_once_with(query="avg:cpu", from_time="f", to_time="t")

    async def test_datadog_logs_is_the_default(self):
        service = _service(_data_source(DataSourceType.DATADOG))
        with patch.object(mod, "DatadogConnector") as connector_cls:
            connector_cls.return_value.fetch_logs = AsyncMock(return_value={"success": True})
            result = await service.query_data_source(1, {"query": "status:error"})

        assert result == {"success": True}
        connector_cls.return_value.fetch_logs.assert_awaited_once_with(
            query="status:error", from_time=None, to_time=None, limit=1000
        )

    async def test_databricks(self):
        service = _service(_data_source(DataSourceType.DATABRICKS))
        with patch.object(mod, "DatabricksConnector") as connector_cls:
            connector_cls.return_value.execute_query = AsyncMock(return_value={"success": True, "row_count": 2})
            result = await service.query_data_source(1, {"query": "SELECT 1", "limit": 5})

        assert result == {"success": True, "row_count": 2}
        connector_cls.return_value.execute_query.assert_awaited_once_with(query="SELECT 1", limit=5)

    async def test_docker_logs_for_specific_container(self):
        service = _service(_data_source(DataSourceType.DOCKER_LOGS))
        with patch.object(mod, "DockerLogsConnector") as connector_cls:
            connector_cls.return_value.fetch_logs = AsyncMock(return_value={"success": True})
            result = await service.query_data_source(1, {"container_name": "api", "since": "1h"})

        assert result == {"success": True}
        connector_cls.return_value.fetch_logs.assert_awaited_once_with(
            container_id=None, container_name="api", since="1h", tail=1000
        )

    async def test_docker_logs_for_all_configured_containers(self):
        service = _service(_data_source(DataSourceType.DOCKER_LOGS))
        with patch.object(mod, "DockerLogsConnector") as connector_cls:
            connector_cls.return_value.fetch_all_configured_logs = AsyncMock(return_value={"success": True})
            await service.query_data_source(1, {"tail": 50})

        connector_cls.return_value.fetch_all_configured_logs.assert_awaited_once_with(since=None, tail=50)

    async def test_unsupported_type(self):
        result = await _service(_data_source(DataSourceType.SLACK)).query_data_source(1, {})
        assert result["success"] is False
        assert result["message"].startswith("Query not supported for data source type:")

    async def test_error_rolls_back_session(self):
        service = _service()
        service.db.execute.side_effect = RuntimeError("db gone")
        result = await service.query_data_source(1, {})
        assert result == {"success": False, "message": "Query failed: db gone", "error": "db gone"}
        service.db.rollback.assert_awaited_once()


def _typed(db_type):
    return MagicMock(database_type=db_type, host="h.example.com", port=None)


class TestSingleTypeConnectorsRefuseOtherConnections:
    """SECURITY: the Datadog, Databricks and Docker tools only ever dial a connection of their own type, re-check
    its target before dialling, and (Databricks) refuse statements that write."""

    @pytest.mark.parametrize(
        ("method", "connector"),
        [
            ("query_docker_connection", "DBDockerConnector"),
            ("query_databricks_connection", "DBDatabricksConnector"),
            ("query_datadog_connection", "DBDatadogConnector"),
        ],
    )
    async def test_a_connection_of_another_type_is_not_handed_to_the_connector(self, method, connector):
        service = _service(_typed("DUCKDB"))
        with patch.object(mod, connector) as connector_cls:
            result = await getattr(service, method)(CONN_ID, "SELECT 1")
        assert result == {"success": False, "message": "Database connection not found"}
        connector_cls.assert_not_called()

    @pytest.mark.parametrize(
        ("method", "connector", "kind"),
        [
            ("query_docker_connection", "DBDockerConnector", "DOCKER"),
            ("query_databricks_connection", "DBDatabricksConnector", "DATABRICKS"),
            ("query_datadog_connection", "DBDatadogConnector", "DATADOG"),
        ],
    )
    async def test_a_target_that_is_not_allowed_is_not_dialled(self, method, connector, kind):
        service = _service(_typed(kind))
        with (
            patch.object(mod, connector) as connector_cls,
            patch("src.services.security.url_validator.check_database_target", return_value="blocked") as target,
        ):
            result = await getattr(service, method)(CONN_ID, "SELECT 1")
        assert result == {"success": False, "message": "Connection target is not allowed: blocked"}
        target.assert_called_once_with(kind, "h.example.com", None)
        connector_cls.assert_not_called()

    async def test_databricks_refuses_a_statement_that_writes(self):
        service = _service(_typed("DATABRICKS"))
        with (
            patch.object(mod, "DBDatabricksConnector") as connector_cls,
            patch("src.services.security.url_validator.check_database_target", return_value=None),
        ):
            result = await service.query_databricks_connection(CONN_ID, "DROP TABLE users")
        assert result["success"] is False and "read-only" in result["message"]
        connector_cls.assert_not_called()


class TestQueryDatadogConnection:
    @pytest.fixture(autouse=True)
    def _target_allowed(self):
        with patch("src.services.security.url_validator.check_database_target", return_value=None) as target:
            yield target

    async def test_not_found(self):
        result = await _service(None).query_datadog_connection(CONN_ID, "q")
        assert result == {"success": False, "message": "Database connection not found"}

    async def test_iso_times_are_converted_to_unix(self):
        connection = _typed("DATADOG")
        service = _service(connection)
        with patch.object(mod, "DBDatadogConnector") as connector_cls:
            connector_cls.return_value.execute_query = AsyncMock(return_value={"success": True})
            result = await service.query_datadog_connection(
                CONN_ID, "avg:cpu", from_time="2024-01-01T00:00:00Z", to_time=" 2024-01-01T01:00:00+00:00 "
            )

        assert result == {"success": True}
        connector_cls.assert_called_once_with(database_connection=connection)
        start = int(datetime(2024, 1, 1, tzinfo=UTC).timestamp())
        connector_cls.return_value.execute_query.assert_awaited_once_with(
            query="avg:cpu", params={"from": start, "to": start + 3600}
        )

    @pytest.mark.parametrize(
        ("relative", "seconds"),
        [("now-30s", 30), ("now-30m", 1800), ("now-24h", 86400), ("now-1d", 86400), ("now-1w", 604800)],
    )
    async def test_relative_times(self, relative, seconds):
        service = _service(_typed("DATADOG"))
        with patch.object(mod, "DBDatadogConnector") as connector_cls:
            connector_cls.return_value.execute_query = AsyncMock(return_value={"success": True})
            await service.query_datadog_connection(CONN_ID, "q", from_time=relative, to_time="now")

        params = connector_cls.return_value.execute_query.await_args.kwargs["params"]
        assert abs((params["to"] - params["from"]) - seconds) <= 2
        assert abs(params["to"] - int(datetime.now(UTC).timestamp())) <= 5

    async def test_no_time_range_sends_no_params(self):
        service = _service(_typed("DATADOG"))
        with patch.object(mod, "DBDatadogConnector") as connector_cls:
            connector_cls.return_value.execute_query = AsyncMock(return_value={"success": True})
            await service.query_datadog_connection(CONN_ID, "q")
        connector_cls.return_value.execute_query.assert_awaited_once_with(query="q", params=None)

    async def test_invalid_time_string(self):
        service = _service(_typed("DATADOG"))
        with patch.object(mod, "DBDatadogConnector") as connector_cls:
            connector_cls.return_value.execute_query = AsyncMock()
            result = await service.query_datadog_connection(CONN_ID, "q", from_time="yesterday-ish")

        assert result["success"] is False
        assert result["message"].startswith("Query failed:")
        connector_cls.return_value.execute_query.assert_not_awaited()


class TestQueryDatabricksConnection:
    @pytest.fixture(autouse=True)
    def _target_allowed(self):
        with patch("src.services.security.url_validator.check_database_target", return_value=None) as target:
            yield target

    async def test_not_found(self):
        result = await _service(None).query_databricks_connection(CONN_ID, "SELECT 1")
        assert result == {"success": False, "message": "Database connection not found"}

    @pytest.mark.parametrize(
        ("query", "limit", "expected"),
        [
            ("SELECT 1", 5, "SELECT 1 LIMIT 5"),
            ("SELECT 1", 0, "SELECT 1 LIMIT 1000"),
            ("SELECT 1", 999999, "SELECT 1 LIMIT 1000"),
            ("SELECT 1", "1; DROP TABLE t", "SELECT 1 LIMIT 1000"),
            ("select 1 limit 2", 5, "select 1 limit 2"),
            ("SELECT 1", None, "SELECT 1"),
        ],
    )
    async def test_limit_handling(self, query, limit, expected):
        connection = _typed("DATABRICKS")
        service = _service(connection)
        with patch.object(mod, "DBDatabricksConnector") as connector_cls:
            connector_cls.return_value.execute_query = AsyncMock(return_value={"success": True})
            result = await service.query_databricks_connection(CONN_ID, query, limit=limit)

        assert result == {"success": True}
        connector_cls.assert_called_once_with(database_connection=connection)
        connector_cls.return_value.execute_query.assert_awaited_once_with(query=expected)

    async def test_error(self):
        service = _service(_typed("DATABRICKS"))
        with patch.object(mod, "DBDatabricksConnector", side_effect=RuntimeError("bad creds")):
            result = await service.query_databricks_connection(CONN_ID, "SELECT 1")
        assert result == {"success": False, "message": "Query failed: bad creds", "error": "bad creds"}


class TestQueryDockerConnection:
    @pytest.fixture(autouse=True)
    def _target_allowed(self):
        with patch("src.services.security.url_validator.check_database_target", return_value=None) as target:
            yield target

    async def test_not_found(self):
        result = await _service(None).query_docker_connection(CONN_ID, "containers")
        assert result == {"success": False, "message": "Database connection not found"}

    async def test_success(self):
        connection = _typed("DOCKER")
        service = _service(connection)
        with patch.object(mod, "DBDockerConnector") as connector_cls:
            connector_cls.return_value.execute_query = AsyncMock(return_value={"success": True, "rows": []})
            result = await service.query_docker_connection(CONN_ID, "containers")

        assert result == {"success": True, "rows": []}
        connector_cls.assert_called_once_with(database_connection=connection)
        connector_cls.return_value.execute_query.assert_awaited_once_with(query="containers")

    async def test_error(self):
        service = _service(_typed("DOCKER"))
        with patch.object(mod, "DBDockerConnector", side_effect=RuntimeError("no socket")):
            result = await service.query_docker_connection(CONN_ID, "containers")
        assert result == {"success": False, "message": "Query failed: no socket", "error": "no socket"}


def _connection(db_type):
    return MagicMock(database_type=db_type, host="db.example.com", port=5432, database_path="/data/x.db", tenant_id="t")


@pytest.fixture
def guards():
    """Neutralise the SQL write guard and the SSRF target check; tests override return values as needed."""
    with (
        patch("src.services.agents.internal_tools.database_tools._write_guard_error", return_value=None) as write,
        patch("src.services.security.url_validator.check_database_target", return_value=None) as target,
    ):
        yield MagicMock(write=write, target=target)


# (stored type, connector attribute on the module, expected constructor kwargs beyond the connection)
CONNECT_STYLE_CASES = [
    ("POSTGRESQL", "PostgreSQLConnector", {"read_only": True}),
    ("mysql", "MySQLConnector", {"read_only": True}),
    ("MONGODB", "MongoDBConnector", {}),
    ("SUPABASE", "SupabaseConnector", {}),
    ("BIGQUERY", "BigQueryConnector", {}),
    ("SNOWFLAKE", "SnowflakeConnector", {}),
    ("mssql", "SQLServerConnector", {"read_only": True}),
    ("CLICKHOUSE", "ClickHouseConnector", {"read_only": True}),
    ("DUCKDB", "DuckDBConnector", {}),
]


class TestQueryDatabaseConnection:
    async def test_not_found(self):
        result = await _service(None).query_database_connection(CONN_ID, "SELECT 1")
        assert result == {"success": False, "message": "Database connection not found"}

    @pytest.mark.parametrize(("db_type", "connector_name", "extra_kwargs"), CONNECT_STYLE_CASES)
    async def test_connectors_connect_query_and_disconnect(self, guards, db_type, connector_name, extra_kwargs):
        connection = _connection(db_type)
        service = _service(connection)
        with patch.object(mod, connector_name) as connector_cls:
            connector = connector_cls.return_value
            connector.connect = AsyncMock()
            connector.disconnect = AsyncMock()
            connector.execute_query = AsyncMock(return_value=[{"n": 1}])
            result = await service.query_database_connection(CONN_ID, "SELECT 1", limit=10)

        assert result == {"success": True, "data": [{"n": 1}], "query": "SELECT 1 LIMIT 10"}
        connector_cls.assert_called_once_with(database_connection=connection, **extra_kwargs)
        connector.connect.assert_awaited_once()
        connector.execute_query.assert_awaited_once_with("SELECT 1 LIMIT 10")
        connector.disconnect.assert_awaited_once()

    async def test_sqlite_uses_path_and_tenant(self, guards):
        service = _service(_connection("SQLITE"))
        with patch.object(mod, "SQLiteConnector") as connector_cls:
            connector = connector_cls.return_value
            connector.connect = AsyncMock()
            connector.disconnect = AsyncMock()
            connector.execute_query = AsyncMock(return_value=[])
            result = await service.query_database_connection(CONN_ID, "SELECT 1")

        assert result == {"success": True, "data": [], "query": "SELECT 1"}
        connector_cls.assert_called_once_with(database_path="/data/x.db", tenant_id="t")
        connector.disconnect.assert_awaited_once()

    async def test_elasticsearch_uses_search(self, guards):
        connection = _connection("ELASTICSEARCH")
        service = _service(connection)
        with patch.object(mod, "ElasticsearchConnector") as connector_cls:
            connector_cls.return_value.search = AsyncMock(return_value={"hits": []})
            result = await service.query_database_connection(CONN_ID, '{"query": {}}')

        assert result["data"] == {"hits": []}
        connector_cls.assert_called_once_with(database_connection=connection)
        connector_cls.return_value.search.assert_awaited_once_with('{"query": {}}')

    async def test_write_statement_blocked_before_any_connection(self, guards):
        guards.write.return_value = "Only read-only queries are allowed"
        service = _service(_connection("POSTGRESQL"))
        with patch.object(mod, "PostgreSQLConnector") as connector_cls:
            result = await service.query_database_connection(CONN_ID, "DROP TABLE users")

        assert result == {"success": False, "message": "Only read-only queries are allowed"}
        guards.write.assert_called_once_with("POSTGRESQL", "DROP TABLE users")
        guards.target.assert_not_called()
        connector_cls.assert_not_called()

    async def test_disallowed_target_blocked(self, guards):
        guards.target.return_value = "private address"
        service = _service(_connection("POSTGRESQL"))
        with patch.object(mod, "PostgreSQLConnector") as connector_cls:
            result = await service.query_database_connection(CONN_ID, "SELECT 1")

        assert result == {"success": False, "message": "Connection target is not allowed: private address"}
        guards.target.assert_called_once_with("POSTGRESQL", "db.example.com", 5432)
        connector_cls.assert_not_called()

    @pytest.mark.parametrize(
        ("query", "limit", "expected"),
        [
            ("SELECT 1", 0, "SELECT 1 LIMIT 1000"),
            ("SELECT 1", 10001, "SELECT 1 LIMIT 1000"),
            ("SELECT 1", "7", "SELECT 1 LIMIT 1000"),
            ("select 1 limit 3", 50, "select 1 limit 3"),
        ],
    )
    async def test_limit_is_sanitised(self, guards, query, limit, expected):
        service = _service(_connection("DUCKDB"))
        with patch.object(mod, "DuckDBConnector") as connector_cls:
            connector = connector_cls.return_value
            connector.connect = AsyncMock()
            connector.disconnect = AsyncMock()
            connector.execute_query = AsyncMock(return_value=[])
            result = await service.query_database_connection(CONN_ID, query, limit=limit)

        assert result["query"] == expected

    async def test_unsupported_database_type(self, guards):
        result = await _service(_connection("ORACLE")).query_database_connection(CONN_ID, "SELECT 1")
        assert result == {"success": False, "message": "Query not supported for database type: ORACLE"}

    async def test_connector_error(self, guards):
        service = _service(_connection("POSTGRESQL"))
        with patch.object(mod, "PostgreSQLConnector") as connector_cls:
            connector_cls.return_value.connect = AsyncMock(side_effect=RuntimeError("refused"))
            result = await service.query_database_connection(CONN_ID, "SELECT 1")
        assert result == {"success": False, "message": "Query failed: refused", "error": "refused"}
