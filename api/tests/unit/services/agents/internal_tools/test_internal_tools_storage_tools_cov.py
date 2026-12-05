"""Coverage tests for storage_tools.py helper functions and error branches."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.internal_tools import storage_tools as st

MOD = "src.services.agents.internal_tools.storage_tools"
TENANT = "11111111-1111-1111-1111-111111111111"
CONTEXT = SimpleNamespace(tenant_id=TENANT, user_id="22222222-2222-2222-2222-222222222222")
ROOT = f"tenants/{TENANT}/"
NO_COMPUTE = "src.services.compute.resolver.get_compute_session_from_config"


@pytest.fixture
def s3():
    service = MagicMock()
    service.bucket_name = "bucket"
    service.upload_file.side_effect = lambda **kw: {"key": kw["key"], "url": f"s3://bucket/{kw['key']}", "bucket": "b"}
    service.generate_presigned_url.side_effect = lambda key, expiration: f"https://signed/{key}"
    with patch(f"{MOD}.get_s3_storage", return_value=service):
        yield service


class TestGetWorkspacePath:
    def test_prefers_config_path(self):
        with patch("src.services.agents.workspace_manager.get_workspace_path_from_config", return_value="/ws"):
            assert st._get_workspace_path({"workspace_path": "/ws"}) == "/ws"

    def test_no_context_returns_none(self):
        with patch("src.services.agents.workspace_manager.get_workspace_path_from_config", return_value=None):
            assert st._get_workspace_path(None) is None
            assert st._get_workspace_path({"_runtime_context": SimpleNamespace(tenant_id=None)}) is None

    def test_fallback_creates_workspace_for_background_tasks(self):
        manager = MagicMock()
        manager.get_or_create_workspace.return_value = "/ws/bg"
        with (
            patch("src.services.agents.workspace_manager.get_workspace_path_from_config", return_value=None),
            patch("src.services.agents.workspace_manager.get_workspace_manager", return_value=manager),
        ):
            assert st._get_workspace_path({"_runtime_context": SimpleNamespace(tenant_id=TENANT)}) == "/ws/bg"
        expected_conv = uuid.uuid5(uuid.UUID(TENANT), "background_tasks")
        manager.get_or_create_workspace.assert_called_once_with(TENANT, expected_conv)

    def test_fallback_uses_conversation_id_and_uuid_tenant(self):
        manager = MagicMock()
        manager.get_or_create_workspace.return_value = "/ws/conv"
        rc = SimpleNamespace(tenant_id=uuid.UUID(TENANT), conversation_id="conv-1")
        with (
            patch("src.services.agents.workspace_manager.get_workspace_path_from_config", return_value=None),
            patch("src.services.agents.workspace_manager.get_workspace_manager", return_value=manager),
        ):
            assert st._get_workspace_path(None, runtime_context=rc) == "/ws/conv"
        manager.get_or_create_workspace.assert_called_once_with(uuid.UUID(TENANT), "conv-1")


class TestValidatePath:
    def test_requires_workspace(self):
        ok, error = st._validate_path_in_workspace("a.txt", None)
        assert ok is False
        assert "No workspace path configured" in error

    def test_relative_and_absolute_inside(self, tmp_path):
        assert st._validate_path_in_workspace("out/a.csv", str(tmp_path)) == (True, None)
        assert st._validate_path_in_workspace(str(tmp_path / "a.csv"), str(tmp_path)) == (True, None)
        assert st._validate_path_in_workspace(str(tmp_path), str(tmp_path)) == (True, None)

    def test_outside_workspace_rejected(self, tmp_path):
        ok, error = st._validate_path_in_workspace("../escape.txt", str(tmp_path / "ws"))
        assert ok is False
        assert "outside the workspace directory" in error

    def test_validation_error_is_reported(self):
        ok, error = st._validate_path_in_workspace(123, "/ws")
        assert ok is False
        assert error.startswith("Error validating path:")


class TestUploadFile:
    async def test_invalid_path_rejected(self, s3, tmp_path):
        with patch(f"{MOD}._get_workspace_path", return_value=str(tmp_path)):
            result = await st.internal_s3_upload_file("/etc/passwd", runtime_context=CONTEXT)
        assert "outside the workspace directory" in result["error"]
        s3.upload_file.assert_not_called()

    async def test_relative_path_uploaded_under_tenant_root(self, s3, tmp_path):
        (tmp_path / "out.txt").write_bytes(b"hello")
        with (
            patch(f"{MOD}._get_workspace_path", return_value=str(tmp_path)),
            patch(NO_COMPUTE, AsyncMock(return_value=None)),
        ):
            result = await st.internal_s3_upload_file("out.txt", runtime_context=CONTEXT)
        assert result["success"] is True
        assert result["s3_key"] == f"{ROOT}out.txt"
        assert result["size"] == 5
        assert s3.upload_file.call_args.kwargs["file_content"] == b"hello"

    async def test_unreadable_file(self, s3, tmp_path):
        with (
            patch(f"{MOD}._get_workspace_path", return_value=str(tmp_path)),
            patch(f"{MOD}.async_path_exists", AsyncMock(return_value=True)),
            patch(f"{MOD}.async_read_file_bytes", AsyncMock(return_value=None)),
        ):
            result = await st.internal_s3_upload_file("gone.txt", runtime_context=CONTEXT)
        assert result == {"error": f"Failed to read file: {tmp_path / 'gone.txt'}"}


class TestUploadDirectory:
    async def test_tenant_mismatch_rejected(self, s3):
        result = await st.internal_s3_upload_directory("/ws/d", "docs", tenant_id="other", runtime_context=CONTEXT)
        assert "differs from authenticated tenant" in result["error"]

    async def test_invalid_directory_path(self, s3, tmp_path):
        with patch(f"{MOD}._get_workspace_path", return_value=str(tmp_path)):
            result = await st.internal_s3_upload_directory("/elsewhere", "docs", runtime_context=CONTEXT)
        assert "outside the workspace directory" in result["error"]

    async def test_directory_not_found(self, s3, tmp_path):
        with (
            patch(f"{MOD}._get_workspace_path", return_value=str(tmp_path)),
            patch(NO_COMPUTE, AsyncMock(return_value=None)),
        ):
            result = await st.internal_s3_upload_directory(str(tmp_path / "nope"), "docs", runtime_context=CONTEXT)
        assert result == {"error": f"Directory not found: {tmp_path / 'nope'}"}

    async def test_remote_session_enumerates_files(self, s3, tmp_path):
        ws = str(tmp_path)
        session = MagicMock(is_remote=True)
        session.exec_command = AsyncMock(
            return_value={"success": True, "output": f"{ws}/d/index.md\n\n{ws}/d/bad.md\n/outside/x.md\n"}
        )

        async def read(path, config=None):
            return None if path.endswith("bad.md") else b"# idx"

        with (
            patch(f"{MOD}._get_workspace_path", return_value=ws),
            patch(f"{MOD}.async_path_exists", AsyncMock(return_value=True)),
            patch(f"{MOD}.async_read_file_bytes", read),
            patch(NO_COMPUTE, AsyncMock(return_value=session)),
        ):
            result = await st.internal_s3_upload_directory(f"{ws}/d", "docs", runtime_context=CONTEXT)
        session.exec_command.assert_awaited_once_with(["find", f"{ws}/d", "-type", "f"])
        assert result["success"] is True
        assert result["total_uploaded"] == 1
        assert result["uploaded_files"][0]["s3_key"] == f"{ROOT}docs/index.md"
        assert result["index_url"] == f"https://signed/{ROOT}docs/index.md"
        errors = {f["filename"]: f["error"] for f in result["failed_files"]}
        assert errors["bad.md"] == f"Could not read file: {ws}/d/bad.md"
        outside = [e for name, e in errors.items() if name.endswith("outside/x.md")]
        assert len(outside) == 1
        assert "outside the workspace directory" in outside[0]
        assert result["total_failed"] == 2

    async def test_remote_find_failure_uploads_nothing(self, s3, tmp_path):
        ws = str(tmp_path)
        session = MagicMock(is_remote=True)
        session.exec_command = AsyncMock(return_value={"success": False})
        with (
            patch(f"{MOD}._get_workspace_path", return_value=ws),
            patch(f"{MOD}.async_path_exists", AsyncMock(return_value=True)),
            patch(NO_COMPUTE, AsyncMock(return_value=session)),
        ):
            result = await st.internal_s3_upload_directory(f"{ws}/d", "docs", runtime_context=CONTEXT)
        assert result == {"error": "No files were uploaded successfully"}

    async def test_path_is_not_a_directory(self, s3, tmp_path):
        (tmp_path / "file.txt").write_text("x")
        with (
            patch(f"{MOD}._get_workspace_path", return_value=str(tmp_path)),
            patch(NO_COMPUTE, AsyncMock(return_value=None)),
        ):
            result = await st.internal_s3_upload_directory(str(tmp_path / "file.txt"), "docs", runtime_context=CONTEXT)
        assert result == {"error": f"Path is not a directory: {tmp_path / 'file.txt'}"}


class TestAnonymousCaller:
    def test_authenticated_and_scheduled_callers_are_not_anonymous(self):
        assert st._is_anonymous_caller(CONTEXT) is False
        scheduled = SimpleNamespace(user_id=None, shared_state={"task_config": {}})
        assert st._is_anonymous_caller(None, {"_runtime_context": scheduled}) is False

    def test_widget_caller_is_anonymous(self):
        assert st._is_anonymous_caller(SimpleNamespace(user_id=None, shared_state={})) is True
        assert st._is_anonymous_caller(None) is True


class TestDownloadFile:
    async def test_invalid_output_path(self, s3, tmp_path):
        with patch(f"{MOD}._get_workspace_path", return_value=str(tmp_path)):
            result = await st.internal_s3_download_file("a.txt", output_path="/etc/x", runtime_context=CONTEXT)
        assert "outside the workspace directory" in result["error"]
        s3.download_file.assert_not_called()

    async def test_relative_output_path_resolved_into_workspace(self, s3, tmp_path):
        s3.download_file.return_value = b"data"
        with (
            patch(f"{MOD}._get_workspace_path", return_value=str(tmp_path)),
            patch(NO_COMPUTE, AsyncMock(return_value=None)),
        ):
            result = await st.internal_s3_download_file("a.txt", output_path="dl/a.txt", runtime_context=CONTEXT)
        assert "error" not in result
        s3.download_file.assert_called_once_with(f"{ROOT}a.txt")
        assert (tmp_path / "dl" / "a.txt").read_bytes() == b"data"
