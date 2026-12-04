"""Additional coverage tests for the data analysis controller."""

import uuid
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.controllers import data_analysis as da_module
from src.controllers.data_analysis import router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id

MOD = "src.controllers.data_analysis"
BASE = "/api/v1/data-analysis"


@pytest.fixture
def ctx():
    app = FastAPI()
    app.include_router(router)
    tenant_id = uuid.uuid4()
    db = AsyncMock()

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: tenant_id
    app.dependency_overrides[get_current_account] = lambda: MagicMock()
    return SimpleNamespace(client=TestClient(app), tenant_id=tenant_id, db=db)


def test_oversized_download_token_rejected():
    assert da_module._verify_download_token("a" * 4097, uuid.uuid4()) is None


class _HugeChunk(bytes):
    """A chunk that reports a length above the upload limit without allocating it."""

    def __len__(self):
        return 101 * 1024 * 1024


class TestUpload:
    async def test_upload_over_limit_is_413(self):
        file = MagicMock()
        file.filename = "big.csv"
        file.read = AsyncMock(side_effect=[_HugeChunk(b"x"), b""])
        with (
            patch(f"{MOD}.DataAnalysisService") as svc_cls,
            pytest.raises(HTTPException) as exc,
        ):
            await da_module.upload_analysis_file(
                file=file, file_type="auto", db=AsyncMock(), current_account=MagicMock(), tenant_id=uuid.uuid4()
            )
        assert exc.value.status_code == 413
        svc_cls.assert_not_called()

    def test_security_validation_failure(self, ctx):
        with (
            patch("src.services.security.file_security.FileSecurityService") as sec_cls,
            patch(f"{MOD}.DataAnalysisService") as svc_cls,
        ):
            sec_cls.return_value.validate_file.return_value = {"is_valid": False, "errors": ["bad magic", "macro"]}
            resp = ctx.client.post(
                f"{BASE}/upload-file", files={"file": ("data.csv", BytesIO(b"a,b\n1,2"), "text/csv")}
            )
        assert resp.status_code == 400
        assert resp.json()["detail"] == "File rejected: bad magic; macro"
        svc_cls.assert_not_called()

    def test_unexpected_error_is_500(self, ctx):
        with (
            patch("src.services.security.file_security.FileSecurityService") as sec_cls,
            patch(f"{MOD}.DataAnalysisService") as svc_cls,
        ):
            sec_cls.return_value.validate_file.return_value = {"is_valid": True}
            svc_cls.return_value.upload_and_process_file = AsyncMock(side_effect=RuntimeError("disk full"))
            resp = ctx.client.post(
                f"{BASE}/upload-file", files={"file": ("data.csv", BytesIO(b"a,b\n1,2"), "text/csv")}
            )
        assert resp.status_code == 500


def test_query_data_source_exception_returns_failure_body(ctx):
    with patch(f"{MOD}.DataAnalysisService") as svc_cls:
        svc_cls.return_value.query_data_source = AsyncMock(side_effect=RuntimeError("boom"))
        resp = ctx.client.post(f"{BASE}/query-data-source", json={"data_source_id": 1, "query_params": {}})
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is False
    assert body["message"] == body["error"]
    assert body["message"]


def test_export_exception_returns_failure_body(ctx):
    with patch(f"{MOD}.ReportExportService") as svc_cls:
        svc_cls.return_value.export_report = AsyncMock(side_effect=RuntimeError("boom"))
        resp = ctx.client.post(f"{BASE}/export-report", json={"data": [{"a": 1}], "format": "csv"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is False
    assert body["message"]
    assert body.get("download_url") is None


class TestDownload:
    def test_invalid_token(self, ctx):
        resp = ctx.client.get(f"{BASE}/download?token=garbage")
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid or expired download token"

    def test_unknown_storage_backend(self, ctx):
        with (
            patch(f"{MOD}._verify_download_token", return_value="reports/t/file.csv"),
            patch(f"{MOD}.storage_config", SimpleNamespace(STORAGE_TYPE="gcs")),
        ):
            resp = ctx.client.get(f"{BASE}/download?token=tok")
        assert resp.status_code == 503

    def test_missing_local_report(self, ctx, tmp_path):
        with (
            patch(f"{MOD}._verify_download_token", return_value="reports/t/file.csv"),
            patch(f"{MOD}.storage_config", SimpleNamespace(STORAGE_TYPE="local", local_storage_path=str(tmp_path))),
            patch(f"{MOD}.local_report_path", return_value=tmp_path / "missing.csv") as resolver,
        ):
            resp = ctx.client.get(f"{BASE}/download?token=tok")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Report not found"
        resolver.assert_called_once_with(str(tmp_path), "reports/t/file.csv", ctx.tenant_id)

    def test_local_report_served_without_caching(self, ctx, tmp_path):
        report = tmp_path / "report.csv"
        report.write_text("a,b\n1,2\n")
        with (
            patch(f"{MOD}._verify_download_token", return_value="reports/t/report.csv"),
            patch(f"{MOD}.storage_config", SimpleNamespace(STORAGE_TYPE="local", local_storage_path=str(tmp_path))),
            patch(f"{MOD}.local_report_path", return_value=report),
        ):
            resp = ctx.client.get(f"{BASE}/download?token=tok")
        assert resp.status_code == 200
        assert resp.text == "a,b\n1,2\n"
        assert resp.headers["cache-control"] == "no-store"

    def test_path_escape_rejected(self, ctx, tmp_path):
        with (
            patch(f"{MOD}._verify_download_token", return_value="../../etc/passwd"),
            patch(f"{MOD}.storage_config", SimpleNamespace(STORAGE_TYPE="local", local_storage_path=str(tmp_path))),
            patch(f"{MOD}.local_report_path", side_effect=ValueError("escape")),
        ):
            resp = ctx.client.get(f"{BASE}/download?token=tok")
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid report path"


@pytest.mark.parametrize("filename", ["..", "///", "__"])
async def test_presigned_url_rejects_unusable_filenames(filename):
    with pytest.raises(HTTPException) as exc:
        await da_module.get_analysis_upload_presigned_url(
            filename=filename, content_type="text/csv", tenant_id=uuid.uuid4()
        )
    assert exc.value.status_code == 400
    assert exc.value.detail == "Invalid filename"
