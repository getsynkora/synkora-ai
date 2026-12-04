"""Additional unit tests for SchedulerService (DB session mocked)."""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.scheduled_task import ScheduledTask
from src.services.scheduler.scheduler_service import SchedulerService

MODULE = "src.services.scheduler.scheduler_service"
NOW = datetime(2025, 6, 1, 12, 0, tzinfo=UTC)
TENANT_ID = uuid.uuid4()


def _result(one=None, many=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = one
    result.scalars.return_value.all.return_value = many or []
    return result


@pytest.fixture
def db():
    session = MagicMock()
    session.execute = AsyncMock(return_value=_result())
    session.scalar = AsyncMock(return_value=uuid.uuid4())
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    session.delete = AsyncMock()
    return session


@pytest.fixture
def service(db):
    with patch(f"{MODULE}.TaskExecutor") as executor_cls:
        instance = SchedulerService(db)
    executor_cls.assert_called_once_with(db)
    instance.task_executor.execute_task = AsyncMock()
    return instance


def _task(**overrides):
    values = {
        "id": uuid.uuid4(),
        "tenant_id": TENANT_ID,
        "task_type": "agent_task",
        "schedule_type": "interval",
        "cron_expression": None,
        "interval_seconds": 60,
        "last_run_at": None,
        "is_active": True,
        "config": {},
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class TestValidateReferences:
    async def test_unknown_agent_rejected(self, service, db):
        db.scalar.return_value = None

        with pytest.raises(ValueError, match="Agent is unavailable in this tenant"):
            await service._validate_references(TENANT_ID, "agent_task", {"agent_id": str(uuid.uuid4())})

    async def test_malformed_database_connection_id_rejected(self, service, db):
        with pytest.raises(ValueError, match="Database connection is unavailable in this tenant"):
            await service._validate_references(TENANT_ID, "database_query", {"database_connection_id": 42})

        db.scalar.assert_not_awaited()

    async def test_unknown_database_connection_rejected(self, service, db):
        db.scalar.return_value = None

        with pytest.raises(ValueError, match="Database connection is unavailable in this tenant"):
            await service._validate_references(
                TENANT_ID, "chart_generation", {"database_connection_id": str(uuid.uuid4())}
            )

    async def test_followup_in_other_tenant_rejected(self, service, db):
        db.scalar.return_value = None
        config = {"agent_id": str(uuid.uuid4()), "followup_item_id": str(uuid.uuid4())}

        with pytest.raises(ValueError, match="Follow-up is unavailable in this tenant"):
            await service._validate_references(TENANT_ID, "followup_reminder", config)

    async def test_task_without_references_needs_no_lookup(self, service, db):
        await service._validate_references(TENANT_ID, "report", {})

        db.scalar.assert_not_awaited()


class TestCreateAgentTask:
    async def test_creates_interval_task(self, service, db):
        creator = uuid.uuid4()
        agent_id = str(uuid.uuid4())

        task = await service.create_agent_task(
            tenant_id=TENANT_ID,
            name="Ping",
            task_type="agent_task",
            interval_seconds=300,
            created_by=creator,
            config={"agent_id": agent_id},
            description="every five minutes",
            is_active=False,
        )

        assert isinstance(task, ScheduledTask)
        assert task.schedule_type == "interval"
        assert task.interval_seconds == 300
        assert task.config == {"agent_id": agent_id}
        assert task.tenant_id == TENANT_ID
        assert task.created_by == creator
        assert task.is_active is False
        assert task.last_run_at is not None
        db.add.assert_called_once_with(task)
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(task)

    async def test_defaults_to_empty_config(self, service):
        task = await service.create_agent_task(
            tenant_id=TENANT_ID, name="Report", task_type="report", interval_seconds=10, created_by=uuid.uuid4()
        )

        assert task.config == {}

    async def test_invalid_reference_is_not_persisted(self, service, db):
        db.scalar.return_value = None

        with pytest.raises(ValueError, match="Agent is unavailable"):
            await service.create_agent_task(
                tenant_id=TENANT_ID,
                name="Ping",
                task_type="agent_task",
                interval_seconds=300,
                created_by=uuid.uuid4(),
                config={"agent_id": str(uuid.uuid4())},
            )

        db.add.assert_not_called()


class TestUpdateTask:
    async def test_missing_task_raises(self, service):
        task_id = uuid.uuid4()

        with pytest.raises(ValueError, match=f"Task {task_id} not found"):
            await service.update_task(task_id, TENANT_ID, name="x")

    async def test_invalid_schedule_rejected(self, service, db):
        db.execute.return_value = _result(one=_task())

        with pytest.raises(ValueError, match="Invalid cron expression"):
            await service.update_task(uuid.uuid4(), TENANT_ID, schedule="not a cron")

        db.commit.assert_not_awaited()

    async def test_schedule_and_chart_config_are_mapped_to_columns(self, service, db):
        task = _task(task_type="report", schedule_type="cron", cron_expression="0 0 * * *")
        db.execute.return_value = _result(one=task)

        updated = await service.update_task(task.id, TENANT_ID, schedule="*/5 * * * *", chart_config={"type": "line"})

        assert updated is task
        assert task.cron_expression == "*/5 * * * *"
        assert task.config == {"type": "line"}
        assert not hasattr(task, "schedule")
        assert not hasattr(task, "chart_config")
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(task)

    async def test_query_and_connection_are_stored_in_config(self, service, db):
        task = _task(task_type="database_query", config={"database_connection_id": "old"})
        db.execute.return_value = _result(one=task)
        connection_id = str(uuid.uuid4())

        await service.update_task(task.id, TENANT_ID, query="SELECT 2", database_connection_id=connection_id)

        assert task.config == {"query": "SELECT 2", "database_connection_id": connection_id}
        assert task.updated_at is not None

    async def test_connection_change_keeps_existing_config(self, service, db):
        task = _task(task_type="database_query", config={"query": "SELECT 1", "database_connection_id": "old"})
        db.execute.return_value = _result(one=task)
        connection_id = str(uuid.uuid4())

        await service.update_task(task.id, TENANT_ID, database_connection_id=connection_id)

        assert task.config == {"query": "SELECT 1", "database_connection_id": connection_id}


class TestDeleteTask:
    async def test_missing_task_raises(self, service, db):
        with pytest.raises(ValueError, match="not found"):
            await service.delete_task(uuid.uuid4(), TENANT_ID)

        db.delete.assert_not_awaited()


class TestDueTasks:
    async def test_returns_only_due_tasks_and_survives_bad_rows(self, service, db):
        due = _task(last_run_at=None)
        not_due = _task(last_run_at=datetime.now(UTC) + timedelta(hours=1))
        broken = _task(last_run_at="yesterday")
        db.execute.return_value = _result(many=[due, not_due, broken])

        assert await service.get_due_tasks() == [due]

    def test_task_without_any_schedule_is_never_due(self, service):
        assert service._is_task_due(_task(interval_seconds=None), NOW) is False

    def test_interval_task_that_never_ran_is_due(self, service):
        assert service._is_task_due(_task(last_run_at=None), NOW) is True

    def test_naive_last_run_is_treated_as_utc(self, service):
        last_run = datetime(2025, 6, 1, 11, 59, 0)

        assert service._is_task_due(_task(last_run_at=last_run, interval_seconds=60), NOW) is True
        assert service._is_task_due(_task(last_run_at=last_run, interval_seconds=61), NOW) is False

    def test_cron_task_delegates_to_cron_check(self, service):
        task = _task(schedule_type="cron", cron_expression="0 * * * *", interval_seconds=None)

        assert service._is_task_due(task, NOW) is True

    def test_cron_task_without_expression_falls_back_to_interval(self, service):
        task = _task(schedule_type="cron", cron_expression=None, interval_seconds=None)

        assert service._is_task_due(task, NOW) is False

    def test_cron_task_due_after_next_occurrence(self, service):
        task = _task(cron_expression="0 * * * *", last_run_at=datetime(2025, 6, 1, 10, 30))

        assert service._is_cron_task_due(task, NOW) is True

    def test_cron_task_not_due_before_next_occurrence(self, service):
        task = _task(cron_expression="0 * * * *", last_run_at=datetime(2025, 6, 1, 11, 30, tzinfo=UTC))

        assert service._is_cron_task_due(task, NOW - timedelta(minutes=1)) is False
        assert service._is_cron_task_due(task, NOW) is True

    def test_invalid_cron_expression_is_not_due(self, service):
        task = _task(cron_expression="definitely not cron", last_run_at=NOW - timedelta(days=1))

        assert service._is_cron_task_due(task, NOW) is False


class TestExecutionAndLookup:
    async def test_execute_task_delegates_to_executor(self, service):
        task_id = uuid.uuid4()
        service.task_executor.execute_task.return_value = {"status": "success"}

        assert await service.execute_task(task_id) == {"status": "success"}
        service.task_executor.execute_task.assert_awaited_once_with(task_id)

    async def test_get_execution(self, service, db):
        execution = SimpleNamespace(id=uuid.uuid4())
        db.execute.return_value = _result(one=execution)

        assert await service.get_execution(execution.id) is execution

    def test_validate_cron_uses_validator(self, service):
        assert service.validate_cron("*/5 * * * *")["is_valid"] is True
        assert service.validate_cron("nope")["is_valid"] is False


class TestNextRunTime:
    async def test_none_for_missing_inactive_or_cron_task(self, service):
        task_id = uuid.uuid4()
        for task in (None, _task(is_active=False), _task(interval_seconds=None)):
            service.get_task = AsyncMock(return_value=task)
            assert await service.get_next_run_time(task_id) is None

    async def test_last_run_plus_interval(self, service):
        service.get_task = AsyncMock(return_value=_task(last_run_at=NOW, interval_seconds=90))

        assert await service.get_next_run_time(uuid.uuid4()) == NOW + timedelta(seconds=90)

    async def test_never_run_task_counts_from_now(self, service):
        service.get_task = AsyncMock(return_value=_task(last_run_at=None, interval_seconds=90))
        before = datetime.now(UTC)

        next_run = await service.get_next_run_time(uuid.uuid4())

        assert before + timedelta(seconds=90) <= next_run <= datetime.now(UTC) + timedelta(seconds=90)

    async def test_unusable_interval_returns_none(self, service):
        service.get_task = AsyncMock(return_value=_task(last_run_at=NOW, interval_seconds="soon"))

        assert await service.get_next_run_time(uuid.uuid4()) is None


class TestToggleTask:
    async def test_missing_task_raises(self, service, db):
        service.get_task = AsyncMock(return_value=None)

        with pytest.raises(ValueError, match="not found"):
            await service.toggle_task(uuid.uuid4(), TENANT_ID)

        db.commit.assert_not_awaited()
