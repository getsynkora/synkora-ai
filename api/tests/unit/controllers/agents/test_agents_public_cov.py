"""Coverage tests for the public agents (marketplace) controller."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.agents import public as mod
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_optional_account

NOW = datetime(2026, 1, 1, tzinfo=UTC)
AGENT_ID = uuid.uuid4()
ACCOUNT_ID = uuid.uuid4()


def _one(value):
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    return res


def _many(values):
    res = MagicMock()
    res.scalars.return_value.all.return_value = values
    return res


def _agent(**kw):
    defaults = {
        "id": AGENT_ID,
        "agent_name": "Helper",
        "description": "desc",
        "avatar": None,
        "category": "productivity",
        "tags": None,
        "likes_count": 2,
        "dislikes_count": 1,
        "usage_count": 10,
        "llm_config": {"model": "gpt-4o", "provider": "openai"},
        "created_at": NOW,
        "allow_subscriptions": True,
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


@pytest.fixture
def db():
    session = AsyncMock()
    session.add = MagicMock()
    return session


@pytest.fixture
def app(db):
    application = FastAPI()
    application.include_router(mod.agents_public_router)

    async def _db():
        yield db

    account = SimpleNamespace(id=ACCOUNT_ID)
    application.dependency_overrides[get_async_db] = _db
    application.dependency_overrides[get_current_account] = lambda: account
    application.dependency_overrides[get_optional_account] = lambda: account
    return application


@pytest.fixture
def client(app):
    return TestClient(app)


class TestGetAvatarUrl:
    def test_passthrough_values(self):
        assert mod.get_avatar_url(None) is None
        assert mod.get_avatar_url("https://cdn/x.png") == "https://cdn/x.png"
        assert mod.get_avatar_url("emoji") == "emoji"

    def test_presigns_s3_keys(self):
        with patch.object(mod, "S3StorageService") as s3:
            s3.return_value.generate_presigned_url.return_value = "https://signed"
            assert mod.get_avatar_url("s3://bucket/key.png") == "https://signed"
            s3.return_value.generate_presigned_url.assert_called_once_with("s3://bucket/key.png", expiration=86400 * 7)

    def test_presign_failure_returns_none(self):
        with patch.object(mod, "S3StorageService", side_effect=RuntimeError("no creds")):
            assert mod.get_avatar_url("avatars/key.png") is None


class TestListPublicAgents:
    @pytest.mark.parametrize("sort_by", ["popular", "recent", "name", "rating"])
    def test_lists_agents_with_pricing_and_slug(self, client, db, sort_by):
        agent = _agent()
        count = MagicMock()
        count.scalar.return_value = 1
        pricing = SimpleNamespace(
            agent_id=AGENT_ID,
            pricing_model="FREE",
            credits_per_use=0,
            session_credits=None,
            daily_credits=None,
            weekly_credits=None,
            monthly_subscription_credits=None,
            trial_messages=None,
        )
        db.execute.side_effect = [
            count,
            _many([agent]),
            [SimpleNamespace(agent_id=AGENT_ID, slug="helper")],
            _many([pricing]),
        ]

        resp = client.get("/public", params={"sort_by": sort_by, "category": "productivity", "search": "help"})

        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["total"] == 1
        item = data["agents"][0]
        assert item["id"] == str(AGENT_ID)
        assert item["slug"] == "helper"
        assert item["tags"] == []
        assert item["model_name"] == "gpt-4o"
        assert item["pricing"]["is_free"] is True
        assert item["pricing"]["trial_messages"] == 0

    def test_agent_without_pricing(self, client, db):
        count = MagicMock()
        count.scalar.return_value = 1
        db.execute.side_effect = [count, _many([_agent(llm_config={})]), [], _many([])]
        item = client.get("/public").json()["data"]["agents"][0]
        assert item["pricing"] is None
        assert item["slug"] is None
        assert item["model_name"] == "Unknown Model"
        assert item["provider"] == "Unknown"

    def test_error(self, client, db):
        db.execute.side_effect = RuntimeError("db down")
        resp = client.get("/public")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to list public agents"


class TestPublicAgentDetails:
    def test_invalid_id(self, client):
        assert client.get("/public/nope").status_code == 400

    def test_not_found(self, client, db):
        db.execute.return_value = _one(None)
        assert client.get(f"/public/{AGENT_ID}").status_code == 404

    def test_details_with_user_rating(self, client, db):
        agent = _agent()
        tool = SimpleNamespace(tool_name="web_search", config={"description": "Search"})
        db.execute.side_effect = [_one(agent), _many([tool]), _one(SimpleNamespace(rating="like"))]
        resp = client.get(f"/public/{AGENT_ID}")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["tools"] == [{"name": "web_search", "description": "Search"}]
        assert data["user_rating"] == "like"
        assert data["usage_count"] == 11
        assert agent.usage_count == 11
        db.commit.assert_awaited_once()

    def test_details_anonymous(self, app, db):
        app.dependency_overrides[get_optional_account] = lambda: None
        db.execute.side_effect = [_one(_agent()), _many([])]
        data = TestClient(app).get(f"/public/{AGENT_ID}").json()["data"]
        assert data["user_rating"] is None
        assert data["tools"] == []
        assert db.execute.await_count == 2

    def test_error(self, client, db):
        db.execute.side_effect = RuntimeError("db down")
        assert client.get(f"/public/{AGENT_ID}").status_code == 500


class TestRateAgent:
    URL = f"/public/{AGENT_ID}/rate"

    def test_validation(self, client, db):
        assert client.post(self.URL, json={"rating": "meh"}).status_code == 400
        assert client.post("/public/nope/rate", json={"rating": "like"}).status_code == 400
        db.execute.return_value = _one(None)
        assert client.post(self.URL, json={"rating": "like"}).status_code == 404

    @pytest.mark.parametrize("rating,likes,dislikes", [("like", 3, 1), ("dislike", 2, 2)])
    def test_new_rating(self, client, db, rating, likes, dislikes):
        agent = _agent()
        db.execute.side_effect = [_one(agent), _one(None)]
        # A user_id in the body must be ignored in favour of the signed-in account
        resp = client.post(self.URL, json={"rating": rating, "user_id": "someone-else"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["message"] == "Rating added successfully"
        assert body["data"]["likes_count"] == likes
        assert body["data"]["dislikes_count"] == dislikes
        added = db.add.call_args.args[0]
        assert added.user_id == str(ACCOUNT_ID)
        assert added.rating == rating
        db.refresh.assert_awaited_once_with(agent)

    @pytest.mark.parametrize(
        "old,new,likes,dislikes", [("like", "dislike", 1, 2), ("dislike", "like", 3, 0), ("like", "like", 2, 1)]
    )
    def test_update_existing_rating(self, client, db, old, new, likes, dislikes):
        existing = SimpleNamespace(rating=old)
        db.execute.side_effect = [_one(_agent()), _one(existing)]
        resp = client.post(self.URL, json={"rating": new})
        body = resp.json()
        assert body["message"] == "Rating updated successfully"
        assert existing.rating == new
        assert body["data"]["likes_count"] == likes
        assert body["data"]["dislikes_count"] == dislikes
        db.add.assert_not_called()

    def test_error_rolls_back(self, client, db):
        db.execute.side_effect = RuntimeError("db down")
        resp = client.post(self.URL, json={"rating": "like"})
        assert resp.status_code == 500
        db.rollback.assert_awaited_once()


class TestRemoveRating:
    URL = f"/public/{AGENT_ID}/rate"

    def test_validation(self, client, db):
        assert client.delete("/public/nope/rate").status_code == 400
        db.execute.return_value = _one(None)
        assert client.delete(self.URL).status_code == 404

    def test_rating_not_found(self, client, db):
        db.execute.side_effect = [_one(_agent()), _one(None)]
        resp = client.delete(self.URL)
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Rating not found"

    @pytest.mark.parametrize("rating,likes,dislikes", [("like", 1, 1), ("dislike", 2, 0)])
    def test_removes_rating(self, client, db, rating, likes, dislikes):
        existing = SimpleNamespace(rating=rating)
        db.execute.side_effect = [_one(_agent()), _one(existing)]
        resp = client.delete(self.URL)
        assert resp.status_code == 200
        assert resp.json()["data"] == {"agent_id": str(AGENT_ID), "likes_count": likes, "dislikes_count": dislikes}
        db.delete.assert_awaited_once_with(existing)
        db.commit.assert_awaited_once()

    def test_error_rolls_back(self, client, db):
        db.execute.side_effect = RuntimeError("db down")
        assert client.delete(self.URL).status_code == 500
        db.rollback.assert_awaited_once()
