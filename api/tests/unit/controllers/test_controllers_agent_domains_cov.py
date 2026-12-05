"""Additional unit tests for the agent domains controller (not-found branches and host header resolution)."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.agent_domains import public_router, router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id

NOW = datetime(2026, 11, 1, tzinfo=UTC)
BASE = "/api/v1/agents/my-agent/domains"


def _domain(agent_id, **kw):
    base = {
        "id": uuid.uuid4(),
        "agent_id": agent_id,
        "tenant_id": uuid.uuid4(),
        "subdomain": "my-agent",
        "domain": None,
        "is_custom_domain": False,
        "is_active": True,
        "is_verified": False,
        "verification_token": "tok",
        "verification_method": "dns",
        "chat_page_config": None,
        "created_at": NOW,
        "updated_at": NOW,
    }
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.fixture
def ctx():
    db = AsyncMock()
    agent = SimpleNamespace(id=uuid.uuid4(), agent_name="My Agent", agent_type="assistant", description=None)
    found = MagicMock()
    found.scalar_one_or_none.return_value = agent
    db.execute.return_value = found

    app = FastAPI()
    app.include_router(router)
    app.include_router(public_router)

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: uuid.uuid4()
    app.dependency_overrides[get_current_account] = lambda: SimpleNamespace(id=uuid.uuid4())

    with (
        patch("src.services.auth_service.AuthService.check_permission", new=AsyncMock(return_value=True)),
        patch("src.controllers.agent_domains.DomainService") as domain_cls,
        patch("src.controllers.agent_domains.DNSService") as dns_cls,
        patch("src.controllers.agent_domains.DomainResolver") as resolver_cls,
    ):
        domain_cls.return_value = AsyncMock()
        dns_cls.return_value = AsyncMock()
        resolver_cls.return_value = AsyncMock()
        resolver_cls.return_value.resolve_agent_from_domain.return_value = agent
        resolver_cls.return_value.get_chat_config.return_value = {"theme": "light"}
        yield SimpleNamespace(
            client=TestClient(app),
            agent=agent,
            domains=domain_cls.return_value,
            dns=dns_cls.return_value,
            resolver=resolver_cls.return_value,
        )


class TestDomainOfAnotherAgent:
    """A domain that exists but belongs to a different agent is reported as not found."""

    def _foreign(self, ctx):
        ctx.domains.get_domain.return_value = _domain(uuid.uuid4(), is_custom_domain=True, domain="chat.example.com")
        return uuid.uuid4()

    def test_update(self, ctx):
        resp = ctx.client.put(f"{BASE}/{self._foreign(ctx)}", json={"subdomain": "new"})
        assert resp.status_code == 404
        ctx.domains.update_domain.assert_not_awaited()

    def test_delete(self, ctx):
        resp = ctx.client.delete(f"{BASE}/{self._foreign(ctx)}")
        assert resp.status_code == 404
        ctx.domains.delete_domain.assert_not_awaited()

    def test_dns_records(self, ctx):
        resp = ctx.client.get(f"{BASE}/{self._foreign(ctx)}/dns-records")
        assert resp.status_code == 404
        ctx.dns.get_required_dns_records.assert_not_awaited()

    def test_verify(self, ctx):
        resp = ctx.client.post(f"{BASE}/{self._foreign(ctx)}/verify")
        assert resp.status_code == 404
        ctx.dns.verify_custom_domain.assert_not_awaited()


class TestUpdateAndVerify:
    def test_update_conflict_is_400(self, ctx):
        ctx.domains.get_domain.return_value = _domain(ctx.agent.id)
        ctx.domains.update_domain.side_effect = ValueError("Subdomain already taken")
        resp = ctx.client.put(f"{BASE}/{uuid.uuid4()}", json={"subdomain": "taken"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Subdomain already taken"

    def test_verify_requires_a_custom_domain(self, ctx):
        ctx.domains.get_domain.return_value = _domain(ctx.agent.id, is_custom_domain=False)
        resp = ctx.client.post(f"{BASE}/{uuid.uuid4()}/verify")
        assert resp.status_code == 400
        assert "not a custom domain" in resp.json()["detail"]
        ctx.dns.verify_custom_domain.assert_not_awaited()


class TestResolveFromHeaders:
    def test_forwarded_host_wins_and_port_is_dropped(self, ctx):
        resp = ctx.client.get(
            "/api/domains/resolve",
            headers={"X-Forwarded-Host": "chat.example.com:8443, proxy.internal", "X-Original-Host": "other.test"},
        )
        assert resp.status_code == 200
        assert resp.json()["domain"] == "chat.example.com"
        assert resp.json()["description"] == ""
        ctx.resolver.resolve_agent_from_domain.assert_awaited_once_with("chat.example.com")
        ctx.resolver.get_chat_config.assert_awaited_once_with(str(ctx.agent.id), "chat.example.com")

    def test_original_host_is_used_next(self, ctx):
        resp = ctx.client.get("/api/domains/resolve", headers={"X-Original-Host": "orig.example.com:443"})
        assert resp.status_code == 200
        assert resp.json()["domain"] == "orig.example.com"

    def test_host_header_is_the_fallback(self, ctx):
        resp = ctx.client.get("/api/domains/resolve", headers={"host": "plain.example.com:5001"})
        assert resp.status_code == 200
        ctx.resolver.resolve_agent_from_domain.assert_awaited_once_with("plain.example.com")

    def test_agent_slug_resolves_directly(self, ctx):
        ctx.resolver.resolve_agent_by_slug.return_value = ctx.agent
        resp = ctx.client.get("/api/domains/resolve?agent_slug=my-agent")
        assert resp.status_code == 200
        assert resp.json()["domain"] == "direct"
        ctx.resolver.get_chat_config.assert_awaited_once_with(str(ctx.agent.id), None)
        ctx.resolver.resolve_agent_from_domain.assert_not_awaited()
