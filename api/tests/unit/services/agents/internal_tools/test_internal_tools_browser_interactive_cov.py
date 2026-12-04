"""Additional coverage tests for browser_interactive (scraper proxies, screenshot, upload, PDF)."""

import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.internal_tools import browser_interactive as bi

MOD = "src.services.agents.internal_tools.browser_interactive"
TENANT = "11111111-1111-1111-1111-111111111111"
RESOLVER = "src.services.compute.resolver.get_compute_session_from_config"

# (tool suffix, kwargs passed, extra kwargs expected on the scraper call)
PROXIES = [
    ("snapshot", {"session_id": "s", "max_elements": 10}, {"interactive_only": True}),
    ("fill", {"ref": "e1", "text": "hi"}, {"clear_first": True}),
    ("type", {"ref": "e1", "text": "hi", "submit": True}, {"delay_ms": 0}),
    ("fill_form", {"fields": [{"ref": "e1", "value": "v"}], "submit_ref": "e2"}, {"session_id": "default"}),
    ("select", {"ref": "e1", "values": ["a"]}, {"page_id": None}),
    ("check", {"ref": "e1", "checked": False}, {"timeout_ms": None}),
    ("press", {"key": "Enter", "ref": "e1"}, {"session_id": "default"}),
    ("wait", {"selector": "#x", "timeout_ms": 500}, {"text": None, "load_state": None}),
    ("get_cookies", {"urls": ["https://e.com"]}, {"session_id": "default"}),
    ("set_cookies", {"cookies": [{"name": "a", "value": "b"}]}, {"page_id": None}),
    ("clear_cookies", {"session_id": "s"}, {"page_id": None}),
    ("new_page", {"url": "https://e.com"}, {"session_id": "default"}),
    ("close_page", {"page_id": "p1"}, {"session_id": "default"}),
    ("list_pages", {"session_id": "s"}, {}),
    ("list_frames", {"page_id": "p1"}, {"session_id": "default"}),
    ("wait_for_new_page", {"session_id": "s"}, {"timeout_ms": 15000}),
    ("close_session", {"session_id": "s"}, {}),
    ("hover", {"ref": "e1"}, {"timeout_ms": None}),
    ("scroll_into_view", {"ref": "e1"}, {"page_id": None}),
    ("drag", {"source_ref": "e1", "target_ref": "e2"}, {"session_id": "default"}),
    ("handle_dialog", {"action": "dismiss", "prompt_text": "no"}, {"session_id": "default", "page_id": None}),
    ("evaluate", {"expression": "1+1"}, {"ref": None}),
    ("resize", {"width": 800, "height": 600}, {"session_id": "default"}),
    ("get_storage", {"key": "k"}, {"storage_type": "local"}),
    ("set_storage", {"storage_type": "session", "items": {"a": "b"}}, {"page_id": None}),
    ("clear_storage", {"storage_type": "session"}, {"session_id": "default"}),
    ("get_console", {"session_id": "s"}, {"limit": 50}),
    ("get_errors", {"session_id": "s"}, {"limit": 20}),
    ("get_network_requests", {"filter_type": "xhr"}, {"limit": 50}),
    ("set_offline", {"offline": True}, {"session_id": "default"}),
    ("set_extra_headers", {"headers": {"X-A": "1"}}, {"session_id": "default"}),
    ("set_http_credentials", {"username": "u", "password": "p"}, {"session_id": "default"}),
    ("focus_page", {"page_id": "p1"}, {"session_id": "default"}),
]


@pytest.fixture
def scraper():
    client = MagicMock()
    with patch(f"{MOD}._scraper", return_value=client):
        yield client


class TestHelpers:
    def test_scraper_accessor(self):
        sentinel = object()
        with patch("src.core.scraper_client.get_scraper_client", return_value=sentinel):
            assert bi._scraper() is sentinel

    def test_normalize_timeout_clamps(self):
        assert bi.normalize_timeout(None) == bi.DEFAULT_TIMEOUT
        assert bi.normalize_timeout(5) == bi.MIN_TIMEOUT
        assert bi.normalize_timeout(10**9) == bi.MAX_TIMEOUT


@pytest.mark.parametrize("suffix,kwargs,expected_extra", PROXIES, ids=[p[0] for p in PROXIES])
class TestScraperProxies:
    async def test_forwards_arguments_and_returns_result(self, scraper, suffix, kwargs, expected_extra):
        method = AsyncMock(return_value={"success": True, "tool": suffix})
        setattr(scraper, f"browser_{suffix}", method)
        result = await getattr(bi, f"internal_browser_{suffix}")(**kwargs, runtime_context=MagicMock(), config={})
        assert result == {"success": True, "tool": suffix}
        method.assert_awaited_once()
        sent = method.await_args.kwargs
        for key, value in {**kwargs, **expected_extra}.items():
            assert sent[key] == value
        assert "runtime_context" not in sent
        assert "config" not in sent

    async def test_scraper_exception_becomes_error_result(self, scraper, suffix, kwargs, expected_extra):
        setattr(scraper, f"browser_{suffix}", AsyncMock(side_effect=RuntimeError("scraper unavailable")))
        result = await getattr(bi, f"internal_browser_{suffix}")(**kwargs)
        assert result == {"success": False, "error": "scraper unavailable"}


class TestSetStorageDefault:
    async def test_items_default_to_empty_dict(self, scraper):
        scraper.browser_set_storage = AsyncMock(return_value={"success": True})
        await bi.internal_browser_set_storage()
        assert scraper.browser_set_storage.await_args.kwargs["items"] == {}


class TestScreenshot:
    IMAGE = base64.b64encode(b"\x89PNG-bytes").decode()

    def _scraper_result(self, **extra):
        return {"success": True, "image_base64": self.IMAGE, "page_url": "https://shop.example.com:8443/p", **extra}

    async def test_unsuccessful_scraper_result_passed_through(self, scraper):
        scraper.browser_screenshot = AsyncMock(return_value={"success": False, "error": "no page"})
        assert await bi.internal_browser_screenshot() == {"success": False, "error": "no page"}

    async def test_missing_image_data(self, scraper):
        scraper.browser_screenshot = AsyncMock(return_value={"success": True})
        result = await bi.internal_browser_screenshot()
        assert result == {"success": False, "error": "Scraper returned no image data"}

    async def test_requires_tenant(self, scraper):
        scraper.browser_screenshot = AsyncMock(return_value=self._scraper_result())
        with patch("src.services.storage.s3_storage.get_s3_storage", return_value=MagicMock()) as get_s3:
            result = await bi.internal_browser_screenshot()
        assert result["success"] is False
        assert "tenant_id not available" in result["error"]
        get_s3.return_value.upload_file.assert_not_called()

    async def test_uploads_to_s3_using_runtime_context_from_config(self, scraper):
        scraper.browser_screenshot = AsyncMock(return_value=self._scraper_result())
        s3 = MagicMock()
        s3.generate_presigned_url.return_value = "https://s3/presigned"
        ctx = SimpleNamespace(tenant_id=TENANT, agent_id="agent-9")
        with patch("src.services.storage.s3_storage.get_s3_storage", return_value=s3):
            result = await bi.internal_browser_screenshot(
                session_id="s1", full_page=True, image_type="jpeg", quality=80, config={"_runtime_context": ctx}
            )
        assert result["success"] is True
        assert result["image_url"] == "https://s3/presigned"
        assert result["format"] == "jpeg"
        assert result["full_page"] is True
        assert result["page_url"] == "https://shop.example.com:8443/p"
        assert "https://s3/presigned" in result["message"]
        upload = s3.upload_file.call_args.kwargs
        assert upload["file_content"] == b"\x89PNG-bytes"
        assert upload["content_type"] == "image/jpeg"
        assert upload["key"].startswith(f"tenants/{TENANT}/screenshots/")
        assert "/screenshot_shop_example_com_8443_" in upload["key"]
        assert upload["key"].endswith(".jpg")
        assert upload["metadata"]["agent_id"] == "agent-9"
        assert upload["metadata"]["session_id"] == "s1"
        s3.generate_presigned_url.assert_called_once_with(upload["key"], expiration=604800)
        assert scraper.browser_screenshot.await_args.kwargs["quality"] == 80

    async def test_element_screenshot_is_never_full_page(self, scraper):
        scraper.browser_screenshot = AsyncMock(return_value=self._scraper_result())
        s3 = MagicMock()
        s3.generate_presigned_url.return_value = "https://s3/u"
        ctx = SimpleNamespace(tenant_id=TENANT)
        with patch("src.services.storage.s3_storage.get_s3_storage", return_value=s3):
            result = await bi.internal_browser_screenshot(ref="e3", full_page=True, runtime_context=ctx)
        assert result["full_page"] is False
        assert result["element_ref"] == "e3"
        upload = s3.upload_file.call_args.kwargs
        assert upload["key"].endswith(".png")
        assert upload["content_type"] == "image/png"
        assert upload["metadata"]["agent_id"] == ""

    async def test_s3_failure_falls_back_to_base64(self, scraper):
        scraper.browser_screenshot = AsyncMock(return_value=self._scraper_result())
        s3 = MagicMock()
        s3.upload_file.side_effect = RuntimeError("AccessDenied")
        ctx = SimpleNamespace(tenant_id=TENANT)
        with patch("src.services.storage.s3_storage.get_s3_storage", return_value=s3):
            result = await bi.internal_browser_screenshot(runtime_context=ctx)
        assert result["success"] is True
        assert result["image_base64"] == self.IMAGE
        assert "image_url" not in result
        assert result["message"] == "Screenshot captured as base64 (S3 upload unavailable)."


class TestUploadFile:
    @pytest.fixture
    def ctx(self):
        return SimpleNamespace(tenant_id=TENANT, compute_session=None)

    async def test_requires_tenant_context(self, scraper):
        result = await bi.internal_browser_upload_file("e1", ["a.txt"])
        assert result == {"success": False, "error": "Verified tenant context is required for storage access"}

    async def test_rejects_empty_and_oversized_lists(self, scraper, ctx):
        expected = {"success": False, "error": "Supply between one and ten workspace files"}
        assert await bi.internal_browser_upload_file("e1", [], runtime_context=ctx) == expected
        too_many = [f"f{i}.txt" for i in range(11)]
        assert await bi.internal_browser_upload_file("e1", too_many, runtime_context=ctx) == expected

    async def test_requires_workspace(self, scraper, ctx):
        with patch(RESOLVER, AsyncMock(return_value=None)):
            result = await bi.internal_browser_upload_file("e1", ["a.txt"], runtime_context=ctx, config={})
        assert result == {"success": False, "error": "An owned workspace is required for browser uploads"}

    async def test_compute_without_binary_support(self, scraper):
        ctx = SimpleNamespace(tenant_id=TENANT, compute_session=SimpleNamespace(base_path="/ws"))
        result = await bi.internal_browser_upload_file("e1", ["a.txt"], runtime_context=ctx)
        assert result == {"success": False, "error": "This workspace does not support binary uploads"}

    async def test_reads_local_workspace_file(self, scraper, ctx, tmp_path):
        (tmp_path / "cv.pdf").write_bytes(b"%PDF-1.4")
        scraper.browser_upload_file = AsyncMock(return_value={"success": True, "uploaded": 1})
        with patch(RESOLVER, AsyncMock(return_value=None)):
            result = await bi.internal_browser_upload_file(
                "e1", ["cv.pdf"], session_id="s1", runtime_context=ctx, config={"workspace_path": str(tmp_path)}
            )
        assert result == {"success": True, "uploaded": 1}
        sent = scraper.browser_upload_file.await_args.kwargs
        assert sent["file_ref"] == "e1"
        assert sent["session_id"] == "s1"
        assert sent["files"] == [
            {"name": "cv.pdf", "mime_type": "application/pdf", "content_base64": base64.b64encode(b"%PDF-1.4").decode()}
        ]

    async def test_reads_through_compute_session(self, scraper):
        compute = SimpleNamespace(base_path="/remote/ws", read_file_bytes=AsyncMock(return_value=b"\x00\x01"))
        ctx = SimpleNamespace(tenant_id=TENANT, compute_session=compute)
        scraper.browser_upload_file = AsyncMock(return_value={"success": True})
        result = await bi.internal_browser_upload_file("e1", ["out/blob.unknownext"], config={"_runtime_context": ctx})
        assert result == {"success": True}
        compute.read_file_bytes.assert_awaited_once_with("/remote/ws/out/blob.unknownext")
        sent_file = scraper.browser_upload_file.await_args.kwargs["files"][0]
        assert sent_file["name"] == "blob.unknownext"
        assert sent_file["mime_type"] == "application/octet-stream"

    async def test_unreadable_compute_file(self, scraper):
        compute = SimpleNamespace(base_path="/remote/ws", read_file_bytes=AsyncMock(return_value=None))
        ctx = SimpleNamespace(tenant_id=TENANT, compute_session=compute)
        result = await bi.internal_browser_upload_file("e1", ["a.txt"], runtime_context=ctx)
        assert result == {"success": False, "error": "Workspace file could not be read"}

    async def test_total_size_limit(self, scraper):
        compute = SimpleNamespace(base_path="/remote/ws", read_file_bytes=AsyncMock(return_value=b"123456"))
        ctx = SimpleNamespace(tenant_id=TENANT, compute_session=compute)
        scraper.browser_upload_file = AsyncMock()
        with patch("src.services.security.workspace_files.MAX_UPLOAD_BYTES", 10):
            result = await bi.internal_browser_upload_file("e1", ["a.txt", "b.txt"], runtime_context=ctx)
        assert result == {"success": False, "error": "Total upload exceeds 10 MiB"}
        scraper.browser_upload_file.assert_not_called()

    async def test_path_traversal_rejected(self, scraper, ctx, tmp_path):
        with patch(RESOLVER, AsyncMock(return_value=None)):
            result = await bi.internal_browser_upload_file(
                "e1", ["../secret.txt"], runtime_context=ctx, config={"workspace_path": str(tmp_path)}
            )
        assert result == {"success": False, "error": "Invalid workspace path"}


class TestPdf:
    PDF = base64.b64encode(b"%PDF-data").decode()
    HELPERS = "src.services.agents.internal_tools.git_helpers"

    async def test_scraper_exception(self, scraper):
        scraper.browser_pdf = AsyncMock(side_effect=RuntimeError("crash"))
        assert await bi.internal_browser_pdf() == {"success": False, "error": "Browser PDF failed: crash"}

    async def test_without_path_returns_scraper_result(self, scraper):
        scraper.browser_pdf = AsyncMock(return_value={"success": True, "pdf_base64": self.PDF})
        result = await bi.internal_browser_pdf(session_id="s1", format="A4", print_background=False)
        assert result == {"success": True, "pdf_base64": self.PDF}
        scraper.browser_pdf.assert_awaited_once_with(session_id="s1", page_id=None, format="A4", print_background=False)

    async def test_writes_pdf_inside_workspace(self, scraper, tmp_path):
        scraper.browser_pdf = AsyncMock(return_value={"success": True, "pdf_base64": self.PDF})
        target = str(tmp_path / "out" / "page.pdf")
        config = {"workspace_path": str(tmp_path)}
        with (
            patch(f"{self.HELPERS}.async_makedirs", new_callable=AsyncMock) as makedirs,
            patch(f"{self.HELPERS}.async_write_file_bytes", new_callable=AsyncMock) as write,
        ):
            result = await bi.internal_browser_pdf(session_id="s1", path=target, config=config)
        assert result == {"success": True, "action": "pdf", "path": target, "size_bytes": 9, "session_id": "s1"}
        makedirs.assert_awaited_once_with(str(tmp_path / "out"), config)
        write.assert_awaited_once_with(target, b"%PDF-data", config)

    async def test_rejects_path_outside_workspace(self, scraper, tmp_path):
        scraper.browser_pdf = AsyncMock(return_value={"success": True, "pdf_base64": self.PDF})
        workspace = tmp_path / "ws"
        workspace.mkdir()
        with patch(f"{self.HELPERS}.async_write_file_bytes", new_callable=AsyncMock) as write:
            result = await bi.internal_browser_pdf(
                path=str(tmp_path / "elsewhere.pdf"), config={"workspace_path": str(workspace)}
            )
        assert result == {"success": False, "error": f"PDF path must be within workspace: {workspace}"}
        write.assert_not_called()

    async def test_workspace_resolved_from_runtime_context(self, scraper, tmp_path):
        import uuid

        scraper.browser_pdf = AsyncMock(return_value={"success": True, "pdf_base64": self.PDF})
        tenant_id = uuid.UUID(TENANT)
        ctx = SimpleNamespace(tenant_id=tenant_id, conversation_id=None)
        manager = MagicMock()
        manager.get_or_create_workspace.return_value = str(tmp_path)
        target = str(tmp_path / "page.pdf")
        config = {"_runtime_context": ctx}
        with (
            patch("src.services.agents.workspace_manager.get_workspace_manager", return_value=manager),
            patch(f"{self.HELPERS}.async_makedirs", new_callable=AsyncMock),
            patch(f"{self.HELPERS}.async_write_file_bytes", new_callable=AsyncMock) as write,
        ):
            result = await bi.internal_browser_pdf(path=target, config=config)
        assert result["success"] is True
        assert result["path"] == target
        manager.get_or_create_workspace.assert_called_once_with(tenant_id, uuid.uuid5(tenant_id, "background_tasks"))
        write.assert_awaited_once_with(target, b"%PDF-data", config)

    async def test_failed_scraper_result_is_not_written(self, scraper, tmp_path):
        scraper.browser_pdf = AsyncMock(return_value={"success": False, "error": "no page"})
        with patch(f"{self.HELPERS}.async_write_file_bytes", new_callable=AsyncMock) as write:
            result = await bi.internal_browser_pdf(
                path=str(tmp_path / "a.pdf"), config={"workspace_path": str(tmp_path)}
            )
        assert result == {"success": False, "error": "no page"}
        write.assert_not_called()
