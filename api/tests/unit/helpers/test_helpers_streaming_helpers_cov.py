"""Unit tests for src/helpers/streaming_helpers.py."""

import datetime
import decimal
import json
import sys
import uuid

import numpy as np
import pytest

from src.helpers import streaming_helpers as sh


def _payload(event: str) -> dict:
    assert event.startswith("data: ")
    assert event.endswith("\n\n")
    return json.loads(event[len("data: ") :])


class TestConvertToJsonSerializable:
    def test_nested_containers_and_scalars(self):
        uid = uuid.uuid4()
        value = {
            "list": [decimal.Decimal("1.5"), uid],
            "tuple": (datetime.date(2026, 1, 2), datetime.time(3, 4, 5)),
            "dt": datetime.datetime(2026, 1, 2, 3, 4, 5),
            "plain": "x",
        }
        assert sh.convert_to_json_serializable(value) == {
            "list": [1.5, str(uid)],
            "tuple": ("2026-01-02", "03:04:05"),
            "dt": "2026-01-02T03:04:05",
            "plain": "x",
        }

    def test_numpy_types(self):
        converted = sh.convert_to_json_serializable(
            {"i": np.int64(3), "f": np.float32(0.5), "a": np.array([1, 2]), "b": np.bool_(True)}
        )
        assert converted == {"i": 3, "f": 0.5, "a": [1, 2], "b": True}
        assert type(converted["i"]) is int
        assert type(converted["f"]) is float
        assert type(converted["b"]) is bool

    def test_unknown_objects_pass_through(self):
        marker = object()
        assert sh.convert_to_json_serializable(marker) is marker

    def test_works_without_numpy_installed(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "numpy", None)  # makes `import numpy` raise ImportError
        marker = object()
        assert sh.convert_to_json_serializable({"a": [marker, 1]}) == {"a": [marker, 1]}


class TestExtractUserFriendlyError:
    @pytest.mark.parametrize(
        ("message", "expected_fragment"),
        [
            ("AuthenticationError: bad key", "API key is invalid or expired"),
            ("Error code: 401 - Unauthorized", "API key is invalid or expired"),
            ("Error 413: Limit 6000, Requested 9000 tokens per minute", "too large for this model's token limit"),
            ("Request Entity Too Large", "conversation has grown too large"),
            ("RateLimitError: slow down", "temporarily unavailable"),
            ("upstream is overloaded", "temporarily unavailable"),
            ("APIConnectionError: connection refused", "Unable to connect to the AI provider"),
            ("request timeout after 30s", "Unable to connect to the AI provider"),
            ("context_length exceeded", "Message too long"),
            ("prompt is too long", "Message too long"),
            ("The model `gpt-9` does not exist", "configured AI model is not available"),
            ("Error code: 404 - no route", "configured AI model is not available"),
            ("invalid model: gpt-9", "configured AI model is not available"),
            ("{'code': 'invalid_model'}", "configured AI model is not available"),
            # A request the provider refused for another reason is not a missing model, though its error type says
            # "invalid" and its text says "model"; the provider's own words are shown.
            (
                "Error code: 400 - {'type': 'error', 'error': {'type': 'invalid_request_error', 'message': "
                "'This model does not support assistant message prefill. The conversation must end with a user "
                "message.'}, 'request_id': 'req_011CiLpm3yPeqUAVJwHHVBoo'}",
                "The conversation must end with a user message",
            ),
            # the digits of a status code inside a request id are not a status code
            (
                "Error code: 400 - {'error': {'message': 'Unsupported parameter given'}, 'request_id': 'req_a404b'}",
                "Unsupported parameter given",
            ),
            ("{'type': 'not_found_error', 'message': 'model: claude-9'}", "Model 'claude-9' not found"),
            ("violates our content policy", "blocked by content policy"),
            ("the provider refused", "blocked by content policy"),
            ("Error code: 402 - Payment Required", "AI provider billing issue. Please check"),
            ("{'message': 'Your credit balance is too low'}", "billing issue: Your credit balance is too low"),
            (
                "{'error': {'message': 'Tool schema has an unsupported keyword'}}",
                "Tool schema has an unsupported keyword",
            ),
            ("{'message': 'Something went wrong, sorry'}", "An error occurred while processing your request"),
            ("{'message': 'Traceback (most recent call last)'}", "An error occurred while processing your request"),
            ("totally unexpected", "An error occurred while processing your request"),
        ],
    )
    def test_error_mapping(self, message, expected_fragment):
        assert expected_fragment in sh.extract_user_friendly_error(Exception(message))

    def test_is_expected_llm_error(self):
        assert sh.is_expected_llm_error(Exception("RateLimitError: 429")) is True
        assert sh.is_expected_llm_error(Exception("tokens per minute exceeded")) is True
        assert sh.is_expected_llm_error(Exception("KeyError: 'foo'")) is False


class TestSseEvents:
    async def test_generate_sse_event_serialises_special_types(self):
        uid = uuid.uuid4()
        payload = _payload(await sh.generate_sse_event("custom", {"id": uid, "cost": decimal.Decimal("0.25")}))
        assert payload == {"type": "custom", "id": str(uid), "cost": 0.25}

    async def test_start_chunk_status_events(self):
        assert _payload(await sh.generate_start_event("bot", 12.5, workflow_type="sequential")) == {
            "type": "start",
            "agent": "bot",
            "start_time": 12.5,
            "workflow_type": "sequential",
        }
        assert _payload(await sh.generate_chunk_event("hello")) == {"type": "chunk", "content": "hello"}
        assert _payload(await sh.generate_status_event("thinking")) == {"type": "status", "content": "thinking"}

    async def test_tool_status_with_explicit_description_and_metrics(self):
        payload = _payload(
            await sh.generate_tool_status_event(
                "internal_run_command",
                "completed",
                description="Ran tests",
                arguments={"command": ["pytest", "-q"], "branch_name": "main"},
                duration_ms=120,
                input_tokens=10,
                output_tokens=20,
            )
        )
        assert payload == {
            "type": "tool_status",
            "tool_name": "internal_run_command",
            "status": "completed",
            "description": "Ran tests",
            "details": {"command": "pytest -q", "branch": "main"},
            "duration_ms": 120,
            "input_tokens": 10,
            "output_tokens": 20,
        }

    async def test_tool_status_generates_description(self):
        payload = _payload(await sh.generate_tool_status_event("internal_web_search", "started"))
        assert payload == {
            "type": "tool_status",
            "tool_name": "internal_web_search",
            "status": "started",
            "description": "Searching the web",
        }

    async def test_llm_call_event(self):
        assert _payload(await sh.generate_llm_call_event("started")) == {"type": "llm_call", "status": "started"}
        full = _payload(
            await sh.generate_llm_call_event("completed", model="gpt", call_index=2, input_tokens=5, output_tokens=7)
        )
        assert full == {
            "type": "llm_call",
            "status": "completed",
            "model": "gpt",
            "call_index": 2,
            "input_tokens": 5,
            "output_tokens": 7,
        }

    async def test_compaction_event(self):
        assert _payload(await sh.generate_compaction_event()) == {"type": "compaction"}
        assert _payload(await sh.generate_compaction_event(pruned_count=3, tokens_saved=900)) == {
            "type": "compaction",
            "pruned_count": 3,
            "tokens_saved": 900,
        }

    async def test_error_event(self):
        assert _payload(await sh.generate_error_event("boom", code=7)) == {"type": "error", "error": "boom", "code": 7}

    async def test_done_event_injects_ai_disclosure(self):
        payload = _payload(await sh.generate_done_event())
        assert payload == {"type": "done", "metadata": {"generated_by_ai": True, "model_provider": "ai"}}

    async def test_done_event_keeps_caller_metadata_and_sources(self):
        metadata = {"tokens": 5, "model_provider": "custom"}
        payload = _payload(await sh.generate_done_event(sources=[{"title": "doc"}], metadata=metadata, extra="x"))
        assert payload["sources"] == [{"title": "doc"}]
        assert payload["metadata"] == {"tokens": 5, "model_provider": "custom", "generated_by_ai": True}
        assert payload["extra"] == "x"
        # the caller's dict is not mutated
        assert metadata == {"tokens": 5, "model_provider": "custom"}

    async def test_satisfaction_and_first_token_events(self):
        assert _payload(await sh.generate_satisfaction_prompt_event("c-1")) == {
            "type": "satisfaction_prompt",
            "conversation_id": "c-1",
        }
        assert _payload(await sh.generate_first_token_event(0.42)) == {
            "type": "first_token",
            "time_to_first_token": 0.42,
        }

    async def test_security_block_stream(self):
        events = [_payload(e) async for e in sh.generate_security_block_stream({"reason": "prompt_injection"})]
        assert len(events) == 1
        assert events[0]["type"] == "error"
        assert events[0]["error_type"] == "security_violation"
        assert events[0]["violation_id"].startswith("CHAT_")
        assert events[0]["reason"] == "prompt_injection"
        plain = [_payload(e) async for e in sh.generate_security_block_stream()]
        assert "reason" not in plain[0]


class TestToolDescriptions:
    @pytest.mark.parametrize(
        ("tool", "arguments", "expected"),
        [
            ("internal_read_file", {"file_path": "/a/b/c.py"}, "Reading file: c.py"),
            ("internal_read_file", {"file_path": "c.py"}, "Reading file: c.py"),
            ("internal_directory_tree", {"path": "/srv/app"}, "Listing directory tree: app"),
            ("internal_directory_tree", {"path": "app"}, "Listing directory tree: app"),
            ("internal_run_command", {"command": ["git", "status", "-s", "--long"]}, "Running command: git status -s"),
            ("internal_run_command", {"command": "ls -la /tmp /var"}, "Running command: ls -la /tmp"),
            ("internal_run_command", {"command": "x" * 60}, "Running command: " + "x" * 40 + "..."),
            ("internal_git_clone_repo", {"repo_url": "https://github.com/o/repo.git"}, "Cloning repository: repo"),
            ("internal_browser_navigate", {"url": "https://x.io"}, "Navigating to page"),
            ("internal_web_search", {"query": "short"}, "Searching the web: short"),
            ("internal_web_search", {"query": "q" * 40}, "Searching the web: " + "q" * 30 + "..."),
            # A tool is named to the user by what it does, never by its own name or its service's
            ("otoride_rider_get_my_trips", None, "Checking your trips"),
            ("otoride_rider_get_trip_detail", {"trip_id": "7"}, "Checking trip detail"),
            ("otoride_rider_report_vehicle_issue", None, "Reporting vehicle issue"),
            ("otoride-rider.find_vehicle_to_report", None, "Finding vehicle to report"),
            ("internal_load_context_file", None, "Loading context file"),
            ("internal_custom_thing", {"other": 1}, "Working on it"),
            ("otoride_rider_handoff", None, "Working on it"),
        ],
    )
    def test_generate_tool_description(self, tool, arguments, expected):
        assert sh._generate_tool_description(tool, arguments) == expected

    def test_extract_display_details(self):
        assert sh._extract_display_details("t", {"file_path": "/a", "path": "/ignored", "command": "ls"}) == {
            "file_path": "/a",
            "command": "ls",
        }
        assert sh._extract_display_details("t", {"path": "/p", "repo_url": "r", "url": "ignored"}) == {
            "path": "/p",
            "repo_url": "r",
        }
        assert sh._extract_display_details("t", {"url": "u", "branch_name": "dev"}) == {"url": "u", "branch": "dev"}
        assert sh._extract_display_details("t", {"unrelated": 1}) == {}
