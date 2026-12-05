"""Unit tests for tool-result context pruning helpers and edge branches."""

import json
from unittest.mock import patch

import pytest

from src.services.agents import context_pruning as mod
from src.services.agents.context_pruning import (
    RESULT_PRUNED_MARKER,
    PruningSettings,
    PruningStats,
    _aggressive_prune,
    _create_summary_placeholder,
    _extract_result_summary,
    _get_content_as_string,
    _get_content_length,
    _get_tool_name_for_result,
    _is_data_bearing_tool,
    _is_error_result,
    _looks_like_base64,
    _strip_base64_from_content,
    _trim_content,
    estimate_context_usage,
    prune_tool_results,
    should_prune,
)

pytestmark = pytest.mark.unit

B64 = "QUJD" * 400  # 1600 chars of valid base64 alphabet


def _tool(content, name: str = "", tool_call_id: str | None = None) -> dict:
    msg: dict = {"role": "tool", "content": content}
    if name:
        msg["name"] = name
    if tool_call_id:
        msg["tool_call_id"] = tool_call_id
    return msg


class TestContentHelpers:
    def test_get_content_length_by_type(self):
        assert _get_content_length("abcd") == 4
        assert _get_content_length({"a": 1}) == len(json.dumps({"a": 1}))
        assert _get_content_length(["ab", {"a": 1}, 123]) == 2 + len('{"a": 1}') + 3
        assert _get_content_length(12345) == 5
        assert _get_content_length(None) == 4

    def test_get_content_as_string_by_type(self):
        assert _get_content_as_string("abc") == "abc"
        assert json.loads(_get_content_as_string({"a": [1, 2]})) == {"a": [1, 2]}
        assert _get_content_as_string([1]) == json.dumps([1], indent=2)
        assert _get_content_as_string(42) == "42"

    def test_trim_content(self):
        settings = PruningSettings(max_result_chars=20, head_chars=5, tail_chars=3)

        assert _trim_content("short", settings) == "short"
        trimmed = _trim_content("H" * 5 + "m" * 30 + "T" * 3, settings)
        assert trimmed.startswith("HHHHH\n\n[... 30 characters trimmed")
        assert trimmed.endswith("TTT")

    def test_create_summary_placeholder(self):
        assert _create_summary_placeholder("search", 12345) == (
            "[Previous search result: 12,345 chars - cleared for context efficiency]"
        )

    def test_is_error_result(self):
        assert _is_error_result('{"error": "bad"}') is True
        assert _is_error_result('{"ok": true}') is False
        assert _is_error_result("[1, 2]") is False
        assert _is_error_result("Error: connection refused") is True
        assert _is_error_result("x" * 200 + " error") is False
        assert _is_error_result({"error": None}) is True
        assert _is_error_result({"data": 1}) is False
        assert _is_error_result(["error"]) is False

    def test_is_data_bearing_tool(self):
        settings = PruningSettings()

        assert _is_data_bearing_tool("INTERNAL_QUERY_database", settings) is True
        assert _is_data_bearing_tool("internal_github_get_file_content", settings) is True
        assert _is_data_bearing_tool("internal_send_email", settings) is False


class TestBase64Stripping:
    def test_looks_like_base64(self):
        assert _looks_like_base64("QUJD") is False  # too short
        assert _looks_like_base64("not base64! " * 20) is False
        assert _looks_like_base64(B64) is True
        assert _looks_like_base64("QUJD\n" * 50) is True

    def test_strips_base64_fields_from_dict_recursively(self):
        content = {
            "screenshot": B64,
            "image": "tiny",
            "data": "plain text, definitely not base64 " * 40,
            "nested": {"image_data": B64, "keep": 1},
            "items": [{"base64": B64}, "text"],
            "title": "page",
        }

        stripped, saved = _strip_base64_from_content(content)

        assert saved == 3 * len(B64)
        assert stripped["screenshot"].startswith("[BASE64_REMOVED: ~1.2KB")
        assert stripped["image"] == "tiny"
        assert stripped["data"] == content["data"]
        assert stripped["nested"]["image_data"].startswith("[BASE64_REMOVED")
        assert stripped["nested"]["keep"] == 1
        assert stripped["items"][0]["base64"].startswith("[BASE64_REMOVED")
        assert stripped["items"][1] == "text"
        assert stripped["title"] == "page"

    def test_strips_base64_from_json_string(self):
        stripped, saved = _strip_base64_from_content(json.dumps({"screenshot": B64, "url": "https://x.test"}))

        parsed = json.loads(stripped)
        assert saved == len(B64)
        assert parsed["url"] == "https://x.test"
        assert parsed["screenshot"].startswith("[BASE64_REMOVED")

    def test_strips_base64_from_non_json_string(self):
        content = f'Result -> "image": "{B64}", then "screenshot":"{B64}" (truncated'

        stripped, saved = _strip_base64_from_content(content)

        assert saved == 2 * len(B64)
        assert B64 not in stripped
        assert '"image": "[BASE64_REMOVED: ~1.2KB - use image_url instead]"' in stripped
        assert '"screenshot": "[BASE64_REMOVED: ~1.2KB - use image_url instead]"' in stripped
        assert stripped.startswith("Result -> ")
        assert stripped.endswith(" (truncated")

    def test_plain_text_and_scalars_are_untouched(self):
        assert _strip_base64_from_content("just some text") == ("just some text", 0)
        assert _strip_base64_from_content(None) == (None, 0)


class TestToolNameResolution:
    def test_name_field_wins(self):
        assert _get_tool_name_for_result(_tool("x", name="direct"), [], 0) == "direct"

    def test_resolved_from_matching_assistant_tool_call(self):
        messages = [
            {"role": "assistant", "tool_calls": [{"id": "c0", "function": {"name": "other"}}]},
            {"role": "user", "content": "hi"},
            {"role": "assistant", "tool_calls": [{"id": "c1", "function": {"name": "internal_search_web"}}]},
            _tool("result", tool_call_id="c1"),
        ]

        assert _get_tool_name_for_result(messages[3], messages, 3) == "internal_search_web"

    def test_falls_back_to_generic_name(self):
        messages = [
            {"role": "assistant", "tool_calls": [{"id": "c1", "function": {}}]},
            _tool("result", tool_call_id="c1"),
            _tool("result", tool_call_id="unknown"),
            _tool("result"),
        ]

        assert _get_tool_name_for_result(messages[1], messages, 1) == "tool"
        assert _get_tool_name_for_result(messages[2], messages, 2) == "tool"
        assert _get_tool_name_for_result(messages[3], messages, 3) == "tool"


class TestExtractResultSummary:
    @pytest.mark.parametrize(
        ("content", "expected_suffix"),
        [
            ("plain\ntext output", "t: plain text output]"),
            ([1, 2, 3], "t: returned 3 items]"),
            ("42", "t: completed]"),
            ({"error": "bad\nthing"}, "t failed: bad thing]"),
            ({"success": False}, "t: failed]"),
            ({"row_count": 7}, "t: returned 7 rows]"),
            ({"rows": [1, 2]}, "t: returned 2 rows]"),
            ({"messages": [1]}, "t: returned 1 messages]"),
            ({"files": ["a", "b", "c"]}, "t: listed 3 files]"),
            ({"items": []}, "t: returned 0 items]"),
            ({"number": 12}, "t: #12]"),
            ({"id": "abc"}, "t: id=abc]"),
            ({"url": "https://x.test/" + "p" * 100}, "t: url=https://x.test/" + "p" * 65 + "]"),
            ({"content": "line one\nline two"}, "t: content='line one line two']"),
            ({"success": True}, "t: succeeded]"),
            ({"ok": True}, "t: ok]"),
            ({"a": 1, "b": 2}, "t: completed — keys=['a', 'b']]"),
            ('{"row_count": 3}', "t: returned 3 rows]"),
        ],
    )
    def test_summary_variants(self, content, expected_suffix):
        assert _extract_result_summary("t", content) == f"{RESULT_PRUNED_MARKER}{expected_suffix}"


class TestPruneToolResults:
    def test_disabled_returns_messages_untouched(self):
        messages = [_tool("x" * 100), {"role": "user", "content": "hi"}]

        pruned, stats = prune_tool_results(messages, PruningSettings(enabled=False))

        assert pruned is messages
        assert stats.original_messages == stats.pruned_messages == 2
        assert stats.original_chars == stats.pruned_chars == 102
        assert stats.chars_saved == 0

    def test_default_settings_with_few_results_is_noop(self):
        messages = [{"role": "user", "content": "hi"}, _tool("result")]

        pruned, stats = prune_tool_results(messages)

        assert pruned == messages
        assert stats.tool_results_count == 1
        assert stats.tool_results_pruned == 0
        assert stats.chars_saved == 0

    def test_base64_is_stripped_even_when_nothing_else_is_pruned(self):
        messages = [_tool({"screenshot": B64, "url": "u"})]

        pruned, stats = prune_tool_results(messages)

        assert pruned[0]["content"]["screenshot"].startswith("[BASE64_REMOVED")
        assert pruned[0]["content"]["url"] == "u"
        assert stats.chars_saved == len(B64)
        assert stats.estimated_tokens_saved == len(B64) // 4
        assert stats.pruned_messages == 1
        # The caller's message must not be mutated
        assert messages[0]["content"]["screenshot"] == B64

    def test_old_error_results_are_summarised(self):
        settings = PruningSettings(keep_last_results=1)
        messages = [_tool('{"error": "rate limited"}', name="internal_send_email"), _tool("latest")]

        pruned, stats = prune_tool_results(messages, settings)

        assert pruned[0]["content"] == f"{RESULT_PRUNED_MARKER}internal_send_email failed: rate limited]"
        assert pruned[0]["name"] == "internal_send_email"
        assert pruned[1] == messages[1]
        assert stats.tool_results_pruned == 1

    def test_old_error_results_kept_when_error_pruning_disabled(self):
        settings = PruningSettings(keep_last_results=1, prune_error_results=False)
        messages = [_tool('{"error": "rate limited"}', name="t"), _tool("latest")]

        pruned, stats = prune_tool_results(messages, settings)

        assert pruned == messages
        assert stats.tool_results_pruned == 0

    def test_large_data_bearing_result_keeps_head_and_tail(self):
        settings = PruningSettings(keep_last_results=1, max_result_chars=50, head_chars=10, tail_chars=10)
        big = "H" * 10 + "m" * 200 + "T" * 10
        messages = [_tool(big, name="internal_query_database"), _tool("latest")]

        pruned, stats = prune_tool_results(messages, settings)

        assert pruned[0]["content"].startswith("H" * 10 + "\n\n[... 200 characters trimmed")
        assert pruned[0]["content"].endswith("T" * 10)
        assert stats.data_bearing_pruned == 1
        assert stats.tool_results_pruned == 1
        assert stats.chars_saved > 0

    def test_large_non_data_result_becomes_meaningful_summary(self):
        settings = PruningSettings(keep_last_results=1, max_result_chars=50)
        messages = [
            {"role": "assistant", "tool_calls": [{"id": "c1", "function": {"name": "internal_send_email"}}]},
            _tool(json.dumps({"id": "msg_1", "body": "b" * 200}), tool_call_id="c1"),
            _tool("latest"),
        ]

        pruned, stats = prune_tool_results(messages, settings)

        assert pruned[1]["content"] == f"{RESULT_PRUNED_MARKER}internal_send_email: id=msg_1]"
        assert pruned[1]["tool_call_id"] == "c1"
        assert stats.data_bearing_pruned == 0
        assert stats.tool_results_pruned == 1

    def test_summary_failure_falls_back_to_placeholder(self):
        settings = PruningSettings(keep_last_results=1, max_result_chars=50)
        messages = [_tool("z" * 200, name="custom_tool"), _tool("latest")]

        with patch.object(mod, "_extract_result_summary", side_effect=RuntimeError("cannot summarise")):
            pruned, stats = prune_tool_results(messages, settings)

        assert pruned[0]["content"] == "[Previous custom_tool result: 200 chars - cleared for context efficiency]"
        assert stats.tool_results_pruned == 1

    def test_legacy_mode_trims_head_and_tail(self):
        settings = PruningSettings(
            keep_last_results=1, max_result_chars=50, head_chars=5, tail_chars=5, use_meaningful_summaries=False
        )
        messages = [_tool("A" * 5 + "m" * 100 + "Z" * 5, name="custom_tool"), _tool("latest")]

        pruned, stats = prune_tool_results(messages, settings)

        assert pruned[0]["content"].startswith("AAAAA\n\n[... 100 characters trimmed")
        assert pruned[0]["content"].endswith("ZZZZZ")
        assert stats.data_bearing_pruned == 0
        assert stats.tool_results_pruned == 1

    def test_total_budget_exceeded_triggers_aggressive_pruning(self):
        settings = PruningSettings(keep_last_results=1, max_result_chars=1000, max_total_tool_chars=100)
        rows = "r" * 80
        messages = [
            {"role": "user", "content": "go"},
            _tool(json.dumps({"items": [1, 2, 3], "pad": "p" * 60}), name="custom_tool"),
            _tool(rows, name="internal_read_file"),
            _tool("latest " * 5),
        ]

        pruned, stats = prune_tool_results(messages, settings)

        assert pruned[0] == messages[0]
        assert pruned[1]["content"] == f"{RESULT_PRUNED_MARKER}custom_tool: returned 3 items]"
        # Data-bearing results are never reduced to a one-liner
        assert pruned[2]["content"] == rows
        assert pruned[3] == messages[3]
        assert stats.tool_results_pruned == 2
        assert stats.data_bearing_pruned == 1
        assert stats.pruned_messages == 4
        assert stats.chars_saved == stats.original_chars - stats.pruned_chars > 0


class TestAggressivePrune:
    def test_noop_when_not_enough_tool_results(self):
        messages = [_tool("a"), {"role": "user", "content": "b"}]
        stats = PruningStats()

        assert _aggressive_prune(messages, PruningSettings(keep_last_results=3), stats) is messages
        assert stats.tool_results_pruned == 0

    def test_summary_failure_falls_back_to_placeholder(self):
        messages = [_tool("z" * 30, name="custom_tool"), {"role": "user", "content": "hi"}, _tool("latest")]
        stats = PruningStats()

        with patch.object(mod, "_extract_result_summary", side_effect=RuntimeError("cannot summarise")):
            pruned = _aggressive_prune(messages, PruningSettings(keep_last_results=1), stats)

        assert pruned[0]["content"] == "[Previous custom_tool result: 30 chars - cleared for context efficiency]"
        assert pruned[1:] == messages[1:]
        assert stats.tool_results_pruned == 1


class TestUsageEstimation:
    def test_estimate_context_usage(self):
        messages = [{"role": "user", "content": "u" * 40}, _tool("t" * 60)]
        tools = [{"name": "x"}]

        usage = estimate_context_usage(messages, system_prompt="s" * 100, tools=tools)

        tools_chars = len(json.dumps(tools))
        total = 100 + 100 + tools_chars
        assert usage == {
            "message_chars": 100,
            "system_prompt_chars": 100,
            "tools_definition_chars": tools_chars,
            "tool_results_chars": 60,
            "total_chars": total,
            "estimated_tokens": total // 4,
            "tool_results_percentage": round(60 / total * 100, 1),
        }

    def test_estimate_context_usage_empty(self):
        usage = estimate_context_usage([])

        assert usage["total_chars"] == 0
        assert usage["tools_definition_chars"] == 0
        assert usage["tool_results_percentage"] == 0

    def test_should_prune_compares_against_threshold(self):
        messages = [{"role": "user", "content": "x" * 400}]  # ~100 tokens

        assert should_prune(messages, context_window_tokens=200, threshold_percentage=0.3) is True
        assert should_prune(messages, context_window_tokens=1000, threshold_percentage=0.3) is False
        assert should_prune(messages) is False
