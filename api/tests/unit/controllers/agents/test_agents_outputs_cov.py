"""Coverage tests for the agent output configuration controller."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.agents import outputs as mod
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.services.auth_service import AuthService

TENANT_ID = uuid.uuid4()
AGENT_ID = uuid.uuid4()
OUTPUT_ID = uuid.uuid4()
BOT_ID = uuid.uuid4()
BASE = f"/{AGENT_ID}/outputs"
ONE = f"{BASE}/{OUTPUT_ID}"


def _one(value):
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    return res


def _many(values):
    res = MagicMock()
    res.scalars.return_value.all.return_value = values
    return res


def _config_dict(**kw):
    data = {
        "id": str(OUTPUT_ID),
        "agent_id": str(AGENT_ID),
        "tenant_id": str(TENANT_ID),
        "name": "Slack alerts",
        "description": None,
        "provider": "slack",
        "oauth_app_id": None,
        "slack_bot_id": None,
        "config": {"channel": "#alerts"},
        "conditions": None,
        "output_template": None,
        "is_enabled": True,
        "send_on_webhook_trigger": True,
        "send_on_chat_completion": False,
        "retry_on_failure": True,
        "max_retries": 3,
        "created_at": "2026-01-01T00:00:00",
        "updated_at": "2026-01-01T00:00:00",
    }
    data.update(kw)
    return data


def _config(provider="slack", **kw):
    cfg = MagicMock()
    cfg.provider = provider
    cfg.to_dict.side_effect = lambda include_stats=False: _config_dict(
        stats={"total": 0} if include_stats else None, **kw
    )
    return cfg


def _delivery_dict():
    return {
        "id": str(uuid.uuid4()),
        "output_config_id": str(OUTPUT_ID),
        "agent_id": str(AGENT_ID),
        "webhook_event_id": None,
        "status": "failed",
        "provider": "slack",
        "formatted_output": "hello",
        "attempt_count": 1,
        "error_message": "timeout",
        "provider_message_id": None,
        "created_at": "2026-01-01T00:00:00",
        "delivered_at": None,
    }


@pytest.fixture
def db():
    session = AsyncMock()
    session.add = MagicMock()
    return session


@pytest.fixture
def client(db, monkeypatch):
    app = FastAPI()
    app.include_router(mod.router)

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_account] = lambda: MagicMock(id=uuid.uuid4())
    app.dependency_overrides[get_current_tenant_id] = lambda: TENANT_ID
    monkeypatch.setattr(AuthService, "check_permission", AsyncMock(return_value=True))
    return TestClient(app)


class TestListOutputConfigs:
    def test_by_uuid_with_stats(self, client, db):
        db.execute.side_effect = [_one(SimpleNamespace(id=AGENT_ID)), _many([_config()])]
        resp = client.get(BASE, params={"include_stats": "true"})
        assert resp.status_code == 200
        body = resp.json()
        assert len(body) == 1
        assert body[0]["stats"] == {"total": 0}
        assert body[0]["provider"] == "slack"

    def test_by_slug_without_stats(self, client, db):
        db.execute.side_effect = [_one(SimpleNamespace(id=AGENT_ID)), _many([_config()])]
        resp = client.get("/my-agent/outputs")
        assert resp.status_code == 200
        assert resp.json()[0]["stats"] is None

    def test_agent_not_found(self, client, db):
        db.execute.return_value = _one(None)
        assert client.get(BASE).status_code == 404
        assert client.get("/my-agent/outputs").status_code == 404


class TestCreateOutputConfig:
    BODY = {"name": "Slack alerts", "provider": "slack", "config": {"channel": "#alerts"}}

    def test_agent_not_found(self, client, db):
        db.execute.return_value = _one(None)
        assert client.post(BASE, json=self.BODY).status_code == 404
        assert client.post("/my-agent/outputs", json=self.BODY).status_code == 404

    def test_oauth_app_not_found(self, client, db):
        db.execute.side_effect = [_one(SimpleNamespace(id=AGENT_ID)), _one(None)]
        resp = client.post(BASE, json={**self.BODY, "oauth_app_id": 7})
        assert resp.status_code == 404
        assert resp.json()["detail"] == "OAuth app not found"

    def test_oauth_provider_mismatch(self, client, db):
        db.execute.side_effect = [_one(SimpleNamespace(id=AGENT_ID)), _one(SimpleNamespace(provider="Gmail"))]
        resp = client.post(BASE, json={**self.BODY, "oauth_app_id": 7})
        assert resp.status_code == 400
        assert "doesn't match" in resp.json()["detail"]

    def test_invalid_slack_bot_id(self, client, db):
        db.execute.return_value = _one(SimpleNamespace(id=AGENT_ID))
        resp = client.post(BASE, json={**self.BODY, "slack_bot_id": "nope"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid slack_bot_id format"

    def test_slack_bot_not_found(self, client, db):
        db.execute.side_effect = [_one(SimpleNamespace(id=AGENT_ID)), _one(None)]
        resp = client.post(BASE, json={**self.BODY, "slack_bot_id": str(BOT_ID)})
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Slack bot not found"

    def test_creates_config(self, client, db):
        db.execute.side_effect = [
            _one(SimpleNamespace(id=AGENT_ID)),
            _one(SimpleNamespace(provider="Slack")),
            _one(SimpleNamespace(id=BOT_ID)),
        ]
        with patch.object(mod, "AgentOutputConfig") as model:
            model.return_value = _config(oauth_app_id=7, slack_bot_id=str(BOT_ID))
            resp = client.post(BASE, json={**self.BODY, "oauth_app_id": 7, "slack_bot_id": str(BOT_ID)})

        assert resp.status_code == 201
        assert resp.json()["slack_bot_id"] == str(BOT_ID)
        kwargs = model.call_args.kwargs
        assert kwargs["tenant_id"] == TENANT_ID
        assert kwargs["slack_bot_id"] == BOT_ID
        assert kwargs["name"] == "Slack alerts"
        assert kwargs["max_retries"] == 3
        db.add.assert_called_once_with(model.return_value)
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(model.return_value)


class TestGetOutputConfig:
    def test_found_with_stats(self, client, db):
        db.execute.return_value = _one(_config())
        resp = client.get(ONE, params={"include_stats": "true"})
        assert resp.status_code == 200
        assert resp.json()["stats"] == {"total": 0}

    def test_not_found(self, client, db):
        db.execute.return_value = _one(None)
        assert client.get(ONE).status_code == 404


class TestUpdateOutputConfig:
    def test_not_found(self, client, db):
        db.execute.return_value = _one(None)
        assert client.patch(ONE, json={"name": "x"}).status_code == 404

    def test_oauth_app_unavailable(self, client, db):
        db.execute.return_value = _one(_config())
        db.scalar.return_value = None
        resp = client.patch(ONE, json={"oauth_app_id": 9})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "OAuth app is unavailable in this tenant"

    def test_oauth_provider_mismatch(self, client, db):
        db.execute.return_value = _one(_config())
        db.scalar.return_value = SimpleNamespace(provider="Gmail")
        resp = client.patch(ONE, json={"oauth_app_id": 9})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "OAuth app provider does not match output provider"

    def test_invalid_slack_bot_id(self, client, db):
        db.execute.return_value = _one(_config())
        resp = client.patch(ONE, json={"slack_bot_id": "nope"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid slack_bot_id format"

    def test_slack_bot_unavailable(self, client, db):
        db.execute.return_value = _one(_config())
        db.scalar.return_value = None
        resp = client.patch(ONE, json={"slack_bot_id": str(BOT_ID)})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Slack bot is unavailable in this tenant"

    def test_updates_fields_and_bot(self, client, db):
        cfg = _config()
        db.execute.return_value = _one(cfg)
        db.scalar.side_effect = [SimpleNamespace(provider="Slack"), SimpleNamespace(id=BOT_ID)]
        resp = client.patch(ONE, json={"name": "Renamed", "oauth_app_id": 9, "slack_bot_id": str(BOT_ID)})
        assert resp.status_code == 200
        assert cfg.name == "Renamed"
        assert cfg.oauth_app_id == 9
        assert cfg.slack_bot_id == BOT_ID
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(cfg)

    def test_clears_slack_bot(self, client, db):
        cfg = _config()
        cfg.slack_bot_id = BOT_ID
        db.execute.return_value = _one(cfg)
        resp = client.patch(ONE, json={"slack_bot_id": None, "is_enabled": False})
        assert resp.status_code == 200
        assert cfg.slack_bot_id is None
        assert cfg.is_enabled is False


class TestDeleteOutputConfig:
    def test_deletes(self, client, db):
        cfg = _config()
        db.execute.return_value = _one(cfg)
        resp = client.delete(ONE)
        assert resp.status_code == 204
        db.delete.assert_awaited_once_with(cfg)
        db.commit.assert_awaited_once()

    def test_not_found(self, client, db):
        db.execute.return_value = _one(None)
        assert client.delete(ONE).status_code == 404
        db.delete.assert_not_awaited()


class TestDeliveries:
    def test_list(self, client, db):
        delivery = MagicMock()
        delivery.to_dict.return_value = _delivery_dict()
        db.execute.side_effect = [_one(_config()), _many([delivery])]
        resp = client.get(f"{ONE}/deliveries", params={"limit": 5, "offset": 0})
        assert resp.status_code == 200
        assert resp.json()[0]["error_message"] == "timeout"

    def test_list_config_not_found(self, client, db):
        db.execute.return_value = _one(None)
        assert client.get(f"{ONE}/deliveries").status_code == 404

    def test_retry(self, client, db):
        delivery_id = uuid.uuid4()
        url = f"{ONE}/deliveries/{delivery_id}/retry"

        db.execute.return_value = _one(None)
        assert client.post(url).status_code == 404

        db.execute.return_value = _one(_config())
        with patch.object(mod, "AgentOutputService") as service_cls:
            delivery = MagicMock()
            delivery.to_dict.return_value = _delivery_dict()
            service_cls.return_value.retry_failed_delivery = AsyncMock(return_value=delivery)
            resp = client.post(url)
            assert resp.status_code == 200
            assert resp.json()["status"] == "failed"
            service_cls.return_value.retry_failed_delivery.assert_awaited_once_with(delivery_id, tenant_id=TENANT_ID)

            service_cls.return_value.retry_failed_delivery.side_effect = ValueError("Delivery is not failed")
            resp = client.post(url)
            assert resp.status_code == 400
            assert resp.json()["detail"] == "Delivery is not failed"
