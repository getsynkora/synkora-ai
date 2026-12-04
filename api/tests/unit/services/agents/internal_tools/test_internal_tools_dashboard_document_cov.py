"""Coverage tests for dashboard_tools.py and document_tools.py (remaining branches)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.services.agents.internal_tools import document_tools
from src.services.agents.internal_tools.dashboard_tools import internal_generate_dashboard

DASH = "src.services.agents.internal_tools.dashboard_tools"
SECTIONS = [{"type": "kpi", "title": "Total", "column": "n", "agg": "sum"}]
DATA = [{"n": 1}, {"n": 2}]


def _config():
    return {"_runtime_context": {"tenant_id": str(uuid4())}}


class TestDashboard:
    async def test_data_must_be_list(self):
        result = await internal_generate_dashboard("T", SECTIONS, {"n": 1})
        assert result == {"success": False, "error": "data must be an array of row objects"}

    async def test_render_failure(self):
        with patch(
            "src.services.dashboards.dashboard_renderer.render_dashboard", side_effect=RuntimeError("bad section")
        ):
            result = await internal_generate_dashboard("T", SECTIONS, DATA, config=_config())
        assert result == {"success": False, "error": "Render failed: bad section"}

    async def test_public_without_public_endpoint_falls_back_to_presigned(self):
        s3 = MagicMock()
        s3.public_endpoint_url = None
        s3.generate_presigned_url.return_value = "https://signed/dash"
        config = _config()
        with patch(f"{DASH}.get_s3_storage", return_value=s3):
            result = await internal_generate_dashboard("T", SECTIONS, DATA, visibility="public", config=config)

        assert result["success"] is True
        assert result["url"] == "https://signed/dash"
        assert result["visibility"] == "public"
        assert "expires_at" in result
        key = s3.upload_file.call_args.kwargs["key"]
        assert key.startswith(f"dashboards/{config['_runtime_context']['tenant_id']}/")
        s3.generate_presigned_url.assert_called_once_with(key=key, expiration=604800)

    async def test_url_generation_failure(self):
        s3 = MagicMock()
        s3.generate_presigned_url.side_effect = RuntimeError("signing failed")
        with patch(f"{DASH}.get_s3_storage", return_value=s3):
            result = await internal_generate_dashboard("T", SECTIONS, DATA, config=_config())
        assert result == {"success": False, "error": "URL generation failed: signing failed"}


def _session_factory():
    db = MagicMock()
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=db)
    cm.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=MagicMock(return_value=cm)), db


DOC_CASES = [
    (
        document_tools.internal_generate_pdf,
        {"content": "# Hi"},
        "generate_pdf",
        {"content": "# Hi", "filename": None, "title": "Document", "author": "Synkora Agent", "include_metadata": True},
        "PDF generation failed",
    ),
    (
        document_tools.internal_generate_powerpoint,
        {"slides_content": [{"title": "S"}], "title": "Deck"},
        "generate_powerpoint",
        {"slides_content": [{"title": "S"}], "filename": None, "title": "Deck"},
        "PowerPoint generation failed",
    ),
    (
        document_tools.internal_generate_google_doc,
        {"content": "body", "share_with_emails": ["a@b.co"]},
        "generate_google_doc",
        {"content": "body", "title": "Document", "share_with_emails": ["a@b.co"]},
        "Google Doc generation failed",
    ),
    (
        document_tools.internal_generate_google_sheet,
        {"data": [["a"], [1]]},
        "generate_google_sheet",
        {"data": [["a"], [1]], "title": "Spreadsheet", "sheet_name": "Sheet1", "share_with_emails": None},
        "Google Sheet generation failed",
    ),
]


@pytest.mark.parametrize(
    ("func", "kwargs", "method", "expected_call", "prefix"), DOC_CASES, ids=[c[2] for c in DOC_CASES]
)
class TestDocumentTools:
    async def test_object_runtime_context_delegates_to_service(self, func, kwargs, method, expected_call, prefix):
        tenant_id = uuid4()
        factory, db = _session_factory()
        with (
            patch("src.core.database.get_async_session_factory", factory),
            patch("src.services.document_generation_service.DocumentGenerationService") as service_cls,
        ):
            service_method = AsyncMock(return_value={"success": True, "file_name": "out"})
            setattr(service_cls.return_value, method, service_method)
            result = await func(**kwargs, runtime_context=SimpleNamespace(tenant_id=str(tenant_id)))

        assert result == {"success": True, "file_name": "out"}
        service_cls.assert_called_once_with(db, tenant_id)
        service_method.assert_awaited_once_with(**expected_call)

    async def test_object_runtime_context_without_tenant(self, func, kwargs, method, expected_call, prefix):
        result = await func(**kwargs, runtime_context=SimpleNamespace(tenant_id=None))
        assert result == {"success": False, "error": "Tenant ID not found in runtime context"}

    async def test_service_error_is_reported(self, func, kwargs, method, expected_call, prefix):
        factory, _ = _session_factory()
        with (
            patch("src.core.database.get_async_session_factory", factory),
            patch("src.services.document_generation_service.DocumentGenerationService") as service_cls,
        ):
            setattr(service_cls.return_value, method, AsyncMock(side_effect=RuntimeError("disk full")))
            result = await func(**kwargs, runtime_context={"tenant_id": str(uuid4())})

        assert result == {"success": False, "error": "disk full", "message": f"{prefix}: disk full"}
