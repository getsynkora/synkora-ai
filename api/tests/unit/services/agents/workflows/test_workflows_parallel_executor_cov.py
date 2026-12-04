"""Unit tests for ParallelExecutor result accounting when sub-agent tasks raise."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from src.services.agents.workflows.parallel_executor import ParallelExecutor


def _sub_agent(name, order):
    sub_agent_id = uuid4()
    return SimpleNamespace(
        id=uuid4(),
        sub_agent_id=sub_agent_id,
        sub_agent=SimpleNamespace(id=sub_agent_id, agent_name=name, slug=name, output_key=None),
        execution_order=order,
        execution_config={},
    )


def _executor(subs):
    agent = SimpleNamespace(
        id=uuid4(), agent_name="fanout", workflow_type="parallel", tenant_id=None, workflow_config={}
    )
    return ParallelExecutor(agent, subs)


@pytest.mark.unit
class TestParallelExecutorFailures:
    async def test_exceptions_from_tasks_are_counted_as_failures(self):
        subs = [_sub_agent("a", 1), _sub_agent("b", 2), _sub_agent("c", 3)]
        executor = _executor(subs)
        executor._execute_sub_agent_with_logging = AsyncMock(side_effect=["ok", RuntimeError("boom"), None])

        result = await executor.execute("go", "user-1", db="db")

        assert executor._execute_sub_agent_with_logging.await_count == 3
        assert result["state"]["parallel_execution"] == {
            "total_agents": 3,
            "success_count": 1,
            "failure_count": 2,
            "wait_for_all": True,
        }
        assert result["status"] == "completed"

    async def test_logging_wrapper_swallows_sub_agent_errors(self):
        subs = [_sub_agent("a", 1), _sub_agent("b", 2)]
        executor = _executor(subs)
        executor.execute_sub_agent = AsyncMock(side_effect=[RuntimeError("boom"), "fine"])

        result = await executor.execute("go", "user-1")

        stats = result["state"]["parallel_execution"]
        assert stats["success_count"] == 1
        assert stats["failure_count"] == 1
