"""Unit tests for ContextWindowGuard."""

import pytest

from src.services.agents import context_window_guard as mod
from src.services.agents.context_window_guard import (
    MODEL_CONTEXT_LIMITS,
    ContextExhaustedError,
    ContextGuardAction,
    ContextGuardResult,
    ContextWindowGuard,
    get_context_guard,
)

pytestmark = pytest.mark.unit


def _result(action: ContextGuardAction) -> ContextGuardResult:
    return ContextGuardResult(
        action=action, current_tokens=1, max_tokens=10, remaining_tokens=9, remaining_percentage=0.9
    )


class TestContextGuardResult:
    @pytest.mark.parametrize(
        ("action", "block", "warn", "summarize"),
        [
            (ContextGuardAction.OK, False, False, False),
            (ContextGuardAction.WARN, False, True, False),
            (ContextGuardAction.SUMMARIZE, False, True, True),
            (ContextGuardAction.BLOCK, True, False, False),
        ],
    )
    def test_flags(self, action, block, warn, summarize):
        result = _result(action)

        assert result.should_block is block
        assert result.should_warn is warn
        assert result.should_summarize is summarize


class TestGetModelLimit:
    def test_defaults_and_custom_thresholds(self):
        default = ContextWindowGuard()
        custom = ContextWindowGuard(warn_threshold=0.5, summarize_threshold=0.3, block_threshold=10)

        assert (default.warn_threshold, default.summarize_threshold, default.block_threshold) == (0.40, 0.25, 1000)
        assert (custom.warn_threshold, custom.summarize_threshold, custom.block_threshold) == (0.5, 0.3, 10)

    def test_exact_match_is_case_insensitive(self):
        guard = ContextWindowGuard()

        assert guard.get_model_limit("GPT-4") == 8000
        assert guard.get_model_limit("gemini-2.5-pro") == 1000000

    def test_partial_match(self):
        guard = ContextWindowGuard()

        assert guard.get_model_limit("anthropic/claude-opus-4-7-20260101") == MODEL_CONTEXT_LIMITS["claude-opus-4-7"]

    def test_unknown_model_uses_default(self):
        assert ContextWindowGuard().get_model_limit("zzz-unknown-model") == MODEL_CONTEXT_LIMITS["default"]


class TestEvaluate:
    def test_ok(self):
        result = ContextWindowGuard().evaluate("gpt-4", 1000, custom_limit=10000)

        assert result.action == ContextGuardAction.OK
        assert result.max_tokens == 10000
        assert result.remaining_tokens == 9000
        assert result.remaining_percentage == pytest.approx(0.9)
        assert result.message is None

    def test_warn(self):
        result = ContextWindowGuard().evaluate("gpt-4", 6500, custom_limit=10000)

        assert result.action == ContextGuardAction.WARN
        assert result.remaining_tokens == 3500
        assert "3500 tokens remaining (35.0%)" in result.message

    def test_summarize(self):
        result = ContextWindowGuard().evaluate("gpt-4", 8000, custom_limit=10000)

        assert result.action == ContextGuardAction.SUMMARIZE
        assert result.should_summarize is True
        assert "Summarization recommended" in result.message

    def test_block_at_absolute_threshold(self):
        result = ContextWindowGuard().evaluate("gpt-4", 9000, custom_limit=10000)

        assert result.action == ContextGuardAction.BLOCK
        assert result.should_block is True
        assert "1000 tokens remaining (minimum 1000 required)" in result.message

    def test_block_when_over_limit(self):
        result = ContextWindowGuard().evaluate("gpt-4", 9000)

        assert result.action == ContextGuardAction.BLOCK
        assert result.max_tokens == 8000
        assert result.remaining_tokens == -1000

    def test_uses_model_limit_when_no_custom_limit(self):
        result = ContextWindowGuard().evaluate("gpt-4o", 1000)

        assert result.max_tokens == 120000
        assert result.action == ContextGuardAction.OK


class TestCanAddMessage:
    def test_estimate_tokens_for_message(self):
        guard = ContextWindowGuard()

        assert guard.estimate_tokens_for_message("a" * 40) == 14
        assert guard.estimate_tokens_for_message("", role="system") == 4

    def test_can_add_when_room_remains(self):
        can_add, result = ContextWindowGuard().can_add_message("gpt-4o", 1000, "a" * 400)

        assert can_add is True
        assert result.current_tokens == 1000 + 104 + 4000
        assert result.action == ContextGuardAction.OK

    def test_cannot_add_when_response_would_exhaust_context(self):
        can_add, result = ContextWindowGuard().can_add_message("gpt-4", 3500, "hello", expected_response_tokens=4000)

        assert can_add is False
        assert result.action == ContextGuardAction.BLOCK


class TestMisc:
    def test_context_exhausted_error_carries_result(self):
        result = _result(ContextGuardAction.BLOCK)

        error = ContextExhaustedError("exhausted", result)

        assert str(error) == "exhausted"
        assert error.result is result
        assert ContextExhaustedError("x").result is None

    def test_get_context_guard_returns_singleton(self, monkeypatch):
        monkeypatch.setattr(mod, "_guard_instance", None)

        first = get_context_guard()

        assert isinstance(first, ContextWindowGuard)
        assert get_context_guard() is first
