"""Unit tests for CustomExecutor stage edge cases (empty stages, stop-on-error in loop/parallel)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from src.services.agents.workflows.custom_executor import CustomExecutor


def _sub_agent(name, order, role=None):
    sub_agent_id = uuid4()
    return SimpleNamespace(
        id=uuid4(),
        sub_agent_id=sub_agent_id,
        sub_agent=SimpleNamespace(id=sub_agent_id, agent_name=name, slug=name, output_key=None),
        execution_order=order,
        execution_config={"role": role} if role else {},
    )


def _executor(nodes, subs, **config):
    agent = SimpleNamespace(
        id=uuid4(),
        agent_name="custom",
        workflow_type="custom",
        tenant_id=None,
        workflow_config={"nodes": nodes, **config},
    )
    return CustomExecutor(agent, subs)


@pytest.mark.unit
class TestCustomExecutorEdges:
    async def test_stage_without_matching_agents_is_skipped(self):
        subs = [_sub_agent("writer", 1)]
        executor = _executor(
            [{"type": "sequential", "agents": ["nobody"]}, {"type": "agent", "agents": ["writer"]}],
            subs,
        )
        executor.execute_sub_agent = AsyncMock(return_value="written")

        result = await executor.execute("go", "user-1")

        executor.execute_sub_agent.assert_awaited_once()
        assert executor.execute_sub_agent.await_args.args[0] is subs[0]
        assert result["status"] == "completed"
        assert result["state"]["final_response"] == "written"

    async def test_loop_stage_stops_on_failed_agent(self):
        subs = [_sub_agent("writer", 1), _sub_agent("critic", 2)]
        executor = _executor([{"type": "loop", "iterations": 3}], subs)
        executor.execute_sub_agent = AsyncMock(side_effect=["draft", "feedback", None])

        result = await executor.execute("go", "user-1")

        assert executor.execute_sub_agent.await_count == 3
        assert result["state"]["stopped_at"] == "writer"
        assert result["state"]["iteration"] == 2
        assert result["state"]["previous_output"] == "feedback"
        assert "final_response" not in result["state"]

    async def test_loop_stage_continues_when_stop_on_error_disabled(self):
        subs = [_sub_agent("writer", 1)]
        executor = _executor([{"type": "loop", "iterations": 2}], subs, stop_on_error=False)
        executor.execute_sub_agent = AsyncMock(side_effect=[None, "second try"])

        result = await executor.execute("go", "user-1")

        assert executor.execute_sub_agent.await_count == 2
        assert "stopped_at" not in result["state"]
        assert result["state"]["final_response"] == "second try"

    async def test_parallel_stage_stops_when_an_agent_returns_none(self):
        subs = [_sub_agent("a", 1), _sub_agent("b", 2), _sub_agent("c", 3)]
        executor = _executor([{"type": "parallel"}, {"type": "agent", "agents": ["a"]}], subs)
        executor.execute_sub_agent = AsyncMock(side_effect=["ok", None, "late"])

        result = await executor.execute("go", "user-1")

        # all three ran concurrently, but the follow-up stage never started
        assert executor.execute_sub_agent.await_count == 3
        assert result["state"]["stopped_at"] == "b"
        assert "final_response" not in result["state"]

    async def test_parallel_stage_stops_on_exception(self):
        subs = [_sub_agent("a", 1), _sub_agent("b", 2)]
        executor = _executor([{"type": "parallel"}], subs)
        executor.execute_sub_agent = AsyncMock(side_effect=[RuntimeError("kaboom"), "ok"])

        result = await executor.execute("go", "user-1")

        assert result["status"] == "failed"
        assert result["state"]["error"] == "kaboom"
        assert result["state"]["stopped_at"] == "a"
