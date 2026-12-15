"""Coverage tests for the white-label portal controller."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.controllers import portal as pc
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.models.tenant_portal import TenantPortal

TENANT_ID = uuid.uuid4()
NOW = datetime(2025, 4, 1, tzinfo=UTC)


def _result(scalar=None, items=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = scalar
    result.scalars.return_value.all.return_value = items or []
    return result


def _portal(**overrides):
    data = {
        "id": uuid.uuid4(),
        "tenant_id": TENANT_ID,
        "portal_enabled": True,
        "subdomain": "acme",
        "portal_domain": None,
        "branding_config": {"site_title": "Acme"},
        "featured_agent_slugs": None,
        "seo_config": None,
        "created_at": NOW,
        "updated_at": NOW,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def _agent(**overrides):
    data = {
        "slug": "helper",
        "agent_name": "Helper",
        "description": "Helps",
        "avatar": None,
        "category": "Support",
        "tags": ["a", "b"],
        "suggestion_prompts": ["Hi"],
        "portal_visibility": "public",
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def _request(authorization=None):
    headers = {"Authorization": authorization} if authorization else {}
    return SimpleNamespace(headers=headers)


@pytest.fixture
def db():
    session = AsyncMock()
    session.add = MagicMock()
    session.execute = AsyncMock(return_value=_result())
    return session


@pytest.fixture
def client(db, monkeypatch):
    from src.services.auth_service import AuthService

    # The settings write needs a workspace admin
    monkeypatch.setattr(AuthService, "check_permission", AsyncMock(return_value=True))
    app = FastAPI()
    app.include_router(pc.router)
    app.include_router(pc.public_router)

    async def _db():
        yield db

    account = MagicMock()
    account.id = uuid.uuid4()
    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: TENANT_ID
    app.dependency_overrides[get_current_account] = lambda: account
    return TestClient(app, raise_server_exceptions=False)


class TestIsPortalMember:
    @pytest.mark.parametrize("header", [None, "Token abc", "Bearer", "Bearer a b"])
    async def test_malformed_header(self, db, header):
        with patch.object(pc, "authenticate_tenant_token", new=AsyncMock()) as auth:
            assert await pc._is_portal_member(_request(header), TENANT_ID, db) is False
        auth.assert_not_called()

    async def test_member_of_tenant(self, db):
        with patch.object(
            pc, "authenticate_tenant_token", new=AsyncMock(return_value=(MagicMock(), TENANT_ID))
        ) as auth:
            assert await pc._is_portal_member(_request("bearer tok"), TENANT_ID, db) is True
        auth.assert_awaited_once_with("tok", db)

    async def test_other_tenant(self, db):
        with patch.object(pc, "authenticate_tenant_token", new=AsyncMock(return_value=(MagicMock(), uuid.uuid4()))):
            assert await pc._is_portal_member(_request("Bearer tok"), TENANT_ID, db) is False

    async def test_invalid_token(self, db):
        failing = AsyncMock(side_effect=HTTPException(status_code=401, detail="bad"))
        with patch.object(pc, "authenticate_tenant_token", new=failing):
            assert await pc._is_portal_member(_request("Bearer tok"), TENANT_ID, db) is False


class TestHelpers:
    async def test_get_portal_by_slug_found(self, db):
        portal = _portal()
        db.execute.return_value = _result(scalar=portal)
        assert await pc._get_portal_by_slug("acme", db) is portal

    async def test_get_portal_by_slug_missing(self, db):
        with pytest.raises(HTTPException) as exc:
            await pc._get_portal_by_slug("nope", db)
        assert exc.value.status_code == 404
        assert exc.value.detail == "Portal not found or not enabled"

    async def test_get_portal_agents_public_only(self, db):
        agents = [_agent()]
        db.execute.return_value = _result(items=agents)
        result = await pc._get_portal_agents(_portal(), db, page=3, limit=500)
        assert result == agents
        params = db.execute.call_args.args[0].compile().params
        assert ["public"] in params.values()
        assert 100 in params.values()  # limit capped
        assert 1000 in params.values()  # offset = (page - 1) * limit

    async def test_get_portal_agents_members_and_search(self, db):
        await pc._get_portal_agents(_portal(), db, include_members_only=True, search="50%_off\\")
        params = db.execute.call_args.args[0].compile().params
        assert ["public", "members_only"] in params.values()
        assert "%50\\%\\_off\\\\%" in params.values()

    def test_agent_to_portal_response_defaults(self):
        resp = pc._agent_to_portal_response(_agent(slug=None, tags=None, portal_visibility=None))
        assert resp.slug == "Helper"
        assert resp.tags is None
        assert resp.portal_visibility == "hidden"

    def test_portal_to_response(self):
        portal = _portal(featured_agent_slugs=("a", "b"))
        resp = pc._portal_to_response(portal)
        assert resp.id == str(portal.id)
        assert resp.tenant_id == str(TENANT_ID)
        assert resp.featured_agent_slugs == ["a", "b"]
        assert resp.created_at == NOW.isoformat()

    @pytest.mark.parametrize(
        ("name", "expected"),
        [("Acme Corp, Inc.", "acme-corp-inc"), ("  --  ", "portal"), ("A" * 120, "a" * 80)],
    )
    def test_make_slug(self, name, expected):
        assert pc._make_slug(name) == expected

    async def test_ensure_unique_slug_first_free(self, db):
        assert await pc._ensure_unique_slug("acme", db) == "acme"
        assert db.execute.await_count == 1

    async def test_ensure_unique_slug_appends_suffix(self, db):
        db.execute.side_effect = [_result(scalar=object()), _result(scalar=object()), _result()]
        assert await pc._ensure_unique_slug("acme", db) == "acme-2"

    async def test_ensure_unique_slug_exhausted(self, db):
        db.execute.return_value = _result(scalar=object())
        with pytest.raises(ValueError, match="after 2 attempts"):
            await pc._ensure_unique_slug("acme", db, max_attempts=2)
        assert db.execute.await_count == 3


class TestPublicEndpoints:
    def test_config_without_featured(self, client, db):
        db.execute.return_value = _result(scalar=_portal())
        resp = client.get("/api/v1/portal/acme/config")
        assert resp.status_code == 200
        assert resp.json() == {
            "portal_enabled": True,
            "subdomain": "acme",
            "branding_config": {"site_title": "Acme"},
            "seo_config": None,
            "featured_agents": [],
        }
        assert db.execute.await_count == 1

    def test_config_featured_keeps_configured_order(self, client, db):
        portal = _portal(featured_agent_slugs=["second", "missing", "first"])
        first = _agent(slug="first", agent_name="First")
        unslugged = _agent(slug=None, agent_name="second")
        db.execute.side_effect = [_result(scalar=portal), _result(items=[first, unslugged])]
        resp = client.get("/api/v1/portal/acme/config")
        assert resp.status_code == 200
        assert [a["agent_name"] for a in resp.json()["featured_agents"]] == ["second", "First"]

    def test_config_portal_missing(self, client):
        resp = client.get("/api/v1/portal/nope/config")
        assert resp.status_code == 404

    def test_list_agents_anonymous(self, client, db):
        db.execute.side_effect = [_result(scalar=_portal()), _result(items=[_agent()])]
        resp = client.get("/api/v1/portal/acme/agents?page=2&limit=5&search=hel")
        assert resp.status_code == 200
        data = resp.json()
        assert data["page"] == 2
        assert data["limit"] == 5
        assert data["data"][0]["slug"] == "helper"
        params = db.execute.call_args.args[0].compile().params
        assert ["public"] in params.values()

    def test_list_agents_as_member(self, client, db):
        db.execute.side_effect = [_result(scalar=_portal()), _result(items=[])]
        with patch.object(pc, "authenticate_tenant_token", new=AsyncMock(return_value=(MagicMock(), TENANT_ID))):
            resp = client.get("/api/v1/portal/acme/agents", headers={"Authorization": "Bearer tok"})
        assert resp.status_code == 200
        assert resp.json() == {"data": [], "page": 1, "limit": 20}
        params = db.execute.call_args.args[0].compile().params
        assert ["public", "members_only"] in params.values()

    def test_get_agent_public(self, client, db):
        db.execute.side_effect = [_result(scalar=_portal()), _result(scalar=_agent())]
        resp = client.get("/api/v1/portal/acme/agents/helper")
        assert resp.status_code == 200
        assert resp.json()["data"]["agent_name"] == "Helper"

    def test_get_agent_missing(self, client, db):
        db.execute.side_effect = [_result(scalar=_portal()), _result()]
        resp = client.get("/api/v1/portal/acme/agents/helper")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Agent not found"

    def test_get_agent_hidden(self, client, db):
        db.execute.side_effect = [_result(scalar=_portal()), _result(scalar=_agent(portal_visibility=None))]
        resp = client.get("/api/v1/portal/acme/agents/helper")
        assert resp.status_code == 404

    def test_get_agent_members_only_requires_auth(self, client, db):
        db.execute.side_effect = [_result(scalar=_portal()), _result(scalar=_agent(portal_visibility="members_only"))]
        resp = client.get("/api/v1/portal/acme/agents/helper")
        assert resp.status_code == 401
        assert resp.json()["detail"] == "Authentication required to view this agent"

    def test_get_agent_members_only_as_member(self, client, db):
        db.execute.side_effect = [_result(scalar=_portal()), _result(scalar=_agent(portal_visibility="members_only"))]
        with patch.object(pc, "authenticate_tenant_token", new=AsyncMock(return_value=(MagicMock(), TENANT_ID))):
            resp = client.get("/api/v1/portal/acme/agents/helper", headers={"Authorization": "Bearer tok"})
        assert resp.status_code == 200
        assert resp.json()["data"]["portal_visibility"] == "members_only"


class TestSettings:
    def test_get_defaults_when_unconfigured(self, client):
        resp = client.get("/api/v1/portal/settings")
        assert resp.status_code == 200
        assert resp.json()["data"] == {
            "portal_enabled": False,
            "subdomain": None,
            "portal_domain": None,
            "branding_config": None,
            "featured_agent_slugs": None,
            "seo_config": None,
        }

    def test_get_existing(self, client, db):
        portal = _portal(portal_domain="portal.acme.com")
        db.execute.return_value = _result(scalar=portal)
        resp = client.get("/api/v1/portal/settings")
        assert resp.status_code == 200
        assert resp.json()["data"]["id"] == str(portal.id)
        assert resp.json()["data"]["portal_domain"] == "portal.acme.com"

    def test_update_existing_all_fields(self, client, db):
        portal = _portal()
        db.execute.return_value = _result(scalar=portal)
        body = {
            "portal_enabled": False,
            "portal_domain": "",
            "branding_config": {"primary_color": "#112233", "site_title": "New"},
            "featured_agent_slugs": ["a"],
            "seo_config": {"meta_description": "desc"},
        }

        resp = client.put("/api/v1/portal/settings", json=body)

        assert resp.status_code == 200
        assert portal.portal_enabled is False
        assert portal.portal_domain is None
        assert portal.branding_config == {"primary_color": "#112233", "site_title": "New"}
        assert portal.featured_agent_slugs == ["a"]
        assert portal.seo_config == {"meta_description": "desc"}
        assert resp.json()["data"]["featured_agent_slugs"] == ["a"]
        db.add.assert_not_called()
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(portal)

    def test_update_empty_body_changes_nothing(self, client, db):
        portal = _portal()
        db.execute.return_value = _result(scalar=portal)
        resp = client.put("/api/v1/portal/settings", json={})
        assert resp.status_code == 200
        assert portal.portal_enabled is True
        assert portal.branding_config == {"site_title": "Acme"}

    @pytest.mark.parametrize(
        ("tenant", "expected_slug"),
        [(SimpleNamespace(name="Acme Corp"), "acme-corp"), (None, str(TENANT_ID))],
        ids=["tenant-name", "tenant-missing"],
    )
    def test_update_creates_portal(self, client, db, tenant, expected_slug):
        db.execute.side_effect = [_result(), _result(scalar=tenant), _result()]

        async def _refresh(obj):
            obj.id = uuid.uuid4()
            obj.created_at = NOW
            obj.updated_at = NOW

        db.refresh.side_effect = _refresh

        resp = client.put("/api/v1/portal/settings", json={"portal_enabled": True, "portal_domain": "p.acme.com"})

        assert resp.status_code == 200
        created = db.add.call_args.args[0]
        assert isinstance(created, TenantPortal)
        assert created.tenant_id == TENANT_ID
        assert created.subdomain == expected_slug
        assert created.portal_enabled is True
        assert resp.json()["data"]["subdomain"] == expected_slug
        assert resp.json()["data"]["portal_domain"] == "p.acme.com"
        db.commit.assert_awaited_once()

    def test_update_rejects_invalid_color(self, client, db):
        resp = client.put("/api/v1/portal/settings", json={"branding_config": {"primary_color": "red"}})
        assert resp.status_code == 422
        db.commit.assert_not_called()
