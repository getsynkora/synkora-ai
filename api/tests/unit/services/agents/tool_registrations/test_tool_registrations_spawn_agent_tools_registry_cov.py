"""Unit tests for the spawn_agent / check_task / list_background_tasks wrappers."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.tool_registrations.spawn_agent_tools_registry import register_spawn_agent_tools

TOOLS = "src.services.agents.internal_tools.spawn_agent_tool"


@pytest.fixture
def tools():
    spawn = AsyncMock(return_value={"result": "done"})
    check = AsyncMock(return_value={"status": "completed"})
    list_tasks = AsyncMock(return_value={"tasks": []})
    registry = MagicMock()
    with (
        patch(f"{TOOLS}.internal_spawn_agent", spawn),
        patch(f"{TOOLS}.internal_check_task", check),
        patch(f"{TOOLS}.internal_list_background_tasks", list_tasks),
    ):
        register_spawn_agent_tools(registry)
    wrappers = {call.kwargs["name"]: call.kwargs["function"] for call in registry.register_tool.call_args_list}
    return SimpleNamespace(wrappers=wrappers, spawn=spawn, check=check, list_tasks=list_tasks)


def _ctx(agent=None, execute_error=None, **overrides):
    result = MagicMock()
    result.scalar_one_or_none.return_value = agent
    session = MagicMock()
    session.execute = AsyncMock(return_value=result, side_effect=execute_error)
    values = {"db_session": session, "tenant_id": uuid.uuid4(), "agent_id": uuid.uuid4()}
    values.update(overrides)
    return SimpleNamespace(**values)


def test_registers_three_tools(tools):
    assert list(tools.wrappers) == ["spawn_agent", "check_task", "list_background_tasks"]


class TestSpawnAgentWrapper:
    async def test_passes_parent_agent_slug(self, tools):
        ctx = _ctx(agent=SimpleNamespace(slug="orchestrator"))
        result = await tools.wrappers["spawn_agent"](
            config={"_runtime_context": ctx},
            task_description="review the PR",
            agent_name="security-reviewer",
            run_in_background=True,
        )
        assert result == {"result": "done"}
        tools.spawn.assert_awaited_once_with(
            task_description="review the PR",
            agent_name="security-reviewer",
            run_in_background=True,
            db=ctx.db_session,
            tenant_id=str(ctx.tenant_id),
            parent_agent_id=str(ctx.agent_id),
            parent_agent_name="orchestrator",
        )

    async def test_unknown_parent_agent_has_no_name(self, tools):
        ctx = _ctx(agent=None)
        await tools.wrappers["spawn_agent"](config={"_runtime_context": ctx}, task_description="t")
        kwargs = tools.spawn.await_args.kwargs
        assert kwargs["parent_agent_name"] is None
        assert kwargs["agent_name"] is None
        assert kwargs["run_in_background"] is False

    async def test_parent_lookup_failure_still_spawns(self, tools):
        ctx = _ctx(execute_error=RuntimeError("db down"))
        result = await tools.wrappers["spawn_agent"](config={"_runtime_context": ctx}, task_description="t")
        assert result == {"result": "done"}
        assert tools.spawn.await_args.kwargs["parent_agent_name"] is None
        assert tools.spawn.await_args.kwargs["parent_agent_id"] == str(ctx.agent_id)

    async def test_without_runtime_context(self, tools):
        await tools.wrappers["spawn_agent"]()
        tools.spawn.assert_awaited_once_with(
            task_description="",
            agent_name=None,
            run_in_background=False,
            db=None,
            tenant_id=None,
            parent_agent_id=None,
            parent_agent_name=None,
        )


class TestTaskWrappers:
    async def test_check_task_is_scoped_to_the_tenant(self, tools):
        ctx = _ctx()
        result = await tools.wrappers["check_task"](config={"_runtime_context": ctx}, task_id="abc")
        assert result == {"status": "completed"}
        tools.check.assert_awaited_once_with(task_id="abc", tenant_id=str(ctx.tenant_id))

    async def test_check_task_without_context(self, tools):
        await tools.wrappers["check_task"]()
        tools.check.assert_awaited_once_with(task_id="", tenant_id=None)

    async def test_list_background_tasks_forwards_limit(self, tools):
        ctx = _ctx()
        result = await tools.wrappers["list_background_tasks"](config={"_runtime_context": ctx}, limit=5)
        assert result == {"tasks": []}
        tools.list_tasks.assert_awaited_once_with(tenant_id=str(ctx.tenant_id), limit=5)

    async def test_list_background_tasks_defaults(self, tools):
        await tools.wrappers["list_background_tasks"]()
        tools.list_tasks.assert_awaited_once_with(tenant_id=None, limit=20)
