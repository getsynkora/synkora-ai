"""Extra unit tests for jev_router edge branches (no network — TypeSafe client is mocked)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from src.services.agents.routing.jev_router import _MAX_TOOL_QUESTIONS, parse_jev_answers, run_jev_routing


def _cfg(id_, *, is_default=False, enabled=True):
    return SimpleNamespace(id=id_, is_default=is_default, enabled=enabled, model_name=f"model-{id_}")


@pytest.mark.unit
class TestParseJevAnswersEdges:
    def test_first_config_used_when_no_enabled_default(self):
        configs = [_cfg("first", enabled=False), _cfg("second")]
        result = parse_jev_answers({}, {"model_routing": True, "tool_filtering": False}, [], {}, configs)
        assert result.config_id == "first"
        assert result.fallback_config_ids == ["second"]
        assert result.allowed_tool_names is None
        assert result.complexity == "moderate"
        assert result.model_tier == "standard"

    def test_tools_beyond_question_cap_are_always_allowed(self):
        tools = [{"name": f"t{i}", "description": "d"} for i in range(_MAX_TOOL_QUESTIONS + 2)]
        answers = {f"tool_t{i}": "no" for i in range(_MAX_TOOL_QUESTIONS)}
        result = parse_jev_answers(answers, {"model_routing": False, "tool_filtering": True}, tools, {}, [_cfg("a")])
        assert result.allowed_tool_names == {f"t{_MAX_TOOL_QUESTIONS}", f"t{_MAX_TOOL_QUESTIONS + 1}"}


@pytest.mark.unit
class TestRunJevRoutingEdges:
    async def test_tool_registry_failure_degrades_to_no_tools(self):
        client = SimpleNamespace(evaluate=AsyncMock(return_value={"answers": {"complexity": "simple"}}))
        agent = SimpleNamespace(description="Helps with things", agent_name="helper")
        with patch("src.services.agents.adk_tools.get_tool_registry", side_effect=RuntimeError("registry down")):
            result = await run_jev_routing(agent, "hi", None, [_cfg("a", is_default=True)], client, {})

        assert result.config_id == "a"
        assert result.allowed_tool_names == set()
        assert result.complexity == "simple"
        questions = client.evaluate.await_args.kwargs["questions"]
        assert not any(key.startswith("tool_") for key in questions)
        assert client.evaluate.await_args.kwargs["model"] == "jev-latest"

    async def test_recent_history_is_summarised_into_state(self):
        client = SimpleNamespace(evaluate=AsyncMock(return_value={"answers": {}}))
        agent = SimpleNamespace(description="", agent_name="helper")
        history = [{"role": "user", "content": f"msg-{i}"} for i in range(7)]
        history.append({"content": "x" * 300})
        registry = SimpleNamespace(list_tools=lambda: [])
        with patch("src.services.agents.adk_tools.get_tool_registry", return_value=registry):
            await run_jev_routing(agent, "what now", history, [_cfg("a")], client, {"model": "jev-custom"})

        kwargs = client.evaluate.await_args.kwargs
        state = kwargs["state"]
        assert kwargs["model"] == "jev-custom"
        assert "Agent purpose: General purpose agent" in state
        assert "Query: what now" in state
        assert "Conversation turns: 8" in state
        # only the last five turns are summarised, each truncated to 100 chars
        assert "msg-2" not in state
        assert "user: msg-3 | user: msg-4" in state
        assert f"?: {'x' * 100}" in state
        assert "x" * 101 not in state
