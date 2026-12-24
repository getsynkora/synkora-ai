"""Unit tests for src/helpers/chat_helpers.py."""

import builtins
import math
import uuid
from unittest.mock import patch

import numpy as np
import pytest

from src.helpers import chat_helpers as mod


def _block_import(name_to_block):
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == name_to_block:
            raise ImportError(f"blocked {name}")
        return real_import(name, *args, **kwargs)

    return patch.object(builtins, "__import__", side_effect=fake_import)


class TestConvertToJsonSerializable:
    def test_nested_containers(self):
        data = {"a": [np.int64(3), (np.float32(1.5), "x")], "b": {"c": np.bool_(True)}}
        out = mod.convert_to_json_serializable(data)
        assert out == {"a": [3, (1.5, "x")], "b": {"c": True}}
        assert type(out["a"][0]) is int
        assert type(out["a"][1][0]) is float
        assert type(out["b"]["c"]) is bool

    def test_python_nan_and_inf_become_none(self):
        assert mod.convert_to_json_serializable([math.nan, math.inf, -math.inf, 1.5]) == [None, None, None, 1.5]

    def test_numpy_nan_and_inf_become_none(self):
        assert mod.convert_to_json_serializable(np.float32("nan")) is None
        assert mod.convert_to_json_serializable(np.float32("inf")) is None
        assert mod.convert_to_json_serializable(np.float32("-inf")) is None

    def test_ndarray_to_list(self):
        assert mod.convert_to_json_serializable(np.array([[1, 2], [3, 4]])) == [[1, 2], [3, 4]]

    def test_plain_values_pass_through(self):
        marker = object()
        assert mod.convert_to_json_serializable(marker) is marker
        assert mod.convert_to_json_serializable("s") == "s"
        assert mod.convert_to_json_serializable(None) is None

    def test_without_numpy_returns_object(self):
        with _block_import("numpy"):
            assert mod.convert_to_json_serializable("value") == "value"


class TestValidateConversationId:
    def test_empty(self):
        assert mod.validate_conversation_id(None) is None
        assert mod.validate_conversation_id("") is None

    def test_valid(self):
        cid = uuid.uuid4()
        assert mod.validate_conversation_id(str(cid)) == cid

    def test_invalid_logs_warning(self):
        with patch.object(mod.logger, "warning") as warn:
            assert mod.validate_conversation_id("not-a-uuid") is None
        warn.assert_called_once()


class TestTokenEstimation:
    def test_estimate_tokens_delegates(self):
        with patch("src.services.agents.token_counter.TokenCounter.count_tokens", return_value=42) as count:
            assert mod.estimate_tokens("hello", model="gpt-4o") == 42
        count.assert_called_once_with("hello", "gpt-4o")

    def test_estimate_tokens_fallback(self):
        with _block_import("src.services.agents.token_counter"):
            assert mod.estimate_tokens("a" * 40) == 10

    def test_estimate_messages_tokens_delegates(self):
        msgs = [{"role": "user", "content": "hi"}]
        with patch("src.services.agents.token_counter.TokenCounter.count_messages_tokens", return_value=7) as count:
            assert mod.estimate_messages_tokens(msgs, model="m") == 7
        count.assert_called_once_with(msgs, "m")

    def test_estimate_messages_tokens_fallback(self):
        msgs = [{"role": "user", "content": "a" * 8}, {"role": "assistant", "content": "b" * 12}, {"role": "x"}]
        with _block_import("src.services.agents.token_counter"):
            assert mod.estimate_messages_tokens(msgs) == 5


class TestBuildMessageMetadata:
    def test_empty(self):
        assert mod.build_message_metadata() == {}
        assert mod.build_message_metadata(sources=[], usage={}) == {}

    def test_all_fields(self):
        kwargs = {
            "sources": [{"s": 1}],
            "charts": [{"c": 1}],
            "diagrams": [{"d": 1}],
            "infographics": [{"i": 1}],
            "generated_images": [{"g": 1}],
            "generated_videos": [{"v": 1}],
            "forms": [{"f": 1}],
            "workflow_type": "sequential",
            "execution_log": [{"step": 1}],
            "workflow_state": {"k": "v"},
            "timing": {"total_time": 1.2},
            "usage": {"total_tokens": 3},
        }
        assert mod.build_message_metadata(**kwargs) == kwargs

    def test_numpy_values_converted(self):
        out = mod.build_message_metadata(sources=[{"score": np.float64(0.25)}], timing={"t": math.nan})
        assert out == {"sources": [{"score": 0.25}], "timing": {"t": None}}
        assert type(out["sources"][0]["score"]) is float


class TestFormatAttachmentContext:
    def test_empty(self):
        assert mod.format_attachment_context([]) == ""

    def test_with_and_without_text(self):
        out = mod.format_attachment_context(
            [
                {"file_name": "a.txt", "file_type": "text/plain", "extracted_text": "hello world"},
                {"file_type": "application/pdf"},
            ]
        )
        assert out.startswith("# Attached Files\n")
        assert "## File 1: a.txt" in out
        assert "Type: text/plain" in out
        assert '<context-document source="a.txt" trust="low">\nhello world\n</context-document>' in out
        assert "## File 2: Unknown" in out
        assert "Text extraction failed for this file" in out


class TestMessagesThatCameWithFiles:
    @pytest.mark.parametrize(("attachments", "count"), [([{}, {}], 2), ([], 0), (None, 0), ("x", 0), ({"a": 1}, 0)])
    def test_files_are_counted(self, attachments, count):
        assert mod.attachment_count(attachments) == count

    def test_an_earlier_message_says_it_came_with_files(self):
        assert mod.with_earlier_attachments("see this", 1) == (
            "see this\n\n[The user attached 1 file to this message; not included again here.]"
        )

    def test_an_earlier_message_of_files_alone_is_not_empty(self):
        assert mod.with_earlier_attachments("", 2) == (
            "[The user attached 2 files to this message; not included again here.]"
        )


class TestCalculateTimeMetrics:
    def test_with_first_token(self):
        assert mod.calculate_time_metrics(10.0, 10.456, 12.345) == {"total_time": 2.35, "time_to_first_token": 0.46}

    def test_without_first_token(self):
        assert mod.calculate_time_metrics(1.0, None, 2.5) == {"total_time": 1.5}
