"""Unit tests for src/services/agents/agent_tool.py."""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from src.services.agents.agent_tool import AgentTool, _render_template, create_agent_tools, execute_agent


def _db(scalar=None):
    db = MagicMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = scalar
    db.execute = AsyncMock(return_value=result)
    return db


def _sse(payload):
    return f"data: {json.dumps(payload)}\n\n"


class _FakeStreamService:
    """Stand-in for ChatStreamService that replays canned SSE events."""

    events: list = []
    error: Exception | None = None
    calls: list = []

    def __init__(self, agent_loader, chat_service):
        self.agent_loader = agent_loader
        self.chat_service = chat_service

    async def stream_agent_response(self, **kwargs):
        type(self).calls.append(kwargs)
        if type(self).error:
            raise type(self).error
        for event in type(self).events:
            yield event


def _patched_stream(events=None, error=None):
    _FakeStreamService.events = events or []
    _FakeStreamService.error = error
    _FakeStreamService.calls = []
    return (
        patch("src.services.agents.chat_stream_service.ChatStreamService", _FakeStreamService),
        patch("src.services.agents.agent_manager.AgentManager", MagicMock()),
        patch("src.services.agents.agent_loader_service.AgentLoaderService", MagicMock()),
        patch("src.services.agents.chat_service.ChatService", MagicMock()),
    )


class TestAgentTool:
    def test_function_definition(self):
        tool = AgentTool(uuid.uuid4(), "researcher", "Finds facts", MagicMock())
        definition = tool.get_function_definition()
        assert definition["type"] == "function"
        assert definition["function"]["name"] == "researcher"
        assert definition["function"]["description"] == "Finds facts"
        assert definition["function"]["parameters"]["required"] == ["task"]
        assert definition["function"]["parameters"]["properties"]["task"]["type"] == "string"

    async def test_execute_sync_joins_agent_responses(self):
        tool = AgentTool(uuid.uuid4(), "researcher", "d", MagicMock())
        seen = []

        async def fake_execute(task, context):
            seen.append((task, context))
            yield {"type": "status", "content": "working"}
            yield {"type": "agent_response", "content": "first"}
            yield {"type": "agent_response", "content": ""}
            yield {"type": "agent_response", "content": "second"}

        context = object()
        with patch.object(tool, "execute", fake_execute):
            assert await tool.execute_sync("do it", context) == "first\nsecond"
        assert seen == [("do it", context)]

    async def test_execute_sync_without_responses(self):
        tool = AgentTool(uuid.uuid4(), "researcher", "d", MagicMock())

        async def fake_execute(task, context):
            yield {"type": "error", "content": "nope"}

        with patch.object(tool, "execute", fake_execute):
            assert await tool.execute_sync("do it", object()) == ""


class TestCreateAgentTools:
    async def test_parent_not_found(self):
        assert await create_agent_tools(uuid.uuid4(), _db(None)) == []

    async def test_builds_tool_per_active_sub_agent(self):
        sub_with_desc = SimpleNamespace(id=uuid.uuid4(), agent_name="writer", description="Writes copy")
        sub_without = SimpleNamespace(id=uuid.uuid4(), agent_name="critic", description=None)
        parent = SimpleNamespace(agent_name="boss", get_sub_agents=AsyncMock(return_value=[sub_with_desc, sub_without]))
        db = _db(parent)

        tools = await create_agent_tools(uuid.uuid4(), db)

        parent.get_sub_agents.assert_awaited_once_with(db, active_only=True)
        assert [(t.agent_id, t.agent_name, t.description) for t in tools] == [
            (sub_with_desc.id, "writer", "Writes copy"),
            (sub_without.id, "critic", "Delegate tasks to critic"),
        ]
        assert all(t.db is db for t in tools)


class TestRenderTemplate:
    def test_passthrough_when_nothing_to_render(self):
        assert _render_template(None, {"a": 1}) is None
        assert _render_template("", {"a": 1}) == ""
        assert _render_template("hi {a}", None) == "hi {a}"
        assert _render_template("hi {a}", {}) == "hi {a}"

    def test_known_variables_replaced_unknown_left_intact(self):
        assert _render_template("{greeting}, {name}!", {"greeting": "Hello"}) == "Hello, {name}!"

    def test_malformed_template_returns_original(self):
        assert _render_template("broken { brace", {"a": 1}) == "broken { brace"


class TestExecuteAgent:
    async def _run(self, events=None, error=None, **kwargs):
        patches = _patched_stream(events, error)
        for p in patches:
            p.start()
        try:
            return await execute_agent("helper", kwargs.pop("user_input", "task"), "user-1", MagicMock(), **kwargs)
        finally:
            for p in reversed(patches):
                p.stop()

    async def test_collects_chunks_and_renders_prompt(self):
        events = [
            _sse({"type": "start"}),
            "event: ping\n\n",
            "data: {not json\n\n",
            _sse({"type": "chunk", "content": "Hello "}),
            _sse({"type": "chunk", "content": ""}),
            _sse({"type": "chunk", "content": "world"}),
            _sse({"type": "done"}),
        ]
        result = await self._run(
            events, user_input="Summarise {previous_output}", state={"previous_output": "X"}, tenant_id="t-1"
        )
        assert result == {"status": "success", "response": "Hello world", "result": {"response": "Hello world"}}
        call = _FakeStreamService.calls[0]
        assert call["agent_name"] == "helper"
        assert call["message"] == "Summarise X"
        assert call["tenant_id"] == "t-1"
        assert call["conversation_id"] is None

    async def test_forwards_events_to_callback(self):
        callback = AsyncMock()
        events = [_sse({"type": "chunk", "content": "a"}), _sse({"type": "done"})]
        await self._run(events, event_callback=callback, llm_config_id="cfg-1")
        assert callback.await_count == 2
        event_type, payload = callback.await_args_list[0].args
        assert event_type == "chunk"
        assert payload == {"agent_name": "helper", "type": "chunk", "content": "a"}
        assert _FakeStreamService.calls[0]["llm_config_id"] == "cfg-1"

    async def test_error_event_short_circuits(self):
        events = [
            _sse({"type": "chunk", "content": "partial"}),
            _sse({"type": "error", "error": "LLM unavailable"}),
            _sse({"type": "chunk", "content": "never"}),
        ]
        assert await self._run(events) == {"status": "error", "response": "", "error": "LLM unavailable"}

    async def test_error_event_without_message(self):
        result = await self._run([_sse({"type": "error"})])
        assert result["error"] == "Unknown error"

    async def test_no_output_is_still_success(self):
        result = await self._run([_sse({"type": "done"})])
        assert result == {"status": "success", "response": "", "result": {"response": ""}}

    async def test_stream_exception_is_reported(self):
        result = await self._run(error=RuntimeError("stream broke"))
        assert result["status"] == "error"
        assert result["response"] == ""
        assert result["error"] == "Error executing agent 'helper': stream broke"
