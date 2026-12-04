"""query_database_to_s3 may only read the tenant's own S3 objects and only write under analysis/<tenant>/."""

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.services.agents.internal_tools import data_pipeline_tools as dp

pytestmark = pytest.mark.unit

TENANT = "11111111-1111-1111-1111-111111111111"
OTHER = "22222222-2222-2222-2222-222222222222"


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example/x.csv",
        "http://169.254.169.254/latest/meta-data",
        "file:///etc/passwd",
        "/etc/passwd",
        "s3://other-bucket/data-uploads/x.csv",
        f"s3://bkt/data-uploads/{OTHER}/2026/01/01/x.csv",
        f"s3://bkt/tenants/{OTHER}/x.csv",
        f"s3://bkt/data-uploads/{TENANT}/x.csv') ; SELECT 1 --",
        f"s3://bkt/data-uploads/{TENANT}/../{OTHER}/x.csv",
    ],
)
def test_filter_url_rejects_foreign_or_unsafe(url):
    with pytest.raises(ValueError):
        dp._resolve_filter_s3_url(url, "bkt", TENANT)


def test_filter_url_accepts_own_upload_and_relative():
    key = f"data-uploads/{TENANT}/2026/05/19/abc_sales.csv"
    assert dp._resolve_filter_s3_url(f"s3://bkt/{key}", "bkt", TENANT) == f"s3://bkt/{key}"
    assert (
        dp._resolve_filter_s3_url("reports/users.csv", "bkt", TENANT) == f"s3://bkt/tenants/{TENANT}/reports/users.csv"
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("results.csv", f"analysis/{TENANT}/results.csv"),
        ("analysis/results.csv", f"analysis/{TENANT}/results.csv"),
        (f"analysis/{TENANT}/r.csv", f"analysis/{TENANT}/r.csv"),
        (f"analysis/{OTHER}/r.csv", f"analysis/{TENANT}/{OTHER}/r.csv"),
    ],
)
def test_output_key_forced_under_tenant(value, expected):
    key = dp._resolve_output_key(value, TENANT)
    if expected is None:
        assert key.startswith(f"analysis/{TENANT}/")
    else:
        assert key == expected


@pytest.mark.parametrize("value", ["../x.csv", "a/../../b.csv", "x y.csv", "a\\b.csv"])
def test_output_key_rejects_traversal(value):
    with pytest.raises(ValueError):
        dp._resolve_output_key(value, TENANT)


def _ctx():
    conn = MagicMock(status="active", database_type="POSTGRESQL")
    session = AsyncMock()
    session.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=conn)))
    cid = str(uuid4())
    rc = MagicMock(db_session=session, tenant_id=TENANT, allowed_database_connections=[cid])
    return cid, {"_runtime_context": rc}


@pytest.mark.asyncio
async def test_tool_rejects_foreign_filter_url_before_reading():
    cid, config = _ctx()
    s3 = MagicMock(bucket_name="bkt")
    with (
        patch("src.services.storage.s3_storage.get_s3_storage", return_value=s3),
        patch.object(dp, "_duckdb_read_column", AsyncMock()) as reader,
    ):
        result = await dp.query_database_to_s3(
            cid,
            "SELECT * FROM t WHERE id IN ({values})",
            filter_from_s3_url="http://169.254.169.254/x.csv",
            filter_column="id",
            config=config,
        )
    assert result["success"] is False
    reader.assert_not_called()


@pytest.mark.asyncio
async def test_tool_rejects_write_query():
    cid, config = _ctx()
    with patch("src.services.storage.s3_storage.get_s3_storage", return_value=MagicMock(bucket_name="bkt")):
        result = await dp.query_database_to_s3(cid, "/**/DELETE FROM users", config=config)
    assert result["success"] is False


@pytest.mark.asyncio
async def test_tool_reads_own_upload_and_writes_tenant_prefix():
    cid, config = _ctx()
    s3 = MagicMock(bucket_name="bkt")
    s3.upload_file.return_value = {"bucket": "bkt", "url": "s3://bkt/x"}
    s3.generate_presigned_url.return_value = "https://signed"
    key = f"data-uploads/{TENANT}/2026/05/19/abc_users.csv"
    with (
        patch("src.services.storage.s3_storage.get_s3_storage", return_value=s3),
        patch.object(dp, "_duckdb_read_column", AsyncMock(return_value=[1, 2])) as reader,
        patch(
            "src.services.agents.internal_tools.database_tools._execute_postgresql_query",
            AsyncMock(return_value={"success": True, "data": [{"id": 1}], "columns": ["id"]}),
        ),
    ):
        result = await dp.query_database_to_s3(
            cid,
            "SELECT * FROM t WHERE id IN ({values})",
            output_s3_key="analysis/out.csv",
            filter_from_s3_url=f"s3://bkt/{key}",
            filter_column="id",
            config=config,
        )
    assert result["success"] is True, result
    reader.assert_awaited_once_with(f"s3://bkt/{key}", "id")
    assert result["s3_key"] == f"analysis/{TENANT}/out.csv"


def test_duckdb_session_cannot_read_local_files(tmp_path):
    import asyncio

    f = tmp_path / "x.csv"
    f.write_text("id\n1\n")
    with pytest.raises(Exception, match="(?i)disabled|permission"):
        asyncio.run(dp._duckdb_read_column(str(f), "id"))
