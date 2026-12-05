"""Coverage tests for src/services/agents/internal_tools/data_pipeline_tools.py."""

import sys
import types
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.services.agents.internal_tools import data_pipeline_tools as dp
from src.services.agents.internal_tools.data_pipeline_tools import query_database_to_s3

DB_TOOLS = "src.services.agents.internal_tools.database_tools"
S3 = "src.services.storage.s3_storage.get_s3_storage"


def _connection(db_type="MYSQL", status="active"):
    return SimpleNamespace(id=uuid4(), name="Warehouse", database_type=db_type, status=status)


def _ctx(connection, allowed=None, tenant_id=None):
    db = MagicMock()
    db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=connection)))
    conn_id = str(connection.id) if connection else str(uuid4())
    ctx = SimpleNamespace(
        db_session=db,
        tenant_id=tenant_id or str(uuid4()),
        allowed_database_connections=[conn_id] if allowed is None else allowed,
    )
    return ctx, conn_id


def _s3():
    s3 = MagicMock()
    s3.bucket_name = "bucket"
    s3.upload_file.return_value = {"bucket": "bucket", "url": "s3://bucket/out.csv"}
    s3.generate_presigned_url.return_value = "https://signed/out.csv"
    return s3


class TestHelpers:
    def test_sql_value_list_escapes(self):
        assert dp._sql_value_list([1, None, "O'Brien", 2.5]) == "1, NULL, 'O''Brien', 2.5"

    def test_resolve_output_key_default_and_prefix_stripping(self):
        assert dp._resolve_output_key("analysis/t1/out.csv", "t1") == "analysis/t1/out.csv"
        assert dp._resolve_output_key("/analysis/other.csv", "t1") == "analysis/t1/other.csv"
        generated = dp._resolve_output_key(None, "t1")
        assert generated.startswith("analysis/t1/")
        assert generated.endswith("_results.csv")

    @pytest.mark.parametrize("bad", ["../x.csv", "a b.csv", "a//b.csv", "analysis/"])
    def test_resolve_output_key_rejects_unsafe(self, bad):
        with pytest.raises(ValueError, match="output_s3_key"):
            dp._resolve_output_key(bad, "t1")


class _FakeDuckConn:
    def __init__(self, values):
        self.statements = []
        self.closed = False
        self._values = values

    def execute(self, sql):
        self.statements.append(sql)
        return self

    def fetchdf(self):
        return {"user_id": SimpleNamespace(tolist=lambda: self._values)}

    def close(self):
        self.closed = True


class TestDuckdbReadColumn:
    @pytest.fixture
    def fake_duckdb(self, monkeypatch):
        conn = _FakeDuckConn([1, 2, 3])
        module = types.ModuleType("duckdb")
        module.connect = MagicMock(return_value=conn)
        monkeypatch.setitem(sys.modules, "duckdb", module)
        return conn

    async def test_configures_credentials_and_custom_endpoint(self, fake_duckdb, monkeypatch):
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AK'1")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
        monkeypatch.setenv("AWS_REGION", "eu-west-1")
        monkeypatch.setenv("AWS_ENDPOINT_URL", "http://minio:9000/")

        values = await dp._duckdb_read_column("s3://bucket/data/users.parquet", "user_id")

        assert values == [1, 2, 3]
        statements = fake_duckdb.statements
        assert "SET s3_access_key_id='AK''1'" in statements
        assert "SET s3_secret_access_key='secret'" in statements
        assert "SET s3_region='eu-west-1'" in statements
        assert "SET s3_endpoint='minio:9000'" in statements
        assert "SET s3_use_ssl=false" in statements
        assert "SET disabled_filesystems='LocalFileSystem'" in statements
        assert "read_parquet('s3://bucket/data/users.parquet')" in statements[-1]
        assert fake_duckdb.closed is True

    @pytest.mark.parametrize(
        ("url", "read_fn"),
        [("s3://b/x.JSONL", "read_json_auto"), ("s3://b/x.json", "read_json_auto"), ("s3://b/x.csv", "read_csv_auto")],
    )
    async def test_reader_chosen_by_extension_without_credentials(self, fake_duckdb, monkeypatch, url, read_fn):
        for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_ENDPOINT_URL"):
            monkeypatch.delenv(name, raising=False)

        await dp._duckdb_read_column(url, "user_id")

        assert f"{read_fn}('{url}')" in fake_duckdb.statements[-1]
        assert not any(s.startswith("SET s3_") for s in fake_duckdb.statements)


class TestQueryDatabaseToS3Guards:
    async def test_requires_runtime_context(self):
        result = await query_database_to_s3(str(uuid4()), "SELECT 1")
        assert result == {"success": False, "error": "Runtime context not available"}

    async def test_dict_context_missing_session(self):
        config = {"_runtime_context": {"db_session": None, "tenant_id": "t"}}
        result = await query_database_to_s3(str(uuid4()), "SELECT 1", config=config)
        assert result == {"success": False, "error": "Runtime context incomplete (missing db_session or tenant_id)"}

    async def test_object_context_missing_tenant(self):
        ctx = SimpleNamespace(db_session=MagicMock(), tenant_id=None)
        result = await query_database_to_s3(str(uuid4()), "SELECT 1", config={"_runtime_context": ctx})
        assert result["error"] == "Runtime context incomplete (missing db_session or tenant_id)"

    async def test_no_connections_attached(self):
        ctx, conn_id = _ctx(_connection(), allowed=[])
        result = await query_database_to_s3(conn_id, "SELECT 1", config={"_runtime_context": ctx})
        assert result["success"] is False
        assert "No database connections are attached" in result["error"]
        ctx.db_session.execute.assert_not_awaited()

    async def test_connection_not_attached(self):
        ctx, conn_id = _ctx(_connection(), allowed=[str(uuid4())])
        result = await query_database_to_s3(conn_id, "SELECT 1", config={"_runtime_context": ctx})
        assert f"Connection '{conn_id}' is not attached to this agent" in result["error"]
        ctx.db_session.execute.assert_not_awaited()

    async def test_connection_not_found(self):
        ctx, conn_id = _ctx(None)
        result = await query_database_to_s3(conn_id, "SELECT 1", config={"_runtime_context": ctx})
        assert result == {"success": False, "error": f"Database connection not found: {conn_id}"}

    async def test_connection_inactive(self):
        ctx, conn_id = _ctx(_connection(status="error"))
        result = await query_database_to_s3(conn_id, "SELECT 1", config={"_runtime_context": ctx})
        assert result == {"success": False, "error": "Database connection is not active: error"}

    async def test_batch_mode_requires_placeholder(self):
        ctx, conn_id = _ctx(_connection())
        result = await query_database_to_s3(
            conn_id,
            "SELECT * FROM t LIMIT 5",
            filter_from_s3_url="uploads/u.csv",
            filter_column="user_id",
            config={"_runtime_context": ctx},
        )
        assert result["success"] is False
        assert "{values} placeholder" in result["error"]

    async def test_write_query_rejected(self):
        ctx, conn_id = _ctx(_connection())
        result = await query_database_to_s3(conn_id, "DELETE FROM t", config={"_runtime_context": ctx})
        assert result["success"] is False
        assert result["error"]

    async def test_invalid_output_key(self):
        ctx, conn_id = _ctx(_connection())
        with patch(S3, return_value=_s3()):
            result = await query_database_to_s3(
                conn_id, "SELECT 1", output_s3_key="../../etc/passwd", config={"_runtime_context": ctx}
            )
        assert result["success"] is False
        assert result["error"].startswith("Invalid storage location:")


class TestQueryDatabaseToS3Direct:
    async def test_direct_query_uploads_csv(self):
        ctx, conn_id = _ctx(_connection("POSTGRESQL"))
        s3 = _s3()
        pg = AsyncMock(return_value={"success": True, "data": [{"id": 1, "name": "a"}, {"id": 2, "name": "b"}]})
        with patch(S3, return_value=s3), patch(f"{DB_TOOLS}._execute_postgresql_query", pg):
            result = await query_database_to_s3(
                conn_id, "SELECT id, name FROM t LIMIT 2", output_s3_key="out.csv", config={"_runtime_context": ctx}
            )

        assert result["success"] is True
        assert result["row_count"] == 2
        # Columns are inferred from the first row when the connector reports none
        assert result["columns"] == ["id", "name"]
        assert result["s3_key"] == f"analysis/{ctx.tenant_id}/out.csv"
        assert result["presigned_url"] == "https://signed/out.csv"
        assert result["s3_uri"] == "s3://bucket/out.csv"
        assert "batches_run" not in result
        upload = s3.upload_file.call_args.kwargs
        assert upload["file_content"].decode().splitlines() == ["id,name", "1,a", "2,b"]
        assert upload["content_type"] == "text/csv"
        s3.generate_presigned_url.assert_called_once_with(key=result["s3_key"], expiration=86400 * 7)

    async def test_direct_query_failure_is_returned(self):
        ctx, conn_id = _ctx(_connection())
        s3 = _s3()
        failed = {"success": False, "error": "table missing"}
        with patch(S3, return_value=s3), patch(f"{DB_TOOLS}._execute_generic_query", AsyncMock(return_value=failed)):
            result = await query_database_to_s3(conn_id, "SELECT 1", config={"_runtime_context": ctx})
        assert result == failed
        s3.upload_file.assert_not_called()

    async def test_upload_failure(self):
        ctx, conn_id = _ctx(_connection())
        s3 = _s3()
        s3.upload_file.side_effect = RuntimeError("access denied")
        ok = {"success": True, "rows": [{"a": 1}], "columns": ["a"]}
        with patch(S3, return_value=s3), patch(f"{DB_TOOLS}._execute_generic_query", AsyncMock(return_value=ok)):
            result = await query_database_to_s3(conn_id, "SELECT 1", config={"_runtime_context": ctx})
        assert result == {"success": False, "error": "Failed to upload results to S3: access denied"}


class TestQueryDatabaseToS3Batched:
    QUERY = "SELECT user_id, total FROM orders WHERE user_id IN ({values}) LIMIT 1000"

    async def _run(self, ctx, conn_id, s3, **patches):
        with patch(S3, return_value=s3), patch.multiple(dp, **patches):
            return await query_database_to_s3(
                conn_id,
                self.QUERY,
                filter_from_s3_url="uploads/users.csv",
                filter_column="user_id",
                batch_size=1,  # clamped up to the minimum of 50
                config={"_runtime_context": ctx},
            )

    async def test_foreign_bucket_rejected(self):
        ctx, conn_id = _ctx(_connection())
        with patch(S3, return_value=_s3()):
            result = await query_database_to_s3(
                conn_id,
                self.QUERY,
                filter_from_s3_url="s3://someone-else/users.csv",
                filter_column="user_id",
                config={"_runtime_context": ctx},
            )
        assert result["success"] is False
        assert result["error"].startswith("Invalid storage location:")

    async def test_filter_file_read_failure(self):
        ctx, conn_id = _ctx(_connection())
        result = await self._run(
            ctx, conn_id, _s3(), _duckdb_read_column=AsyncMock(side_effect=RuntimeError("no such column"))
        )
        assert result == {"success": False, "error": "Failed to read 'user_id' from S3 file: no such column"}

    async def test_empty_filter_column(self):
        ctx, conn_id = _ctx(_connection())
        read = AsyncMock(return_value=[])
        result = await self._run(ctx, conn_id, _s3(), _duckdb_read_column=read)
        assert result["success"] is False
        assert "Column 'user_id' is empty or not found" in result["error"]
        # The filter file is resolved inside the tenant's own storage
        assert read.await_args.args[0] == f"s3://bucket/tenants/{ctx.tenant_id}/uploads/users.csv"

    async def test_batches_accumulate_and_failed_batches_are_skipped(self):
        ctx, conn_id = _ctx(_connection())
        s3 = _s3()
        values = list(range(120))  # 3 batches of 50/50/20
        generic = AsyncMock(
            side_effect=[
                {"success": True, "data": [{"user_id": 1, "total": 5}], "columns": ["user_id", "total"]},
                {"success": False, "error": "timeout"},
                {"success": True, "rows": [{"user_id": 101, "total": 9}]},
            ]
        )
        with patch(f"{DB_TOOLS}._execute_generic_query", generic):
            result = await self._run(ctx, conn_id, s3, _duckdb_read_column=AsyncMock(return_value=values))

        assert result["success"] is True
        assert result["batches_run"] == 2
        assert result["row_count"] == 2
        assert result["columns"] == ["user_id", "total"]
        assert generic.await_count == 3
        first_sql = generic.await_args_list[0].args[1]
        assert "IN (0, 1, 2," in first_sql
        assert "{values}" not in first_sql
        last_sql = generic.await_args_list[2].args[1]
        assert "IN (100, 101," in last_sql
        csv_lines = s3.upload_file.call_args.kwargs["file_content"].decode().splitlines()
        assert csv_lines == ["user_id,total", "1,5", "101,9"]

    async def test_unsafe_substituted_query_is_blocked(self):
        ctx, conn_id = _ctx(_connection())
        generic = AsyncMock()
        guard = MagicMock(side_effect=[None, "multiple statements"])
        with patch(f"{DB_TOOLS}._execute_generic_query", generic), patch(f"{DB_TOOLS}._write_guard_error", guard):
            result = await self._run(ctx, conn_id, _s3(), _duckdb_read_column=AsyncMock(return_value=["a"]))

        assert result == {"success": False, "error": "Filter values produced an unsafe query: multiple statements"}
        generic.assert_not_awaited()
