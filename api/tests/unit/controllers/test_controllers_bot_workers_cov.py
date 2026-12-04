"""Coverage tests for the bot workers controller."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.bot_worker.redis_state import BotType
from src.controllers.bot_workers import router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id

MOD = "src.controllers.bot_workers"
BASE = "/api/v1/bot-workers"


def _worker(worker_id="w1", healthy=True):
    data = {
        "worker_id": worker_id,
        "capacity": 10,
        "active_bots": 2,
        "started_at": 1.0,
        "last_heartbeat": 2.0,
        "is_healthy": healthy,
        "utilization_percent": 20.0,
        "host": "h",
    }
    return SimpleNamespace(is_healthy=healthy, to_dict=lambda: data)


@pytest.fixture
def ctx():
    app = FastAPI()
    app.include_router(router)
    tenant_id = uuid.uuid4()
    db = AsyncMock()
    account = MagicMock()
    account.id = uuid.uuid4()
    account.is_platform_admin = "true"

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: tenant_id
    app.dependency_overrides[get_current_account] = lambda: account

    redis_client = MagicMock(name="redis")
    with (
        patch("src.middleware.auth_middleware.AuthService.check_permission", new=AsyncMock(return_value=True)),
        patch(f"{MOD}.get_redis", return_value=redis_client),
        patch(f"{MOD}.WorkerRegistry") as registry_cls,
        patch(f"{MOD}.BotDeploymentService") as service_cls,
    ):
        service = service_cls.return_value
        service.bot_belongs_to_tenant = AsyncMock(return_value=True)
        service.activate_slack_bot = AsyncMock()
        service.deactivate_slack_bot = AsyncMock()
        service.activate_telegram_bot = AsyncMock()
        service.deactivate_telegram_bot = AsyncMock()
        yield SimpleNamespace(
            client=TestClient(app),
            tenant_id=tenant_id,
            account=account,
            db=db,
            redis=redis_client,
            registry_cls=registry_cls,
            registry=registry_cls.return_value,
            service_cls=service_cls,
            service=service,
        )


class TestWorkerEndpoints:
    def test_list_workers_counts_healthy(self, ctx):
        ctx.registry.get_all_workers.return_value = [_worker("w1", True), _worker("w2", False)]
        resp = ctx.client.get(BASE)
        assert resp.status_code == 200
        body = resp.json()
        assert body["total_workers"] == 2
        assert body["healthy_workers"] == 1
        assert [w["worker_id"] for w in body["workers"]] == ["w1", "w2"]
        ctx.registry_cls.assert_called_once_with(ctx.redis)

    def test_list_workers_requires_platform_admin(self, ctx):
        ctx.account.is_platform_admin = "false"
        resp = ctx.client.get(BASE)
        assert resp.status_code == 403
        ctx.registry.get_all_workers.assert_not_called()

    def test_capacity(self, ctx):
        capacity = {
            "total_capacity": 20,
            "active_bots": 5,
            "available_capacity": 15,
            "healthy_workers": 2,
            "total_workers": 3,
        }
        ctx.registry.get_total_capacity.return_value = capacity
        resp = ctx.client.get(f"{BASE}/capacity")
        assert resp.status_code == 200
        assert resp.json() == capacity

    def test_get_worker_found(self, ctx):
        ctx.registry.get_worker.return_value = _worker("w9")
        resp = ctx.client.get(f"{BASE}/w9")
        assert resp.status_code == 200
        assert resp.json()["worker_id"] == "w9"
        ctx.registry.get_worker.assert_called_once_with("w9")

    def test_get_worker_missing(self, ctx):
        ctx.registry.get_worker.return_value = None
        resp = ctx.client.get(f"{BASE}/ghost")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Worker ghost not found"

    def test_get_worker_bots(self, ctx):
        ctx.registry.get_bots_for_worker.return_value = [{"bot_id": "b1", "bot_type": "slack"}]
        resp = ctx.client.get(f"{BASE}/w1/bots")
        assert resp.status_code == 200
        assert resp.json() == {"worker_id": "w1", "bots": [{"bot_id": "b1", "bot_type": "slack"}], "bot_count": 1}

    def test_cleanup(self, ctx):
        ctx.registry.cleanup_dead_workers.return_value = ["w3", "w4"]
        resp = ctx.client.post(f"{BASE}/cleanup")
        assert resp.status_code == 200
        assert resp.json() == {"success": True, "removed_workers": ["w3", "w4"], "removed_count": 2}


class TestBotDeployment:
    def test_status_invalid_uuid_is_404(self, ctx):
        resp = ctx.client.get(f"{BASE}/bots/not-a-uuid/status")
        assert resp.status_code == 404
        ctx.service.bot_belongs_to_tenant.assert_not_called()

    def test_status_foreign_bot_is_404(self, ctx):
        ctx.service.bot_belongs_to_tenant.return_value = False
        resp = ctx.client.get(f"{BASE}/bots/{uuid.uuid4()}/status")
        assert resp.status_code == 404
        ctx.service.get_bot_status.assert_not_called()

    def test_status_success(self, ctx):
        bot_id = uuid.uuid4()
        ctx.service.get_bot_status.return_value = {
            "bot_id": str(bot_id),
            "is_deployed": True,
            "assigned_worker": "w1",
            "bot_type": "slack",
            "worker_healthy": True,
        }
        resp = ctx.client.get(f"{BASE}/bots/{bot_id}/status")
        assert resp.status_code == 200
        assert resp.json()["assigned_worker"] == "w1"
        ctx.service.bot_belongs_to_tenant.assert_awaited_once_with(bot_id, ctx.tenant_id)
        ctx.service_cls.assert_called_once_with(ctx.db, ctx.redis)

    @pytest.mark.parametrize(
        "path,method",
        [
            ("slack/{id}/activate", "activate_slack_bot"),
            ("slack/{id}/deactivate", "deactivate_slack_bot"),
            ("telegram/{id}/activate", "activate_telegram_bot"),
            ("telegram/{id}/deactivate", "deactivate_telegram_bot"),
        ],
    )
    def test_activate_deactivate(self, ctx, path, method):
        bot_id = uuid.uuid4()
        getattr(ctx.service, method).return_value = {"success": True, "bot_id": str(bot_id), "assigned_worker": "w1"}
        resp = ctx.client.post(f"{BASE}/{path.format(id=bot_id)}")
        assert resp.status_code == 200
        assert resp.json() == {
            "success": True,
            "bot_id": str(bot_id),
            "bot_type": None,
            "assigned_worker": "w1",
            "error": None,
        }
        getattr(ctx.service, method).assert_awaited_once_with(bot_id, tenant_id=ctx.tenant_id)

    @pytest.mark.parametrize("platform,bot_type", [("slack", BotType.SLACK), ("telegram", BotType.TELEGRAM)])
    def test_restart_success(self, ctx, platform, bot_type):
        bot_id = uuid.uuid4()
        ctx.service.restart_bot.return_value = {"success": True, "bot_id": str(bot_id), "bot_type": platform}
        resp = ctx.client.post(f"{BASE}/{platform}/{bot_id}/restart")
        assert resp.status_code == 200
        assert resp.json()["success"] is True
        ctx.service.bot_belongs_to_tenant.assert_awaited_once_with(bot_id, ctx.tenant_id, bot_type)
        ctx.service.restart_bot.assert_called_once_with(str(bot_id), bot_type)

    @pytest.mark.parametrize("platform", ["slack", "telegram"])
    def test_restart_foreign_bot(self, ctx, platform):
        ctx.service.bot_belongs_to_tenant.return_value = False
        resp = ctx.client.post(f"{BASE}/{platform}/{uuid.uuid4()}/restart")
        assert resp.status_code == 404
        ctx.service.restart_bot.assert_not_called()
