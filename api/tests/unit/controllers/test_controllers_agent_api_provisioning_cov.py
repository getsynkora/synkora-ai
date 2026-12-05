"""Additional unit tests for the provisioning API controller (endpoint bodies)."""

from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers import agent_api_provisioning as prov
from src.controllers.agent_api_account import CurrentPlanResponse, UsageHistoryResponse, UsageResponse
from src.services.tenant_provisioning_service import ProvisioningError

BASE = "/api/v1/public/tenants"
NOW = datetime(2026, 11, 1, tzinfo=UTC)


def _tenant(name="Customer one"):
    return SimpleNamespace(id=uuid4(), name=name, external_ref="c-1", status="ACTIVE", created_at=NOW)


def _agent():
    return SimpleNamespace(id=uuid4(), agent_name="Helper", slug="helper", quota_pool="default", status="ACTIVE")


def _key():
    return SimpleNamespace(
        id=uuid4(),
        agent_id=uuid4(),
        key_name="backend",
        key_prefix="sk_live_abc",
        permissions=["chat"],
        is_active=True,
        created_at=NOW,
    )


@pytest.fixture
def ctx():
    tenant = _tenant()
    service = MagicMock()
    service.db = AsyncMock()
    service.actor_key = MagicMock()
    service.request = MagicMock()
    service.get_managed = AsyncMock(return_value=tenant)
    service.create_tenant = AsyncMock(return_value=tenant)
    service.update_tenant = AsyncMock(return_value=tenant)
    service.set_subscription = AsyncMock()
    service.list_agents = AsyncMock(return_value=[])
    service.create_agent_from_template = AsyncMock()
    service.set_llm_key = AsyncMock()
    service.create_api_key = AsyncMock()

    app = FastAPI()
    app.include_router(prov.router)
    app.dependency_overrides[prov.get_provisioning_service] = lambda: service

    plan = CurrentPlanResponse(plan=None, subscription=None)
    with (
        patch.object(prov, "audit_api_action") as audit,
        patch.object(prov, "build_plan_response", new=AsyncMock(return_value=plan)) as build_plan,
    ):
        yield SimpleNamespace(
            client=TestClient(app), service=service, tenant=tenant, audit=audit, build_plan=build_plan
        )


def _not_found(ctx):
    ctx.service.get_managed.side_effect = ProvisioningError("Tenant not found", 404)


class TestTenants:
    def test_create_tenant(self, ctx):
        resp = ctx.client.post(BASE, json={"name": "Customer one", "external_ref": "c-1", "plan": "pro"})
        assert resp.status_code == 201
        body = resp.json()
        assert body["id"] == str(ctx.tenant.id)
        assert body["plan"] == {"plan": None, "subscription": None}
        assert ctx.service.create_tenant.await_args.kwargs["plan"] == "pro"
        ctx.build_plan.assert_awaited_once_with(ctx.service.db, ctx.tenant.id)
        args, kwargs = ctx.audit.call_args
        assert args[2] == "managed_tenant.created"
        assert kwargs["resource_id"] == ctx.tenant.id
        assert kwargs["details"]["plan"] == "pro"

    def test_create_tenant_error_is_not_audited(self, ctx):
        ctx.service.create_tenant.side_effect = ProvisioningError("external_ref already used", 409)
        resp = ctx.client.post(BASE, json={"name": "Customer one"})
        assert resp.status_code == 409
        assert resp.json()["detail"] == "external_ref already used"
        ctx.audit.assert_not_called()

    def test_get_tenant(self, ctx):
        resp = ctx.client.get(f"{BASE}/{ctx.tenant.id}")
        assert resp.status_code == 200
        assert resp.json()["name"] == "Customer one"
        ctx.service.get_managed.assert_awaited_once_with(ctx.tenant.id)

    def test_update_tenant(self, ctx):
        renamed = _tenant("Renamed")
        ctx.service.update_tenant.return_value = renamed
        resp = ctx.client.patch(f"{BASE}/{ctx.tenant.id}", json={"name": "Renamed"})
        assert resp.status_code == 200
        assert resp.json()["name"] == "Renamed"
        ctx.service.update_tenant.assert_awaited_once_with(ctx.tenant, name="Renamed", external_ref=None)
        assert ctx.audit.call_args.kwargs["details"] == {"customer_tenant_id": str(renamed.id), "name": "Renamed"}

    def test_update_tenant_not_found(self, ctx):
        _not_found(ctx)
        resp = ctx.client.patch(f"{BASE}/{uuid4()}", json={"name": "Renamed"})
        assert resp.status_code == 404
        ctx.service.update_tenant.assert_not_awaited()


class TestPlanAndUsage:
    def test_set_subscription(self, ctx):
        resp = ctx.client.put(f"{BASE}/{ctx.tenant.id}/subscription", json={"plan": "pro", "renew": True})
        assert resp.status_code == 200
        assert resp.json() == {"plan": None, "subscription": None}
        args, kwargs = ctx.service.set_subscription.await_args
        assert args == (ctx.tenant,)
        assert kwargs["plan"] == "pro"
        assert kwargs["renew"] is True
        assert ctx.audit.call_args.args[2] == "managed_tenant.subscription_changed"

    def test_set_subscription_refused(self, ctx):
        ctx.service.set_subscription.side_effect = ProvisioningError("Not allowed to assign paid plans", 403)
        resp = ctx.client.put(f"{BASE}/{ctx.tenant.id}/subscription", json={"plan": "pro"})
        assert resp.status_code == 403
        ctx.audit.assert_not_called()

    def test_get_plan(self, ctx):
        resp = ctx.client.get(f"{BASE}/{ctx.tenant.id}/plan")
        assert resp.status_code == 200
        ctx.build_plan.assert_awaited_once_with(ctx.service.db, ctx.tenant.id)

    def test_get_plan_not_found(self, ctx):
        _not_found(ctx)
        assert ctx.client.get(f"{BASE}/{uuid4()}/plan").status_code == 404
        ctx.build_plan.assert_not_awaited()

    def test_get_usage(self, ctx):
        usage = UsageResponse(
            metering="credits", period_start=None, period_end=None, pools=[], credits=None, resources={}
        )
        with patch.object(prov, "build_usage_response", new=AsyncMock(return_value=usage)) as build:
            resp = ctx.client.get(f"{BASE}/{ctx.tenant.id}/usage")
        assert resp.status_code == 200
        assert resp.json()["metering"] == "credits"
        build.assert_awaited_once_with(ctx.service.db, ctx.tenant.id)

    def test_get_usage_not_found(self, ctx):
        _not_found(ctx)
        assert ctx.client.get(f"{BASE}/{uuid4()}/usage").status_code == 404

    def test_get_usage_history(self, ctx):
        history = UsageHistoryResponse(from_date=date(2026, 10, 1), to_date=date(2026, 10, 7), total=0, series=[])
        with patch.object(prov, "build_usage_history", new=AsyncMock(return_value=history)) as build:
            resp = ctx.client.get(f"{BASE}/{ctx.tenant.id}/usage/history?days=7")
        assert resp.status_code == 200
        assert resp.json()["total"] == 0
        build.assert_awaited_once_with(ctx.service.db, ctx.tenant.id, 7)

    def test_get_usage_history_not_found(self, ctx):
        _not_found(ctx)
        assert ctx.client.get(f"{BASE}/{uuid4()}/usage/history").status_code == 404


class TestAgents:
    def test_list_agents(self, ctx):
        agent = _agent()
        ctx.service.list_agents.return_value = [agent]
        resp = ctx.client.get(f"{BASE}/{ctx.tenant.id}/agents")
        assert resp.status_code == 200
        assert resp.json() == [
            {"id": str(agent.id), "name": "Helper", "slug": "helper", "quota_pool": "default", "status": "ACTIVE"}
        ]

    def test_list_agents_not_found(self, ctx):
        _not_found(ctx)
        assert ctx.client.get(f"{BASE}/{uuid4()}/agents").status_code == 404
        ctx.service.list_agents.assert_not_awaited()

    def test_create_agent(self, ctx):
        agent = _agent()
        template_id = uuid4()
        ctx.service.create_agent_from_template.return_value = agent
        resp = ctx.client.post(
            f"{BASE}/{ctx.tenant.id}/agents",
            json={"template_agent_id": str(template_id), "name": "Helper", "llm_api_key": "sk-secret"},
        )
        assert resp.status_code == 201
        assert resp.json()["id"] == str(agent.id)
        kwargs = ctx.service.create_agent_from_template.await_args.kwargs
        assert kwargs["template_agent_id"] == template_id
        assert kwargs["llm_api_key"] == "sk-secret"
        details = ctx.audit.call_args.kwargs["details"]
        assert details["llm_key_supplied"] is True
        assert "sk-secret" not in str(details)

    def test_create_agent_error(self, ctx):
        ctx.service.create_agent_from_template.side_effect = ProvisioningError("Template agent not found", 404)
        resp = ctx.client.post(
            f"{BASE}/{ctx.tenant.id}/agents", json={"template_agent_id": str(uuid4()), "name": "Helper"}
        )
        assert resp.status_code == 404
        ctx.audit.assert_not_called()

    def test_set_llm_key_error(self, ctx):
        ctx.service.set_llm_key.side_effect = ProvisioningError("Agent not found", 404)
        resp = ctx.client.put(f"{BASE}/{ctx.tenant.id}/agents/{uuid4()}/llm-key", json={"api_key": "sk-x"})
        assert resp.status_code == 404
        ctx.audit.assert_not_called()


class TestApiKeys:
    def test_list_keys(self, ctx):
        key = _key()
        result = MagicMock()
        result.scalars.return_value.all.return_value = [key]
        ctx.service.db.execute.return_value = result
        resp = ctx.client.get(f"{BASE}/{ctx.tenant.id}/api-keys")
        assert resp.status_code == 200
        body = resp.json()
        assert body[0]["key_prefix"] == "sk_live_abc"
        assert "key" not in body[0]

    def test_list_keys_not_found(self, ctx):
        _not_found(ctx)
        assert ctx.client.get(f"{BASE}/{uuid4()}/api-keys").status_code == 404
        ctx.service.db.execute.assert_not_awaited()

    def test_revoke_key(self, ctx):
        key = _key()
        ctx.service.db.scalar.return_value = key
        resp = ctx.client.delete(f"{BASE}/{ctx.tenant.id}/api-keys/{key.id}")
        assert resp.status_code == 204
        assert key.is_active is False
        ctx.service.db.commit.assert_awaited_once()
        assert ctx.audit.call_args.args[2] == "managed_tenant.api_key_revoked"

    def test_revoke_unknown_key(self, ctx):
        ctx.service.db.scalar.return_value = None
        resp = ctx.client.delete(f"{BASE}/{ctx.tenant.id}/api-keys/{uuid4()}")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "API key not found"
        ctx.service.db.commit.assert_not_awaited()
        ctx.audit.assert_not_called()

    def test_revoke_key_tenant_not_found(self, ctx):
        _not_found(ctx)
        assert ctx.client.delete(f"{BASE}/{uuid4()}/api-keys/{uuid4()}").status_code == 404
        ctx.service.db.scalar.assert_not_awaited()
