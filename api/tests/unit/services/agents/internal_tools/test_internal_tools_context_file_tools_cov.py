"""Coverage tests for context_file_tools.internal_load_context_file."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.internal_tools.context_file_tools import internal_load_context_file

FACTORY = "src.core.database.get_async_session_factory"
CACHE = "src.services.cache.get_agent_cache"
S3 = "src.services.storage.s3_storage.S3StorageService"
PROCESSOR = "src.services.agents.context_file_processor.AgentContextFileProcessor"


def _config():
    return {"_runtime_context": SimpleNamespace(agent_id="agent-1", tenant_id="tenant-1")}


def _session_factory(context_file):
    result = MagicMock()
    result.scalar_one_or_none.return_value = context_file
    session = MagicMock()
    session.execute = AsyncMock(return_value=result)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=session)
    cm.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=MagicMock(return_value=cm)), session


@pytest.fixture
def context_file():
    return SimpleNamespace(id="file-1", s3_bucket="bkt", s3_key="k/doc.pdf", file_type="pdf")


@pytest.fixture
def cache():
    c = MagicMock()
    c.get_context_file_content = AsyncMock(return_value=None)
    c.set_context_file_content = AsyncMock()
    return c


class TestValidation:
    async def test_filename_required(self):
        assert await internal_load_context_file("") == {"success": False, "error": "filename is required"}

    async def test_no_config(self):
        result = await internal_load_context_file("a.txt")
        assert result == {"success": False, "error": "No runtime context available"}

    async def test_missing_ids(self):
        cfg = {"_runtime_context": SimpleNamespace(agent_id=None, tenant_id="t")}
        result = await internal_load_context_file("a.txt", config=cfg)
        assert result == {"success": False, "error": "Missing agent_id or tenant_id in runtime context"}

    async def test_session_factory_failure_is_reported(self):
        with patch(FACTORY, side_effect=RuntimeError("db down")):
            result = await internal_load_context_file("a.txt", config=_config())
        assert result == {"success": False, "error": "db down"}


class TestLoad:
    async def test_file_not_found(self, cache):
        factory, session = _session_factory(None)
        with patch(FACTORY, factory), patch(CACHE, return_value=cache):
            result = await internal_load_context_file("a.txt", config=_config())
        assert result == {"success": False, "error": "Context file 'a.txt' not found for this agent"}
        session.execute.assert_awaited_once()
        cache.get_context_file_content.assert_not_called()

    async def test_cache_hit(self, cache, context_file):
        cache.get_context_file_content.return_value = "cached text"
        factory, _ = _session_factory(context_file)
        with patch(FACTORY, factory), patch(CACHE, return_value=cache), patch(S3) as s3_cls:
            result = await internal_load_context_file("a.txt", config=_config())
        assert result == {"success": True, "filename": "a.txt", "content": "cached text"}
        cache.get_context_file_content.assert_awaited_once_with("file-1")
        s3_cls.assert_not_called()

    async def test_s3_fallback_recaches(self, cache, context_file):
        cache.get_context_file_content.side_effect = RuntimeError("redis down")
        factory, _ = _session_factory(context_file)
        s3 = MagicMock()
        s3.download_file_content = AsyncMock(return_value=b"raw")
        processor = MagicMock()
        processor._extract_text = AsyncMock(return_value="extracted")
        with (
            patch(FACTORY, factory),
            patch(CACHE, return_value=cache),
            patch(S3, return_value=s3),
            patch(PROCESSOR, return_value=processor) as proc_cls,
        ):
            result = await internal_load_context_file("a.txt", config=_config())
        assert result == {"success": True, "filename": "a.txt", "content": "extracted"}
        s3.download_file_content.assert_awaited_once_with("s3://bkt/k/doc.pdf")
        proc_cls.assert_called_once_with(db=None)
        processor._extract_text.assert_awaited_once_with(b"raw", "pdf", "a.txt")
        cache.set_context_file_content.assert_awaited_once_with("file-1", "extracted")

    async def test_recache_failure_still_returns_content(self, cache, context_file):
        cache.set_context_file_content.side_effect = RuntimeError("redis down")
        factory, _ = _session_factory(context_file)
        s3 = MagicMock()
        s3.download_file_content = AsyncMock(return_value=b"raw")
        processor = MagicMock()
        processor._extract_text = AsyncMock(return_value="extracted")
        with (
            patch(FACTORY, factory),
            patch(CACHE, return_value=cache),
            patch(S3, return_value=s3),
            patch(PROCESSOR, return_value=processor),
        ):
            result = await internal_load_context_file("a.txt", config=_config())
        assert result["success"] is True
        assert result["content"] == "extracted"

    async def test_s3_failure(self, cache, context_file):
        factory, _ = _session_factory(context_file)
        s3 = MagicMock()
        s3.download_file_content = AsyncMock(side_effect=RuntimeError("NoSuchKey"))
        with patch(FACTORY, factory), patch(CACHE, return_value=cache), patch(S3, return_value=s3), patch(PROCESSOR):
            result = await internal_load_context_file("a.txt", config=_config())
        assert result == {"success": False, "error": "Failed to load file content: NoSuchKey"}
        cache.set_context_file_content.assert_not_called()
