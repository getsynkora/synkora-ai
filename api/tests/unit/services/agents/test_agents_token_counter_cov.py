"""Unit tests for src/services/agents/token_counter.py."""

from unittest.mock import MagicMock, patch

import pytest
import tiktoken

from src.services.agents import token_counter as mod
from src.services.agents.token_counter import TokenCounter, count_messages_tokens, estimate_tokens


@pytest.fixture(autouse=True)
def _clear_encoding_cache():
    TokenCounter.get_encoding.cache_clear()
    yield
    TokenCounter.get_encoding.cache_clear()


def _failing_encoding():
    enc = MagicMock()
    enc.encode.side_effect = RuntimeError("encode failed")
    return enc


class TestGetEncoding:
    def test_known_model_prefix(self):
        assert TokenCounter.get_encoding("gpt-4o-mini-2024-07-18").name in {"cl100k_base", "o200k_base"}

    def test_unknown_model_uses_default_encoding(self):
        assert TokenCounter.get_encoding("totally-unknown-model").name == "cl100k_base"

    def test_falls_back_to_cl100k_when_encoding_lookup_fails(self):
        sentinel = object()
        with patch.object(mod.tiktoken, "get_encoding", side_effect=[RuntimeError("no such encoding"), sentinel]) as ge:
            assert TokenCounter.get_encoding("some-odd-model") is sentinel
        assert ge.call_args_list[-1].args == ("cl100k_base",)


class TestCountTokens:
    def test_empty_text_is_zero(self):
        assert TokenCounter.count_tokens("") == 0

    def test_counts_with_tiktoken(self):
        text = "hello world, this is a test"
        expected = len(tiktoken.get_encoding("cl100k_base").encode(text))
        assert TokenCounter.count_tokens(text, "gpt-4") == expected
        assert estimate_tokens(text) == expected

    def test_fallback_estimate_when_encoding_fails(self):
        with patch.object(TokenCounter, "get_encoding", side_effect=RuntimeError("boom")):
            assert TokenCounter.count_tokens("a" * 41) == 10

    def test_count_prompt_tokens_adds_system_overhead(self):
        prompt_only = TokenCounter.count_prompt_tokens("hello there")
        system = TokenCounter.count_tokens("be nice")
        assert TokenCounter.count_prompt_tokens("hello there", "be nice") == (
            prompt_only + system + TokenCounter.SYSTEM_PROMPT_OVERHEAD
        )
        assert prompt_only == TokenCounter.count_tokens("hello there")


class TestCountMessagesTokens:
    def test_empty_messages(self):
        assert TokenCounter.count_messages_tokens([]) == 0

    def test_counts_content_role_and_overhead(self):
        enc = tiktoken.get_encoding("cl100k_base")
        messages = [{"role": "user", "content": "hello world"}, {"role": "assistant"}, {"content": "no role"}]
        raw = sum(len(enc.encode(s)) for s in ["hello world", "user", "assistant", "no role"])
        assert TokenCounter.count_messages_tokens(messages, include_overhead=False) == raw
        assert TokenCounter.count_messages_tokens(messages) == raw + 3 * TokenCounter.MESSAGE_TOKEN_OVERHEAD
        assert count_messages_tokens(messages) == raw + 3 * TokenCounter.MESSAGE_TOKEN_OVERHEAD

    def test_fallback_when_encode_fails(self):
        with patch.object(TokenCounter, "get_encoding", return_value=_failing_encoding()):
            total = TokenCounter.count_messages_tokens(
                [{"role": "assistant", "content": "x" * 40}], include_overhead=False
            )
        # 40 // 4 for content + len("assistant") // 4 for the role
        assert total == 10 + 2


class TestBudgetAndTruncate:
    @pytest.mark.parametrize(
        ("input_tokens", "max_ctx", "ratio", "expected"),
        [(100, 1000, 0.2, 700), (950, 1000, 0.2, 0), (0, 1000, 0.0, 1000)],
    )
    def test_estimate_response_budget(self, input_tokens, max_ctx, ratio, expected):
        assert TokenCounter.estimate_response_budget(input_tokens, max_ctx, ratio) == expected

    def test_truncate_empty_and_short_text_unchanged(self):
        assert TokenCounter.truncate_to_tokens("", 5) == ""
        assert TokenCounter.truncate_to_tokens("short", 50) == "short"

    def test_truncate_long_text_fits_budget(self):
        text = "word " * 200
        result = TokenCounter.truncate_to_tokens(text, 20)
        assert result.endswith("...")
        assert TokenCounter.count_tokens(result) <= 20
        assert text.startswith(result[:-3])

    def test_truncate_without_suffix(self):
        text = "word " * 200
        result = TokenCounter.truncate_to_tokens(text, 10, suffix="")
        assert TokenCounter.count_tokens(result) == 10
        assert text.startswith(result)

    def test_truncate_falls_back_to_char_estimate(self):
        enc = MagicMock()
        # count_tokens -> 100 tokens, suffix -> 1 token, then encoding the text fails
        enc.encode.side_effect = [list(range(100)), [1], RuntimeError("encode failed")]
        with patch.object(TokenCounter, "get_encoding", return_value=enc):
            result = TokenCounter.truncate_to_tokens("abcdefghij" * 10, 5)
        assert result == "abcdefghij" * 2 + "..."
