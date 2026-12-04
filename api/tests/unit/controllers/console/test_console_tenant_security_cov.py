"""Coverage tests for the tenant security console controller."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from src.controllers.console.tenant_security import TenantSecuritySettings, router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id


def _result(scalar):
    res = MagicMock()
    res.scalar_one_or_none.return_value = scalar
    return res


@pytest.fixture
def ctx():
    app = FastAPI()
    app.include_router(router)
    tenant_id = uuid.uuid4()
    account = MagicMock()
    account.id = uuid.uuid4()
    db = AsyncMock()
    db.add = MagicMock()

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: tenant_id
    app.dependency_overrides[get_current_account] = lambda: account
    with patch(
        "src.middleware.auth_middleware.AuthService.check_permission", new=AsyncMock(return_value=True)
    ) as check:
        yield SimpleNamespace(client=TestClient(app), tenant_id=tenant_id, account=account, db=db, check=check)


def _tenant(tenant_id, mfa="false", allowlist=None):
    return SimpleNamespace(id=tenant_id, mfa_required=mfa, console_ip_allowlist=allowlist)


class TestSchema:
    def test_cleans_entries(self):
        settings = TenantSecuritySettings(console_ip_allowlist=[" 10.0.0.1 ", "", "192.168.0.0/24", "*", "::1"])
        assert settings.console_ip_allowlist == ["10.0.0.1", "192.168.0.0/24", "*", "::1"]

    def test_empty_list_means_disabled(self):
        assert TenantSecuritySettings(console_ip_allowlist=["  "]).console_ip_allowlist is None

    @pytest.mark.parametrize("bad", ["not-an-ip", "10.0.0.0/99", "300.1.1.1"])
    def test_invalid_entry_rejected(self, bad):
        with pytest.raises(ValidationError, match="Invalid IP address or CIDR range"):
            TenantSecuritySettings(console_ip_allowlist=[bad])


class TestGet:
    def test_returns_settings(self, ctx):
        ctx.db.execute.return_value = _result(_tenant(ctx.tenant_id, mfa="true", allowlist=["10.0.0.1"]))
        resp = ctx.client.get("/security")
        assert resp.status_code == 200
        assert resp.json() == {
            "tenant_id": str(ctx.tenant_id),
            "mfa_required": True,
            "console_ip_allowlist": ["10.0.0.1"],
        }

    def test_tenant_missing(self, ctx):
        ctx.db.execute.return_value = _result(None)
        resp = ctx.client.get("/security")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Tenant not found"

    def test_forbidden_without_role(self, ctx):
        ctx.check.return_value = False
        resp = ctx.client.get("/security")
        assert resp.status_code == 403


class TestPatch:
    def test_set_allowlist_and_mfa(self, ctx):
        tenant = _tenant(ctx.tenant_id)
        ctx.db.execute.return_value = _result(tenant)
        resp = ctx.client.patch("/security", json={"console_ip_allowlist": ["10.0.0.0/8"], "mfa_required": True})
        assert resp.status_code == 200
        assert resp.json()["mfa_required"] is True
        assert resp.json()["console_ip_allowlist"] == ["10.0.0.0/8"]
        assert tenant.mfa_required == "true"
        ctx.db.add.assert_called_once_with(tenant)
        ctx.db.commit.assert_awaited_once()
        ctx.db.refresh.assert_awaited_once_with(tenant)

    def test_explicit_null_disables_allowlist(self, ctx):
        tenant = _tenant(ctx.tenant_id, mfa="true", allowlist=["10.0.0.1"])
        ctx.db.execute.return_value = _result(tenant)
        resp = ctx.client.patch("/security", json={"console_ip_allowlist": None, "mfa_required": False})
        assert resp.status_code == 200
        assert tenant.console_ip_allowlist is None
        assert tenant.mfa_required == "false"
        assert resp.json()["mfa_required"] is False
        ctx.db.commit.assert_awaited_once()

    def test_empty_body_changes_nothing(self, ctx):
        tenant = _tenant(ctx.tenant_id, allowlist=["10.0.0.1"])
        ctx.db.execute.return_value = _result(tenant)
        resp = ctx.client.patch("/security", json={})
        assert resp.status_code == 200
        assert resp.json()["console_ip_allowlist"] == ["10.0.0.1"]
        ctx.db.commit.assert_not_called()
        ctx.db.add.assert_not_called()

    def test_invalid_ip_is_422(self, ctx):
        resp = ctx.client.patch("/security", json={"console_ip_allowlist": ["nope"]})
        assert resp.status_code == 422
        ctx.db.commit.assert_not_called()
