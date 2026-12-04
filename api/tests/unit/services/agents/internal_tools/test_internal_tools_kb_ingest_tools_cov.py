"""Coverage tests for knowledge base ingest internal tools."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from src.models.data_source import DataSourceType
from src.services.agents.internal_tools import kb_ingest_tools as kit

MOD = "src.services.agents.internal_tools.kb_ingest_tools"
SAFE = "src.services.agents.internal_tools.web_tools._is_url_safe"
FACTORY = "src.core.database.get_async_session_factory"
TENANT = uuid.uuid4()


def _config():
    return {"_runtime_context": SimpleNamespace(tenant_id=TENANT, agent_id=uuid.uuid4())}


def _kb():
    return SimpleNamespace(id=7, tenant_id=TENANT, name="Docs")


def _db(data_source):
    result = MagicMock()
    result.scalar_one_or_none.return_value = data_source
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    return db


def _factory(db):
    session_cm = MagicMock()
    session_cm.__aenter__ = AsyncMock(return_value=db)
    session_cm.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=MagicMock(return_value=session_cm))


class TestLoadScopedKb:
    async def test_requires_runtime_context(self):
        kb, err = await kit._load_scoped_kb(MagicMock(), 1, None)
        assert kb is None
        assert err == "Knowledge base ingestion requires an agent runtime context"

    async def test_invalid_id(self):
        kb, err = await kit._load_scoped_kb(MagicMock(), "abc", _config())
        assert kb is None
        assert err == "Invalid knowledge base id: abc"

    async def test_not_found(self):
        result = MagicMock()
        result.scalars.return_value.first.return_value = None
        db = MagicMock()
        db.execute = AsyncMock(return_value=result)
        kb, err = await kit._load_scoped_kb(db, "5", _config())
        assert kb is None
        assert err == "Knowledge base 5 not found or not attached to this agent"

    async def test_found(self):
        expected = _kb()
        result = MagicMock()
        result.scalars.return_value.first.return_value = expected
        db = MagicMock()
        db.execute = AsyncMock(return_value=result)
        kb, err = await kit._load_scoped_kb(db, 7, _config())
        assert kb is expected
        assert err is None


class TestCrawlUrl:
    async def test_rejects_non_http_url(self):
        result = await kit.internal_kb_crawl_url("ftp://x", 1)
        assert result == {"success": False, "error": "URL must start with http:// or https://"}

    async def test_blocks_unsafe_url(self):
        with patch(SAFE, AsyncMock(return_value=(False, "private ip"))):
            result = await kit.internal_kb_crawl_url("http://10.0.0.1", 1)
        assert result == {"success": False, "error": "URL blocked for security reasons: private ip"}

    async def test_kb_not_accessible(self):
        with (
            patch(SAFE, AsyncMock(return_value=(True, None))),
            patch(FACTORY, _factory(_db(None))),
            patch(f"{MOD}._load_scoped_kb", AsyncMock(return_value=(None, "not attached"))),
            patch("src.tasks.kb_tasks.crawl_and_process_kb") as task,
        ):
            result = await kit.internal_kb_crawl_url("https://example.com", 1, config=_config())
        assert result == {"success": False, "error": "not attached"}
        task.delay.assert_not_called()

    async def test_creates_data_source_and_queues_crawl(self):
        db = _db(None)
        with (
            patch(SAFE, AsyncMock(return_value=(True, None))),
            patch(FACTORY, _factory(db)),
            patch(f"{MOD}._load_scoped_kb", AsyncMock(return_value=(_kb(), None))),
            patch("src.tasks.kb_tasks.crawl_and_process_kb") as task,
        ):
            result = await kit.internal_kb_crawl_url("https://example.com", 7, max_pages=9999, config=_config())
        created = db.add.call_args.args[0]
        assert created.type == DataSourceType.WEB
        assert created.name == "Web Crawl"
        assert created.knowledge_base_id == 7
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(created)
        task.delay.assert_called_once_with(
            data_source_id=created.id,
            tenant_id=str(TENANT),
            url="https://example.com",
            max_pages=500,
            include_subpages=True,
        )
        assert result["success"] is True
        assert result["max_pages"] == 500
        assert "up to 500 pages" in result["message"]
        assert "'Docs'" in result["message"]

    async def test_reuses_data_source_single_page(self):
        existing = SimpleNamespace(id=42)
        db = _db(existing)
        with (
            patch(SAFE, AsyncMock(return_value=(True, None))),
            patch(FACTORY, _factory(db)),
            patch(f"{MOD}._load_scoped_kb", AsyncMock(return_value=(_kb(), None))),
            patch("src.tasks.kb_tasks.crawl_and_process_kb") as task,
        ):
            result = await kit.internal_kb_crawl_url(
                "https://example.com", 7, include_subpages=False, max_pages=0, config=_config()
            )
        db.add.assert_not_called()
        assert task.delay.call_args.kwargs["data_source_id"] == 42
        assert task.delay.call_args.kwargs["max_pages"] == 1
        assert "single page" in result["message"]

    async def test_exception(self):
        with (
            patch(SAFE, AsyncMock(return_value=(True, None))),
            patch(FACTORY, side_effect=RuntimeError("db unavailable")),
        ):
            result = await kit.internal_kb_crawl_url("https://example.com", 7, config=_config())
        assert result == {"success": False, "error": "db unavailable"}


class TestAddText:
    async def test_empty_title(self):
        assert await kit.internal_kb_add_text("  ", "c", 1) == {"success": False, "error": "title must not be empty"}

    async def test_empty_content(self):
        assert await kit.internal_kb_add_text("t", "", 1) == {"success": False, "error": "content must not be empty"}

    async def test_kb_not_accessible(self):
        with (
            patch(FACTORY, _factory(_db(None))),
            patch(f"{MOD}._load_scoped_kb", AsyncMock(return_value=(None, "not attached"))),
        ):
            result = await kit.internal_kb_add_text("t", "c", 1, config=_config())
        assert result == {"success": False, "error": "not attached"}

    async def test_creates_manual_source_and_queues(self):
        db = _db(None)
        with (
            patch(FACTORY, _factory(db)),
            patch(f"{MOD}._load_scoped_kb", AsyncMock(return_value=(_kb(), None))),
            patch("src.tasks.kb_tasks.process_kb_documents") as task,
        ):
            result = await kit.internal_kb_add_text("Guide", "How to", 7, config=_config())
        created = db.add.call_args.args[0]
        assert created.type == DataSourceType.MANUAL
        assert created.name == "Manual Entries"
        db.commit.assert_awaited_once()
        args = task.delay.call_args.args
        assert args[1] == str(TENANT)
        assert args[2] == [
            {
                "id": "Guide",
                "text": "How to",
                "metadata": {"title": "Guide", "source_type": "manual", "upload_source": "agent"},
            }
        ]
        assert result == {
            "success": True,
            "message": "Content 'Guide' queued and will be added to knowledge base Docs.",
            "title": "Guide",
            "knowledge_base_id": 7,
        }

    async def test_reuses_existing_source(self):
        db = _db(SimpleNamespace(id=11))
        with (
            patch(FACTORY, _factory(db)),
            patch(f"{MOD}._load_scoped_kb", AsyncMock(return_value=(_kb(), None))),
            patch("src.tasks.kb_tasks.process_kb_documents") as task,
        ):
            result = await kit.internal_kb_add_text("Guide", "How to", 7, config=_config())
        db.add.assert_not_called()
        assert task.delay.call_args.args[0] == 11
        assert result["success"] is True

    async def test_exception(self):
        with patch(FACTORY, side_effect=RuntimeError("db unavailable")):
            result = await kit.internal_kb_add_text("Guide", "How to", 7, config=_config())
        assert result == {"success": False, "error": "db unavailable"}
