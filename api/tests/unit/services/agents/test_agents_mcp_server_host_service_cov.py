"""Unit tests for the MCP server host service streaming/collection paths (chat stream is mocked)."""

import json
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.services.agents import mcp_server_host_service as mcp_mod
from src.services.agents.mcp_server_host_service import (
    MCPServerHostService,
    _build_tool_schema,
    _collect_agent_response,
    _server_info,
)


def _sse(payload: dict) -> str:
    return f"data: {json.dumps(payload)}\n\n"


SCRIPT = [
    ": keepalive\n\n",
    "data: {oops\n\n",
    _sse({"type": "status", "content": "thinking"}),
    _sse({"type": "chunk", "content": "Hel"}),
    _sse({"type": "chunk", "content": ""}),
    _sse({"type": "chunk"}),
    _sse({"type": "chunk", "content": "lo"}),
]


@pytest.fixture
def agent():
    return SimpleNamespace(
        id=uuid4(),
        tenant_id=uuid4(),
        agent_name="Helper",
        slug="helper-slug",
        description="Helps out",
        agent_metadata=None,
    )


@pytest.fixture
def stream_calls():
    """Patch the lazily imported agent services; yields the list of stream_agent_response kwargs."""
    calls: list[dict] = []

    async def _stream(**kwargs):
        calls.append(kwargs)
        for item in SCRIPT:
            yield item

    with ExitStack() as stack:
        manager = stack.enter_context(patch("src.services.agents.agent_manager.AgentManager"))
        loader = stack.enter_context(patch("src.services.agents.agent_loader_service.AgentLoaderService"))
        chat = stack.enter_context(patch("src.services.agents.chat_service.ChatService"))
        stream_cls = stack.enter_context(patch("src.services.agents.chat_stream_service.ChatStreamService"))
        stream_cls.return_value = SimpleNamespace(stream_agent_response=_stream)
        yield calls
        loader.assert_called_once_with(manager.return_value)
        stream_cls.assert_called_once_with(agent_loader=loader.return_value, chat_service=chat.return_value)


@pytest.mark.unit
class TestSchemaHelpers:
    def test_defaults_come_from_agent(self, agent):
        assert _server_info(agent) == {"name": "Helper", "version": "1.0.0"}
        schema = _build_tool_schema(agent)
        assert schema["name"] == "chat"
        assert schema["description"] == "Helps out"
        assert schema["inputSchema"]["required"] == ["message"]

    def test_integrations_config_overrides(self, agent):
        agent.agent_metadata = {
            "integrations_config": {"mcp_server_name": "custom-server", "mcp_server_description": "Custom desc"}
        }
        assert _server_info(agent)["name"] == "custom-server"
        assert _build_tool_schema(agent)["description"] == "Custom desc"

    def test_description_falls_back_to_generic_text(self, agent):
        agent.description = None
        assert _build_tool_schema(agent)["description"] == "Send a message to the Helper agent"


@pytest.mark.unit
class TestCollectAgentResponse:
    async def test_joins_chunk_content_only(self, agent, stream_calls):
        db = MagicMock()

        text = await _collect_agent_response(agent, "hi there", "conv-1", db)

        assert text == "Hello"
        assert stream_calls == [
            {
                "agent_name": "helper-slug",
                "message": "hi there",
                "conversation_history": None,
                "conversation_id": "conv-1",
                "attachments": None,
                "llm_config_id": None,
                "db": db,
                "tenant_id": agent.tenant_id,
            }
        ]


@pytest.mark.unit
class TestToolsCall:
    async def test_success_wraps_collected_text(self, agent):
        service = MCPServerHostService()
        payload = {
            "id": 7,
            "method": "tools/call",
            "params": {"name": "chat", "arguments": {"message": "hi", "conversation_id": "c-9"}},
        }
        db = MagicMock()
        with patch.object(mcp_mod, "_collect_agent_response", new=AsyncMock(return_value="answer")) as collect:
            result = await service.handle_request(agent, payload, db)

        collect.assert_awaited_once_with(agent, "hi", "c-9", db)
        assert result == {
            "jsonrpc": "2.0",
            "id": 7,
            "result": {"content": [{"type": "text", "text": "answer"}], "isError": False},
        }

    async def test_agent_failure_maps_to_internal_error(self, agent):
        service = MCPServerHostService()
        payload = {"id": 8, "method": "tools/call", "params": {"name": "chat", "arguments": {"message": "hi"}}}
        with patch.object(mcp_mod, "_collect_agent_response", new=AsyncMock(side_effect=RuntimeError("secret detail"))):
            result = await service.handle_request(agent, payload, MagicMock())

        assert result["id"] == 8
        assert result["error"] == {"code": -32603, "message": "Internal error executing tool"}
        assert "result" not in result


@pytest.mark.unit
class TestStreamToolsCall:
    async def test_streams_chunks_then_done_event(self, agent, stream_calls):
        service = MCPServerHostService()
        db = MagicMock()
        params = {"arguments": {"message": "stream it", "conversation_id": "conv-2"}}

        lines = [line async for line in service.stream_tools_call(agent, params, db)]

        assert all(line.startswith("data: ") and line.endswith("\n\n") for line in lines)
        events = [json.loads(line[6:]) for line in lines]
        assert len(events) == 3
        assert [e["result"]["content"] for e in events[:2]] == [
            [{"type": "text", "text": "Hel"}],
            [{"type": "text", "text": "lo"}],
        ]
        assert all(e["result"]["streaming"] is True for e in events[:2])
        assert events[2]["result"] == {"content": [], "isError": False, "streaming": False}
        assert all(e["jsonrpc"] == "2.0" for e in events)
        assert len({e["id"] for e in events}) == 1

        assert stream_calls[0]["agent_name"] == "helper-slug"
        assert stream_calls[0]["message"] == "stream it"
        assert stream_calls[0]["conversation_id"] == "conv-2"
        assert stream_calls[0]["db"] is db

    async def test_missing_arguments_default_to_empty_message(self, agent, stream_calls):
        service = MCPServerHostService()

        lines = [line async for line in service.stream_tools_call(agent, {}, MagicMock())]

        assert len(lines) == 3
        assert stream_calls[0]["message"] == ""
        assert stream_calls[0]["conversation_id"] is None
