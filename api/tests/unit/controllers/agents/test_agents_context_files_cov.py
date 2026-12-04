"""Coverage tests for src/controllers/agents/context_files.py."""

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.agents import context_files as ctl
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id

PROCESSOR = "src.services.agents.context_file_processor.AgentContextFileProcessor"
S3 = "src.services.storage.s3_storage.S3StorageService"
CACHE = "src.services.cache.get_agent_cache"
FILE_ID = str(uuid.uuid4())


def _result(value=None, items=None):
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    res.scalars.return_value.all.return_value = items if items is not None else []
    return res


def _ctx_file(filename="notes.md"):
    f = MagicMock()
    f.id = uuid.UUID(FILE_ID)
    f.agent_id = uuid.uuid4()
    f.filename = filename
    f.file_type = "text/markdown"
    f.file_size = 12
    f.extraction_status = "COMPLETED"
    f.extraction_error = None
    f.display_order = 1
    f.load_mode = "always"
    f.description = "desc"
    f.s3_key = "ctx/notes.md"
    f.created_at = datetime(2025, 1, 1, tzinfo=UTC)
    f.updated_at = datetime(2025, 1, 2, tzinfo=UTC)
    return f


@pytest.fixture
def ctx():
    app = FastAPI()
    app.include_router(ctl.agents_context_files_router)
    db = AsyncMock()

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: uuid.uuid4()
    app.dependency_overrides[get_current_account] = lambda: MagicMock(id=uuid.uuid4())
    with patch("src.middleware.auth_middleware.AuthService.check_permission", AsyncMock(return_value=True)):
        yield TestClient(app), db


@pytest.fixture
def valid_file():
    with patch.object(ctl, "file_security") as sec:
        sec.validate_file.return_value = {"is_valid": True, "errors": [], "warnings": ["odd header"]}
        yield sec


def _upload(client, name="notes.md", content=b"# hello"):
    return client.post("/my-agent/context-files/upload", files={"file": (name, content, "text/markdown")})


class TestUpload:
    def test_disallowed_extension(self, ctx):
        client, _ = ctx
        resp = _upload(client, name="evil.exe")
        assert resp.status_code == 400
        assert "File type '.exe' not allowed" in resp.json()["detail"]

    def test_too_large(self, ctx):
        client, _ = ctx
        with patch.object(ctl, "MAX_UPLOAD_SIZE_BYTES", 3):
            resp = _upload(client, content=b"12345")
        assert resp.status_code == 413
        assert "exceeds maximum allowed size" in resp.json()["detail"]

    def test_empty_file(self, ctx):
        client, _ = ctx
        resp = _upload(client, content=b"")
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Empty files are not allowed"

    def test_security_validation_failure(self, ctx):
        client, db = ctx
        with patch.object(ctl, "file_security") as sec:
            sec.validate_file.return_value = {"is_valid": False, "errors": ["bad magic", "script"], "warnings": []}
            resp = _upload(client)
        assert resp.status_code == 400
        assert resp.json()["detail"] == "File validation failed: bad magic; script"
        db.execute.assert_not_awaited()

    def test_agent_not_found(self, ctx, valid_file):
        client, db = ctx
        db.execute = AsyncMock(return_value=_result(None))
        resp = _upload(client)
        assert resp.status_code == 404
        assert "Agent 'my-agent' not found" in resp.json()["detail"]

    def test_success(self, ctx, valid_file):
        client, db = ctx
        agent = MagicMock()
        db.execute = AsyncMock(return_value=_result(agent))
        with patch(PROCESSOR) as proc_cls:
            proc_cls.return_value.process_file = AsyncMock(return_value=_ctx_file())
            resp = _upload(client)
        assert resp.status_code == 200
        body = resp.json()
        assert body["message"] == "File 'notes.md' uploaded successfully"
        assert body["data"] == {
            "file_id": FILE_ID,
            "filename": "notes.md",
            "file_size": 12,
            "extraction_status": "COMPLETED",
        }
        kwargs = proc_cls.return_value.process_file.await_args.kwargs
        assert kwargs["agent"] is agent
        assert kwargs["filename"] == "notes.md"
        assert valid_file.validate_file.call_args.kwargs["category"] == "document"
        assert valid_file.validate_file.call_args.kwargs["file_content"] == b"# hello"

    def test_processor_value_error_is_400(self, ctx, valid_file):
        client, db = ctx
        db.execute = AsyncMock(return_value=_result(MagicMock()))
        with patch(PROCESSOR) as proc_cls:
            proc_cls.return_value.process_file = AsyncMock(side_effect=ValueError("unsupported"))
            resp = _upload(client)
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid file or file format"

    def test_unexpected_error_is_500(self, ctx, valid_file):
        client, db = ctx
        db.execute = AsyncMock(side_effect=RuntimeError("db"))
        resp = _upload(client)
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to upload file"


class TestList:
    def test_agent_not_found(self, ctx):
        client, db = ctx
        db.execute = AsyncMock(return_value=_result(None))
        assert client.get("/my-agent/context-files").status_code == 404

    def test_success(self, ctx):
        client, db = ctx
        db.execute = AsyncMock(side_effect=[_result(MagicMock(id=uuid.uuid4())), _result(items=[_ctx_file()])])
        resp = client.get("/my-agent/context-files")
        assert resp.status_code == 200
        body = resp.json()
        assert body["message"] == "Found 1 context files"
        entry = body["data"]["files"][0]
        assert entry["id"] == FILE_ID
        assert entry["filename"] == "notes.md"
        assert entry["load_mode"] == "always"
        assert entry["created_at"].startswith("2025-01-01")
        assert entry["updated_at"].startswith("2025-01-02")

    def test_error(self, ctx):
        client, db = ctx
        db.execute = AsyncMock(side_effect=RuntimeError("db"))
        resp = client.get("/my-agent/context-files")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to list context files"


class TestDownload:
    URL = f"/context-files/{FILE_ID}/download"

    def test_invalid_id(self, ctx):
        client, _ = ctx
        resp = client.get("/context-files/nope/download")
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid file ID format"

    def test_not_found(self, ctx):
        client, db = ctx
        db.execute = AsyncMock(return_value=_result(None))
        assert client.get(self.URL).status_code == 404

    def test_success(self, ctx):
        client, db = ctx
        cf = _ctx_file()
        db.execute = AsyncMock(return_value=_result(cf))
        with patch(PROCESSOR) as proc_cls:
            proc_cls.return_value.get_download_url = AsyncMock(return_value="https://s3/signed")
            resp = client.get(self.URL)
        assert resp.status_code == 200
        assert resp.json()["data"] == {"download_url": "https://s3/signed", "filename": "notes.md", "expires_in": 3600}
        proc_cls.return_value.get_download_url.assert_awaited_once_with(cf)

    def test_error(self, ctx):
        client, db = ctx
        db.execute = AsyncMock(return_value=_result(_ctx_file()))
        with patch(PROCESSOR) as proc_cls:
            proc_cls.return_value.get_download_url = AsyncMock(side_effect=RuntimeError("s3"))
            resp = client.get(self.URL)
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to generate download URL"


class TestGetContent:
    URL = f"/context-files/{FILE_ID}/content"

    def test_invalid_id(self, ctx):
        client, _ = ctx
        assert client.get("/context-files/nope/content").status_code == 400

    def test_not_found(self, ctx):
        client, db = ctx
        db.execute = AsyncMock(return_value=_result(None))
        assert client.get(self.URL).status_code == 404

    @pytest.mark.parametrize("raw", [b"hello bytes", "hello str"])
    def test_success_decodes_content(self, ctx, raw):
        client, db = ctx
        db.execute = AsyncMock(return_value=_result(_ctx_file()))
        with patch(S3) as s3_cls:
            s3_cls.return_value.download_file.return_value = raw
            resp = client.get(self.URL)
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["content"] == (raw.decode() if isinstance(raw, bytes) else raw)
        assert data["file_id"] == FILE_ID
        assert data["file_type"] == "text/markdown"
        s3_cls.return_value.download_file.assert_called_once_with("ctx/notes.md")

    def test_error(self, ctx):
        client, db = ctx
        db.execute = AsyncMock(return_value=_result(_ctx_file()))
        with patch(S3) as s3_cls:
            s3_cls.return_value.download_file.side_effect = RuntimeError("s3")
            resp = client.get(self.URL)
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to get file content"


class TestUpdateContent:
    URL = f"/context-files/{FILE_ID}/content"

    def test_is_file_editable(self):
        assert ctl.is_file_editable("Notes.MD") is True
        assert ctl.is_file_editable("data.csv") is True
        assert ctl.is_file_editable("doc.pdf") is False

    def test_invalid_id(self, ctx):
        client, _ = ctx
        assert client.put("/context-files/nope/content", json={"content": "x"}).status_code == 400

    def test_not_found(self, ctx):
        client, db = ctx
        db.execute = AsyncMock(return_value=_result(None))
        assert client.put(self.URL, json={"content": "x"}).status_code == 404

    def test_not_editable(self, ctx):
        client, db = ctx
        db.execute = AsyncMock(return_value=_result(_ctx_file("report.pdf")))
        resp = client.put(self.URL, json={"content": "x"})
        assert resp.status_code == 400
        assert "can be edited" in resp.json()["detail"]

    def test_success_uploads_and_invalidates_cache(self, ctx):
        client, db = ctx
        cf = _ctx_file()
        cf.extraction_error = "old error"
        db.execute = AsyncMock(return_value=_result(cf))
        cache = MagicMock(invalidate_context_file_content=AsyncMock(), invalidate_agent=AsyncMock())
        with patch(S3) as s3_cls, patch(CACHE, return_value=cache):
            resp = client.put(self.URL, json={"content": "  new content é "})
        assert resp.status_code == 200
        encoded = "  new content é ".encode()
        s3_cls.return_value.upload_file.assert_called_once_with(
            file_content=encoded, key="ctx/notes.md", content_type="text/markdown"
        )
        assert cf.file_size == len(encoded)
        assert cf.description == "new content é"
        assert cf.extraction_status == "COMPLETED"
        assert cf.extraction_error is None
        db.commit.assert_awaited_once()
        cache.invalidate_context_file_content.assert_awaited_once_with(FILE_ID)
        cache.invalidate_agent.assert_awaited_once_with(agent_id=str(cf.agent_id))
        assert resp.json()["data"]["file_size"] == len(encoded)

    def test_cache_failure_is_non_fatal(self, ctx):
        client, db = ctx
        db.execute = AsyncMock(return_value=_result(_ctx_file()))
        with patch(S3), patch(CACHE, side_effect=RuntimeError("redis down")):
            resp = client.put(self.URL, json={"content": "x"})
        assert resp.status_code == 200
        assert resp.json()["message"] == "File 'notes.md' updated successfully"

    def test_s3_failure_rolls_back(self, ctx):
        client, db = ctx
        db.execute = AsyncMock(return_value=_result(_ctx_file()))
        with patch(S3) as s3_cls:
            s3_cls.return_value.upload_file.side_effect = RuntimeError("s3")
            resp = client.put(self.URL, json={"content": "x"})
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to update file content"
        db.rollback.assert_awaited_once()
        db.commit.assert_not_awaited()


class TestPatch:
    URL = f"/context-files/{FILE_ID}"

    def test_invalid_id(self, ctx):
        client, _ = ctx
        assert client.patch("/context-files/nope", json={}).status_code == 400

    def test_not_found(self, ctx):
        client, db = ctx
        db.execute = AsyncMock(return_value=_result(None))
        resp = client.patch(self.URL, json={"load_mode": "always"})
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Context file not found"

    def test_invalid_load_mode(self, ctx):
        client, db = ctx
        db.execute = AsyncMock(return_value=_result(_ctx_file()))
        resp = client.patch(self.URL, json={"load_mode": "sometimes"})
        assert resp.status_code == 400
        db.commit.assert_not_awaited()

    def test_success_truncates_description(self, ctx):
        client, db = ctx
        cf = _ctx_file()
        db.execute = AsyncMock(return_value=_result(cf))
        cache = MagicMock(invalidate_agent=AsyncMock())
        with patch(CACHE, return_value=cache):
            resp = client.patch(self.URL, json={"load_mode": "on_demand", "description": "d" * 600})
        assert resp.status_code == 200
        assert cf.load_mode == "on_demand"
        assert cf.description == "d" * 500
        assert resp.json()["data"] == {"id": FILE_ID, "load_mode": "on_demand", "description": "d" * 500}
        cache.invalidate_agent.assert_awaited_once_with(agent_id=str(cf.agent_id))

    def test_cache_failure_is_non_fatal(self, ctx):
        client, db = ctx
        cf = _ctx_file()
        db.execute = AsyncMock(return_value=_result(cf))
        with patch(CACHE, side_effect=RuntimeError("redis")):
            resp = client.patch(self.URL, json={})
        assert resp.status_code == 200
        assert cf.load_mode == "always"
        assert cf.description == "desc"

    def test_commit_failure_rolls_back(self, ctx):
        client, db = ctx
        db.execute = AsyncMock(return_value=_result(_ctx_file()))
        db.commit = AsyncMock(side_effect=RuntimeError("db"))
        resp = client.patch(self.URL, json={"description": "x"})
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to update context file"
        db.rollback.assert_awaited_once()


class TestDelete:
    URL = f"/context-files/{FILE_ID}"

    def test_invalid_id(self, ctx):
        client, _ = ctx
        assert client.delete("/context-files/nope").status_code == 400

    def test_not_found(self, ctx):
        client, db = ctx
        db.execute = AsyncMock(return_value=_result(None))
        assert client.delete(self.URL).status_code == 404

    def test_success(self, ctx):
        client, db = ctx
        cf = _ctx_file()
        db.execute = AsyncMock(return_value=_result(cf))
        cache = MagicMock(invalidate_context_file_content=AsyncMock(), invalidate_agent=AsyncMock())
        with patch(PROCESSOR) as proc_cls, patch(CACHE, return_value=cache):
            proc_cls.return_value.delete_file = AsyncMock()
            resp = client.delete(self.URL)
        assert resp.status_code == 200
        assert resp.json()["message"] == "File 'notes.md' deleted successfully"
        proc_cls.return_value.delete_file.assert_awaited_once_with(cf)
        cache.invalidate_context_file_content.assert_awaited_once_with(FILE_ID)
        cache.invalidate_agent.assert_awaited_once_with(agent_id=str(cf.agent_id))

    def test_cache_failure_is_non_fatal(self, ctx):
        client, db = ctx
        db.execute = AsyncMock(return_value=_result(_ctx_file()))
        with patch(PROCESSOR) as proc_cls, patch(CACHE, side_effect=RuntimeError("redis")):
            proc_cls.return_value.delete_file = AsyncMock()
            resp = client.delete(self.URL)
        assert resp.status_code == 200

    def test_processor_failure(self, ctx):
        client, db = ctx
        db.execute = AsyncMock(return_value=_result(_ctx_file()))
        with patch(PROCESSOR) as proc_cls:
            proc_cls.return_value.delete_file = AsyncMock(side_effect=RuntimeError("s3"))
            resp = client.delete(self.URL)
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to delete file"
