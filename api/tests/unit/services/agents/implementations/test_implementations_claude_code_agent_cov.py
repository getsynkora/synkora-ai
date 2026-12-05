"""Coverage tests for ClaudeCodeAgent: SDK message handling, error paths and helpers."""

import logging
from types import SimpleNamespace

import claude_agent_sdk
import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)
from claude_agent_sdk.types import StreamEvent

from src.config.settings import settings
from src.services.agents.config import AgentConfig, ModelConfig
from src.services.agents.implementations import claude_code_agent as mod
from src.services.agents.implementations.claude_code_agent import ClaudeCodeAgent, create_claude_code_agent


def _agent(model_name: str = "claude-x", api_key: str | None = "k", api_base: str | None = None) -> ClaudeCodeAgent:
    cfg = AgentConfig(
        name="cc",
        description="",
        system_prompt="sys",
        llm_config=ModelConfig(provider="anthropic", model_name=model_name, api_key=api_key or "", api_base=api_base),
    )
    agent = ClaudeCodeAgent(cfg)
    if api_key:
        agent.initialize_client(api_key)
    return agent


@pytest.fixture
def sdk(monkeypatch, tmp_path):
    """Replace claude_agent_sdk.query with a scripted stream and isolate the workspace root."""
    state: dict = {"messages": [], "raise": None}

    async def fake_query(prompt, options):
        state["prompt"] = prompt
        state["options"] = options
        if state["raise"] is not None:
            raise state["raise"]
        for message in state["messages"]:
            yield message

    monkeypatch.setattr(claude_agent_sdk, "query", fake_query)
    monkeypatch.setattr(settings, "claude_code_local_execution_enabled", False, raising=False)
    monkeypatch.setattr(mod, "_WORKSPACE_ROOT", str(tmp_path / "ws-root"))
    return state


def _stream_event(event: dict) -> StreamEvent:
    return StreamEvent(uuid="u", session_id="s", event=event)


def _result(**kwargs) -> ResultMessage:
    base = {"subtype": "success", "duration_ms": 5, "duration_api_ms": 4, "is_error": False, "num_turns": 1}
    base.update(kwargs)
    return ResultMessage(session_id="s", **base)


async def _collect(agent, **kwargs) -> list[dict]:
    return [event async for event in agent.execute_stream(prompt="do it", **kwargs)]


class TestHelpers:
    async def test_hook_fails_closed_when_validation_raises(self, tmp_path):
        hooks = mod._build_restriction_hooks(str(tmp_path))
        hook = hooks["PreToolUse"][0].hooks[0]

        class Exploding:
            def get(self, *_args, **_kwargs):
                raise RuntimeError("boom")

        result = await hook(Exploding(), None, None)

        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert result["hookSpecificOutput"]["permissionDecisionReason"] == "Tool call could not be validated."

    async def test_hook_allows_safe_tool_inside_workspace(self, tmp_path):
        hook = mod._build_restriction_hooks(str(tmp_path))["PreToolUse"][0].hooks[0]

        assert await hook({"tool_name": "Read", "tool_input": {"file_path": "notes.md"}}, None, None) == {}

    def test_initialize_client_without_key_leaves_agent_uninitialized(self, caplog):
        agent = _agent(api_key=None)
        agent.config.llm_config.api_key = None

        with caplog.at_level(logging.WARNING, logger=mod.__name__):
            agent.initialize_client()

        assert agent._sdk_initialized is False
        assert agent._api_key is None
        assert "No API key provided" in caplog.text

    def test_get_api_key_raises_without_key(self):
        agent = _agent(api_key=None)
        agent.config.llm_config.api_key = None

        with pytest.raises(ValueError, match="Anthropic API key is required"):
            agent._get_api_key()

    def test_get_model_strips_provider_prefix(self):
        assert _agent(model_name="anthropic/claude-sonnet-4-6")._get_model() == "claude-sonnet-4-6"

    def test_get_model_defaults_when_unset(self):
        agent = _agent()
        agent.config.llm_config.model_name = ""

        assert agent._get_model() == "claude-sonnet-4-6"

    def test_cli_env_includes_custom_base_url_and_blanks_secrets(self, monkeypatch):
        monkeypatch.setenv("SOME_PLATFORM_SECRET", "s3cr3t")
        agent = _agent(api_base="https://proxy.example/v1")

        env = agent._build_cli_env()

        assert env["ANTHROPIC_BASE_URL"] == "https://proxy.example/v1"
        assert env["ANTHROPIC_API_KEY"] == "k"
        assert env["SOME_PLATFORM_SECRET"] == ""

    def test_create_claude_code_agent_defaults(self):
        agent = create_claude_code_agent("key-1")

        assert isinstance(agent, ClaudeCodeAgent)
        assert agent.config.name == "claude_code_agent"
        assert agent.config.llm_config.model_name == "claude-sonnet-4-6"
        assert agent.config.llm_config.api_key == "key-1"
        assert "expert software engineer" in agent.config.system_prompt

    def test_create_claude_code_agent_custom_prompt(self):
        agent = create_claude_code_agent("key-1", name="mine", system_prompt="custom")

        assert agent.config.name == "mine"
        assert agent.config.system_prompt == "custom"


class TestExecute:
    async def test_requires_prompt(self):
        with pytest.raises(ValueError, match="'prompt' is required"):
            await _agent().execute({})

    async def test_collects_text_tools_usage_and_cost(self, sdk):
        sdk["messages"] = [
            SimpleNamespace(
                content=[
                    SimpleNamespace(text="first"),
                    SimpleNamespace(type="tool_use", name="Read", input={"file_path": "a.py"}),
                    SimpleNamespace(type="other"),
                ]
            ),
            SimpleNamespace(content=[SimpleNamespace(text="second")], usage=None, total_cost_usd=None),
            SimpleNamespace(usage={"input_tokens": 11, "output_tokens": 7}, total_cost_usd=0.25),
        ]

        result = await _agent().execute({"prompt": "review"})

        assert sdk["prompt"] == "review"
        assert result == {
            "response": "first\nsecond",
            "tool_calls": [{"name": "Read", "input": {"file_path": "a.py"}}],
            "usage": {"input_tokens": 11, "output_tokens": 7},
            "cost_usd": 0.25,
            "model": "claude-x",
            "provider": "anthropic",
        }

    async def test_import_error_is_reraised_with_install_hint(self, sdk):
        sdk["raise"] = ImportError("no sdk")

        with pytest.raises(ImportError, match="pip install claude-agent-sdk"):
            await _agent().execute({"prompt": "x"})

    async def test_other_errors_propagate(self, sdk):
        sdk["raise"] = RuntimeError("cli crashed")

        with pytest.raises(RuntimeError, match="cli crashed"):
            await _agent().execute({"prompt": "x"})


class TestExecuteStream:
    async def test_stream_events_deltas_tools_and_result(self, sdk):
        sdk["messages"] = [
            SystemMessage(subtype="init", data={"session_id": "s1", "model": "claude-x"}),
            SystemMessage(subtype="status", data={}),
            _stream_event({"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "hm"}}),
            _stream_event({"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "hm2"}}),
            _stream_event({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hello"}}),
            _stream_event({"type": "content_block_delta", "delta": {"type": "text_delta", "text": ""}}),
            _stream_event({"type": "content_block_delta", "delta": {"type": "text_delta", "text": " world"}}),
            _stream_event({"type": "content_block_start", "content_block": {"type": "tool_use", "name": "Grep"}}),
            _stream_event(
                {"type": "content_block_start", "content_block": {"type": "tool_use", "name": "Grep", "id": "t-early"}}
            ),
            _stream_event({"type": "content_block_delta", "delta": {"type": "input_json_delta", "partial_json": "{"}}),
            _stream_event({"type": "message_delta", "delta": {"stop_reason": "tool_use"}}),
            AssistantMessage(
                content=[
                    TextBlock(text="world"),  # already streamed -> skipped
                    TextBlock(text="Hello world!"),  # overlaps -> only "!" is new
                    ToolUseBlock(id="t1", name="Read", input={"file_path": "a.py"}),
                    ToolResultBlock(tool_use_id="t1", content="inline result"),
                    ThinkingBlock(thinking="pondering", signature="sig"),
                    ThinkingBlock(thinking="more", signature="sig"),
                    object(),
                ],
                model="claude-x",
                error="rate_limit",
            ),
            UserMessage(
                content=[
                    ToolResultBlock(tool_use_id="t-early", content="x" * 600, is_error=True),
                    ToolResultBlock(tool_use_id="unknown-id", content=None),
                    TextBlock(text="ignored"),
                ]
            ),
            UserMessage(content=""),
            _result(result="world!", usage={"input_tokens": 30, "output_tokens": 12}, total_cost_usd=0.5),
            _result(result="Hello world! Done."),
            _result(result="Different summary"),
            _result(result="Hidden error text", is_error=True),
            object(),
        ]

        events = await _collect(_agent(), mcp_servers={"synkora": {"type": "http", "url": "https://x"}})

        assert events[0]["type"] == "start"
        assert events[0]["agent_name"] == "cc"
        types = [e["type"] for e in events]
        assert types.count("thinking_start") == 2  # once for the deltas, once for the ThinkingBlocks
        assert types.count("thinking_end") == 1
        assert types.count("first_token") == 1
        assert types.index("thinking_start") < types.index("thinking_end") < types.index("first_token")

        texts = [e["content"] for e in events if e["type"] == "text"]
        assert texts == ["Hello", " world", "!", " Done.", "Different summary"]

        assert [e for e in events if e["type"] == "function_call"] == [
            {"type": "function_call", "name": "Read", "arguments": {"file_path": "a.py"}}
        ]
        results = [e for e in events if e["type"] == "function_result"]
        assert results[0] == {"type": "function_result", "name": "Read", "result": "inline result"}
        assert results[1] == {"type": "function_result", "name": "Grep", "result": "x" * 500, "is_error": True}
        assert results[2]["name"] == "unknown-id"
        assert results[2]["result"] == ""

        done = events[-1]
        assert done["type"] == "done"
        assert done["metadata"]["input_tokens"] == 30
        assert done["metadata"]["output_tokens"] == 12
        assert done["metadata"]["total_tokens"] == 42
        assert done["metadata"]["cost_usd"] == 0.5
        assert done["metadata"]["tool_calls_count"] == 1
        assert done["metadata"]["model"] == "claude-x"
        assert done["metadata"]["time_to_first_token"] is not None

        options = sdk["options"]
        assert options.system_prompt == "sys"
        assert options.include_partial_messages is True
        assert "synkora" in options.mcp_servers

    async def test_assistant_message_without_deltas_yields_first_token_and_full_text(self, sdk):
        sdk["messages"] = [
            AssistantMessage(content=[TextBlock(text="Complete answer")], model="claude-x"),
            AssistantMessage(content=[TextBlock(text="Unrelated second block")], model="claude-x"),
            _result(result="Unrelated second block"),
        ]

        events = await _collect(_agent(), system_prompt="override", model="claude-other", allowed_tools=["Read"])

        assert [e["type"] for e in events] == ["start", "first_token", "text", "text", "done"]
        assert events[2]["content"] == "Complete answer"
        assert events[3]["content"] == "Unrelated second block"
        assert events[-1]["metadata"]["model"] == "claude-other"
        assert events[-1]["metadata"]["input_tokens"] == 0
        assert events[-1]["metadata"]["cost_usd"] == 0.0
        assert sdk["options"].system_prompt == "override"
        assert sdk["options"].allowed_tools == ["Read"]

    async def test_no_content_reports_no_first_token(self, sdk):
        sdk["messages"] = []

        events = await _collect(_agent())

        assert [e["type"] for e in events] == ["start", "done"]
        assert events[-1]["metadata"]["time_to_first_token"] is None

    async def test_stderr_callback_logs_non_empty_cli_output(self, sdk, caplog):
        await _collect(_agent())
        callback = sdk["options"].stderr

        with caplog.at_level(logging.INFO, logger=mod.__name__):
            callback("   \n")
            callback("  cli says hi \n")

        cli_lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("[Claude CLI]")]
        assert cli_lines == ["[Claude CLI] cli says hi"]

    async def test_import_error_becomes_error_event(self, sdk):
        sdk["raise"] = ImportError("missing")

        events = await _collect(_agent())

        assert events[0]["type"] == "start"
        assert events[-1]["type"] == "error"
        assert "claude-agent-sdk is not installed" in events[-1]["error"]

    async def test_runtime_error_becomes_error_event(self, sdk):
        sdk["raise"] = RuntimeError("cli exploded")

        events = await _collect(_agent())

        assert events[-1] == {"type": "error", "error": "cli exploded"}

    async def test_missing_api_key_yields_error_before_start(self, sdk):
        agent = _agent(api_key=None)
        agent.config.llm_config.api_key = None

        events = await _collect(agent)

        assert events == [{"type": "error", "error": "Anthropic API key is required for Claude Code Agent"}]


class TestResumeSession:
    async def test_resume_forwards_stream_events(self, sdk):
        sdk["messages"] = [AssistantMessage(content=[TextBlock(text="resumed")], model="claude-x")]

        events = [e async for e in _agent().resume_session("session-1", "continue", max_turns=3)]

        assert sdk["prompt"] == "continue"
        assert sdk["options"].max_turns == 3
        assert [e["type"] for e in events] == ["start", "first_token", "text", "done"]

    async def test_resume_reports_stream_failure(self, monkeypatch):
        agent = _agent()

        async def broken_stream(**_kwargs):
            raise RuntimeError("session gone")
            yield  # unreachable; makes this an async generator

        monkeypatch.setattr(agent, "execute_stream", broken_stream)

        events = [e async for e in agent.resume_session("session-1", "continue")]

        assert events == [{"type": "error", "error": "session gone"}]
