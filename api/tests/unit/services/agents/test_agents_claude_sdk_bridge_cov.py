"""Unit tests for the Synkora <-> Claude Agent SDK MCP bridge."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents import claude_sdk_bridge as bridge

pytestmark = pytest.mark.unit


def _registry(tools: list[dict], execute: AsyncMock | None = None) -> MagicMock:
    registry = MagicMock()
    registry.list_tools.return_value = tools
    registry.execute_tool = execute or AsyncMock(return_value="ok")
    return registry


def _build(tool_names, registry, runtime_context=None, **kwargs):
    """Run the bridge with the SDK server factory stubbed; return (config, sdk_tools, factory)."""
    factory = MagicMock(return_value={"type": "sdk", "name": "stub"})
    with (
        patch("claude_agent_sdk.create_sdk_mcp_server", factory),
        patch("src.services.agents.adk_tools.tool_registry", registry),
    ):
        config = bridge.create_synkora_mcp_config(tool_names, runtime_context=runtime_context, **kwargs)
    return config, factory.call_args.kwargs["tools"], factory


class TestCreateSynkoraMcpConfig:
    def test_builds_sdk_tools_for_known_names_and_skips_unknown(self):
        registry = _registry(
            [
                {"name": "t1", "description": "first", "parameters": {"type": "object", "properties": {"a": {}}}},
                {"name": "t2"},
            ]
        )

        config, sdk_tools, factory = _build(["t1", "missing", "t2"], registry)

        assert config == {"type": "sdk", "name": "stub"}
        assert factory.call_args.kwargs["name"] == bridge.MCP_SERVER_NAME
        assert factory.call_args.kwargs["version"] == "1.0.0"
        assert [t.name for t in sdk_tools] == ["t1", "t2"]
        assert sdk_tools[0].description == "first"
        assert sdk_tools[0].input_schema == {"type": "object", "properties": {"a": {}}}
        # Defaults applied when the definition lacks description / parameters
        assert sdk_tools[1].description == "Synkora tool: t2"
        assert sdk_tools[1].input_schema == {"type": "object", "properties": {}}

    def test_custom_server_name_is_forwarded(self):
        _, sdk_tools, factory = _build([], _registry([]), server_name="custom")

        assert sdk_tools == []
        assert factory.call_args.kwargs["name"] == "custom"

    def test_runtime_context_registry_overrides_global_registry(self):
        global_registry = _registry([{"name": "t1"}])
        ctx_registry = _registry([{"name": "ctx_tool"}])
        ctx = SimpleNamespace(tool_registry=ctx_registry)

        _, sdk_tools, _ = _build(["t1", "ctx_tool"], global_registry, runtime_context=ctx)

        assert [t.name for t in sdk_tools] == ["ctx_tool"]
        global_registry.list_tools.assert_not_called()

    def test_runtime_context_without_registry_uses_global_registry(self):
        global_registry = _registry([{"name": "t1"}])
        ctx = SimpleNamespace(tool_registry=None)

        _, sdk_tools, _ = _build(["t1"], global_registry, runtime_context=ctx)

        assert [t.name for t in sdk_tools] == ["t1"]

    def test_real_sdk_server_config_is_returned(self):
        registry = _registry([{"name": "t1", "description": "d"}])
        with patch("src.services.agents.adk_tools.tool_registry", registry):
            config = bridge.create_synkora_mcp_config(["t1"])

        assert config["type"] == "sdk"
        assert config["name"] == bridge.MCP_SERVER_NAME


class TestBridgeHandler:
    async def test_string_result_without_context(self):
        execute = AsyncMock(return_value="hello")
        _, sdk_tools, _ = _build(["t1"], _registry([{"name": "t1"}], execute))

        result = await sdk_tools[0].handler({"x": 1})

        assert result == {"content": [{"type": "text", "text": "hello"}]}
        execute.assert_awaited_once_with("t1", {"x": 1})

    async def test_dict_result_is_json_encoded_and_context_is_passed(self):
        execute = AsyncMock(return_value={"rows": 2, "when": object})
        ctx = SimpleNamespace(tool_registry=None)
        _, sdk_tools, _ = _build(["t1"], _registry([{"name": "t1"}], execute), runtime_context=ctx)

        result = await sdk_tools[0].handler({"q": "select"})

        payload = json.loads(result["content"][0]["text"])
        assert payload["rows"] == 2
        assert payload["when"] == str(object)  # non-serialisable values fall back to str()
        execute.assert_awaited_once_with("t1", {"q": "select"}, runtime_context=ctx)

    async def test_other_result_types_are_stringified(self):
        execute = AsyncMock(return_value=[1, 2, 3])
        _, sdk_tools, _ = _build(["t1"], _registry([{"name": "t1"}], execute))

        result = await sdk_tools[0].handler({})

        assert result == {"content": [{"type": "text", "text": "[1, 2, 3]"}]}

    async def test_tool_failure_becomes_mcp_error(self):
        execute = AsyncMock(side_effect=RuntimeError("boom"))
        _, sdk_tools, _ = _build(["t1"], _registry([{"name": "t1"}], execute))

        result = await sdk_tools[0].handler({})

        assert result == {"content": [{"type": "text", "text": "Error: boom"}], "is_error": True}

    async def test_each_handler_is_bound_to_its_own_tool_name(self):
        execute = AsyncMock(return_value="ok")
        _, sdk_tools, _ = _build(["a", "b"], _registry([{"name": "a"}, {"name": "b"}], execute))

        await sdk_tools[0].handler({})
        await sdk_tools[1].handler({})

        assert [c.args[0] for c in execute.await_args_list] == ["a", "b"]


class TestNameHelpers:
    def test_get_mcp_tool_names_default_and_custom_server(self):
        assert bridge.get_mcp_tool_names(["a", "b"]) == ["mcp__synkora_tools__a", "mcp__synkora_tools__b"]
        assert bridge.get_mcp_tool_names(["a"], server_name="srv") == ["mcp__srv__a"]
        assert bridge.get_mcp_tool_names([]) == []

    def test_default_claude_code_tools(self):
        tools = bridge.get_default_claude_code_tools()

        assert "internal_read_file" in tools
        assert "internal_run_command" in tools
        assert "internal_query_database" in tools
        assert len(tools) == len(set(tools))
        assert all(name.startswith("internal_") for name in tools)
