"""Additional coverage tests for file_analysis_tools (staging, export and error paths)."""

import io
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pandas as pd
import pytest

from src.services.agents.internal_tools import file_analysis_tools as fa

MOD = "src.services.agents.internal_tools.file_analysis_tools"
EMPTY = {"rows": [], "columns": [], "row_count": 0, "truncated": False}


def _storage(body, bucket="bucket"):
    storage = MagicMock()
    storage.bucket_name = bucket
    storage.s3_client.get_object.return_value = {"Body": body}
    return storage


class TestValidators:
    def test_s3_url_unsupported_characters(self):
        assert fa._validate_s3_url("s3://bucket/a'b.csv") == "s3_url contains unsupported characters"
        assert fa._validate_s3_url("s3://bucket/a.csv?versionId=1") == "s3_url contains unsupported characters"
        assert fa._validate_s3_url("s3://bucket/a.csv") is None

    def test_query_size_and_comments(self):
        url = "s3://bucket/a.csv"
        assert fa._validate_query("x" * 40000, url) == "Analysis query exceeds size limit"
        assert fa._validate_query(f"SELECT * FROM read_csv_auto('{url}') -- hi", url) == (
            "SQL comments are not supported in file analysis"
        )
        assert fa._validate_query(f"SELECT * FROM read_csv_auto('{url}')", url) is None


class TestQueryLocalDataset:
    def test_only_single_select_allowed(self, tmp_path):
        path = tmp_path / "dataset"
        path.write_text("a\n1\n")
        url = "s3://bucket/a.csv"
        with pytest.raises(ValueError, match="Only one SELECT statement is allowed"):
            fa._query_local_dataset(f"SELECT * FROM read_csv_auto('{url}'); SELECT 2", url, str(path))
        with pytest.raises(ValueError, match="Only one SELECT statement is allowed"):
            fa._query_local_dataset(f"CREATE TABLE t AS SELECT * FROM read_csv_auto('{url}')", url, str(path))


class TestRunDuckdbQuery:
    async def test_stages_object_and_queries_it(self):
        tenant = uuid4()
        url = f"s3://bucket/data-uploads/{tenant}/sales.csv"
        body = io.BytesIO(b"category,amount\nA,1\nB,2\nA,3\n")
        storage = _storage(body)
        with patch("src.services.storage.s3_storage.get_s3_storage", return_value=storage):
            df = await fa._run_duckdb_query(
                f"SELECT category, SUM(amount) AS total FROM read_csv_auto('{url}') GROUP BY category ORDER BY category",
                url,
                tenant,
            )
        assert list(df.columns) == ["category", "total"]
        assert df.to_dict(orient="records") == [{"category": "A", "total": 4}, {"category": "B", "total": 2}]
        storage.s3_client.get_object.assert_called_once_with(Bucket="bucket", Key=f"data-uploads/{tenant}/sales.csv")
        assert body.closed

    async def test_rejects_other_tenants_file(self):
        url = f"s3://bucket/tenants/{uuid4()}/sales.csv"
        storage = _storage(io.BytesIO(b""))
        with (
            patch("src.services.storage.s3_storage.get_s3_storage", return_value=storage),
            pytest.raises(ValueError, match="does not belong to the current tenant"),
        ):
            await fa._run_duckdb_query(f"SELECT * FROM read_csv_auto('{url}')", url, uuid4())
        storage.s3_client.get_object.assert_not_called()

    async def test_rejects_oversized_input(self):
        class HugeChunk:
            def __len__(self):
                return 65 * 1024 * 1024

        tenant = uuid4()
        url = f"s3://bucket/tenants/{tenant}/big.csv"
        body = MagicMock()
        body.read.return_value = HugeChunk()
        with (
            patch("src.services.storage.s3_storage.get_s3_storage", return_value=_storage(body)),
            pytest.raises(ValueError, match="Analysis input exceeds 64 MiB"),
        ):
            await fa._run_duckdb_query(f"SELECT * FROM read_csv_auto('{url}')", url, tenant)
        body.close.assert_called_once()

    async def test_busy_when_no_slot_available(self):
        tenant = uuid4()
        url = f"s3://bucket/tenants/{tenant}/a.csv"
        slots = MagicMock()
        slots.acquire.return_value = False
        storage = _storage(io.BytesIO(b""))
        with (
            patch("src.services.storage.s3_storage.get_s3_storage", return_value=storage),
            patch(f"{MOD}._ANALYSIS_SLOTS", slots),
            pytest.raises(ValueError, match="File analysis is busy"),
        ):
            await fa._run_duckdb_query(f"SELECT * FROM read_csv_auto('{url}')", url, tenant)
        slots.acquire.assert_called_once_with(timeout=15)
        slots.release.assert_not_called()
        storage.s3_client.get_object.assert_not_called()


class TestQueryFileWithDuckdb:
    URL = "s3://bucket/data-uploads/t/file.csv"
    QUERY = f"SELECT * FROM read_csv_auto('{URL}')"

    async def test_requires_tenant_context(self):
        result = await fa.query_file_with_duckdb(self.URL, self.QUERY)
        assert result == {"success": False, "error": "Verified tenant context is required", **EMPTY}
        result = await fa.query_file_with_duckdb(
            self.URL, self.QUERY, config={"_runtime_context": SimpleNamespace(tenant_id=None)}
        )
        assert result["error"] == "Verified tenant context is required"

    async def test_duckdb_not_installed(self):
        rc = SimpleNamespace(tenant_id=uuid4())
        with patch(f"{MOD}._run_duckdb_query", AsyncMock(side_effect=ImportError("duckdb"))):
            result = await fa.query_file_with_duckdb(self.URL, self.QUERY, config={"_runtime_context": rc})
        assert result == {"success": False, "error": "duckdb is not installed on this server", **EMPTY}

    async def test_export_to_relative_workspace_path(self, tmp_path):
        rc = SimpleNamespace(tenant_id=uuid4())
        df = pd.DataFrame([{"a": 1, "b": "x"}, {"a": 2, "b": "y"}])
        with patch(f"{MOD}._run_duckdb_query", AsyncMock(return_value=df)):
            result = await fa.query_file_with_duckdb(
                self.URL,
                self.QUERY,
                output_path="exports/out.csv",
                config={"workspace_path": str(tmp_path)},
                runtime_context=rc,
            )
        expected = os.path.join(str(tmp_path), "exports", "out.csv")
        assert result["success"] is True
        assert result["output_path"] == expected
        assert result["row_count"] == 2
        assert result["truncated"] is False
        assert result["columns"] == ["a", "b"]
        assert "file_path='exports/out.csv'" in result["message"]
        assert "rows" not in result
        assert pd.read_csv(expected).to_dict(orient="records") == [{"a": 1, "b": "x"}, {"a": 2, "b": "y"}]

    async def test_export_to_absolute_path_truncates(self, tmp_path):
        rc = SimpleNamespace(tenant_id=uuid4())
        df = pd.DataFrame({"n": range(fa.MAX_ROWS + 1)})
        target = str(tmp_path / "big.csv")
        with patch(f"{MOD}._run_duckdb_query", AsyncMock(return_value=df)):
            result = await fa.query_file_with_duckdb(
                self.URL, self.QUERY, output_path=target, config={"workspace_path": str(tmp_path)}, runtime_context=rc
            )
        assert result["output_path"] == target
        assert result["row_count"] == fa.MAX_ROWS
        assert result["truncated"] is True
        assert len(pd.read_csv(target)) == fa.MAX_ROWS

    async def test_export_outside_workspace_rejected(self, tmp_path):
        rc = SimpleNamespace(tenant_id=uuid4())
        df = pd.DataFrame([{"a": 1}])
        with patch(f"{MOD}._run_duckdb_query", AsyncMock(return_value=df)):
            result = await fa.query_file_with_duckdb(
                self.URL,
                self.QUERY,
                output_path="/somewhere/else/out.csv",
                config={"workspace_path": str(tmp_path)},
                runtime_context=rc,
            )
        assert result["success"] is False
        assert "outside the workspace directory" in result["error"]
        assert result["rows"] == []

    async def test_inline_rows_fall_back_to_strings_when_json_fails(self):
        rc = SimpleNamespace(tenant_id=uuid4())
        df = pd.DataFrame([{"a": 1, "b": 2.5}])
        with (
            patch(f"{MOD}._run_duckdb_query", AsyncMock(return_value=df)),
            patch("json.dumps", side_effect=TypeError("not serializable")),
        ):
            result = await fa.query_file_with_duckdb(self.URL, self.QUERY, runtime_context=rc)
        assert result["success"] is True
        assert result["rows"] == [{"a": "1", "b": "2.5"}]
        assert result["row_count"] == 1
