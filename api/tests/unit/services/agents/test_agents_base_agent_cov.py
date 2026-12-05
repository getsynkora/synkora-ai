"""Additional unit tests for src/services/agents/base_agent.py (tracing and history edge cases)."""

from unittest.mock import MagicMock, patch

import pytest

from src.services.agents.base_agent import BaseAgent
from src.services.agents.config import AgentConfig, AgentStatus, ModelConfig


class _Agent(BaseAgent):
    fail_with: Exception | None = None

    async def execute(self, input_data):
        if self.fail_with:
            raise self.fail_with
        return {"output": "processed"}


@pytest.fixture
def agent():
    config = AgentConfig(
        name="TestAgent", description="d", llm_config=ModelConfig(provider="openai", model_name="gpt-4", api_key="k")
    )
    instance = _Agent(config)
    instance.langfuse_service = MagicMock()
    instance.langfuse_service.should_trace.return_value = True
    instance.langfuse_service.create_trace.return_value = "trace-1"
    return instance


def test_initialize_client_stores_explicit_api_key(agent):
    with patch("src.services.agents.base_agent.get_llm_client_pool") as get_pool:
        get_pool.return_value.get_client.return_value = MagicMock()
        agent.initialize_client("new-key")
    assert agent.config.llm_config.api_key == "new-key"
    assert agent.llm_client is get_pool.return_value.get_client.return_value


async def test_trace_creation_failure_does_not_break_run(agent):
    agent.langfuse_service.create_trace.side_effect = RuntimeError("langfuse down")
    result = await agent.run({"q": 1})
    assert result["status"] == "success"
    assert result["result"] == {"output": "processed"}
    agent.langfuse_service.update_trace.assert_not_called()


async def test_trace_update_failure_on_success_is_swallowed(agent):
    agent.langfuse_service.update_trace.side_effect = RuntimeError("langfuse down")
    result = await agent.run({"q": 1}, user_id="u", session_id="s")
    assert result["status"] == "success"
    assert agent.status == AgentStatus.COMPLETED
    assert agent.langfuse_service.create_trace.call_args.kwargs["user_id"] == "u"
    assert agent.langfuse_service.create_trace.call_args.kwargs["session_id"] == "s"
    agent.langfuse_service.flush.assert_not_called()


async def test_failed_run_records_error_on_trace(agent):
    agent.fail_with = ValueError("bad input")
    result = await agent.run({"q": 1})
    assert result["status"] == "error"
    assert "bad input" in result["error"]
    assert agent.error_count == 1
    update = agent.langfuse_service.update_trace.call_args.kwargs
    assert update["trace_id"] == "trace-1"
    assert update["output"] == {"error": "bad input"}
    assert update["metadata"]["status"] == "error"
    agent.langfuse_service.flush.assert_called_once()


async def test_failed_run_survives_trace_update_failure(agent):
    agent.fail_with = ValueError("bad input")
    agent.langfuse_service.update_trace.side_effect = RuntimeError("langfuse down")
    result = await agent.run({"q": 1})
    assert result["status"] == "error"
    agent.langfuse_service.flush.assert_not_called()


def test_history_is_capped_at_100_entries(agent):
    for i in range(105):
        agent._add_to_history({"i": i}, {"ok": True}, "success", 0.1)
    history = agent.get_history()
    assert len(history) == 100
    assert history[0]["input"] == {"i": 5}
    assert history[-1]["input"] == {"i": 104}


def test_get_history_with_limit(agent):
    for i in range(5):
        agent._add_to_history({"i": i}, None, "success", 0.1)
    assert [h["input"]["i"] for h in agent.get_history(limit=2)] == [3, 4]
