"""Scheduled tasks created by agent tools are counted against the plan, like the REST route."""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.internal_tools import followup_tools
from src.services.billing.plan_restriction_service import PlanRestrictionError, PlanRestrictionService
from src.services.scheduler.scheduler_service import SchedulerService

pytestmark = pytest.mark.unit

TENANT = uuid.uuid4()


def _service(db):
    with (
        patch("src.services.scheduler.scheduler_service.TaskExecutor"),
        patch("src.services.scheduler.scheduler_service.CronValidator") as validator,
    ):
        service = SchedulerService(db)
    service.cron_validator = validator.return_value
    service.cron_validator.validate.return_value = {"is_valid": True}
    service._validate_references = AsyncMock()
    return service


def _db():
    db = MagicMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    return db


class TestSchedulerServiceAppliesThePlanLimit:
    async def test_cron_task_is_refused_at_the_limit_and_nothing_is_written(self):
        db = _db()
        refusal = PlanRestrictionError("Scheduled task limit reached")
        with patch.object(PlanRestrictionService, "enforce_creation", AsyncMock(side_effect=refusal)) as enforce:
            with pytest.raises(PlanRestrictionError):
                await _service(db).create_task(
                    tenant_id=TENANT, name="t", task_type="agent_task", schedule="0 0 * * *", created_by=uuid.uuid4()
                )
        enforce.assert_awaited_once_with(TENANT, "scheduled_task")
        db.add.assert_not_called()
        db.commit.assert_not_awaited()

    async def test_interval_task_is_refused_at_the_limit_and_nothing_is_written(self):
        db = _db()
        refusal = PlanRestrictionError("Scheduled task limit reached")
        with patch.object(PlanRestrictionService, "enforce_creation", AsyncMock(side_effect=refusal)) as enforce:
            with pytest.raises(PlanRestrictionError):
                await _service(db).create_agent_task(
                    tenant_id=TENANT, name="t", task_type="agent_task", interval_seconds=3600, created_by=uuid.uuid4()
                )
        enforce.assert_awaited_once_with(TENANT, "scheduled_task")
        db.add.assert_not_called()

    async def test_task_within_the_plan_is_created(self):
        db = _db()
        with patch.object(PlanRestrictionService, "enforce_creation", AsyncMock()):
            task = await _service(db).create_agent_task(
                tenant_id=TENANT, name="t", task_type="agent_task", interval_seconds=3600, created_by=uuid.uuid4()
            )
        assert task.tenant_id == TENANT
        db.add.assert_called_once()


class TestFollowupToolAppliesThePlanLimit:
    async def test_followup_is_refused_at_the_limit_and_nothing_is_written(self):
        session = _db()

        async def fake_get_async_db():
            yield session

        refusal = PlanRestrictionError("Scheduled task limit reached")
        with (
            patch.object(followup_tools, "get_async_db", fake_get_async_db),
            patch.object(PlanRestrictionService, "enforce_creation", AsyncMock(side_effect=refusal)) as enforce,
        ):
            result = await followup_tools.internal_create_followup_item(
                title="Ship report",
                initial_message="please ship",
                source_type="slack_message",
                source_id="1700000000.000100",
                runtime_context={"agent_id": str(uuid.uuid4()), "tenant_id": str(TENANT)},
            )

        assert result == {"success": False, "error": "Scheduled task limit reached"}
        enforce.assert_awaited_once_with(TENANT, "scheduled_task")
        session.add.assert_not_called()
        session.commit.assert_not_awaited()
