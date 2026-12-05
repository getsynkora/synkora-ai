"""Coverage tests for the Slack app manifest controller."""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.agents.slack_manifest import (
    BOT_EVENTS,
    BOT_SCOPES,
    _build_manifest,
    _slugify,
    slack_manifest_router,
)
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id


class TestSlugify:
    def test_slugifies_names(self):
        assert _slugify("My  Cool_Agent!") == "my-cool-agent"
        assert _slugify("--Edge--") == "edge"

    def test_falls_back_when_nothing_is_left(self):
        assert _slugify("!!!") == "agent"


class TestBuildManifest:
    def test_defaults(self):
        manifest = _build_manifest("Bot", None)
        assert manifest["display_information"]["description"] == "AI agent"
        assert manifest["features"]["agent_view"] == {"agent_description": "AI agent"}
        assert manifest["oauth_config"]["scopes"]["bot"] == BOT_SCOPES
        assert manifest["settings"]["event_subscriptions"]["bot_events"] == BOT_EVENTS
        assert manifest["settings"]["socket_mode_enabled"] is True

    def test_truncates_to_slack_limits(self):
        manifest = _build_manifest("N" * 100, "d" * 400)
        assert len(manifest["display_information"]["name"]) == 35
        assert len(manifest["features"]["bot_user"]["display_name"]) == 80
        assert manifest["display_information"]["description"] == "d" * 77 + "..."
        assert manifest["features"]["agent_view"]["agent_description"] == "d" * 297 + "..."

    def test_suggested_prompts(self):
        prompts = [
            {"title": "One", "prompt": "Do one"},
            {"title": "Two", "description": "About two"},
            {"title": "Three"},
            {"prompt": "no title, skipped"},
            {"title": "Five, beyond the first four"},
        ]
        manifest = _build_manifest("Bot", "desc", prompts)
        assert manifest["features"]["agent_view"]["suggested_prompts"] == [
            {"title": "One", "message": "Do one"},
            {"title": "Two", "message": "About two"},
            {"title": "Three", "message": "Three"},
        ]

    def test_prompts_without_titles_are_omitted(self):
        manifest = _build_manifest("Bot", "desc", [{"prompt": "x"}])
        assert "suggested_prompts" not in manifest["features"]["agent_view"]


class TestDownloadEndpoint:
    @pytest.fixture
    def db(self):
        return AsyncMock()

    @pytest.fixture
    def client(self, db):
        app = FastAPI()
        app.include_router(slack_manifest_router)

        async def _db():
            yield db

        app.dependency_overrides[get_async_db] = _db
        app.dependency_overrides[get_current_account] = lambda: MagicMock(id=uuid.uuid4())
        app.dependency_overrides[get_current_tenant_id] = uuid.uuid4
        return TestClient(app)

    def test_not_found(self, client, db):
        res = MagicMock()
        res.scalar_one_or_none.return_value = None
        db.execute.return_value = res
        assert client.get(f"/{uuid.uuid4()}/slack-manifest").status_code == 404

    def test_download(self, client, db):
        res = MagicMock()
        res.scalar_one_or_none.return_value = SimpleNamespace(
            agent_name="Support Bot", description="Helps customers", suggestion_prompts=[{"title": "Hi"}]
        )
        db.execute.return_value = res
        resp = client.get(f"/{uuid.uuid4()}/slack-manifest")
        assert resp.status_code == 200
        assert resp.headers["content-disposition"] == 'attachment; filename="slack-manifest-support-bot.json"'
        manifest = json.loads(resp.text)
        assert manifest["display_information"]["name"] == "Support Bot"
        assert manifest["features"]["agent_view"]["suggested_prompts"] == [{"title": "Hi", "message": "Hi"}]
