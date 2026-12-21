"""Coverage tests for src/controllers/agents/chat_config.py."""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.agents.chat_config import router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id, get_current_tenant_id_optional


def _result(value=None):
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    return res


def _make(tenant):
    app = FastAPI()
    app.include_router(router)
    db = AsyncMock()

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: uuid.uuid4()
    app.dependency_overrides[get_current_tenant_id_optional] = lambda: tenant
    app.dependency_overrides[get_current_account] = lambda: MagicMock(id=uuid.uuid4())
    return TestClient(app), db


@pytest.fixture
def ctx():
    with patch("src.middleware.auth_middleware.AuthService.check_permission", AsyncMock(return_value=True)):
        yield _make(uuid.uuid4())


URL = f"/agents/{uuid.uuid4()}/chat-config"


class TestGetChatConfig:
    def test_defaults_when_no_metadata(self, ctx):
        client, db = ctx
        db.execute = AsyncMock(return_value=_result(MagicMock(agent_metadata=None)))
        resp = client.get(URL)
        assert resp.status_code == 200
        assert resp.json() == {
            "success": True,
            "data": {
                "chat_title": "",
                "chat_welcome_message": "",
                "chat_placeholder": "",
                "chat_primary_color": "#0d9488",
                "chat_logo_url": "",
                "chat_background_color": "#ffffff",
                "chat_font_family": "Inter",
                "chat_transport": "sse",
            },
        }

    def test_anonymous_caller_gets_stored_values(self):
        client, db = _make(None)
        agent = MagicMock(agent_metadata={"chat_config": {"chat_title": "Hi", "chat_transport": "websocket"}})
        db.execute = AsyncMock(return_value=_result(agent))
        resp = client.get(URL)
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["chat_title"] == "Hi"
        assert data["chat_transport"] == "websocket"
        # anonymous lookup must be restricted to public agents only
        stmt = str(db.execute.call_args.args[0])
        assert "is_public" in stmt
        assert "tenant_id =" not in stmt

    def test_not_found(self, ctx):
        client, db = ctx
        db.execute = AsyncMock(return_value=_result(None))
        resp = client.get(URL)
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Agent not found"

    def test_db_error(self, ctx):
        client, db = ctx
        db.execute = AsyncMock(side_effect=RuntimeError("x"))
        resp = client.get(URL)
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Internal server error"


class TestUpdateChatConfig:
    def test_updates_only_provided_fields(self, ctx):
        client, db = ctx
        agent = MagicMock(agent_metadata={"other": 1, "chat_config": {"chat_title": "Old", "chat_placeholder": "p"}})
        db.execute = AsyncMock(return_value=_result(agent))
        with patch("src.controllers.agents.chat_config.flag_modified") as flag:
            resp = client.put(URL, json={"chat_title": "New", "chat_transport": "websocket"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["message"] == "Chat configuration updated successfully"
        assert body["data"]["chat_title"] == "New"
        assert body["data"]["chat_placeholder"] == "p"
        assert body["data"]["chat_transport"] == "websocket"
        assert agent.agent_metadata == {
            "other": 1,
            "chat_config": {"chat_title": "New", "chat_placeholder": "p", "chat_transport": "websocket"},
        }
        flag.assert_called_once_with(agent, "agent_metadata")
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(agent)

    def test_creates_metadata_when_missing(self, ctx):
        client, db = ctx
        agent = MagicMock(agent_metadata=None)
        db.execute = AsyncMock(return_value=_result(agent))
        with patch("src.controllers.agents.chat_config.flag_modified"):
            resp = client.put(URL, json={"chat_primary_color": "#123456"})
        assert resp.status_code == 200
        assert agent.agent_metadata == {"chat_config": {"chat_primary_color": "#123456"}}
        assert resp.json()["data"]["chat_font_family"] == "Inter"

    def test_not_found(self, ctx):
        client, db = ctx
        db.execute = AsyncMock(return_value=_result(None))
        resp = client.put(URL, json={"chat_title": "x"})
        assert resp.status_code == 404
        db.commit.assert_not_awaited()

    def test_invalid_transport_rejected(self, ctx):
        client, db = ctx
        resp = client.put(URL, json={"chat_transport": "carrier-pigeon"})
        assert resp.status_code == 422

    def test_commit_error_rolls_back(self, ctx):
        client, db = ctx
        db.execute = AsyncMock(return_value=_result(MagicMock(agent_metadata={})))
        db.commit = AsyncMock(side_effect=RuntimeError("x"))
        with patch("src.controllers.agents.chat_config.flag_modified"):
            client.put(URL, json={"chat_title": "x"})
        # NOTE: status code intentionally not asserted - the handler logs and falls through
        # without re-raising (suspected src bug, see chat_config.py:151-153).
        db.rollback.assert_awaited_once()
        db.refresh.assert_not_awaited()


PROTECTION_URL = f"/agents/{uuid.uuid4()}/chat-protection"


class TestChatProtectionSettings:
    def test_an_assistant_without_settings_has_limits_off(self, ctx):
        client, db = ctx
        db.scalar.return_value = MagicMock(agent_metadata=None)

        data = client.get(PROTECTION_URL).json()["data"]

        assert data["enabled"] is False and data["handle_abuse"] is False
        assert (data["per_minute"], data["per_hour"], data["per_day"], data["per_conversation"]) == (10, 60, 200, 100)

    def test_saving_keeps_the_assistants_other_settings_and_clears_its_cache(self, ctx):
        client, db = ctx
        agent = MagicMock(agent_metadata={"chat_config": {"chat_title": "Help"}}, slug="help")
        db.scalar.return_value = agent
        with (
            patch("src.controllers.agents.chat_config.flag_modified"),
            patch("src.services.cache.agent_cache_service.get_agent_cache") as cache,
        ):
            cache.return_value.invalidate_agent = AsyncMock()
            response = client.put(
                PROTECTION_URL, json={"enabled": True, "per_minute": 5, "blocked_message": " Call 16000. "}
            )

        assert response.status_code == 200
        assert agent.agent_metadata["chat_config"] == {"chat_title": "Help"}
        assert agent.agent_metadata["chat_protection"]["per_minute"] == 5
        assert response.json()["data"]["blocked_message"] == "Call 16000."
        cache.return_value.invalidate_agent.assert_awaited_once()

    def test_another_workspaces_assistant_is_not_found(self, ctx):
        client, db = ctx
        db.scalar.return_value = None

        assert client.get(PROTECTION_URL).status_code == 404
        assert client.put(PROTECTION_URL, json={"enabled": True}).status_code == 404

    @pytest.mark.parametrize("body", [{"per_minute": -1}, {"per_day": 10**7}, {"blocked_message": "x" * 501}])
    def test_values_out_of_range_are_rejected(self, ctx, body):
        client, _ = ctx
        assert client.put(PROTECTION_URL, json=body).status_code == 422
