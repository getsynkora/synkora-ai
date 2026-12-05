"""Unit tests for ContextManager: memory tiers, context building, compression and incremental updates."""

import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.context_manager import (
    ContextConfig,
    ContextManager,
    ContextStrategy,
    MemoryPriority,
)

pytestmark = pytest.mark.unit

TOKEN_COUNTER_MODULE = "src.services.agents.token_counter"


def _msgs(n: int, prefix: str = "message number") -> list[dict[str, str]]:
    return [{"role": "user", "content": f"{prefix} {i}"} for i in range(n)]


def _part(context: dict, part_type: str) -> dict:
    return next(p for p in context["context_parts"] if p["type"] == part_type)


@pytest.fixture
def no_token_counter(monkeypatch):
    """Make `from src.services.agents.token_counter import ...` raise ImportError."""
    monkeypatch.setitem(sys.modules, TOKEN_COUNTER_MODULE, None)


class TestTokenEstimation:
    def test_estimate_tokens_fallback_without_token_counter(self, no_token_counter):
        assert ContextManager().estimate_tokens("a" * 40) == 10

    def test_count_messages_tokens_fallback_without_token_counter(self, no_token_counter):
        messages = [{"role": "user", "content": "a" * 40}, {"role": "assistant", "content": "b" * 8}, {"role": "x"}]

        assert ContextManager().count_messages_tokens(messages) == 12

    def test_count_messages_tokens_uses_token_counter(self):
        manager = ContextManager()

        assert manager.count_messages_tokens(_msgs(3)) > 0
        assert manager.count_messages_tokens([]) <= manager.count_messages_tokens(_msgs(1))


class TestMemoryTiers:
    def test_add_context_routes_by_priority(self):
        manager = ContextManager()

        manager.add_context("always", MemoryPriority.PERMANENT, "identity", {"k": 1})
        manager.add_context("session", MemoryPriority.MEDIUM_TERM, "decision")
        manager.add_context("now", MemoryPriority.SHORT_TERM, "tool_result")

        assert [i.content for i in manager.permanent_context] == ["always"]
        assert manager.permanent_context[0].metadata == {"k": 1}
        assert manager.permanent_context[0].item_type == "identity"
        assert manager.permanent_context[0].token_count == manager.estimate_tokens("always")
        assert [i.content for i in manager.medium_term_context] == ["session"]
        assert manager.medium_term_context[0].metadata == {}
        assert [i.content for i in manager.short_term_context] == ["now"]

    def test_short_term_is_trimmed_to_configured_size(self):
        manager = ContextManager(ContextConfig(hierarchical_short_term_size=2))

        for i in range(4):
            manager.add_to_short_term(f"item {i}")

        assert [i.content for i in manager.short_term_context] == ["item 2", "item 3"]
        assert manager.short_term_context[0].item_type == "context"

    def test_convenience_adders_use_default_item_types(self):
        manager = ContextManager()

        manager.add_to_medium_term("m")
        manager.add_to_permanent("p", metadata={"src": "user"})

        assert manager.medium_term_context[0].item_type == "session_context"
        assert manager.medium_term_context[0].priority == MemoryPriority.MEDIUM_TERM
        assert manager.permanent_context[0].item_type == "preference"
        assert manager.permanent_context[0].priority == MemoryPriority.PERMANENT
        assert manager.permanent_context[0].metadata == {"src": "user"}

    def test_clear_methods(self):
        manager = ContextManager()
        manager.add_to_short_term("s")
        manager.add_to_medium_term("m")
        manager.add_to_permanent("p")
        manager.build_context_incremental("conv", _msgs(2))

        manager.clear_all()

        assert manager.short_term_context == []
        assert manager.medium_term_context == []
        assert len(manager.permanent_context) == 1
        assert manager.get_stats()["incremental_state"]["has_cached_context"] is False

        manager.clear_permanent()
        assert manager.permanent_context == []

    def test_reset_incremental_state(self):
        manager = ContextManager()
        manager.build_context_incremental("conv", _msgs(2))
        assert manager.get_stats()["incremental_state"]["conversation_id"] == "conv"

        manager.reset_incremental_state()

        assert manager.get_stats()["incremental_state"] == {
            "conversation_id": None,
            "last_message_count": 0,
            "last_token_count": 0,
            "has_cached_context": False,
        }

    def test_get_stats(self):
        manager = ContextManager(ContextConfig(strategy=ContextStrategy.HIERARCHICAL, max_tokens=999))
        manager.add_to_short_term("short term content")
        manager.add_to_medium_term("medium term content")
        manager.add_to_permanent("permanent content")
        manager.add_to_permanent("more permanent content")

        stats = manager.get_stats()

        assert stats["permanent_items"] == 2
        assert stats["medium_term_items"] == 1
        assert stats["short_term_items"] == 1
        assert stats["total_items"] == 4
        assert stats["permanent_tokens"] == sum(i.token_count for i in manager.permanent_context)
        assert stats["medium_term_tokens"] == manager.medium_term_context[0].token_count
        assert stats["short_term_tokens"] == manager.short_term_context[0].token_count
        assert stats["strategy"] == "hierarchical"
        assert stats["max_tokens"] == 999
        assert stats["auto_summarize_enabled"] is True


class TestSlidingWindowAndDelta:
    def test_sliding_window_keeps_most_recent(self):
        manager = ContextManager(ContextConfig(sliding_window_size=3))
        messages = _msgs(5)

        assert manager.apply_sliding_window(messages) == messages[-3:]

    def test_sliding_window_noop_when_within_window(self):
        manager = ContextManager(ContextConfig(sliding_window_size=5))
        messages = _msgs(5)

        assert manager.apply_sliding_window(messages) == messages

    def test_hierarchical_strategy(self):
        manager = ContextManager(ContextConfig(hierarchical_short_term_size=2))

        assert manager._apply_hierarchical_strategy(_msgs(2)) == _msgs(2)
        assert manager._apply_hierarchical_strategy(_msgs(5)) == _msgs(5)[-2:]

    def test_get_context_delta(self):
        messages = _msgs(5)

        assert ContextManager().get_context_delta(messages, 3) == messages[3:]
        assert ContextManager().get_context_delta(messages, 5) == []


class TestShouldSummarize:
    def test_disabled_auto_summarize(self):
        manager = ContextManager(ContextConfig(auto_summarize=False, summarize_threshold_messages=1))

        assert manager.should_summarize(_msgs(50)) is False

    def test_message_threshold_without_summary(self):
        manager = ContextManager(ContextConfig(summarize_threshold_messages=3))

        assert manager.should_summarize(_msgs(3)) is True

    def test_token_threshold_without_summary(self):
        manager = ContextManager(ContextConfig(summarize_threshold_messages=100, summarize_threshold_tokens=5))

        assert manager.should_summarize(_msgs(4)) is True

    def test_below_all_thresholds_without_summary(self):
        manager = ContextManager()

        assert manager.should_summarize(_msgs(2)) is False

    def test_incremental_threshold_with_existing_summary(self):
        manager = ContextManager(ContextConfig(incremental_threshold_messages=5))

        assert manager.should_summarize(_msgs(15), "summary", summary_message_count=10) is True
        assert manager.should_summarize(_msgs(14), "summary", summary_message_count=10) is False


class TestMaybeSummarizeOldMessages:
    async def test_no_summarization_needed_returns_input(self):
        manager = ContextManager()
        messages = _msgs(3)

        assert await manager.maybe_summarize_old_messages(messages, AsyncMock(), "old") == (messages, "old")

    async def test_not_enough_messages_to_split_returns_input(self):
        manager = ContextManager(ContextConfig(summarize_threshold_messages=2, keep_recent_messages=10))
        messages = _msgs(4)

        assert await manager.maybe_summarize_old_messages(messages, AsyncMock()) == (messages, None)

    async def test_summarizer_failure_falls_back_to_sliding_window(self):
        manager = ContextManager(
            ContextConfig(summarize_threshold_messages=4, keep_recent_messages=2, sliding_window_size=3)
        )
        messages = _msgs(6)
        failing = MagicMock()
        failing.summarize_messages = AsyncMock(side_effect=RuntimeError("llm down"))

        with patch("src.services.agents.context_summarizer.ContextSummarizer", return_value=failing):
            recent, summary = await manager.maybe_summarize_old_messages(messages, AsyncMock())

        assert recent == messages[-3:]
        assert summary is None

    async def test_existing_summary_is_passed_as_context_prefix(self):
        manager = ContextManager(
            ContextConfig(
                summarize_threshold_messages=4,
                keep_recent_messages=2,
                incremental_threshold_messages=1,
                summary_max_tokens=321,
            )
        )
        messages = _msgs(6)
        summarizer = MagicMock()
        summarizer.summarize_messages = AsyncMock(return_value="updated")

        with patch("src.services.agents.context_summarizer.ContextSummarizer", return_value=summarizer):
            recent, summary = await manager.maybe_summarize_old_messages(messages, AsyncMock(), "earlier facts")

        assert (recent, summary) == (messages[-2:], "updated")
        kwargs = summarizer.summarize_messages.await_args.kwargs
        assert kwargs["messages"] == messages[:-2]
        assert kwargs["max_summary_length"] == 321
        assert kwargs["context_prefix"].startswith("Previous summary:\nearlier facts")


class TestBuildContext:
    def test_all_memory_tiers_are_included_in_order(self):
        manager = ContextManager()
        manager.add_to_permanent("identity fact", item_type="identity")
        manager.add_to_medium_term("session decision", item_type="decision")
        manager.add_to_short_term("tool output", item_type="tool_result", metadata={"tool": "x"})
        messages = _msgs(3)

        context = manager.build_context(
            system_prompt="You are helpful",
            messages=messages,
            user_preferences="likes brevity",
            current_goals="ship it",
            relevant_history="earlier we discussed Y",
            conversation_summary="summary so far",
        )

        assert [p["type"] for p in context["context_parts"]] == [
            "system_prompt",
            "user_preferences",
            "current_goals",
            "identity",
            "conversation_summary",
            "relevant_history",
            "decision",
            "tool_result",
            "recent_messages",
        ]
        assert _part(context, "system_prompt")["memory_tier"] == "permanent"
        assert _part(context, "conversation_summary")["memory_tier"] == "long_term"
        assert _part(context, "relevant_history")["memory_tier"] == "medium_term"
        assert _part(context, "tool_result") == {
            "type": "tool_result",
            "content": "tool output",
            "memory_tier": "short_term",
            "metadata": {"tool": "x"},
        }
        assert _part(context, "recent_messages")["content"] == messages
        assert context["strategy_used"] == "combined"
        assert context["has_summary"] is True
        assert context["memory_stats"] == {"permanent": 1, "long_term": 1, "medium_term": 2, "short_term": 4}

        expected_tokens = sum(
            manager.estimate_tokens(text)
            for text in (
                "You are helpful",
                "likes brevity",
                "ship it",
                "identity fact",
                "summary so far",
                "earlier we discussed Y",
                "session decision",
                "tool output",
                *(m["content"] for m in messages),
            )
        )
        assert context["estimated_tokens"] == expected_tokens

    def test_minimal_context_has_only_recent_messages(self):
        context = ContextManager().build_context(system_prompt="", messages=[])

        assert context["context_parts"] == [{"type": "recent_messages", "content": [], "memory_tier": "short_term"}]
        assert context["estimated_tokens"] == 0
        assert context["has_summary"] is False
        assert context["memory_stats"] == {"permanent": 0, "long_term": 0, "medium_term": 0, "short_term": 0}

    def test_relevant_history_dropped_when_rag_disabled(self):
        manager = ContextManager(ContextConfig(rag_enabled=False))

        context = manager.build_context(system_prompt="sys", messages=_msgs(1), relevant_history="history")

        assert "relevant_history" not in [p["type"] for p in context["context_parts"]]

    def test_sliding_window_strategy(self):
        manager = ContextManager(ContextConfig(strategy=ContextStrategy.SLIDING_WINDOW, sliding_window_size=2))
        messages = _msgs(5)

        context = manager.build_context(system_prompt="sys", messages=messages)

        assert _part(context, "recent_messages")["content"] == messages[-2:]
        assert context["strategy_used"] == "sliding_window"

    def test_hierarchical_strategy(self):
        manager = ContextManager(
            ContextConfig(strategy=ContextStrategy.HIERARCHICAL, hierarchical_short_term_size=3, sliding_window_size=1)
        )
        messages = _msgs(6)

        context = manager.build_context(system_prompt="sys", messages=messages)

        assert _part(context, "recent_messages")["content"] == messages[-3:]
        assert context["strategy_used"] == "hierarchical"

    def test_over_budget_context_drops_oldest_messages(self):
        manager = ContextManager(ContextConfig(max_tokens=60, sliding_window_size=50))
        messages = _msgs(30, prefix="a fairly long message body number")

        context = manager.build_context(system_prompt="sys", messages=messages, conversation_summary="short summary")

        kept = _part(context, "recent_messages")["content"]
        assert 0 < len(kept) < len(messages)
        assert kept == messages[-len(kept) :]
        assert _part(context, "system_prompt")["content"] == "sys"
        assert _part(context, "conversation_summary")["content"] == "short summary"
        kept_tokens = sum(manager.estimate_tokens(m["content"]) for m in kept)
        assert kept_tokens <= int(60 * 0.8)

    def test_over_budget_system_prompt_is_truncated(self):
        manager = ContextManager(ContextConfig(max_tokens=20))
        system_prompt = "word " * 200

        context = manager.build_context(system_prompt=system_prompt, messages=_msgs(2))

        assert [p["type"] for p in context["context_parts"]] == ["system_prompt"]
        truncated = context["context_parts"][0]["content"]
        assert len(truncated) < len(system_prompt)
        assert system_prompt.startswith(truncated.removesuffix("..."))


class TestCompressionHelpers:
    def test_compress_messages_keeps_newest_within_budget(self, no_token_counter):
        manager = ContextManager()
        messages = [{"role": "user", "content": "x" * 40} for _ in range(5)]  # 10 tokens each

        assert manager._compress_messages(messages, token_budget=25) == messages[-2:]
        assert manager._compress_messages(messages, token_budget=5) == []
        assert manager._compress_messages(messages, token_budget=1000) == messages

    def test_compress_context_truncates_by_chars_without_token_counter(self, no_token_counter):
        manager = ContextManager()
        parts = [
            {"type": "recent_messages", "content": [{"role": "user", "content": "y" * 40}]},
            {"type": "conversation_summary", "content": "s" * 400},
            {"type": "system_prompt", "content": "p" * 40},
            {"type": "unknown_type", "content": "ignored"},
        ]

        compressed = manager._compress_context(parts, target_tokens=30)

        # Priority order: system prompt first, then summary truncated to the remaining budget
        assert [p["type"] for p in compressed] == ["system_prompt", "conversation_summary"]
        assert compressed[0]["content"] == "p" * 40
        assert compressed[1]["content"] == "s" * 80 + "..."

    def test_compress_context_fits_messages_into_remaining_budget(self, no_token_counter):
        manager = ContextManager()
        messages = [{"role": "user", "content": "y" * 40} for _ in range(6)]  # 10 tokens each
        parts = [
            {"type": "system_prompt", "content": "p" * 40},
            {"type": "user_preferences", "content": "u" * 40},
            {"type": "recent_messages", "content": messages},
        ]

        compressed = manager._compress_context(parts, target_tokens=45)

        assert [p["type"] for p in compressed] == ["system_prompt", "user_preferences", "recent_messages"]
        assert compressed[2]["content"] == messages[-2:]


class TestBuildContextIncremental:
    def test_first_call_is_full_rebuild(self):
        manager = ContextManager()
        messages = _msgs(3)

        context = manager.build_context_incremental("conv-1", messages, system_prompt="sys", existing_summary="sum")

        assert context["incremental_update"] is False
        assert context["has_summary"] is True
        assert _part(context, "recent_messages")["content"] == messages
        state = manager.get_stats()["incremental_state"]
        assert state == {
            "conversation_id": "conv-1",
            "last_message_count": 3,
            "last_token_count": context["estimated_tokens"],
            "has_cached_context": True,
        }

    def test_new_messages_trigger_incremental_update(self):
        manager = ContextManager()
        first = _msgs(3)
        base = manager.build_context_incremental("conv-1", list(first), system_prompt="sys")
        base_tokens = base["estimated_tokens"]
        new = [{"role": "assistant", "content": "a brand new reply"}]

        updated = manager.build_context_incremental("conv-1", first + new, system_prompt="sys")

        assert updated is base
        assert updated["incremental_update"] is True
        assert updated["estimated_tokens"] == base_tokens + manager.count_messages_tokens(new)
        assert _part(updated, "recent_messages")["content"] == first + new
        assert manager.get_stats()["incremental_state"]["last_message_count"] == 4

    def test_incremental_update_beyond_window_still_tracks_counts(self):
        manager = ContextManager(ContextConfig(sliding_window_size=2))
        first = _msgs(2)
        manager.build_context_incremental("conv-1", list(first))
        extra = _msgs(3, prefix="later")

        updated = manager.build_context_incremental("conv-1", first + extra)

        assert updated["incremental_update"] is True
        assert manager.get_stats()["incremental_state"]["last_message_count"] == 5

    def test_same_conversation_without_new_messages_rebuilds(self):
        manager = ContextManager()
        messages = _msgs(2)
        manager.build_context_incremental("conv-1", messages)

        context = manager.build_context_incremental("conv-1", messages)

        assert context["incremental_update"] is False

    def test_different_conversation_rebuilds(self):
        manager = ContextManager()
        manager.build_context_incremental("conv-1", _msgs(2))

        context = manager.build_context_incremental("conv-2", _msgs(5))

        assert context["incremental_update"] is False
        state = manager.get_stats()["incremental_state"]
        assert state["conversation_id"] == "conv-2"
        assert state["last_message_count"] == 5
