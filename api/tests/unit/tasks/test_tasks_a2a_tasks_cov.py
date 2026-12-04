"""Coverage tests for src/tasks/a2a_tasks.py."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.tasks.a2a_tasks import execute_a2a_task

SERVICE = "src.services.agents.a2a_service.A2AService"


@pytest.fixture(autouse=True)
def _clear_event_loop():
    """The task installs (then closes) its own loop as the current one."""
    yield
    asyncio.set_event_loop(None)


def test_executes_task_via_service():
    service = MagicMock()
    service.execute_task = AsyncMock()
    with patch(SERVICE, return_value=service):
        out = execute_a2a_task.run("task-123")
    assert out == {"task_db_id": "task-123", "status": "executed"}
    service.execute_task.assert_awaited_once_with("task-123")


def test_service_failure_propagates_and_loop_is_closed():
    service = MagicMock()
    service.execute_task = AsyncMock(side_effect=RuntimeError("agent crashed"))
    created = []
    real_new_loop = asyncio.new_event_loop

    def new_loop():
        loop = real_new_loop()
        created.append(loop)
        return loop

    with (
        patch(SERVICE, return_value=service),
        patch("asyncio.new_event_loop", side_effect=new_loop),
        pytest.raises(RuntimeError, match="agent crashed"),
    ):
        execute_a2a_task.run("task-123")
    assert len(created) == 1
    assert created[0].is_closed()
