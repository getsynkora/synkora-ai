"""Coverage tests for FunctionCallingHandler: streaming loop side-channels, provider calls, retries, history."""

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.services.agents import function_calling as fc_mod
from src.services.agents.context_pruning import PruningStats
from src.services.agents.function_calling import (
    FunctionCallingHandler,
    ToolExecutionResult,
    _compact_schema,
    _fetch_youtube_oembed,
    _scrub_for_observability,
)

TEST_TOOL = {
    "name": "test_tool",
    "description": "A test tool",
    "parameters": {"type": "object", "properties": {"arg": {"type": "string"}}},
}
OTHER_TOOL = {"name": "other_tool", "description": "Another tool", "parameters": {}}


@pytest.fixture
def llm_client():
    client = MagicMock()
    client.provider = "OPENAI"
    client.config.model_name = "gpt-4"
    client.config.api_key = "test-key"
    client.config.api_base = None
    client.config.max_tokens = 1000
    client._client = MagicMock()
    client._client.chat.completions.create = AsyncMock()
    client._prepare_litellm_model_name.return_value = "openai/gpt-4"
    return client


@pytest.fixture
def registry():
    mock = MagicMock()
    mock.list_tools.return_value = [dict(TEST_TOOL), dict(OTHER_TOOL)]
    mock.execute_tool = AsyncMock()
    with patch.dict("sys.modules", {"src.services.agents.adk_tools": SimpleNamespace(tool_registry=mock)}):
        yield mock


@pytest.fixture
def langfuse():
    with patch("src.services.agents.function_calling.LangfuseService") as mock_cls:
        instance = MagicMock()
        instance.should_trace.return_value = False
        mock_cls.for_agent.return_value = instance
        yield instance


@pytest.fixture
def handler(llm_client, registry, langfuse):
    return FunctionCallingHandler(llm_client=llm_client, tools=["test_tool"])


@pytest.fixture(autouse=True)
def usage_recording():
    """Recording a model call writes to the database in the background; keep these unit tests off it."""
    with patch("src.services.billing.llm_cost_service.fire_persist_llm_usage") as persist:
        yield persist


@pytest.fixture
def trace_service():
    fake = SimpleNamespace(fire_tool_call=MagicMock(), fire_llm_call=MagicMock(), fire_tool_pruning=MagicMock())
    with patch.dict("sys.modules", {"src.services.agents.agent_trace_service": fake}):
        yield fake


@pytest.fixture
def no_sleep():
    with patch("src.services.agents.function_calling.asyncio.sleep", new=AsyncMock()) as sleep:
        yield sleep


class RuntimeContextStub:
    def __init__(self, all_available_tools=None):
        self.tenant_id = uuid4()
        self.agent_id = uuid4()
        self.conversation_id = uuid4()
        self.event_sequence = 0
        self.llm_call_index = 0
        self.all_available_tools = all_available_tools
        self.tool_registry = None

    @asynccontextmanager
    async def scoped_db_context(self):
        yield self


def _resp(text=None, calls=(), reasoning=None, usage=None, model="gpt-4", finish="stop"):
    """OpenAI-shaped completion. `calls` is a sequence of (name, args) or (name, args, id)."""
    tool_calls = []
    for call in calls:
        name, args = call[0], call[1]
        fields = {"function": SimpleNamespace(name=name, arguments=args if isinstance(args, str) else json.dumps(args))}
        if len(call) > 2:
            fields["id"] = call[2]
        tool_calls.append(SimpleNamespace(**fields))
    message = SimpleNamespace(content=text, tool_calls=tool_calls or None)
    if reasoning is not None:
        message.reasoning_content = reasoning
    return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason=finish)], usage=usage, model=model)


def _by_name(results: dict):
    async def execute(name, _args, **_kwargs):
        return results[name]

    return execute


def _summary_stream(client, chunks=("Sum", "mary")):
    seen = {}

    async def stream(**kwargs):
        seen.update(kwargs)
        for chunk in chunks:
            yield chunk

    client.generate_content_stream_with_messages = stream
    return seen


async def _run(handler, responses, **kwargs) -> list[dict]:
    handler._generate_with_tools = AsyncMock(side_effect=list(responses))
    return [event async for event in handler.generate_with_functions_stream("go", **kwargs)]


def _history(handler) -> list[dict]:
    """Conversation history as seen by the last model call (the list is mutated in place)."""
    return handler._generate_with_tools.call_args.args[0]


def _tool_messages(handler) -> list[str]:
    return [m["content"] for m in _history(handler) if m.get("role") == "tool"]


# ---------------------------------------------------------------------------
# Module-level helpers
# ---------------------------------------------------------------------------


class TestModuleHelpers:
    async def test_oembed_rejects_malformed_video_id_without_fetching(self):
        with patch("src.services.security.public_http.fetch_public_url", new=AsyncMock()) as fetch:
            result = await _fetch_youtube_oembed("../../etc/passwd")

        assert result == {"title": None, "thumbnail_url": None}
        fetch.assert_not_awaited()

    def test_compact_schema_passes_non_dict_through(self):
        assert _compact_schema("string") == "string"
        assert _compact_schema(None) is None

    def test_compact_schema_strips_descriptions_inside_combinators(self):
        schema = {
            "anyOf": [{"type": "string", "description": "drop"}, "raw"],
            "items": ["tuple", "form"],
            "oneOf": "not-a-list",
        }

        assert _compact_schema(schema) == {
            "anyOf": [{"type": "string"}, "raw"],
            "items": ["tuple", "form"],
            "oneOf": "not-a-list",
        }

    def test_scrub_for_observability_replaces_message_content_with_length(self):
        data = {"messages": [{"role": "user", "content": "secret"}, "raw", {"role": "tool"}], "tools_count": 2}

        scrubbed = _scrub_for_observability(data)

        assert scrubbed["messages"][0] == {"role": "user", "content": "[6 chars]"}
        assert scrubbed["messages"][1] == "raw"
        assert scrubbed["messages"][2] == {"role": "tool"}
        assert scrubbed["tools_count"] == 2
        assert data["messages"][0]["content"] == "secret"  # original untouched

    def test_scrub_for_observability_without_messages(self):
        assert _scrub_for_observability({"a": 1}) == {"a": 1}


class TestProviderToolFormat:
    @pytest.mark.parametrize("provider", ["openai", "mistral"])
    def test_openai_compatible_providers(self, handler, provider):
        handler.provider = provider

        tools = handler._convert_tools_to_provider_format()

        assert tools[0]["type"] == "function"
        assert tools[0]["function"]["name"] == "test_tool"

    @pytest.mark.parametrize("provider", ["anthropic", "claude"])
    def test_anthropic_providers(self, handler, provider):
        handler.provider = provider

        tools = handler._convert_tools_to_provider_format()

        assert tools[0]["type"] == "custom"
        assert tools[0]["input_schema"] == TEST_TOOL["parameters"]

    def test_google_provider(self, handler):
        handler.provider = "gemini"

        tools = handler._convert_tools_to_provider_format()

        assert len(tools) == 1
        assert tools[0].function_declarations[0].name == "test_tool"


# ---------------------------------------------------------------------------
# Non-streaming loop
# ---------------------------------------------------------------------------


class TestGenerateWithFunctions:
    async def test_max_iterations_redacts_results_and_requests_summary(self, handler, llm_client, registry):
        handler.pii_redactor = MagicMock()
        handler.pii_redactor.redact_tool_result.return_value = "REDACTED"
        registry.execute_tool.return_value = {"email": "a@b.c"}
        seen = _summary_stream(llm_client)
        handler._generate_with_tools = AsyncMock(return_value=_resp(calls=[("test_tool", {})]))

        result = await handler.generate_with_functions("prompt", temperature=0.2, max_tokens=50, max_iterations=2)

        assert result == "Summary"
        assert handler._generate_with_tools.await_count == 2
        assert handler.pii_redactor.redact_tool_result.call_count == 2
        wrapped = handler.pii_redactor.redact_tool_result.call_args.args[0]
        assert wrapped.startswith('<external-tool-result tool="test_tool">')
        assert seen["temperature"] == 0.2
        assert seen["max_tokens"] == 50
        messages = seen["messages"]
        assert all(m["role"] != "tool" and "tool_calls" not in m for m in messages)
        assert messages[1] == {"role": "assistant", "content": "[Used tools: test_tool] Results: REDACTED"}
        assert "Maximum tool iterations reached" in messages[-1]["content"]


# ---------------------------------------------------------------------------
# Streaming loop
# ---------------------------------------------------------------------------


class TestStreamBasics:
    async def test_without_tools_streams_plain_text(self, llm_client, registry, langfuse):
        handler = FunctionCallingHandler(llm_client=llm_client, tools=None)
        seen = {}

        async def stream(**kwargs):
            seen.update(kwargs)
            yield "a"
            yield "b"

        llm_client.generate_content_stream = stream

        events = [e async for e in handler.generate_with_functions_stream("hi", temperature=0.1, max_tokens=9)]

        assert events == [{"type": "text", "content": "a"}, {"type": "text", "content": "b"}]
        assert seen == {"prompt": "hi", "temperature": 0.1, "max_tokens": 9}

    async def test_structured_messages_keep_assistant_reasoning_content(self, handler):
        messages = [
            {"role": "user", "content": "q1"},
            {"role": "assistant", "content": "a1", "reasoning_content": "because"},
            {"role": "assistant", "content": "a2", "reasoning_content": ""},
            {"role": "tool", "content": "ignored"},
        ]

        events = await _run(handler, [_resp(text="done")], messages=messages)

        assert events == [{"type": "text", "content": "done"}]
        assert _history(handler) == [
            {"role": "system", "content": "go"},
            {"role": "user", "content": "q1"},
            {"role": "assistant", "content": "a1", "reasoning_content": "because"},
            {"role": "assistant", "content": "a2"},
        ]

    async def test_model_error_propagates_and_clears_delta_callback(self, handler):
        handler._generate_with_tools = AsyncMock(side_effect=RuntimeError("llm down"))

        with pytest.raises(RuntimeError, match="llm down"):
            async for _ in handler.generate_with_functions_stream("go"):
                pass

        assert handler._on_answer_delta is None

    async def test_answer_deltas_are_forwarded_once(self, handler):
        async def generate(_history, _temperature, _max_tokens):
            await handler._on_answer_delta("Hel")
            await handler._on_answer_delta("lo")
            return _resp(text="Hello")

        handler._generate_with_tools = generate

        events = [e async for e in handler.generate_with_functions_stream("go")]

        assert events == [{"type": "text", "content": "Hel"}, {"type": "text", "content": "lo"}]
        assert handler._on_answer_delta is None

    async def test_empty_answer_falls_back_to_plain_stream_openai(self, handler, llm_client):
        seen = _summary_stream(llm_client, chunks=("fallback",))

        events = await _run(handler, [_resp(text="")], messages=[{"role": "user", "content": "q"}])

        assert events == [{"type": "text", "content": "fallback"}]
        assert seen["messages"] == [{"role": "system", "content": "go"}, {"role": "user", "content": "q"}]

    async def test_empty_answer_falls_back_to_plain_stream_anthropic(self, handler, llm_client):
        handler.provider = "anthropic"
        seen = _summary_stream(llm_client, chunks=("fallback",))
        response = SimpleNamespace(content=[], stop_reason="end_turn")

        events = await _run(handler, [response], messages=[{"role": "user", "content": "q"}])

        assert events == [{"type": "text", "content": "fallback"}]
        # Anthropic format carries the system prompt top-level, not in the message list.
        assert seen["messages"] == [{"role": "user", "content": "q"}]

    async def test_max_iterations_streams_summary_without_tool_messages(self, handler, llm_client, registry):
        registry.execute_tool.return_value = "raw"
        seen = _summary_stream(llm_client)

        events = await _run(handler, [_resp(calls=[("test_tool", {})])], max_iterations=1)

        assert [e["type"] for e in events] == ["function_call", "function_result", "text", "text"]
        assert "".join(e["content"] for e in events if e["type"] == "text") == "Summary"
        messages = seen["messages"]
        assert all(m["role"] != "tool" for m in messages)
        assert messages[1]["content"].startswith("[Used tools: test_tool] Results: ")
        assert "Maximum tool iterations reached" in messages[-1]["content"]

    async def test_reasoning_content_is_echoed_on_tool_call_turn(self, handler, registry):
        registry.execute_tool.return_value = "ok"

        await _run(handler, [_resp(calls=[("test_tool", {}, "call_abc")], reasoning="chain"), _resp(text="done")])

        assistant = next(m for m in _history(handler) if m.get("tool_calls"))
        assert assistant["reasoning_content"] == "chain"
        assert assistant["tool_calls"][0]["id"] == "call_abc"
        tool_message = next(m for m in _history(handler) if m["role"] == "tool")
        assert tool_message["tool_call_id"] == "call_abc"

    async def test_google_parts_are_preserved_on_assistant_turn(self, handler, registry):
        handler.provider = "google"
        registry.execute_tool.return_value = "ok"
        parts = [SimpleNamespace(function_call=SimpleNamespace(name="test_tool", args={"arg": "v"}))]
        first = SimpleNamespace(
            candidates=[SimpleNamespace(finish_reason="STOP", content=SimpleNamespace(parts=parts))], text=""
        )
        final = SimpleNamespace(candidates=[], text="done")

        events = await _run(handler, [first, final])

        assert {"type": "function_call", "name": "test_tool", "arguments": {"arg": "v"}, "step": None} in events
        assert events[-1] == {"type": "text", "content": "done"}
        assistant = next(m for m in _history(handler) if m.get("tool_calls"))
        assert assistant["_google_parts"] is parts


class TestStreamPruning:
    def _stats(self):
        return PruningStats(
            tool_results_count=3,
            tool_results_pruned=2,
            data_bearing_pruned=1,
            original_chars=9000,
            pruned_chars=5000,
            chars_saved=4000,
            estimated_tokens_saved=1000,
        )

    async def test_pruning_emits_compaction_and_trace_event(self, handler, registry, trace_service):
        ctx = RuntimeContextStub()
        handler.runtime_context = ctx
        registry.execute_tool.return_value = "ok"
        stats = self._stats()

        with patch("src.services.agents.context_pruning.prune_tool_results", side_effect=lambda h, _s: (h, stats)):
            events = await _run(handler, [_resp(calls=[("test_tool", {})]), _resp(text="done")])

        assert {"type": "compaction", "pruned_count": 2, "tokens_saved": 1000} in events
        trace_service.fire_tool_pruning.assert_called_once()
        kwargs = trace_service.fire_tool_pruning.call_args.kwargs
        assert kwargs["tenant_id"] == ctx.tenant_id
        assert kwargs["chars_saved"] == 4000
        assert kwargs["tool_results_pruned"] == 2
        assert kwargs["data_bearing_pruned"] == 1
        assert kwargs["original_chars"] == 9000
        assert kwargs["turn_index"] == 1

    async def test_pruning_trace_failure_is_non_fatal(self, handler, registry, trace_service):
        handler.runtime_context = RuntimeContextStub()
        registry.execute_tool.return_value = "ok"
        trace_service.fire_tool_pruning.side_effect = RuntimeError("trace down")
        stats = self._stats()
        stats.data_bearing_pruned = 0

        with patch("src.services.agents.context_pruning.prune_tool_results", side_effect=lambda h, _s: (h, stats)):
            events = await _run(handler, [_resp(calls=[("test_tool", {})]), _resp(text="done")])

        assert {"type": "compaction", "pruned_count": 2, "tokens_saved": 1000} in events
        assert events[-1] == {"type": "text", "content": "done"}


class TestStreamLlmCallTracing:
    async def test_llm_call_event_and_trace_payload(self, handler, trace_service):
        ctx = RuntimeContextStub()
        handler.runtime_context = ctx
        usage = SimpleNamespace(input_tokens=10, output_tokens=5, cache_read_tokens=2, cache_creation_tokens=1)
        messages = [
            {"role": "user", "content": [{"type": "text", "text": "x" * 300}, {"type": "image_url"}]},
            {"role": "assistant", "content": "y" * 600},
        ]

        with patch("src.services.billing.llm_cost_service.calculate_cost", return_value=0.42) as cost:
            events = await _run(handler, [_resp(text="answer", usage=usage, model="gpt-4o")], messages=messages)

        assert events == [
            {
                "type": "llm_call",
                "status": "completed",
                "model": "gpt-4o",
                "call_index": 1,
                "input_tokens": 10,
                "output_tokens": 5,
            },
            {"type": "text", "content": "answer"},
        ]
        cost.assert_called_once_with("gpt-4o", 10, 5)
        kwargs = trace_service.fire_llm_call.call_args.kwargs
        assert kwargs["agent_id"] == ctx.agent_id
        assert kwargs["input_tokens"] == 10
        assert kwargs["output_tokens"] == 5
        assert kwargs["cache_read_tokens"] == 2
        assert kwargs["cache_creation_tokens"] == 1
        assert kwargs["cost_usd"] == 0.42
        assert kwargs["response_preview"] == "answer"
        assert kwargs["system_prompt"] == "go"
        assert kwargs["sequence"] == 1
        assert kwargs["context_utilization_pct"] == round(15 / 128000 * 100, 2)
        preview = json.loads(kwargs["messages_json"])
        assert preview[0] == {
            "role": "user",
            "content": [{"type": "text", "text": "x" * 200}, {"type": "image_url", "text": "[non-text]"}],
        }
        assert preview[1] == {"role": "assistant", "content": "y" * 500}
        tools = json.loads(kwargs["tools_json"])
        assert tools == [
            {"name": "test_tool", "description": "A test tool", "parameters": TEST_TOOL["parameters"]},
        ]

    async def test_each_model_call_is_recorded_for_cost_totals(self, handler, trace_service, usage_recording):
        """The tool loop calls the provider SDK itself, so it must record usage; agent cost totals are summed from it."""
        ctx = RuntimeContextStub()
        handler.runtime_context = ctx
        handler.llm_client._cost_context = {"routing_rules": {"cost_per_1k_input": 1}}
        usage = SimpleNamespace(input_tokens=10, output_tokens=5, cache_read_tokens=2, cache_creation_tokens=1)

        await _run(handler, [_resp(text="answer", usage=usage, model="gpt-4o")])

        kwargs = usage_recording.call_args.kwargs
        assert usage_recording.call_count == 1
        assert kwargs["tenant_id"] == ctx.tenant_id
        assert kwargs["agent_id"] == ctx.agent_id
        assert kwargs["conversation_id"] == ctx.conversation_id
        assert kwargs["model_name"] == handler.llm_client.config.model_name
        assert (kwargs["input_tokens"], kwargs["output_tokens"]) == (10, 5)
        assert (kwargs["cache_read_tokens"], kwargs["cache_creation_tokens"]) == (2, 1)
        assert kwargs["routing_rules"] == {"cost_per_1k_input": 1}

    async def test_a_call_without_usage_is_not_recorded(self, handler, trace_service, usage_recording):
        handler.runtime_context = RuntimeContextStub()

        await _run(handler, [_resp(text="answer")])

        usage_recording.assert_not_called()

    async def test_llm_call_trace_failure_is_non_fatal(self, handler, trace_service):
        handler.runtime_context = RuntimeContextStub()
        trace_service.fire_llm_call.side_effect = RuntimeError("trace down")

        with patch("src.services.billing.llm_cost_service.calculate_cost", return_value=None):
            events = await _run(handler, [_resp(text="answer")])

        assert events == [{"type": "text", "content": "answer"}]
        assert handler.runtime_context.llm_call_index == 1


class TestStreamToolDiscovery:
    DISCOVERY = {
        "success": True,
        "tools": [
            {"name": "other_tool"},
            "junk",
            {"name": "test_tool"},
            {"name": "unassigned"},
            {"name": "other_tool"},
        ],
    }

    async def test_discovered_tools_are_injected_from_registry(self, handler, registry):
        registry.execute_tool.side_effect = _by_name({"internal_search_available_tools": self.DISCOVERY})

        await _run(handler, [_resp(calls=[("internal_search_available_tools", {})]), _resp(text="done")])

        assert [t["name"] for t in handler.available_tools] == ["test_tool", "other_tool"]

    async def test_discovered_tools_are_limited_to_runtime_context_assignment(self, handler, registry, trace_service):
        assigned = {"name": "ctx_tool", "description": "ctx", "parameters": {}}
        handler.runtime_context = RuntimeContextStub(all_available_tools=[assigned])
        registry.execute_tool.side_effect = _by_name(
            {
                "internal_search_available_tools": {
                    "success": True,
                    "tools": [{"name": "ctx_tool"}, {"name": "other_tool"}],
                }
            }
        )

        with patch("src.services.billing.llm_cost_service.calculate_cost", return_value=0.0):
            await _run(handler, [_resp(calls=[("internal_search_available_tools", {})]), _resp(text="done")])

        assert [t["name"] for t in handler.available_tools] == ["test_tool", "ctx_tool"]

    async def test_empty_discovery_changes_nothing(self, handler, registry):
        registry.execute_tool.side_effect = _by_name(
            {"internal_search_available_tools": {"success": True, "tools": []}}
        )

        await _run(handler, [_resp(calls=[("internal_search_available_tools", {})]), _resp(text="done")])

        assert [t["name"] for t in handler.available_tools] == ["test_tool"]


class TestStreamErrorHandling:
    async def test_not_found_errors_inject_one_persistent_note_and_skip_breaker(self, handler, registry):
        registry.execute_tool.side_effect = _by_name({"read_file": {"error": "File not found: /tmp/x"}})
        calls = [("read_file", {}), ("read_file", {})]

        events = await _run(handler, [_resp(calls=calls), _resp(calls=calls), _resp(calls=calls), _resp(text="done")])

        assert events[-1] == {"type": "text", "content": "done"}
        assert not any("Circuit Breaker" in str(e.get("content", "")) for e in events)
        notes = [m for m in _history(handler) if m["role"] == "user" and "[System note:" in m["content"]]
        assert len(notes) == 1
        assert "File not found: /tmp/x" in notes[0]["content"]

    async def test_repeated_infra_error_trips_circuit_breaker(self, handler, registry):
        error = "Playwright: executable not found"
        registry.execute_tool.side_effect = _by_name({"browser": {"error": error}})
        responses = [_resp(calls=[("browser", {})]) for _ in range(5)]

        events = await _run(handler, responses)

        assert handler._generate_with_tools.await_count == 3
        assert events[-1]["type"] == "text"
        assert "Circuit Breaker Activated" in events[-1]["content"]
        assert "`browser` failed 3 times" in events[-1]["content"]
        assert error in events[-1]["content"]
        assert not any("[System note:" in str(m.get("content")) for m in _history(handler))

    async def test_raised_tool_failure_counts_towards_breaker(self, handler, registry):
        registry.execute_tool.side_effect = RuntimeError("upstream timeout")
        responses = [_resp(calls=[("test_tool", {})]) for _ in range(5)]

        events = await _run(handler, responses)

        assert registry.execute_tool.await_count == 3
        assert "upstream timeout" in events[-1]["content"]


class TestStreamSideChannelEvents:
    RESULTS = {
        "internal_generate_chart": {
            "chart_id": "c1",
            "chart_type": "line",
            "chart_config": {"a": 1},
            "chart_data": [1],
        },
        "internal_query_and_chart": {"rows": 3, "chart": {"chart_id": "c2", "chart_type": "pie"}},
        "generate_chart_from_data": {"chart": {"title": "Sales", "chart_type": "bar", "data": {"x": [1]}}},
        "analyze_data_statistics": {"success": True, "charts": [{"title": "Dist"}, {}]},
        "internal_generate_diagram": {
            "success": True,
            "diagram": {"title": "Arch", "diagram_type": "flow", "svg_url": "https://s/d.svg", "svg_content": "<svg/>"},
        },
        "internal_get_directions": {"success": True, "map_url": "https://m/1.png", "origin": [1, 2], "distance_km": 4},
        "internal_generate_image": {"success": True, "url": "https://img/1.png", "prompt": "cat", "model": "m1"},
        "internal_higgsfield_generate_video": {
            "success": True,
            "video_url": "https://vid/1.mp4",
            "model": "hf",
            "request_id": "r1",
            "duration": 5,
        },
        "internal_request_user_input": {
            "success": True,
            "form": {"form_id": "f1", "title": "Details", "fields": [{"n": 1}, {"n": 2}]},
        },
        "internal_generate_infographic": {
            "success": True,
            "title": "Info",
            "svg_url": "https://s/i.svg",
            "svg_content": "<svg>big</svg>",
        },
    }

    async def _events(self, handler, registry):
        registry.execute_tool.side_effect = _by_name(self.RESULTS)
        calls = [(name, {}) for name in self.RESULTS]
        return await _run(handler, [_resp(calls=calls), _resp(text="done")])

    async def test_chart_events(self, handler, registry):
        events = await self._events(handler, registry)

        charts = [e for e in events if e["type"] == "chart"]
        assert charts[0] == {
            "type": "chart",
            "chart_id": "c1",
            "chart_type": "line",
            "chart_config": {"a": 1},
            "chart_data": [1],
        }
        assert charts[1]["chart_id"] == "c2"
        assert charts[1]["chart_type"] == "pie"
        inline = charts[2]["chart"]
        assert inline["title"] == "Sales"
        assert inline["inline"] is True
        assert inline["library"] == "chartjs"
        assert inline["data"] == {"x": [1]}
        assert inline["id"].startswith("inline_generate_chart_from_data_")
        stats = [c["chart"] for c in charts[3:]]
        assert [s["title"] for s in stats] == ["Dist", "Statistics"]
        assert all(s["id"].startswith("stat_") and s["chart_type"] == "bar" for s in stats)

    async def test_a_tool_result_with_a_display_block_shows_its_chart(self, handler, registry):
        display = {"chart": {"labels": ["Jan", "Feb"], "series": [{"name": "Trips", "values": [3, 5]}]}}
        registry.execute_tool.side_effect = _by_name({"any_mcp_tool": {"total": 8, "display": display}})

        events = await _run(handler, [_resp(calls=[("any_mcp_tool", {})]), _resp(text="done")])

        charts = [e["chart"] for e in events if e["type"] == "chart"]
        assert len(charts) == 1
        assert charts[0]["data"] == {"labels": ["Jan", "Feb"], "datasets": [{"label": "Trips", "data": [3, 5]}]}
        assert charts[0]["inline"] is True
        # the model still gets the whole result to write its answer from
        assert '"total": 8' in _tool_messages(handler)[0]

    async def test_a_tool_result_with_rich_parts_shows_them(self, handler, registry):
        display = {"blocks": [{"type": "card", "title": "Trip #1", "onclick": "x()"}, {"type": "iframe"}]}
        registry.execute_tool.side_effect = _by_name({"any_mcp_tool": {"total": 1, "display": display}})

        events = await _run(handler, [_resp(calls=[("any_mcp_tool", {})]), _resp(text="done")])

        # checked and rebuilt on the way: only what is known travels
        assert [e["blocks"] for e in events if e["type"] == "blocks"] == [[{"type": "card", "title": "Trip #1"}]]
        assert '"total": 1' in _tool_messages(handler)[0]

    async def test_a_display_block_that_does_not_fit_shows_no_chart(self, handler, registry):
        registry.execute_tool.side_effect = _by_name({"any_mcp_tool": {"display": {"chart": {"labels": []}}}})

        events = await _run(handler, [_resp(calls=[("any_mcp_tool", {})]), _resp(text="done")])

        assert not [e for e in events if e["type"] == "chart"]

    async def test_media_and_form_events(self, handler, registry):
        events = await self._events(handler, registry)
        by_type = {e["type"]: e for e in events}

        assert by_type["diagram"]["diagram"]["title"] == "Arch"
        assert by_type["diagram"]["diagram"]["svg_content"] == "<svg/>"
        assert by_type["vehicle_map"]["map"]["map_url"] == "https://m/1.png"
        assert by_type["vehicle_map"]["map"]["center"] == [1, 2]
        assert by_type["vehicle_map"]["map"]["zoom"] == 13
        assert by_type["generated_image"]["generated_image"]["url"] == "https://img/1.png"
        assert by_type["generated_image"]["generated_image"]["prompt"] == "cat"
        assert by_type["generated_video"]["generated_video"]["url"] == "https://vid/1.mp4"
        assert by_type["generated_video"]["generated_video"]["duration"] == 5
        assert by_type["form"]["form"] == self.RESULTS["internal_request_user_input"]["form"]
        assert by_type["infographic"]["infographic"]["title"] == "Info"
        assert by_type["infographic"]["infographic"]["theme"] == "dark"

    async def test_rendered_payloads_are_stripped_from_model_history(self, handler, registry):
        await self._events(handler, registry)

        history = _history(handler)
        assistant = next(m for m in history if m.get("tool_calls"))
        content_by_tool = {
            call["function"]["name"]: next(m["content"] for m in history if m.get("tool_call_id") == call["id"])
            for call in assistant["tool_calls"]
        }

        diagram = content_by_tool["internal_generate_diagram"]
        assert "Diagram generated and rendered successfully" in diagram
        assert "svg_content" not in diagram
        image = content_by_tool["internal_generate_image"]
        assert "Image generated and displayed" in image
        assert "https://img/1.png" not in image
        video = content_by_tool["internal_higgsfield_generate_video"]
        assert "Video generated and displayed" in video
        assert "https://vid/1.mp4" not in video
        assert "r1" in video
        form = content_by_tool["internal_request_user_input"]
        assert "Interactive form displayed" in form
        assert '"field_count": 2' in form
        infographic = content_by_tool["internal_generate_infographic"]
        assert "Infographic generated and rendered successfully" in infographic
        assert "svg_content" not in infographic
        assert all(c.startswith("<external-tool-result tool=") for c in content_by_tool.values())

    async def test_unsuccessful_results_emit_no_side_channel_events(self, handler, registry):
        failing = dict.fromkeys(self.RESULTS, "plain string result")
        registry.execute_tool.side_effect = _by_name(failing)

        events = await _run(handler, [_resp(calls=[(name, {}) for name in failing]), _resp(text="done")])

        assert {e["type"] for e in events} == {"function_call", "function_result", "text"}

    async def test_oembed_failure_suppresses_video_event(self, handler, registry):
        registry.execute_tool.side_effect = _by_name(
            {"internal_youtube_get_transcript": {"success": True, "video_id": "abcdefghijk"}}
        )

        with patch.object(fc_mod, "_fetch_youtube_oembed", new=AsyncMock(side_effect=RuntimeError("net"))) as oembed:
            events = await _run(handler, [_resp(calls=[("internal_youtube_get_transcript", {})]), _resp(text="done")])

        oembed.assert_awaited_once_with("abcdefghijk")
        assert not any(e["type"] == "video" for e in events)
        assert events[-1] == {"type": "text", "content": "done"}


# ---------------------------------------------------------------------------
# Stream collection
# ---------------------------------------------------------------------------


class _RawChunk:
    """SDK-style chunk: has model_dump() but is not subscriptable."""

    def __init__(self, content=None, reasoning=None):
        delta = {"content": content}
        if reasoning:
            delta["reasoning_content"] = reasoning
        self._data = {"id": "c1", "model": "m", "choices": [{"index": 0, "delta": delta}]}

    def model_dump(self):
        return self._data


class _BrokenChunk:
    def __getitem__(self, key):
        raise KeyError(key)

    @property
    def choices(self):
        raise RuntimeError("corrupt chunk")


class TestCollectOpenAIStream:
    async def test_collects_text_and_reasoning_from_raw_chunks(self):
        async def stream():
            yield _RawChunk(content="Hel", reasoning="think ")
            yield _RawChunk(content="lo", reasoning="hard")
            yield _RawChunk(content=None)

        on_text = AsyncMock()
        built = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="Hello"))])

        with patch("litellm.stream_chunk_builder", return_value=built) as builder:
            result = await FunctionCallingHandler._collect_openai_stream(stream(), [{"role": "user"}], on_text)

        assert result is built
        assert [c.args[0] for c in on_text.await_args_list] == ["Hel", "lo"]
        assert built.choices[0].message.reasoning_content == "think hard"
        assert len(builder.call_args.kwargs["chunks"]) == 3
        assert builder.call_args.kwargs["messages"] == [{"role": "user"}]

    async def test_corrupt_chunk_and_readonly_message_are_tolerated(self):
        async def stream():
            yield _BrokenChunk()
            yield _RawChunk(content="x", reasoning="r")

        class ReadOnlyChoice:
            @property
            def message(self):
                raise RuntimeError("no message")

        built = SimpleNamespace(choices=[ReadOnlyChoice()])

        with patch("litellm.stream_chunk_builder", return_value=built):
            result = await FunctionCallingHandler._collect_openai_stream(stream(), None)

        assert result is built

    async def test_litellm_stream_and_collect_forces_streaming(self):
        async def stream():
            yield _RawChunk(content="hi")

        built = SimpleNamespace(choices=[])
        on_text = AsyncMock()

        with (
            patch("litellm.acompletion", new=AsyncMock(return_value=stream())) as acompletion,
            patch("litellm.stream_chunk_builder", return_value=built),
        ):
            params = {"model": "openai/gpt-4", "messages": [{"role": "user", "content": "q"}]}
            result = await FunctionCallingHandler._litellm_stream_and_collect(params, on_text)

        assert result is built
        assert acompletion.await_args.kwargs["stream"] is True
        assert "stream" not in params  # caller's dict is not mutated
        on_text.assert_awaited_once_with("hi")


# ---------------------------------------------------------------------------
# Provider dispatch / generation
# ---------------------------------------------------------------------------


class TestGenerateWithTools:
    async def test_default_max_tokens_and_openai_compatible_fallback(self, handler, llm_client):
        handler.provider = "deepseek"
        llm_client.config.max_tokens = None
        handler._generate_openai_with_tools = AsyncMock(return_value="resp")

        result = await handler._generate_with_tools([{"role": "user", "content": "q"}], 0.5, None)

        assert result == "resp"
        handler._generate_openai_with_tools.assert_awaited_once_with([{"role": "user", "content": "q"}], 0.5, 16384)

    async def test_mock_provider_returns_canned_response_without_tool_calls(self, handler, no_sleep):
        handler.provider = "mock"

        response = await handler._generate_with_tools([{"role": "user", "content": "q"}], 0.5, None)

        no_sleep.assert_awaited_once()
        assert 0.1 <= no_sleep.await_args.args[0] <= 0.5
        assert response.model == "mock-model"
        assert response.usage.total_tokens == 150
        assert response.choices[0].finish_reason == "stop"
        assert response.choices[0].message.tool_calls is None
        assert handler._extract_function_calls(response) == []
        assert len(handler._extract_text_response(response)) > 20

    async def test_google_empty_stream_raises(self, handler, llm_client):
        handler.provider = "google"
        handler._on_answer_delta = AsyncMock()

        async def empty_stream():
            return
            yield  # unreachable; makes this an async generator

        llm_client._client.aio.models.generate_content_stream = AsyncMock(return_value=empty_stream())

        with pytest.raises(RuntimeError, match="empty stream"):
            await handler._generate_google_with_tools([{"role": "user", "content": "q"}], 0.7, 100)

        handler._on_answer_delta.assert_not_awaited()


class TestGenerateOpenAI:
    async def test_litellm_with_api_base_routes_as_openai_and_captures_reasoning(self, handler, llm_client):
        from src.services.agents.llm_client import _llm_reasoning_ctx

        handler.provider = "litellm"
        llm_client.config.api_base = "https://proxy.example/v1"
        handler._litellm_stream_and_collect = AsyncMock(return_value=_resp(text="x", reasoning="deep thought"))

        await handler._generate_openai_with_tools([{"role": "user", "content": "q"}], 0.3, 77)

        params = handler._litellm_stream_and_collect.await_args.args[0]
        assert params["model"] == "openai/gpt-4"
        assert params["api_base"] == "https://proxy.example/v1"
        assert params["custom_llm_provider"] == "openai"
        assert params["max_tokens"] == 77
        assert params["tool_choice"] == "auto"
        assert params["tools"][0]["function"]["name"] == "test_tool"
        assert _llm_reasoning_ctx.get() == "deep thought"

    async def test_failure_is_traced_then_reraised(self, handler, llm_client, langfuse):
        langfuse.should_trace.return_value = True
        handler.trace_id = "trace-1"
        llm_client._client.chat.completions.create.side_effect = RuntimeError("rate limited")

        with pytest.raises(RuntimeError, match="rate limited"):
            await handler._generate_openai_with_tools([{"role": "user", "content": "secret"}], 0.3, 77)

        kwargs = langfuse.create_generation.call_args.kwargs
        assert kwargs["output_data"] == {"error": "rate limited"}
        assert kwargs["metadata"]["error"] is True
        assert kwargs["metadata"]["error_type"] == "RuntimeError"
        assert kwargs["trace_id"] == "trace-1"
        assert kwargs["input_data"]["messages"] == [{"role": "user", "content": "[6 chars]"}]

    async def test_failure_without_tracing_just_reraises(self, handler, llm_client, langfuse):
        llm_client._client.chat.completions.create.side_effect = RuntimeError("rate limited")

        with pytest.raises(RuntimeError, match="rate limited"):
            await handler._generate_openai_with_tools([{"role": "user", "content": "q"}], 0.3, 77)

        langfuse.create_generation.assert_not_called()


class TestGenerateAnthropic:
    HISTORY = [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "q2"},
    ]

    async def test_litellm_route_with_api_base(self, handler, llm_client):
        handler.provider = "litellm"
        llm_client.config.api_base = "https://proxy.example/v1"
        handler._litellm_stream_and_collect = AsyncMock(return_value="resp")

        result = await handler._generate_anthropic_with_tools(self.HISTORY, 0.2, None)

        assert result == "resp"
        params = handler._litellm_stream_and_collect.await_args.args[0]
        assert params["max_tokens"] == 4096
        assert params["api_base"] == "https://proxy.example/v1"
        assert params["custom_llm_provider"] == "openai"
        assert params["tools"][0]["type"] == "custom"
        assert [m["role"] for m in params["messages"]] == ["user", "assistant", "user"]

    async def test_native_cacheable_model_sets_three_cache_breakpoints(self, handler, llm_client):
        handler.provider = "anthropic"
        llm_client.config.model_name = "claude-sonnet-4-5"
        stable = {"name": "internal_search_available_tools", "description": "find", "parameters": {}}
        handler.available_tools = [dict(TEST_TOOL), stable]
        llm_client._client.messages.create = AsyncMock(return_value="resp")

        result = await handler._generate_anthropic_with_tools(self.HISTORY, 0.2, 20000)

        assert result == "resp"
        kwargs = llm_client._client.messages.create.await_args.kwargs
        assert kwargs["timeout"] == 300
        assert kwargs["max_tokens"] == 4096  # capped for tool detection
        assert kwargs["system"] == [{"type": "text", "text": "SYS", "cache_control": {"type": "ephemeral"}}]
        assert "extra_headers" not in kwargs  # prompt caching needs no beta header
        # Stable (always-included) tools are moved first and carry the breakpoint.
        assert [t["name"] for t in kwargs["tools"]] == ["internal_search_available_tools", "test_tool"]
        assert kwargs["tools"][0]["cache_control"] == {"type": "ephemeral"}
        assert "cache_control" not in kwargs["tools"][1]
        # The mark is on the end of the conversation, so the next call reads all of this back
        assert kwargs["messages"][1] == {"role": "assistant", "content": "a1"}
        assert kwargs["messages"][2] == {
            "role": "user",
            "content": [{"type": "text", "text": "q2", "cache_control": {"type": "ephemeral"}}],
        }

    async def test_native_cacheable_model_splits_the_system_prompt_at_its_unchanging_part(self, handler, llm_client):
        handler.provider = "anthropic"
        llm_client.config.model_name = "claude-fable-5-2"
        llm_client._client.messages.create = AsyncMock(return_value="resp")
        handler.stable_system_prefix = "S"

        await handler._generate_anthropic_with_tools(self.HISTORY, 0.2, 100)

        assert llm_client._client.messages.create.await_args.kwargs["system"] == [
            {"type": "text", "text": "S", "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": "YS"},
        ]

    async def test_native_cacheable_without_stable_tools_caches_last_tool(self, handler, llm_client):
        handler.provider = "anthropic"
        llm_client.config.model_name = "claude-3-5-haiku"
        llm_client._client.messages.create = AsyncMock(return_value="resp")

        await handler._generate_anthropic_with_tools([{"role": "user", "content": "q"}], 0.2, 100)

        kwargs = llm_client._client.messages.create.await_args.kwargs
        assert kwargs["max_tokens"] == 100
        assert "system" not in kwargs
        assert kwargs["tools"][-1]["cache_control"] == {"type": "ephemeral"}
        assert kwargs["messages"] == [
            {"role": "user", "content": [{"type": "text", "text": "q", "cache_control": {"type": "ephemeral"}}]}
        ]

    async def test_native_non_cacheable_model_sends_plain_system_prompt(self, handler, llm_client):
        handler.provider = "anthropic"
        llm_client.config.model_name = "claude-2.1"
        llm_client._client.messages.create = AsyncMock(return_value="resp")

        await handler._generate_anthropic_with_tools(self.HISTORY, 0.2, 100)

        kwargs = llm_client._client.messages.create.await_args.kwargs
        assert kwargs["system"] == "SYS"
        assert "extra_headers" not in kwargs
        assert all("cache_control" not in t for t in kwargs["tools"])
        assert kwargs["messages"][1] == {"role": "assistant", "content": "a1"}

    async def test_caching_failures_fall_back_to_uncached_request(self, handler, llm_client):
        handler.provider = "anthropic"
        llm_client.config.model_name = "claude-opus-4"
        llm_client._client.messages.create = AsyncMock(return_value="resp")
        odd_messages = [{"role": "user", "content": "q"}, "not-a-dict"]
        handler._convert_history_to_anthropic_format = MagicMock(return_value=odd_messages)

        with patch.dict("sys.modules", {"src.services.agents.tool_filter": None}):
            result = await handler._generate_anthropic_with_tools([{"role": "user", "content": "q"}], 0.2, 100)

        assert result == "resp"
        kwargs = llm_client._client.messages.create.await_args.kwargs
        assert kwargs["messages"] is odd_messages
        assert all("cache_control" not in t for t in kwargs["tools"])
        assert "extra_headers" not in kwargs


# ---------------------------------------------------------------------------
# Response extraction
# ---------------------------------------------------------------------------


class TestExtraction:
    @pytest.mark.parametrize("finish", ["length", "content_filter"])
    def test_incomplete_openai_output_executes_no_tools(self, handler, finish):
        response = _resp(calls=[("test_tool", {})], finish=finish)

        with pytest.raises(ValueError, match="did not complete normally"):
            handler._extract_function_calls(response)

    def test_incomplete_anthropic_and_google_output_raise(self, handler):
        with pytest.raises(ValueError, match="did not complete normally"):
            handler._extract_function_calls(SimpleNamespace(stop_reason="max_tokens", content=[]))
        with pytest.raises(ValueError, match="did not complete normally"):
            handler._extract_function_calls(SimpleNamespace(candidates=[SimpleNamespace(finish_reason="SAFETY")]))

    def test_unknown_provider_yields_no_function_calls(self, handler):
        handler.provider = "cohere"

        assert handler._extract_function_calls(_resp(calls=[("test_tool", {})])) == []

    def test_non_object_tool_arguments_are_rejected(self, handler):
        with pytest.raises(ValueError, match="must be a JSON object"):
            handler._extract_function_calls(_resp(calls=[("test_tool", "[1, 2]")]))

    def test_malformed_tool_arguments_are_rejected(self, handler):
        with pytest.raises(ValueError, match="incomplete or malformed tool arguments"):
            handler._extract_function_calls(_resp(calls=[("test_tool", '{"arg": ')]))

    def test_text_response_fallbacks_to_str(self, handler):
        no_choices = SimpleNamespace(choices=[])
        assert handler._extract_text_response(no_choices) == str(no_choices)

        handler.provider = "cohere"
        assert handler._extract_text_response("raw") == "raw"


# ---------------------------------------------------------------------------
# Tool execution
# ---------------------------------------------------------------------------


class TestExecuteSingleTool:
    async def test_schema_violation_is_reported_without_executing(self, handler, registry):
        result = await handler._execute_single_tool_with_retry("test_tool", {"arg": 5}, False)

        assert result.success is False
        assert "is not of type 'string'" in result.error
        assert result.result == {"error": f"Invalid tool arguments: {result.error}"}
        registry.execute_tool.assert_not_awaited()

    async def test_legacy_config_forwards_runtime_context_entry(self, handler, registry):
        handler.tool_configs = {"_runtime_context": "RC", "test_tool": {"k": 1}}
        registry.execute_tool.return_value = "ok"

        result = await handler._execute_single_tool_with_retry("test_tool", {"arg": "v"}, False)

        assert result.success is True
        registry.execute_tool.assert_awaited_once_with(
            "test_tool", {"arg": "v"}, config={"k": 1, "_runtime_context": "RC"}
        )

    @pytest.mark.parametrize(
        "error",
        [
            "Slack integration is not configured",
            "bash: foo: command not found",
            "Response exceeds maximum allowed size",
            "Client error '404 Not Found' for url 'https://x'",
            "Authentication required for this endpoint",
            "Invalid JWT supplied",
        ],
    )
    async def test_deterministic_errors_are_not_retried(self, handler, registry, no_sleep, error):
        registry.get_tool.return_value = {"retry_safe": True}
        registry.execute_tool.return_value = {"error": error}

        result = await handler._execute_single_tool_with_retry("test_tool", {}, False)

        assert registry.execute_tool.await_count == 1
        no_sleep.assert_not_awaited()
        assert result.success is False
        assert result.error == error
        assert result.result == {"error": error}

    async def test_transient_error_result_is_retried_with_backoff(self, handler, registry, no_sleep):
        registry.get_tool.return_value = {"retry_safe": True}
        registry.execute_tool.side_effect = [{"error": "temporary glitch"}, {"error": "temporary glitch"}, {"ok": 1}]

        result = await handler._execute_single_tool_with_retry("test_tool", {}, False)

        assert result.success is True
        assert result.result == {"ok": 1}
        assert result.retry_count == 2
        assert [c.args[0] for c in no_sleep.await_args_list] == [1.0, 2.0]

    async def test_raised_errors_are_retried_then_traced_as_failure(self, handler, registry, langfuse, no_sleep):
        registry.get_tool.return_value = {"retry_safe": True}
        registry.execute_tool.side_effect = [RuntimeError("e1"), RuntimeError("e2"), RuntimeError("e3")]
        handler.trace_id = "trace-1"

        result = await handler._execute_single_tool_with_retry("test_tool", {"arg": "v"}, True)

        assert registry.execute_tool.await_count == 3
        assert [c.args[0] for c in no_sleep.await_args_list] == [1.0, 2.0]
        assert result.success is False
        assert result.error == "e3"
        assert result.retry_count == 2
        kwargs = langfuse.create_span.call_args.kwargs
        assert kwargs["name"] == "tool_test_tool"
        assert kwargs["output_data"] == {"result": {"error": "e3"}, "status": "error"}
        assert kwargs["metadata"]["error"] == "e3"
        assert kwargs["metadata"]["error_type"] == "tool_error"

    async def test_non_retry_safe_tool_fails_after_single_attempt(self, handler, registry, no_sleep):
        registry.get_tool.return_value = {"retry_safe": False}
        registry.execute_tool.side_effect = RuntimeError("write failed")

        result = await handler._execute_single_tool_with_retry("test_tool", {}, False)

        assert registry.execute_tool.await_count == 1
        no_sleep.assert_not_awaited()
        assert result.retry_count == 0
        assert result.error == "write failed"

    async def test_span_creation_failure_does_not_break_tool_result(self, handler, registry, langfuse):
        registry.execute_tool.return_value = "ok"
        langfuse.create_span.side_effect = RuntimeError("langfuse down")
        handler.trace_id = "trace-1"

        result = await handler._execute_single_tool_with_retry("test_tool", {}, True)

        assert result.success is True
        assert result.result == "ok"
        langfuse.create_span.assert_called_once()
        assert "error" not in langfuse.create_span.call_args.kwargs["metadata"]


class TestExecuteFunctions:
    async def test_parallel_read_tools_preserve_order_and_isolate_failures(self, handler, registry):
        registry.get_tool.return_value = {"tool_category": "read"}
        ok = ToolExecutionResult(name="a", result={"v": 1}, success=True)
        handler._execute_single_tool_with_retry = AsyncMock(side_effect=[ok, RuntimeError("kaput")])

        results = await handler._execute_functions(
            [{"name": "a", "arguments": {"x": 1}}, {"name": "b", "arguments": {"y": 2}}]
        )

        assert results[0] is ok
        assert results[1] == ToolExecutionResult(name="b", result={"error": "kaput"}, success=False, error="kaput")
        handler._execute_single_tool_with_retry.assert_any_await("b", {"y": 2}, {})

    async def test_write_tools_run_sequentially_with_tool_tracing_flag(self, handler, registry, langfuse):
        registry.get_tool.side_effect = [{"tool_category": "read"}, {"tool_category": "write"}]
        langfuse.should_trace.return_value = True
        handler.observability_config = {"trace_tools": True}
        order = []

        async def execute(name, _args, should_trace):
            order.append((name, should_trace))
            return ToolExecutionResult(name=name, result="ok", success=True)

        handler._execute_single_tool_with_retry = execute

        results = await handler._execute_functions([{"name": "a", "arguments": {}}, {"name": "b", "arguments": {}}])

        assert order == [("a", True), ("b", True)]
        assert [r.name for r in results] == ["a", "b"]


# ---------------------------------------------------------------------------
# History conversion
# ---------------------------------------------------------------------------


def _tool_call(call_id: str, name: str = "test_tool", arguments: str = '{"arg": "v"}') -> dict:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}


class TestGoogleHistory:
    def test_converts_tool_rounds_and_merges_consecutive_results(self, handler):
        from google.genai import types

        kept_part = types.Part(text="kept")
        history = [
            {"role": "system", "content": "SYS"},
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "thinking", "tool_calls": [_tool_call("c1"), _tool_call("c2", "other")]},
            {"role": "tool", "tool_call_id": "c1", "content": "r1"},
            {"role": "tool", "tool_call_id": "c2", "content": "r2"},
            {"role": "assistant", "content": "ignored", "_google_parts": [kept_part]},
            {"role": "assistant", "content": ""},
        ]

        contents = handler._convert_history_to_google_format(history)

        assert [c.role for c in contents] == ["user", "model", "user", "model"]
        assert contents[0].parts[0].text == "hi"
        model_parts = contents[1].parts
        assert model_parts[0].text == "thinking"
        assert model_parts[1].function_call.name == "test_tool"
        assert model_parts[1].function_call.args == {"arg": "v"}
        assert model_parts[2].function_call.name == "other"
        responses = [p.function_response for p in contents[2].parts]
        assert [(r.name, r.response) for r in responses] == [
            ("test_tool", {"result": "r1"}),
            ("other", {"result": "r2"}),
        ]
        assert contents[3].parts == [kept_part]

    def test_tool_result_without_matching_call_is_rejected(self, handler):
        history = [{"role": "user", "content": "hi"}, {"role": "tool", "tool_call_id": "ghost", "content": "r"}]

        with pytest.raises(ValueError, match="no matching model call"):
            handler._convert_history_to_google_format(history)


class TestOpenAIHistory:
    def test_converts_all_roles_and_skips_legacy_messages(self, handler):
        history = [
            {"role": "system", "content": "SYS"},
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "x", "tool_calls": [_tool_call("c1")], "reasoning_content": "why"},
            {"role": "tool", "tool_call_id": "c1", "content": "r1"},
            {"role": "assistant", "function_calls": [{"name": "legacy"}]},
            {"role": "function", "content": "legacy result"},
            {"role": "assistant", "content": {"k": "v"}, "reasoning_content": "because"},
            {"role": "assistant"},
        ]

        messages = handler._convert_history_to_openai_format(history)

        assert messages == [
            {"role": "system", "content": "SYS"},
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": None, "tool_calls": [_tool_call("c1")], "reasoning_content": "why"},
            {"role": "tool", "tool_call_id": "c1", "content": "r1"},
            {"role": "assistant", "content": '{"k": "v"}', "reasoning_content": "because"},
            {"role": "assistant", "content": ""},
        ]

    def test_filter_tool_messages_condenses_tool_rounds(self, handler):
        messages = [
            {"role": "user", "content": "hi"},
            {"role": "tool", "tool_call_id": "orphan", "content": "dropped"},
            {"role": "assistant", "content": None, "tool_calls": [_tool_call("c1"), {"id": "c2"}]},
            {"role": "tool", "tool_call_id": "c1", "content": "short"},
            {"role": "tool", "tool_call_id": "c2", "content": "z" * 250},
            {"role": "assistant", "content": None, "tool_calls": [_tool_call("c3", "other")]},
            {"role": "assistant", "content": "final"},
        ]

        filtered = handler._filter_tool_messages_for_summary(messages)

        assert filtered == [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": f"[Used tools: test_tool] Results: short; {'z' * 200}..."},
            {"role": "assistant", "content": "[Used tools: other]"},
            {"role": "assistant", "content": "final"},
        ]


class TestAnthropicHistory:
    def test_converts_tool_calls_and_groups_tool_results(self, handler):
        history = [
            {"role": "system", "content": "SYS"},
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [_tool_call("c1"), _tool_call("c2", "other", "{not json"), {"id": "c3"}],
            },
            {"role": "tool", "tool_call_id": "c1", "content": "r1"},
            {"role": "tool", "content": "r2"},
            {"role": "assistant", "content": None},
            {"role": "function", "content": "legacy"},
            {"role": "user"},
        ]

        messages = handler._convert_history_to_anthropic_format(history)

        assert messages == [
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "c1", "name": "test_tool", "input": {"arg": "v"}},
                    {"type": "tool_use", "id": "c2", "name": "other", "input": {}},
                    {"type": "tool_use", "id": "c3", "name": "", "input": {}},
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "c1", "content": "r1"},
                    {"type": "tool_result", "tool_use_id": "", "content": "r2"},
                ],
            },
            {"role": "assistant", "content": ""},
            {"role": "user", "content": ""},
        ]
