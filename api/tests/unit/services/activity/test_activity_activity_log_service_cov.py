"""Additional unit tests for src/services/activity/activity_log_service.py (database mocked)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.activity_log import ActivityType
from src.services.activity import activity_log_service as mod
from src.services.activity.activity_log_service import ActivityLogService


@pytest.fixture
def db():
    session = AsyncMock(spec=AsyncSession)
    session.add = MagicMock()
    session.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=None)))
    return session


@pytest.fixture
def service(db):
    return ActivityLogService(db)


def _params(db):
    return list(db.execute.await_args.args[0].compile().params.values())


class TestHelpers:
    async def test_resolve_awaitable(self):
        async def value():
            return 42

        assert await mod._resolve_sync_or_async(value()) == 42
        assert await mod._resolve_sync_or_async("plain") == "plain"

    def test_failed_background_task_is_logged_and_dropped(self):
        error = RuntimeError("siem down")
        task = MagicMock()
        task.exception.return_value = error
        tasks = {task}
        with patch.object(mod, "logger") as logger:
            mod._finalize_background_task(task, tasks, "SIEM")
        assert tasks == set()
        logger.exception.assert_called_once_with("Background %s task failed", "SIEM", exc_info=error)

    def test_siem_scheduling_failure_never_raises(self):
        entry = SimpleNamespace(
            created_at=None,
            activity_type=None,
            tenant_id=None,
            account_id=None,
            action="login",
            resource_type="account",
            resource_id=None,
            ip_address=None,
            activity_metadata=None,
        )
        with patch("src.services.activity.siem_service.get_siem_service", side_effect=RuntimeError("no siem")) as get:
            assert ActivityLogService._schedule_siem_forwarding(entry) is None
        get.assert_called_once_with()


class TestLogActivity:
    @pytest.mark.parametrize(
        ("resource_type", "expected"),
        [("conversation", ActivityType.CONVERSATION), ("team_member", ActivityType.TEAM)],
    )
    async def test_activity_type_follows_resource_type(self, service, db, resource_type, expected):
        entry = await service.log_activity(
            tenant_id=uuid4(), account_id=uuid4(), action="create", resource_type=resource_type, commit=False
        )
        assert entry.activity_type == expected
        assert entry.resource_type == resource_type
        db.commit.assert_not_awaited()

    async def test_refresh_after_commit(self, service, db):
        entry = await service.log_activity(
            tenant_id=uuid4(),
            account_id=uuid4(),
            action="update",
            resource_type="agent",
            refresh=True,
            forward_to_siem=False,
        )
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(entry)

    async def test_weak_signing_key_is_rejected(self, service, db):
        weak = SimpleNamespace(audit_chain_secret="", secret_key="too-short")
        with patch("src.config.settings.settings", weak), pytest.raises(ValueError, match="strong audit signing key"):
            await service.log_activity(
                tenant_id=uuid4(), account_id=uuid4(), action="create", resource_type="agent", commit=False
            )
        db.add.assert_not_called()


class TestQueries:
    async def test_list_logs_filters_by_resource_id(self, service, db):
        db.execute.return_value.scalars.return_value.all.return_value = ["log"]
        tenant_id = uuid4()
        assert await service.list_logs(tenant_id, resource_type="agent", resource_id="res-1") == ["log"]
        params = _params(db)
        assert "res-1" in params
        assert tenant_id in params

    async def test_user_activities_can_be_scoped_to_tenant(self, service, db):
        db.execute.return_value.scalars.return_value.all.return_value = []
        account_id, tenant_id = uuid4(), uuid4()
        assert await service.get_user_activities(account_id, tenant_id=tenant_id) == []
        params = _params(db)
        assert account_id in params
        assert tenant_id in params

    async def test_count_with_account_and_resource_filters(self, service, db):
        db.execute.return_value.scalar.return_value = 7
        account_id = uuid4()
        assert await service.count_activities(account_id=account_id, resource_type="agent") == 7
        params = _params(db)
        assert account_id in params
        assert "agent" in params
