"""Additional unit tests for the activity logs controller (error handling and member scoping)."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.activity_logs import router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id

BASE = "/api/v1/activity-logs"


@pytest.fixture
def ctx():
    app = FastAPI()
    app.include_router(router)
    account = SimpleNamespace(id=uuid.uuid4())
    tenant_id = uuid.uuid4()

    async def _db():
        yield AsyncMock()

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_account] = lambda: account
    app.dependency_overrides[get_current_tenant_id] = lambda: tenant_id

    with (
        patch("src.controllers.activity_logs.ActivityLogService") as activity_cls,
        patch("src.services.team.team_service.TeamService") as team_cls,
    ):
        activity_cls.return_value = AsyncMock()
        team_cls.return_value = AsyncMock()
        team_cls.return_value.get_team_member.return_value = {"role": "OWNER"}
        yield SimpleNamespace(
            client=TestClient(app),
            activity=activity_cls.return_value,
            team=team_cls.return_value,
            account=account,
            tenant_id=tenant_id,
        )


class TestUnexpectedErrors:
    def test_list_logs_failure_is_500(self, ctx):
        ctx.activity.list_logs.side_effect = RuntimeError("db down")
        resp = ctx.client.get(BASE)
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to list activity logs"

    def test_export_failure_is_500(self, ctx):
        ctx.activity.list_logs.side_effect = RuntimeError("db down")
        resp = ctx.client.get(f"{BASE}/export")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to export activity logs"

    def test_stats_failure_is_500(self, ctx):
        ctx.activity.get_stats.side_effect = RuntimeError("db down")
        resp = ctx.client.get(f"{BASE}/stats")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to get activity statistics"

    def test_get_log_failure_is_500(self, ctx):
        ctx.activity.get_log.side_effect = RuntimeError("db down")
        resp = ctx.client.get(f"{BASE}/7")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to get activity log"

    def test_recent_failure_is_500(self, ctx):
        ctx.activity.list_logs.side_effect = RuntimeError("db down")
        resp = ctx.client.get(f"{BASE}/me/recent")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to get recent activities"

    def test_cleanup_failure_is_500(self, ctx):
        ctx.activity.cleanup_old_logs.side_effect = RuntimeError("db down")
        resp = ctx.client.delete(f"{BASE}/cleanup?days=90")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to cleanup activity logs"


class TestMemberScoping:
    def test_member_cannot_read_someone_elses_log(self, ctx):
        ctx.team.get_team_member.return_value = {"role": "NORMAL"}
        ctx.activity.get_log.return_value = SimpleNamespace(tenant_id=ctx.tenant_id, account_id=uuid.uuid4())
        resp = ctx.client.get(f"{BASE}/7")
        assert resp.status_code == 403
        assert resp.json()["detail"] == "Access denied"
        ctx.activity.get_log.assert_awaited_once_with(7)

    def test_non_member_cannot_read_a_log(self, ctx):
        ctx.team.get_team_member.return_value = None
        ctx.activity.get_log.return_value = SimpleNamespace(tenant_id=ctx.tenant_id, account_id=ctx.account.id)
        resp = ctx.client.get(f"{BASE}/7")
        assert resp.status_code == 403
        assert resp.json()["detail"] == "Access denied"
        ctx.team.get_team_member.assert_awaited_once_with(ctx.tenant_id, str(ctx.account.id))
