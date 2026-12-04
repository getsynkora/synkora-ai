"""Unit tests for ConversationMemoryService and MemorySummarizer."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.models.message import MessageRole
from src.services.agents import conversation_memory_service as mod
from src.services.agents.conversation_memory_service import (
    ConversationMemoryConfig,
    ConversationMemoryService,
    MemorySummarizer,
    get_conversation_memory_service,
)

pytestmark = pytest.mark.unit

CACHE_PATH = "src.services.cache.conversation_cache_service.get_conversation_cache"
TOKEN_COUNT_PATH = "src.services.agents.token_counter.TokenCounter.count_messages_tokens"


def _msgs(n: int, role: str = "user") -> list[dict[str, str]]:
    return [{"role": role, "content": f"message {i}"} for i in range(n)]


def _conversation(**overrides):
    values = {"id": uuid4(), "context_summary": None, "summary_message_count": 0, "message_count": 0}
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.fixture
def cache():
    cache = MagicMock()
    cache.get_conversation_history = AsyncMock(return_value=None)
    cache.set_conversation_history = AsyncMock()
    cache.get_conversation_summary = AsyncMock(return_value=None)
    cache.set_conversation_summary = AsyncMock()
    cache.append_message = AsyncMock(return_value=True)
    cache.invalidate = AsyncMock()
    with patch(CACHE_PATH, return_value=cache):
        yield cache


@pytest.fixture
def db():
    db = MagicMock()
    db.get = AsyncMock(return_value=None)
    db.execute = AsyncMock()
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    return db


def _db_messages(db, rows):
    result = MagicMock()
    result.scalars.return_value.all.return_value = rows
    db.execute.return_value = result


class TestGetConversationContext:
    async def test_missing_conversation_returns_external_context(self, db, cache):
        external = _msgs(2)

        ctx = await ConversationMemoryService(db).get_conversation_context(str(uuid4()), external_context=external)

        assert ctx == {
            "messages": external,
            "summary": None,
            "needs_summarization": False,
            "total_messages": 2,
            "estimated_tokens": 0,
        }
        cache.get_conversation_history.assert_not_awaited()

    async def test_missing_conversation_without_external_context(self, db, cache):
        ctx = await ConversationMemoryService(db).get_conversation_context(uuid4())

        assert ctx["messages"] == []
        assert ctx["total_messages"] == 0

    async def test_cache_hit_skips_db_load(self, db, cache):
        conversation = _conversation(message_count=3)
        db.get.return_value = conversation
        cache.get_conversation_history.return_value = _msgs(3)
        cache.get_conversation_summary.return_value = "cached summary"
        conv_id = str(conversation.id)

        ctx = await ConversationMemoryService(db).get_conversation_context(conv_id, max_messages=7)

        assert ctx["messages"] == _msgs(3)
        assert ctx["summary"] == "cached summary"
        assert ctx["total_messages"] == 3
        assert ctx["estimated_tokens"] > 0
        assert ctx["needs_summarization"] is False
        cache.get_conversation_history.assert_awaited_once_with(conv_id, limit=7)
        db.execute.assert_not_awaited()
        cache.set_conversation_history.assert_not_awaited()

    async def test_cache_miss_loads_from_db_and_caches(self, db, cache):
        conversation = _conversation(context_summary="db summary", summary_message_count=1, message_count=9)
        db.get.return_value = conversation
        _db_messages(
            db,
            [
                SimpleNamespace(role=MessageRole.USER, content="hi"),
                SimpleNamespace(role=MessageRole.ASSISTANT, content=None),
            ],
        )

        ctx = await ConversationMemoryService(db).get_conversation_context(conversation.id)

        expected = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": ""}]
        assert ctx["messages"] == expected
        assert ctx["summary"] == "db summary"
        assert ctx["total_messages"] == 9
        # 9 - 1 = 8 messages since last summary >= incremental threshold (5)
        assert ctx["needs_summarization"] is True
        cache.set_conversation_history.assert_awaited_once_with(str(conversation.id), expected, ttl=7200)
        # DB summary is re-cached
        cache.set_conversation_summary.assert_awaited_once_with(str(conversation.id), "db summary", ttl=7200)

    async def test_empty_db_result_is_not_cached_and_summary_can_be_skipped(self, db, cache):
        conversation = _conversation()
        db.get.return_value = conversation
        _db_messages(db, [])

        ctx = await ConversationMemoryService(db).get_conversation_context(conversation.id, include_summary=False)

        assert ctx["messages"] == []
        assert ctx["summary"] is None
        assert ctx["total_messages"] == 0
        cache.set_conversation_history.assert_not_awaited()
        cache.get_conversation_summary.assert_not_awaited()

    async def test_longer_external_context_takes_precedence(self, db, cache):
        conversation = _conversation()
        db.get.return_value = conversation
        cache.get_conversation_history.return_value = _msgs(2)
        external = _msgs(12, role="assistant")

        ctx = await ConversationMemoryService(db).get_conversation_context(conversation.id, external_context=external)

        assert ctx["messages"] == external
        assert ctx["summary"] is None
        # 12 messages with no summary >= SUMMARIZE_AFTER_MESSAGES (10)
        assert ctx["needs_summarization"] is True
        assert ctx["total_messages"] == 12


class TestSaveSummary:
    async def test_saves_to_db_and_cache(self, db, cache):
        conversation = _conversation()
        db.get.return_value = conversation

        ok = await ConversationMemoryService(db).save_summary(str(conversation.id), "sum", 12, token_count=99)

        assert ok is True
        assert conversation.context_summary == "sum"
        assert conversation.summary_message_count == 12
        assert conversation.total_tokens_estimated == 99
        assert conversation.summary_updated_at is not None
        db.commit.assert_awaited_once()
        cache.set_conversation_summary.assert_awaited_once_with(str(conversation.id), "sum", ttl=7200)

    async def test_missing_conversation_still_caches(self, db, cache):
        conv_id = uuid4()

        ok = await ConversationMemoryService(db).save_summary(conv_id, "sum", 3)

        assert ok is True
        db.commit.assert_not_awaited()
        cache.set_conversation_summary.assert_awaited_once_with(str(conv_id), "sum", ttl=7200)

    async def test_failure_rolls_back_and_returns_false(self, db, cache):
        db.get.return_value = _conversation()
        db.commit.side_effect = RuntimeError("db down")

        ok = await ConversationMemoryService(db).save_summary(uuid4(), "sum", 3)

        assert ok is False
        db.rollback.assert_awaited_once()
        cache.set_conversation_summary.assert_not_awaited()


class TestCacheHelpers:
    async def test_append_message_delegates_to_cache(self, db, cache):
        conv_id = uuid4()

        assert await ConversationMemoryService(db).append_message(conv_id, "user", "hello") is True
        cache.append_message.assert_awaited_once_with(str(conv_id), {"role": "user", "content": "hello"})

    async def test_invalidate_cache(self, db, cache):
        conv_id = uuid4()

        await ConversationMemoryService(db).invalidate_cache(conv_id)

        cache.invalidate.assert_awaited_once_with(str(conv_id))


class TestServiceHelpers:
    def test_merge_contexts_prefers_longer_external(self, db):
        service = ConversationMemoryService(db)

        assert service._merge_contexts(_msgs(1), _msgs(2)) == _msgs(2)
        assert service._merge_contexts(_msgs(3), _msgs(2)) == _msgs(3)
        assert service._merge_contexts(_msgs(2), _msgs(2, role="assistant")) == _msgs(2)

    def test_should_summarize_without_existing_summary(self, db):
        service = ConversationMemoryService(db)

        assert service._should_summarize(10, 0, None, 0, 0) is True
        assert service._should_summarize(1, 15000, None, 0, 0) is True
        assert service._should_summarize(9, 14999, None, 0, 0) is False

    def test_should_summarize_with_existing_summary(self, db):
        service = ConversationMemoryService(db)

        assert service._should_summarize(50, 99999, "s", 10, 15) is True
        assert service._should_summarize(50, 99999, "s", 10, 14) is False

    def test_estimate_tokens_falls_back_to_char_count(self, db):
        messages = [{"role": "user", "content": "a" * 40}, {"role": "assistant"}]

        with patch(TOKEN_COUNT_PATH, side_effect=RuntimeError("no tiktoken")):
            assert ConversationMemoryService(db)._estimate_tokens(messages) == 10

    def test_get_conversation_memory_service_is_cached_per_session(self, db, monkeypatch):
        monkeypatch.setattr(mod, "_memory_service_instances", {})
        other_db = MagicMock()

        first = get_conversation_memory_service(db)

        assert first.db is db
        assert get_conversation_memory_service(db) is first
        assert get_conversation_memory_service(other_db) is not first


class TestMemorySummarizer:
    def test_default_and_custom_config(self):
        config = ConversationMemoryConfig()

        assert isinstance(MemorySummarizer(None).config, ConversationMemoryConfig)
        assert MemorySummarizer(None, config).config is config

    async def test_below_thresholds_returns_input_unchanged(self):
        messages = _msgs(3)

        result = await MemorySummarizer(AsyncMock()).summarize_if_needed(messages, existing_summary="old")

        assert result == (messages, "old")

    async def test_forced_but_too_few_messages_returns_input_unchanged(self):
        messages = _msgs(8)

        result = await MemorySummarizer(AsyncMock()).summarize_if_needed(messages, force=True)

        assert result == (messages, None)

    async def test_summarizes_older_messages_and_keeps_recent(self):
        summarizer = MemorySummarizer(AsyncMock())
        summarizer._generate_summary = AsyncMock(return_value="new summary")
        messages = _msgs(12)

        recent, summary = await summarizer.summarize_if_needed(messages, existing_summary="old")

        assert recent == messages[-8:]
        assert summary == "new summary"
        summarizer._generate_summary.assert_awaited_once_with(messages[:4], "old")

    async def test_token_threshold_triggers_summarization(self):
        summarizer = MemorySummarizer(AsyncMock())
        summarizer._generate_summary = AsyncMock(return_value="s")
        messages = _msgs(9)

        with patch(TOKEN_COUNT_PATH, return_value=15000):
            recent, summary = await summarizer.summarize_if_needed(messages)

        assert recent == messages[-8:]
        assert summary == "s"

    async def test_generate_summary_uses_context_summarizer(self):
        llm = AsyncMock()
        fake = MagicMock()
        fake.summarize_messages = AsyncMock(return_value="llm summary")

        with patch("src.services.agents.context_summarizer.ContextSummarizer", return_value=fake) as cls:
            summary = await MemorySummarizer(llm)._generate_summary(_msgs(2), "old")

        assert summary == "llm summary"
        cls.assert_called_once_with(llm)
        assert fake.summarize_messages.await_args.kwargs["messages"] == _msgs(2)

    async def test_generate_summary_falls_back_when_summarizer_fails(self):
        fake = MagicMock()
        fake.summarize_messages = AsyncMock(side_effect=RuntimeError("llm down"))
        messages = [
            {"role": "user", "content": "need a report"},
            {"role": "assistant", "content": "ok"},
            {"role": "user", "content": "x" * 300},
        ]

        with patch("src.services.agents.context_summarizer.ContextSummarizer", return_value=fake):
            summary = await MemorySummarizer(AsyncMock())._generate_summary(messages, "prior context")

        assert summary == f"Previous context: prior context | Recent user requests: need a report; {'x' * 200}"

    def test_simple_summary_variants(self):
        summarizer = MemorySummarizer(None)
        users = [{"role": "user", "content": f"req {i}"} for i in range(7)]

        assert summarizer._simple_summary([{"role": "assistant", "content": "a"}]) == ""
        assert summarizer._simple_summary([], "p" * 600) == f"Previous context: {'p' * 500}"
        # Only the last five user messages are kept
        assert summarizer._simple_summary(users) == "Recent user requests: req 2; req 3; req 4; req 5; req 6"

    def test_estimate_tokens_falls_back_to_char_count(self):
        with patch(TOKEN_COUNT_PATH, side_effect=RuntimeError("no tiktoken")):
            assert MemorySummarizer(None)._estimate_tokens([{"content": "a" * 8}, {}]) == 2
