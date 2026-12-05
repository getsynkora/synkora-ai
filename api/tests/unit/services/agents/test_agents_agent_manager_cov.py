"""Additional unit tests for src/services/agents/agent_manager.py."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.agent_manager import AgentManager
from src.services.agents.base_agent import BaseAgent
from src.services.agents.config import AgentConfig, ModelConfig, WorkflowConfig


@pytest.fixture
def registry():
    registry = MagicMock()
    registry.contains.return_value = False
    return registry


@pytest.fixture
def manager(registry):
    return AgentManager(registry=registry)


def _config():
    return AgentConfig(name="A", description="d", llm_config=ModelConfig(provider="openai", model_name="gpt-4"))


def _workflow(**kw):
    defaults = {"name": "wf", "description": "d", "agents": ["a", "b", "c"], "max_retries": 0}
    defaults.update(kw)
    return WorkflowConfig(**defaults)


def _ok(result):
    return {"status": "success", "result": result}


def _fail(error="boom"):
    return {"status": "error", "error": error}


class TestCreateAgent:
    async def test_client_initialisation_failure_prevents_registration(self, manager, registry):
        instance = MagicMock(spec=BaseAgent)
        instance.initialize_client.side_effect = RuntimeError("bad key")
        agent_class = MagicMock(return_value=instance)
        with patch("src.services.agents.agent_manager.get_api_key_manager") as key_manager:
            key_manager.return_value.encrypt_api_key.return_value = "enc"
            with pytest.raises(RuntimeError, match="bad key"):
                await manager.create_agent(_config(), agent_class, api_key="secret")
        registry.register.assert_not_called()

    async def test_agent_without_api_key_is_registered_without_client(self, manager, registry):
        instance = MagicMock(spec=BaseAgent)
        agent_class = MagicMock(return_value=instance)
        agent = await manager.create_agent(_config(), agent_class)
        assert agent is instance
        instance.initialize_client.assert_not_called()
        registry.register.assert_called_once()


class TestExecuteWorkflow:
    async def test_sequential_stops_on_first_error(self, manager):
        manager._execute_with_retry = AsyncMock(side_effect=[_ok({"x": 1}), _fail(), _ok({})])
        result = await manager.execute_workflow(_workflow(), {"in": 1})
        assert result["status"] == "partial_success"
        assert len(result["results"]) == 2
        assert manager._execute_with_retry.await_count == 2
        # second agent received the first agent's output
        assert manager._execute_with_retry.await_args_list[1].args[1] == {"x": 1}

    async def test_unknown_execution_mode_reports_error(self, manager):
        result = await manager.execute_workflow(_workflow(execution_mode="round_robin"), {})
        assert result["status"] == "error"
        assert "Unknown execution mode: round_robin" in result["error"]
        assert result["workflow_name"] == "wf"
        assert result["results"] == []


class TestConditionalWorkflow:
    async def test_linear_progression_without_routing(self, manager):
        manager._execute_with_retry = AsyncMock(side_effect=[_ok(1), _ok(2), _ok(3)])
        results = await manager._execute_conditional_workflow(_workflow(execution_mode="conditional"), {"in": 0})
        assert [r["result"] for r in results] == [1, 2, 3]
        assert [c.args[0] for c in manager._execute_with_retry.await_args_list] == ["a", "b", "c"]
        assert [c.args[1] for c in manager._execute_with_retry.await_args_list] == [{"in": 0}, 1, 2]

    async def test_on_success_routing_skips_agents(self, manager):
        manager._execute_with_retry = AsyncMock(side_effect=[_ok(1), _ok(3)])
        workflow = _workflow(execution_mode="conditional", routing_logic={"a": {"on_success": "c"}})
        results = await manager._execute_conditional_workflow(workflow, {})
        assert len(results) == 2
        assert [c.args[0] for c in manager._execute_with_retry.await_args_list] == ["a", "c"]

    async def test_on_success_unknown_agent_stops(self, manager):
        manager._execute_with_retry = AsyncMock(return_value=_ok(1))
        workflow = _workflow(execution_mode="conditional", routing_logic={"a": {"on_success": "ghost"}})
        results = await manager._execute_conditional_workflow(workflow, {})
        assert len(results) == 1

    async def test_failure_without_handler_stops(self, manager):
        manager._execute_with_retry = AsyncMock(return_value=_fail())
        results = await manager._execute_conditional_workflow(_workflow(execution_mode="conditional"), {})
        assert results == [_fail()]

    async def test_on_failure_routing(self, manager):
        manager._execute_with_retry = AsyncMock(side_effect=[_fail(), _ok("recovered")])
        workflow = _workflow(execution_mode="conditional", routing_logic={"a": {"on_failure": "c"}})
        results = await manager._execute_conditional_workflow(workflow, {"in": 0})
        assert [r["status"] for r in results] == ["error", "success"]
        fallback_call = manager._execute_with_retry.await_args_list[1]
        assert fallback_call.args[0] == "c"
        # the fallback agent receives the original input, not the failed result
        assert fallback_call.args[1] == {"in": 0}

    async def test_on_failure_unknown_agent_stops(self, manager):
        manager._execute_with_retry = AsyncMock(return_value=_fail())
        workflow = _workflow(execution_mode="conditional", routing_logic={"a": {"on_failure": "ghost"}})
        assert len(await manager._execute_conditional_workflow(workflow, {})) == 1

    async def test_execute_workflow_dispatches_conditional_mode(self, manager):
        manager._execute_with_retry = AsyncMock(side_effect=[_ok(1), _ok(2), _ok(3)])
        result = await manager.execute_workflow(_workflow(execution_mode="conditional"), {})
        assert result["status"] == "success"
        assert result["agent_count"] == 3


class TestRegistryOperations:
    def test_get_agent_stats_unknown_agent(self, manager, registry):
        registry.get.return_value = None
        with pytest.raises(KeyError, match="ghost"):
            manager.get_agent_stats("ghost", "t1")
        registry.get.assert_called_once_with("ghost", "t1")

    def test_get_all_stats(self, manager, registry):
        registry.get_all_stats.return_value = {"a": {"runs": 1}}
        assert manager.get_all_stats() == {"a": {"runs": 1}}

    async def test_delete_agent(self, manager, registry):
        await manager.delete_agent("a", "t1")
        registry.unregister.assert_called_once_with("a", "t1")

    async def test_reset_agent_evicts_from_registry(self, manager, registry):
        registry.get.return_value = MagicMock()
        await manager.reset_agent("a", "t1")
        registry.unregister.assert_called_once_with("a", "t1")

    async def test_reset_unknown_agent(self, manager, registry):
        registry.get.return_value = None
        with pytest.raises(KeyError, match="ghost"):
            await manager.reset_agent("ghost")
        registry.unregister.assert_not_called()

    async def test_reset_all_agents(self, manager, registry):
        await manager.reset_all_agents()
        registry.reset_all.assert_called_once_with()
