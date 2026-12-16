"""Unit tests for the agent public profile controller."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.agents import agent_public_profile as mod
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id


def _res(scalar=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = scalar
    return result


def _profile(**kw):
    base = {
        "id": uuid.uuid4(),
        "agent_id": uuid.uuid4(),
        "slug": "my-bot",
        "tagline": "Fast",
        "long_description": "Long",
        "hero_image_url": None,
        "preview_video_url": None,
        "gallery_images": [],
        "example_conversations": [],
        "creator_bio": None,
        "creator_display_name": None,
        "seo_title": "T",
        "seo_description": "D",
        "og_image_url": None,
        "cta_label": "Chat",
        "accent_color": "#fff",
        "is_published": False,
    }
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.fixture
def ctx():
    db = AsyncMock()
    tenant_id = uuid.uuid4()
    app = FastAPI()
    app.include_router(mod.router)
    app.include_router(mod.public_router)

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: tenant_id
    app.dependency_overrides[get_current_account] = lambda: SimpleNamespace(id=uuid.uuid4())

    with (
        patch("src.services.auth_service.AuthService.check_permission", new=AsyncMock(return_value=True)),
        patch.object(mod, "AgentPublicProfileService") as svc,
    ):
        svc.upsert_profile = AsyncMock()
        svc.publish_profile = AsyncMock()
        svc.increment_view_count = AsyncMock()
        svc.get_public_profile_full = AsyncMock()
        yield SimpleNamespace(client=TestClient(app), db=db, svc=svc, tenant_id=tenant_id)


class TestGetProfile:
    def test_agent_not_found(self, ctx):
        ctx.db.execute.side_effect = [_res(None)]
        resp = ctx.client.get("/bot/public-profile")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Agent not found"

    def test_profile_not_found(self, ctx):
        ctx.db.execute.side_effect = [_res(SimpleNamespace(id=uuid.uuid4())), _res(None)]
        resp = ctx.client.get("/bot/public-profile")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Public profile not found"

    def test_success(self, ctx):
        profile = _profile()
        ctx.db.execute.side_effect = [_res(SimpleNamespace(id=profile.agent_id)), _res(profile)]
        resp = ctx.client.get("/bot/public-profile")
        assert resp.status_code == 200
        data = resp.json()
        assert data["id"] == str(profile.id)
        assert data["slug"] == "my-bot"
        assert data["is_published"] is False


class TestUpsertProfile:
    def test_agent_not_found(self, ctx):
        ctx.db.execute.side_effect = [_res(None)]
        resp = ctx.client.put("/bot/public-profile", json={"tagline": "x"})
        assert resp.status_code == 404
        ctx.svc.upsert_profile.assert_not_awaited()

    def test_value_error_is_400(self, ctx):
        ctx.db.execute.side_effect = [_res(SimpleNamespace(id=uuid.uuid4()))]
        ctx.svc.upsert_profile.side_effect = ValueError("slug taken")
        resp = ctx.client.put("/bot/public-profile", json={"slug": "taken"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "slug taken"

    def test_success_passes_only_set_fields(self, ctx):
        agent = SimpleNamespace(id=uuid.uuid4())
        ctx.db.execute.side_effect = [_res(agent)]
        ctx.svc.upsert_profile.return_value = _profile(agent_id=agent.id, tagline="New")
        resp = ctx.client.put("/bot/public-profile", json={"tagline": "New"})
        assert resp.status_code == 200
        assert resp.json()["tagline"] == "New"
        assert resp.json()["agent_id"] == str(agent.id)
        kwargs = ctx.svc.upsert_profile.await_args.kwargs
        assert kwargs["data"] == {"tagline": "New"}
        assert kwargs["agent_id"] == agent.id
        assert kwargs["tenant_id"] == ctx.tenant_id


class TestPublishProfile:
    def test_agent_not_found(self, ctx):
        ctx.db.execute.side_effect = [_res(None)]
        assert ctx.client.post("/bot/public-profile/publish").status_code == 404

    def test_value_error_is_400(self, ctx):
        ctx.db.execute.side_effect = [_res(SimpleNamespace(id=uuid.uuid4()))]
        ctx.svc.publish_profile.side_effect = ValueError("no profile")
        resp = ctx.client.post("/bot/public-profile/publish")
        assert resp.status_code == 400
        assert resp.json()["detail"] == "no profile"

    def test_success(self, ctx):
        ctx.db.execute.side_effect = [_res(SimpleNamespace(id=uuid.uuid4()))]
        ctx.svc.publish_profile.return_value = _profile(is_published=True)
        resp = ctx.client.post("/bot/public-profile/publish")
        assert resp.status_code == 200
        assert resp.json() == {"slug": "my-bot", "is_published": True}


class TestPublishedProfile:
    def test_not_found(self, ctx):
        ctx.svc.get_public_profile_full.return_value = None
        resp = ctx.client.get("/api/public/agents/missing")
        assert resp.status_code == 404
        ctx.svc.increment_view_count.assert_not_awaited()

    def test_full_payload(self, ctx):
        agent = SimpleNamespace(
            id=uuid.uuid4(), agent_name="Bot", description="d", category="sales", tags=["a"], is_public=True
        )
        pricing = SimpleNamespace(
            pricing_model="per_session",
            session_credits=5,
            daily_credits=None,
            weekly_credits=None,
            monthly_subscription_credits=None,
            trial_messages=None,
        )
        creator = SimpleNamespace(display_name="Ann", bio="hi")
        ctx.svc.get_public_profile_full.return_value = {
            "profile": _profile(),
            "agent": agent,
            "pricing": pricing,
            "creator": creator,
        }
        resp = ctx.client.get("/api/public/agents/my-bot")
        assert resp.status_code == 200
        data = resp.json()
        assert data["agent"] == {
            "id": str(agent.id),
            "agent_name": "Bot",
            "description": "d",
            "category": "sales",
            "tags": ["a"],
        }
        assert data["pricing"]["model"] == "per_session"
        assert data["pricing"]["trial_messages"] == 0
        assert data["creator"] == {"display_name": "Ann", "bio": "hi"}

    def test_minimal_payload(self, ctx):
        agent = SimpleNamespace(
            id=uuid.uuid4(), agent_name="Bot", description=None, category=None, tags=[], is_public=True
        )
        ctx.svc.get_public_profile_full.return_value = {
            "profile": _profile(),
            "agent": agent,
            "pricing": None,
            "creator": None,
        }
        data = ctx.client.get("/api/public/agents/my-bot").json()
        assert data["slug"] == "my-bot"
        assert data["pricing"] is None
        assert data["creator"] is None

    @pytest.mark.parametrize("agent", [None, SimpleNamespace(id=uuid.uuid4(), is_public=False)])
    def test_private_or_missing_agent_is_not_served(self, ctx, agent):
        ctx.svc.get_public_profile_full.return_value = {
            "profile": _profile(),
            "agent": agent,
            "pricing": None,
            "creator": None,
        }
        assert ctx.client.get("/api/public/agents/my-bot").status_code == 404
        ctx.svc.increment_view_count.assert_not_awaited()
