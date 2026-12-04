"""claude_code agents must not get shell/write/network tools or a tenant cwd unless explicitly enabled."""

import os

import pytest

from src.config.settings import settings
from src.services.agents.config import AgentConfig, ModelConfig
from src.services.agents.implementations import claude_code_agent as mod
from src.services.agents.implementations.claude_code_agent import ClaudeCodeAgent

pytestmark = pytest.mark.unit

ALL_TOOLS = ["Read", "Write", "Edit", "Glob", "Grep", "NotebookEdit", "Bash", "WebFetch", "WebSearch", "Task"]


def _agent() -> ClaudeCodeAgent:
    cfg = AgentConfig(
        name="cc", description="", llm_config=ModelConfig(provider="anthropic", model_name="claude-x", api_key="k")
    )
    agent = ClaudeCodeAgent(cfg)
    agent.initialize_client("k")
    return agent


@pytest.fixture
def captured(monkeypatch):
    import claude_agent_sdk

    seen = {}

    async def fake_query(prompt, options):
        seen["options"] = options
        if False:
            yield None

    monkeypatch.setattr(claude_agent_sdk, "query", fake_query)
    return seen


@pytest.mark.asyncio
async def test_restricted_by_default_execute(captured, monkeypatch):
    monkeypatch.setattr(settings, "claude_code_local_execution_enabled", False, raising=False)
    agent = _agent()
    await agent.execute(
        {"prompt": "hi", "workspace_path": "/", "allowed_tools": ALL_TOOLS, "permission_mode": "bypassPermissions"}
    )
    opts = captured["options"]
    assert opts.allowed_tools == ["Read", "Glob", "Grep"]
    assert {"Bash", "Write", "Edit", "WebFetch", "NotebookEdit", "MultiEdit"} <= set(opts.disallowed_tools)
    assert opts.permission_mode == "default"
    assert str(opts.cwd).startswith(mod._WORKSPACE_ROOT) and os.path.isdir(opts.cwd)
    assert "PreToolUse" in opts.hooks


@pytest.mark.asyncio
async def test_restricted_by_default_stream(captured, monkeypatch):
    monkeypatch.setattr(settings, "claude_code_local_execution_enabled", False, raising=False)
    agent = _agent()
    events = [e async for e in agent.execute_stream("hi", workspace_path="/etc", allowed_tools=ALL_TOOLS)]
    assert events[-1]["type"] == "done"
    opts = captured["options"]
    assert "Bash" not in opts.allowed_tools and "Read" in opts.allowed_tools
    assert opts.permission_mode == "default"
    assert opts.cwd != "/etc" and str(opts.cwd).startswith(mod._WORKSPACE_ROOT)


@pytest.mark.asyncio
async def test_local_execution_opt_in_keeps_legacy_behaviour(captured, monkeypatch):
    monkeypatch.setattr(settings, "claude_code_local_execution_enabled", True, raising=False)
    agent = _agent()
    [e async for e in agent.execute_stream("hi", workspace_path="/srv/ws", allowed_tools=ALL_TOOLS)]
    opts = captured["options"]
    assert opts.allowed_tools == ALL_TOOLS
    assert opts.permission_mode == "acceptEdits"
    assert opts.cwd == "/srv/ws"
    assert not opts.disallowed_tools


def test_hook_policy_blocks_escape_from_workspace(tmp_path):
    ws = str(tmp_path)
    check = mod._check_restricted_tool_use
    assert check("Bash", {"command": "cat /proc/1/environ"}, ws)
    assert check("Read", {"file_path": "/proc/1/environ"}, ws)
    assert check("Read", {"file_path": "../../etc/passwd"}, ws)
    assert check("Grep", {"pattern": "x", "path": "/"}, ws)
    assert check("Glob", {"pattern": "/etc/*"}, ws)
    assert check("Read", {"file_path": os.path.join(ws, "notes.md")}, ws) is None
    assert check("Read", {"file_path": "notes.md"}, ws) is None
    assert check("Grep", {"pattern": "TODO"}, ws) is None
    # MCP tools are allowed only for servers the agent was explicitly configured with.
    assert check("mcp__synkora__search", {"path": "/anything"}, ws, frozenset({"synkora"})) is None
    assert check("mcp__synkora__search", {"path": "/anything"}, ws)


@pytest.mark.asyncio
async def test_hook_returns_deny_decision(tmp_path):
    hooks = mod._build_restriction_hooks(str(tmp_path))
    cb = hooks["PreToolUse"][0].hooks[0]
    denied = await cb({"tool_name": "WebFetch", "tool_input": {"url": "http://169.254.169.254"}}, None, None)
    assert denied["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert await cb({"tool_name": "Read", "tool_input": {"file_path": "a.txt"}}, None, None) == {}
