"""Unit tests for BaseWorkflowExecutor persistence hooks, event callbacks and error branches."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.services.agents.workflows.base_executor import BaseWorkflowExecutor

EXECUTE_AGENT = "src.services.agents.agent_tool.execute_agent"


class _Executor(BaseWorkflowExecutor):
    async def execute(self, initial_input: str, user_id: str, **kwargs):
        self.initialize_state(initial_input)
        return self.get_final_result()


def _sub_agent(config=None, *, name="worker", slug="worker-slug", output_key=None):
    sub_agent_id = uuid4()
    return SimpleNamespace(
        id=uuid4(),
        sub_agent_id=sub_agent_id,
        sub_agent=SimpleNamespace(id=sub_agent_id, agent_name=name, slug=slug, output_key=output_key),
        execution_order=1,
        execution_config=config if config is not None else {},
    )


@pytest.fixture
def agent():
    return SimpleNamespace(id=uuid4(), agent_name="parent", workflow_type="sequential", tenant_id=uuid4())


@pytest.fixture
def persistence():
    return AsyncMock()


def _make(agent, sub, persistence=None):
    executor = _Executor(agent, [sub])
    executor.initialize_state("hello")
    if persistence is not None:
        executor.persistence = persistence
        executor.execution_id = uuid4()
    return executor


@pytest.mark.unit
class TestPersistenceHelpers:
    async def test_helpers_forward_to_persistence(self, agent, persistence):
        executor = _make(agent, _sub_agent(), persistence)
        executor._current_step_index = 4
        executor.log_execution("x", "started")

        await executor._persist_started()
        await executor._persist_state()
        await executor._persist_completed({"status": "completed"})
        await executor._persist_failed("boom")

        persistence.mark_started.assert_awaited_once_with(executor.execution_id)
        persistence.update_state.assert_awaited_once_with(
            executor.execution_id, executor.state, 4, executor.execution_log
        )
        persistence.mark_completed.assert_awaited_once_with(executor.execution_id, {"status": "completed"})
        persistence.mark_failed.assert_awaited_once_with(executor.execution_id, "boom")

    async def test_helpers_are_noops_without_execution_id(self, agent, persistence):
        executor = _make(agent, _sub_agent())
        executor.persistence = persistence  # execution_id left unset

        await executor._persist_started()
        await executor._persist_state()
        await executor._persist_completed({})
        await executor._persist_failed("boom")

        assert persistence.method_calls == []


@pytest.mark.unit
class TestEvaluateCondition:
    def test_evaluator_error_is_treated_as_not_met(self, agent):
        executor = _make(agent, _sub_agent())
        with patch("src.services.security.safe_eval.safe_eval_condition", side_effect=ValueError("bad expr")):
            assert executor.evaluate_condition("state.x ==") is False


@pytest.mark.unit
class TestExecuteSubAgentWithPersistence:
    async def test_skipped_step_is_persisted(self, agent, persistence):
        sub = _sub_agent({"condition": "state.ready == True"})
        executor = _make(agent, sub, persistence)
        executor.state["ready"] = False

        with patch(EXECUTE_AGENT, new=AsyncMock()) as run:
            result = await executor.execute_sub_agent(sub, "user-1", step_index=3, db=MagicMock())

        assert result is None
        run.assert_not_awaited()
        persistence.save_step_skipped.assert_awaited_once_with(
            executor.execution_id, sub, 3, "Condition not met: state.ready == True"
        )
        assert executor.execution_log[-1]["status"] == "skipped"

    async def test_missing_db_persists_failure_and_emits_error(self, agent, persistence):
        sub = _sub_agent()
        executor = _make(agent, sub, persistence)
        callback = AsyncMock()

        result = await executor.execute_sub_agent(sub, "user-1", event_callback=callback)

        assert result is None
        message = "Database session (db) is required but not provided in kwargs"
        assert executor.state["error"] == message
        persistence.save_step_start.assert_awaited_once_with(executor.execution_id, sub, 0, "hello")
        persistence.save_step_failed.assert_awaited_once_with(executor.execution_id, 0, message)
        assert [call.args[0] for call in callback.await_args_list] == ["start", "error"]
        assert callback.await_args_list[1].args[1] == {
            "agent_name": "worker",
            "sub_agent_id": str(sub.sub_agent_id),
            "error": message,
        }

    async def test_success_persists_completion_and_state(self, agent, persistence):
        sub = _sub_agent({"output_key": "draft"})
        executor = _make(agent, sub, persistence)
        executor._current_step_index = 2
        callback = AsyncMock()
        db = MagicMock()

        with patch(EXECUTE_AGENT, new=AsyncMock(return_value={"response": "the draft"})) as run:
            result = await executor.execute_sub_agent(sub, "user-1", db=db, event_callback=callback, extra="x")

        assert result == "the draft"
        assert executor.state["draft"] == "the draft"
        kwargs = run.await_args.kwargs
        assert kwargs["agent_name"] == "worker-slug"
        assert kwargs["user_input"] == "hello"
        assert kwargs["user_id"] == "user-1"
        assert kwargs["db"] is db
        assert kwargs["tenant_id"] == str(agent.tenant_id)
        assert kwargs["extra"] == "x"
        persistence.save_step_start.assert_awaited_once_with(executor.execution_id, sub, 2, "hello")
        persistence.save_step_complete.assert_awaited_once_with(executor.execution_id, 2, "the draft", "draft")
        persistence.update_state.assert_awaited_once_with(
            executor.execution_id, executor.state, 2, executor.execution_log
        )
        assert [call.args[0] for call in callback.await_args_list] == ["start", "done"]
        assert callback.await_args_list[1].args[1]["output_preview"] == "the draft"

    async def test_empty_output_persisted_as_empty_string_with_default_key(self, agent, persistence):
        sub = _sub_agent(slug=None)
        agent.tenant_id = None
        executor = _make(agent, sub, persistence)

        with patch(EXECUTE_AGENT, new=AsyncMock(return_value={})) as run:
            result = await executor.execute_sub_agent(sub, "user-1", db=MagicMock())

        assert result == ""
        assert run.await_args.kwargs["agent_name"] == "worker"
        assert run.await_args.kwargs["tenant_id"] is None
        default_key = f"agent_{sub.sub_agent_id}_output"
        assert executor.state[default_key] == ""
        persistence.save_step_complete.assert_awaited_once_with(executor.execution_id, 0, "", default_key)

    async def test_failure_persists_error_and_emits_event(self, agent, persistence):
        sub = _sub_agent({"retry_on_error": True})
        executor = _make(agent, sub, persistence)
        callback = AsyncMock()

        with patch(EXECUTE_AGENT, new=AsyncMock(side_effect=RuntimeError("llm down"))):
            result = await executor.execute_sub_agent(sub, "user-1", db=MagicMock(), event_callback=callback)

        assert result is None
        assert executor.state["error"] == "llm down"
        assert executor.state[f"error_{sub.sub_agent_id}"] == "llm down"
        assert executor.execution_log[-1]["status"] == "failed"
        persistence.save_step_failed.assert_awaited_once_with(executor.execution_id, 0, "llm down")
        persistence.save_step_complete.assert_not_awaited()
        assert [call.args[0] for call in callback.await_args_list] == ["start", "error"]
        assert callback.await_args_list[1].args[1]["error"] == "llm down"
        assert executor.get_final_result()["status"] == "failed"
