"""Coverage tests for recall_tools.py."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.services.agents.internal_tools import recall_tools as mod


@pytest.fixture
def resolver(monkeypatch):
    inst = MagicMock()
    inst.get_recall_credentials = AsyncMock(return_value=("key", "us-west-2", "whsec"))
    monkeypatch.setattr("src.services.agents.credential_resolver.CredentialResolver", MagicMock(return_value=inst))
    service_cls = MagicMock(side_effect=lambda **kw: SimpleNamespace(**kw))
    monkeypatch.setattr("src.services.recall.recall_service.RecallService", service_cls)
    return inst


class TestGetRecallService:
    async def test_builds_service_from_resolved_credentials(self, resolver):
        service = await mod._get_recall_service(object(), tool_name="internal_recall_list_bots")
        assert service.api_key == "key"
        assert service.region == "us-west-2"
        resolver.get_recall_credentials.assert_awaited_once_with("internal_recall_list_bots")

    async def test_resolver_error_returns_none(self, resolver):
        resolver.get_recall_credentials.side_effect = RuntimeError("db down")
        assert await mod._get_recall_service(object()) is None


def _service(monkeypatch, **methods):
    service = MagicMock()
    for name, value in methods.items():
        setattr(service, name, value)
    getter = AsyncMock(return_value=service)
    monkeypatch.setattr(mod, "_get_recall_service", getter)
    return service


class TestSendBot:
    async def test_agent_id_from_dict_context(self, monkeypatch):
        send = AsyncMock(return_value={"success": True, "data": {"bot_id": "b1"}})
        _service(monkeypatch, send_bot_to_meeting=send)
        result = await mod.internal_recall_send_bot(
            "https://zoom.us/j/1", join_at="2025-01-15T10:00:00Z", runtime_context={"agent_id": "agent-9"}
        )
        assert result == {"success": True, "data": {"bot_id": "b1"}}
        kwargs = send.await_args.kwargs
        assert kwargs["agent_id"] == "agent-9"
        assert kwargs["join_at"].isoformat() == "2025-01-15T10:00:00+00:00"
        assert kwargs["meeting_url"] == "https://zoom.us/j/1"

    async def test_exception(self, monkeypatch):
        _service(monkeypatch, send_bot_to_meeting=AsyncMock(side_effect=RuntimeError("api 500")))
        result = await mod.internal_recall_send_bot("https://zoom.us/j/1", runtime_context={"agent_id": "a"})
        assert result == {"success": False, "error": "api 500"}


class TestSimpleWrappersErrors:
    @pytest.mark.parametrize(
        ("func_name", "method"),
        [
            ("internal_recall_get_bot_status", "get_bot"),
            ("internal_recall_get_transcript", "get_transcript"),
            ("internal_recall_get_recording", "get_recording"),
            ("internal_recall_remove_bot", "remove_bot"),
        ],
    )
    async def test_service_exception(self, monkeypatch, func_name, method):
        _service(monkeypatch, **{method: AsyncMock(side_effect=RuntimeError("upstream"))})
        monkeypatch.setattr(mod, "bot_belongs_to_agent", AsyncMock(return_value=True))
        result = await getattr(mod, func_name)("bot-1", runtime_context=object())
        assert result == {"success": False, "error": "upstream"}

    async def test_list_bots_exception(self, monkeypatch):
        _service(monkeypatch)
        monkeypatch.setattr(mod, "list_agent_bots", AsyncMock(side_effect=RuntimeError("upstream")))
        result = await mod.internal_recall_list_bots(status="done", runtime_context=object())
        assert result == {"success": False, "error": "upstream"}


TRANSCRIPT = {"success": True, "data": {"full_text": "Alice: hi", "segments": [{"s": 1}], "segment_count": 1}}


class TestSummarizeKnowledgeBase:
    @pytest.fixture(autouse=True)
    def _patch(self, monkeypatch):
        monkeypatch.setattr(mod, "internal_recall_get_transcript", AsyncMock(return_value=TRANSCRIPT))
        monkeypatch.setattr(
            mod,
            "internal_recall_get_bot_status",
            AsyncMock(return_value={"success": True, "data": {"meeting_url": "https://m", "bot_name": "Bot"}}),
        )

    async def test_knowledge_base_not_found(self):
        kb_result = MagicMock()
        kb_result.scalar_one_or_none.return_value = None
        db = MagicMock()
        db.execute = AsyncMock(return_value=kb_result)
        ctx = SimpleNamespace(db_session=db, tenant_id="t1")
        result = await mod.internal_recall_summarize_meeting(
            "b1", save_to_knowledge_base=True, knowledge_base_id="kb-1", runtime_context=ctx
        )
        assert result["success"] is True
        assert result["data"]["transcript"] == "Alice: hi"
        assert result["data"]["meeting_info"]["meeting_url"] == "https://m"
        assert "saved_to_knowledge_base" not in result["data"]
        db.execute.assert_awaited_once()

    async def test_no_db_session_skips_lookup(self):
        result = await mod.internal_recall_summarize_meeting(
            "b1", save_to_knowledge_base=True, knowledge_base_id="kb-1", runtime_context={"agent_id": "a"}
        )
        assert result["success"] is True
        assert "saved_to_knowledge_base" not in result["data"]

    async def test_knowledge_base_lookup_error_is_reported(self):
        db = MagicMock()
        db.execute = AsyncMock(side_effect=RuntimeError("db gone"))
        ctx = SimpleNamespace(db_session=db, tenant_id="t1")
        result = await mod.internal_recall_summarize_meeting(
            "b1", save_to_knowledge_base=True, knowledge_base_id="kb-1", runtime_context=ctx
        )
        assert result["success"] is True
        assert result["data"]["knowledge_base_error"] == "db gone"

    async def test_unexpected_error(self, monkeypatch):
        monkeypatch.setattr(mod, "internal_recall_get_transcript", AsyncMock(side_effect=RuntimeError("boom")))
        result = await mod.internal_recall_summarize_meeting("b1", runtime_context=object())
        assert result == {"success": False, "error": "boom"}
