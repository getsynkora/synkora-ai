"""Unit tests for WorkflowPersistenceService (DB session mocked)."""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.models.workflow_execution import (
    WorkflowExecution,
    WorkflowExecutionStatus,
    WorkflowStepExecution,
    WorkflowStepStatus,
)
from src.services.agents.workflow_persistence_service import WorkflowPersistenceService

TENANT_ID = uuid.uuid4()


def _result(scalar=None, items=None, rowcount=0):
    res = MagicMock()
    res.scalar_one_or_none.return_value = scalar
    res.unique.return_value.scalar_one_or_none.return_value = scalar
    res.scalars.return_value.all.return_value = items or []
    res.rowcount = rowcount
    return res


def _service(*results):
    db = AsyncMock()
    db.add = MagicMock()
    db.execute = AsyncMock(side_effect=list(results))
    return WorkflowPersistenceService(db, TENANT_ID), db


def _execution(status=WorkflowExecutionStatus.PENDING, **kwargs):
    return WorkflowExecution(id=uuid.uuid4(), tenant_id=TENANT_ID, status=status, **kwargs)


def _sub_agent(name="Researcher"):
    return SimpleNamespace(sub_agent_id=uuid.uuid4(), sub_agent=SimpleNamespace(agent_name=name))


def _sql(db):
    return str(db.execute.await_args.args[0])


async def test_create_execution_with_sub_agents():
    service, db = _service()
    agent = SimpleNamespace(id=uuid.uuid4(), workflow_type="parallel", agent_name="Flow")
    conversation_id = uuid.uuid4()

    execution = await service.create_execution(
        agent, "user-1", "hello", conversation_id=conversation_id, sub_agents=[_sub_agent(), _sub_agent()]
    )

    assert isinstance(execution, WorkflowExecution)
    assert execution.tenant_id == TENANT_ID
    assert execution.parent_agent_id == agent.id
    assert execution.conversation_id == conversation_id
    assert execution.user_id == "user-1"
    assert execution.workflow_type == "parallel"
    assert execution.workflow_state == {"user_input": "hello"}
    assert execution.status == WorkflowExecutionStatus.PENDING
    assert execution.total_steps == 2
    assert execution.current_step_index == 0
    assert execution.execution_log == []
    db.add.assert_called_once_with(execution)
    db.commit.assert_awaited_once()
    db.refresh.assert_awaited_once_with(execution)


async def test_create_execution_defaults():
    service, _ = _service()
    agent = SimpleNamespace(id=uuid.uuid4(), workflow_type=None, agent_name="Flow")
    execution = await service.create_execution(agent, "user-1", "hi")
    assert execution.workflow_type == "sequential"
    assert execution.total_steps == 0
    assert execution.conversation_id is None


async def test_mark_started():
    execution = _execution()
    service, db = _service(_result(execution))
    await service.mark_started(execution.id)
    assert execution.status == WorkflowExecutionStatus.RUNNING
    assert execution.started_at is not None
    db.commit.assert_awaited_once()


async def test_update_state_with_and_without_log():
    execution = _execution(execution_log=["old"])
    service, db = _service(_result(execution), _result(execution))

    await service.update_state(execution.id, {"a": 1}, 2)
    assert execution.workflow_state == {"a": 1}
    assert execution.current_step_index == 2
    assert execution.execution_log == ["old"]

    await service.update_state(execution.id, {"a": 2}, 3, execution_log=[])
    assert execution.current_step_index == 3
    assert execution.execution_log == []
    assert db.commit.await_count == 2


async def test_save_step_start():
    service, db = _service()
    sub_agent = _sub_agent("Writer")
    execution_id = uuid.uuid4()

    step = await service.save_step_start(execution_id, sub_agent, 1, "input text")

    assert isinstance(step, WorkflowStepExecution)
    assert step.workflow_execution_id == execution_id
    assert step.sub_agent_id == sub_agent.sub_agent_id
    assert step.step_index == 1
    assert step.agent_name == "Writer"
    assert step.input_data == "input text"
    assert step.status == WorkflowStepStatus.RUNNING
    assert datetime.fromisoformat(step.started_at).tzinfo is not None
    db.add.assert_called_once_with(step)
    db.refresh.assert_awaited_once_with(step)


async def test_save_step_complete_with_metadata():
    step = WorkflowStepExecution(id=uuid.uuid4(), status=WorkflowStepStatus.RUNNING)
    service, db = _service(_result(step))

    await service.save_step_complete(uuid.uuid4(), 0, output="done", output_key="result", metadata={"tokens": 5})

    assert step.status == WorkflowStepStatus.COMPLETED
    assert step.output_data == "done"
    assert step.output_key == "result"
    assert step.execution_metadata == {"tokens": 5}
    db.commit.assert_awaited_once()


async def test_save_step_complete_without_metadata():
    step = WorkflowStepExecution(id=uuid.uuid4(), status=WorkflowStepStatus.RUNNING)
    service, _ = _service(_result(step))
    await service.save_step_complete(uuid.uuid4(), 0)
    assert step.status == WorkflowStepStatus.COMPLETED
    assert step.execution_metadata is None


async def test_save_step_failed():
    step = WorkflowStepExecution(id=uuid.uuid4(), status=WorkflowStepStatus.RUNNING)
    service, db = _service(_result(step))
    await service.save_step_failed(uuid.uuid4(), 0, "exploded")
    assert step.status == WorkflowStepStatus.FAILED
    assert step.error == "exploded"
    db.commit.assert_awaited_once()


async def test_save_step_skipped():
    service, db = _service()
    sub_agent = _sub_agent("Reviewer")
    execution_id = uuid.uuid4()

    await service.save_step_skipped(execution_id, sub_agent, 4, "condition false")

    step = db.add.call_args.args[0]
    assert step.workflow_execution_id == execution_id
    assert step.agent_name == "Reviewer"
    assert step.step_index == 4
    assert step.status == WorkflowStepStatus.SKIPPED
    assert step.skip_reason == "condition false"
    assert step.completed_at is not None
    db.commit.assert_awaited_once()


async def test_mark_completed_failed_paused_cancelled():
    execution = _execution(WorkflowExecutionStatus.RUNNING)
    service, db = _service(*[_result(execution)] * 4)

    await service.mark_completed(execution.id, {"answer": 42})
    assert execution.status == WorkflowExecutionStatus.COMPLETED
    assert execution.final_result == {"answer": 42}
    assert execution.completed_at is not None

    await service.mark_failed(execution.id, "bad")
    assert execution.status == WorkflowExecutionStatus.FAILED
    assert execution.error == "bad"

    await service.mark_paused(execution.id)
    assert execution.status == WorkflowExecutionStatus.PAUSED

    await service.mark_cancelled(execution.id)
    assert execution.status == WorkflowExecutionStatus.CANCELLED
    assert db.commit.await_count == 4


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("mark_started", ()),
        ("update_state", ({}, 0)),
        ("save_step_complete", (0,)),
        ("save_step_failed", (0, "err")),
        ("mark_completed", ()),
        ("mark_failed", ("err",)),
        ("mark_paused", ()),
        ("mark_cancelled", ()),
    ],
)
async def test_missing_record_is_a_noop(method, args):
    service, db = _service(_result(None))
    assert await getattr(service, method)(uuid.uuid4(), *args) is None
    db.execute.assert_awaited_once()
    db.commit.assert_not_awaited()


async def test_get_execution_is_tenant_scoped():
    execution = _execution()
    service, db = _service(_result(execution))
    assert await service.get_execution(execution.id) is execution
    compiled = db.execute.await_args.args[0].compile()
    assert "tenant_id" in str(compiled).split("WHERE")[1]
    assert TENANT_ID in compiled.params.values()


async def test_get_execution_with_steps():
    execution = _execution()
    service, db = _service(_result(execution))
    assert await service.get_execution_with_steps(execution.id) is execution
    assert "workflow_step_executions" in _sql(db)
    assert TENANT_ID in db.execute.await_args.args[0].compile().params.values()


async def test_resume_execution_not_found():
    service, db = _service(_result(None))
    assert await service.resume_execution(uuid.uuid4()) == (None, {})
    db.commit.assert_not_awaited()


async def test_resume_execution_not_resumable():
    execution = _execution(WorkflowExecutionStatus.COMPLETED)
    service, db = _service(_result(execution))
    assert await service.resume_execution(execution.id) == (None, {})
    assert execution.status == WorkflowExecutionStatus.COMPLETED
    db.commit.assert_not_awaited()


async def test_resume_execution_restores_state():
    execution = _execution(WorkflowExecutionStatus.PAUSED, workflow_state={"k": "v"}, current_step_index=2)
    service, db = _service(_result(execution))

    resumed, state = await service.resume_execution(execution.id)

    assert resumed is execution
    assert state == {"k": "v"}
    assert execution.status == WorkflowExecutionStatus.RUNNING
    db.commit.assert_awaited_once()


async def test_resume_execution_with_empty_state():
    execution = _execution(WorkflowExecutionStatus.RUNNING, workflow_state=None)
    service, _ = _service(_result(execution))
    assert await service.resume_execution(execution.id) == (execution, {})


async def test_get_pending_executions():
    executions = [_execution(WorkflowExecutionStatus.PAUSED)]
    service, db = _service(_result(items=executions), _result(items=[]))

    assert await service.get_pending_executions() == executions
    assert "parent_agent_id =" not in _sql(db)
    params = db.execute.await_args.args[0].compile().params
    statuses = next(v for v in params.values() if isinstance(v, list))
    assert set(statuses) == {WorkflowExecutionStatus.RUNNING, WorkflowExecutionStatus.PAUSED}

    agent_id = uuid.uuid4()
    assert await service.get_pending_executions(agent_id=agent_id) == []
    assert "parent_agent_id =" in _sql(db)
    assert agent_id in db.execute.await_args.args[0].compile().params.values()


async def test_get_recent_executions():
    executions = [_execution(), _execution()]
    service, db = _service(_result(items=executions), _result(items=[]))

    assert await service.get_recent_executions(limit=3) == executions
    assert "parent_agent_id =" not in _sql(db)
    assert 3 in db.execute.await_args.args[0].compile().params.values()

    agent_id = uuid.uuid4()
    assert await service.get_recent_executions(agent_id=agent_id) == []
    params = db.execute.await_args.args[0].compile().params
    assert agent_id in params.values()
    assert 10 in params.values()


async def test_cleanup_old_executions():
    service, db = _service(_result(rowcount=4), _result(rowcount=0))

    before = datetime.now(UTC) - timedelta(days=7)
    assert await service.cleanup_old_executions(days_to_keep=7) == 4
    after = datetime.now(UTC) - timedelta(days=7)

    stmt = db.execute.await_args.args[0]
    assert str(stmt).startswith("DELETE FROM workflow_executions")
    params = stmt.compile().params
    assert TENANT_ID in params.values()
    statuses = next(v for v in params.values() if isinstance(v, list))
    assert set(statuses) == {
        WorkflowExecutionStatus.COMPLETED,
        WorkflowExecutionStatus.FAILED,
        WorkflowExecutionStatus.CANCELLED,
    }
    cutoff = next(v for v in params.values() if isinstance(v, str) and v[:2] == "20")
    assert before <= datetime.fromisoformat(cutoff) <= after

    assert await service.cleanup_old_executions() == 0
    assert db.commit.await_count == 2
