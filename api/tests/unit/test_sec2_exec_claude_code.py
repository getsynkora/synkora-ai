"""claude_code agents without local execution: allow-listed tools, no settings, no inherited secrets."""

import os

import pytest

from src.config.settings import settings
from src.services.agents.config import AgentConfig, ModelConfig
from src.services.agents.implementations import claude_code_agent as mod
from src.services.agents.implementations.claude_code_agent import ClaudeCodeAgent

pytestmark = pytest.mark.unit

check = mod._check_restricted_tool_use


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
    monkeypatch.setattr(settings, "claude_code_local_execution_enabled", False, raising=False)
    return seen


@pytest.mark.parametrize(
    "tool,tool_input",
    [
        ("Skill", {"skill": "x"}),
        ("PowerShell", {"command": "whoami"}),
        ("Workflow", {}),
        ("CronCreate", {"schedule": "* * * * *"}),
        ("EnterWorktree", {}),
        ("SlashCommand", {"command": "/x"}),
        ("AskUserQuestion", {}),
        ("Bash", {"command": "id"}),
        ("SomeFutureTool", {}),
        ("ReadMcpResourceTool", {"uri": "file:///etc/passwd"}),
        ("ReadMcpResourceTool", {"server": "synkora", "uri": "file:///etc/passwd"}),
        ("ListMcpResourcesTool", {}),
        ("mcp__other__tool", {}),
    ],
)
def test_everything_outside_the_allow_list_is_denied(tmp_path, tool, tool_input):
    assert check(tool, tool_input, str(tmp_path))


def test_path_arguments_must_be_workspace_strings(tmp_path):
    ws = str(tmp_path)
    outside = tmp_path.parent / "outside-secret.txt"
    outside.write_text("x")
    (tmp_path / "escape").symlink_to(outside)
    (tmp_path / "notes.md").write_text("x")

    assert check("Read", {"file_path": ["/etc/passwd"]}, ws)
    assert check("Read", {"file_path": {"path": "/etc/passwd"}}, ws)
    assert check("Read", {"file_path": "~/.ssh/id_rsa"}, ws)
    assert check("Read", {"file_path": "~root/.bashrc"}, ws)
    assert check("Read", {"file_path": "escape"}, ws)
    assert check("Read", {"file_path": str(tmp_path / "escape")}, ws)
    assert check("Grep", {"pattern": "x", "path": ["/"]}, ws)
    assert check("Grep", {"pattern": "x", "glob": "../../*"}, ws)
    assert check("Glob", {"pattern": "~/*"}, ws)
    assert check("Glob", {"pattern": ["/etc/*"]}, ws)
    assert check("Read", "not-a-dict", ws)

    assert check("Read", {"file_path": "notes.md"}, ws) is None
    assert check("Read", {"file_path": str(tmp_path / "notes.md")}, ws) is None
    assert check("Grep", {"pattern": "~TODO|/etc/..", "glob": "**/*.py"}, ws) is None
    assert check("Glob", {"pattern": "**/*.md"}, ws) is None
    assert check("TodoWrite", {"todos": []}, ws) is None


def test_mcp_tools_only_for_configured_servers(tmp_path):
    ws = str(tmp_path)
    servers = frozenset({"synkora_tools"})
    assert check("mcp__synkora_tools__internal_search", {}, ws, servers) is None
    assert check("mcp__evil__run", {}, ws, servers)
    assert check("mcp__synkora_tools_evil__run", {}, ws, servers)
    assert check("ReadMcpResourceTool", {"server": "synkora_tools", "uri": "synkora://doc/1"}, ws, servers) is None
    assert check("ReadMcpResourceTool", {"server": "synkora_tools", "uri": "FILE:///etc/passwd"}, ws, servers)
    assert check("ReadMcpResourceTool", {"server": "synkora_tools", "uri": "/etc/passwd"}, ws, servers)
    assert check("ReadMcpResourceTool", {"server": "evil", "uri": "x://y"}, ws, servers)
    assert check("ListMcpResourcesTool", {}, ws, servers) is None


@pytest.mark.asyncio
async def test_hook_denies_unknown_tools_and_fails_closed(tmp_path):
    cb = mod._build_restriction_hooks(str(tmp_path), frozenset({"synkora"}))["PreToolUse"][0].hooks[0]
    denied = await cb({"tool_name": "Skill", "tool_input": {}}, None, None)
    assert denied["hookSpecificOutput"]["permissionDecision"] == "deny"
    weird = await cb({"tool_name": "Read", "tool_input": "not-a-dict"}, None, None)
    assert weird["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert await cb({"tool_name": "mcp__synkora__x", "tool_input": {}}, None, None) == {}


@pytest.mark.asyncio
async def test_restricted_options_limit_tool_set_and_settings(captured):
    agent = _agent()
    requested = ["Read", "Glob", "Grep", "TodoWrite", "AskUserQuestion", "Skill", "Bash", "mcp__evil", "mcp__mine__t"]
    [e async for e in agent.execute_stream("hi", allowed_tools=requested, mcp_servers={"mine": {"type": "sdk"}})]
    opts = captured["options"]
    assert opts.tools == ["Read", "Glob", "Grep", "TodoWrite"]
    assert opts.allowed_tools == ["Read", "Glob", "Grep", "TodoWrite", "mcp__mine__t"]
    assert opts.setting_sources == []
    assert opts.strict_mcp_config is True
    assert "PreToolUse" in opts.hooks

    await agent.execute({"prompt": "hi", "allowed_tools": requested})
    opts = captured["options"]
    assert opts.tools == ["Read", "Glob", "Grep", "TodoWrite"]
    assert opts.allowed_tools == ["Read", "Glob", "Grep", "TodoWrite"]
    assert opts.setting_sources == []


@pytest.mark.asyncio
async def test_cli_env_blanks_every_inherited_secret(captured, monkeypatch):
    secrets = {
        "DB_PASSWORD": "pw",
        "AWS_SECRET_ACCESS_KEY": "aws",
        "ENCRYPTION_KEY": "enc",
        "OPENAI_API_KEY": "sk-other",
        "ANTHROPIC_AUTH_TOKEN": "platform-token",
        "SANDBOX_API_KEY": "sandbox",
    }
    for key, value in secrets.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("LC_ALL", "C.UTF-8")
    monkeypatch.setenv("NODE_OPTIONS", "--max-old-space-size=512")

    agent = _agent()
    [e async for e in agent.execute_stream("hi")]
    env = captured["options"].env

    # The SDK spawns the CLI with {**os.environ, **options.env}: options.env must override every secret.
    effective = {**os.environ, **env}
    for key in secrets:
        assert effective[key] == "", key
    assert effective["ANTHROPIC_API_KEY"] == "k"
    assert effective["PATH"] == os.environ["PATH"]
    assert effective["LC_ALL"] == "C.UTF-8" and effective["NODE_OPTIONS"] == "--max-old-space-size=512"
    leaked = {k for k, v in effective.items() if v and k not in mod._CLI_ENV_ALLOWLIST | {"ANTHROPIC_API_KEY"}} - {
        k for k in effective if k.startswith(mod._CLI_ENV_ALLOWED_PREFIXES)
    }
    assert not leaked


@pytest.mark.asyncio
async def test_local_execution_opt_in_is_unrestricted(captured, monkeypatch):
    monkeypatch.setattr(settings, "claude_code_local_execution_enabled", True, raising=False)
    agent = _agent()
    [e async for e in agent.execute_stream("hi", workspace_path="/srv/ws", allowed_tools=["Bash", "Read"])]
    opts = captured["options"]
    assert opts.allowed_tools == ["Bash", "Read"]
    assert opts.tools is None and opts.setting_sources is None and not opts.hooks
