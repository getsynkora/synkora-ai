"""Coverage tests for the Telegram bots controller."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.config import settings as app_settings
from src.controllers import telegram_bots as tb
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id

TENANT_ID = uuid.uuid4()
TOKEN = "1234567890:" + "A" * 35


def _bot(**overrides):
    now = datetime(2025, 1, 1, tzinfo=UTC)
    data = {
        "id": uuid.uuid4(),
        "agent_id": uuid.uuid4(),
        "tenant_id": TENANT_ID,
        "bot_name": "Support Bot",
        "bot_username": "support_bot",
        "telegram_bot_id": 4242,
        "use_webhook": False,
        "is_active": True,
        "connection_status": "connected",
        "last_connected_at": now,
        "last_error": None,
        "created_at": now,
        "updated_at": now,
        "deleted_at": None,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


@pytest.fixture
def db():
    session = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = MagicMock()
    session.execute = AsyncMock(return_value=result)
    return session


@pytest.fixture
def manager():
    with patch.object(tb, "TelegramBotManager") as cls:
        cls.return_value = AsyncMock()
        yield cls.return_value


@pytest.fixture
def client(db, manager, monkeypatch):
    app = FastAPI()
    app.include_router(tb.router)
    app.include_router(tb.public_router)

    async def _db():
        yield db

    account = MagicMock()
    account.id = uuid.uuid4()
    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: TENANT_ID
    app.dependency_overrides[get_current_account] = lambda: account
    monkeypatch.setattr(tb, "telegram_webhook_rate_limiter", tb.TelegramWebhookRateLimiter())

    with patch("src.middleware.auth_middleware.AuthService.check_permission", new=AsyncMock(return_value=True)):
        yield TestClient(app, raise_server_exceptions=False)


class TestRateLimiter:
    def test_not_limited_then_minute_limit(self):
        limiter = tb.TelegramWebhookRateLimiter(requests_per_minute=2, requests_per_hour=100)
        assert limiter.is_rate_limited("k") == (False, "")
        limiter.record_request("k")
        limiter.record_request("k")
        limited, reason = limiter.is_rate_limited("k")
        assert limited is True
        assert "2 requests per minute" in reason

    def test_hour_limit(self):
        limiter = tb.TelegramWebhookRateLimiter(requests_per_minute=100, requests_per_hour=1)
        limiter.record_request("k")
        limited, reason = limiter.is_rate_limited("k")
        assert limited is True
        assert "1 requests per hour" in reason

    def test_cleanup_skipped_when_recent(self):
        limiter = tb.TelegramWebhookRateLimiter()
        limiter.minute_window["old"] = [0.0]
        limiter._cleanup_if_needed(limiter._last_cleanup + 10)
        assert "old" in limiter.minute_window

    def test_cleanup_drops_stale_and_keeps_fresh(self):
        limiter = tb.TelegramWebhookRateLimiter()
        now = limiter._last_cleanup + 301
        limiter.minute_window["stale"] = [now - 120]
        limiter.minute_window["fresh"] = [now - 5, now - 120]
        limiter.hour_window["stale"] = [now - 7200]
        limiter.hour_window["fresh"] = [now - 100]

        limiter._cleanup_if_needed(now)

        assert limiter._last_cleanup == now
        assert "stale" not in limiter.minute_window
        assert limiter.minute_window["fresh"] == [now - 5]
        assert "stale" not in limiter.hour_window
        assert limiter.hour_window["fresh"] == [now - 100]


class TestBotToResponse:
    def test_none_last_connected(self):
        resp = tb._bot_to_response(_bot(last_connected_at=None))
        assert resp.last_connected_at is None
        assert resp.bot_name == "Support Bot"
        assert resp.created_at.startswith("2025-01-01")


class TestCreate:
    def _body(self, agent_id=None):
        return {"agent_id": str(agent_id or uuid.uuid4()), "bot_name": "Bot", "bot_token": TOKEN}

    def test_success(self, client, manager):
        bot = _bot()
        manager.create_bot.return_value = bot
        agent_id = uuid.uuid4()

        resp = client.post("/telegram-bots", json=self._body(agent_id))

        assert resp.status_code == 200
        assert resp.json()["id"] == str(bot.id)
        kwargs = manager.create_bot.call_args.kwargs
        assert kwargs["agent_id"] == agent_id
        assert kwargs["tenant_id"] == TENANT_ID
        assert kwargs["bot_token"] == TOKEN
        assert kwargs["use_webhook"] is False

    def test_agent_not_found(self, client, db, manager):
        db.execute.return_value.scalar_one_or_none.return_value = None
        resp = client.post("/telegram-bots", json=self._body())
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Agent not found"
        manager.create_bot.assert_not_called()

    def test_value_error(self, client, manager):
        manager.create_bot.side_effect = ValueError("Invalid token")
        resp = client.post("/telegram-bots", json=self._body())
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid token"

    def test_unexpected_error(self, client, manager):
        manager.create_bot.side_effect = RuntimeError("boom")
        resp = client.post("/telegram-bots", json=self._body())
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to create Telegram bot"

    def test_forbidden_without_role(self, client, manager):
        with patch("src.middleware.auth_middleware.AuthService.check_permission", new=AsyncMock(return_value=False)):
            resp = client.post("/telegram-bots", json=self._body())
        assert resp.status_code == 403
        manager.create_bot.assert_not_called()


class TestValidateToken:
    def test_valid(self, client, manager):
        manager.validate_token.return_value = {"success": True, "message": "ok", "details": {"username": "b"}}
        resp = client.post("/telegram-bots/validate-token", json={"bot_token": TOKEN})
        assert resp.status_code == 200
        assert resp.json() == {"valid": True, "message": "ok", "bot_info": {"username": "b"}}
        manager.validate_token.assert_awaited_once_with(TOKEN)

    def test_invalid(self, client, manager):
        manager.validate_token.return_value = {"success": False, "message": "bad"}
        resp = client.post("/telegram-bots/validate-token", json={"bot_token": TOKEN})
        assert resp.json() == {"valid": False, "message": "bad", "bot_info": {}}

    def test_error(self, client, manager):
        manager.validate_token.side_effect = RuntimeError("net")
        resp = client.post("/telegram-bots/validate-token", json={"bot_token": TOKEN})
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to validate token"


class TestList:
    def test_list_with_filters(self, client, manager):
        manager.list_bots.return_value = [_bot(), _bot(bot_name="Other")]
        agent_id = uuid.uuid4()
        resp = client.get(f"/telegram-bots?agent_id={agent_id}&is_active=true")
        assert resp.status_code == 200
        assert [b["bot_name"] for b in resp.json()] == ["Support Bot", "Other"]
        manager.list_bots.assert_awaited_once_with(tenant_id=TENANT_ID, agent_id=agent_id, is_active=True)

    def test_list_no_filters(self, client, manager):
        manager.list_bots.return_value = []
        resp = client.get("/telegram-bots")
        assert resp.json() == []
        manager.list_bots.assert_awaited_once_with(tenant_id=TENANT_ID, agent_id=None, is_active=None)

    def test_list_error(self, client, manager):
        manager.list_bots.side_effect = RuntimeError("db")
        resp = client.get("/telegram-bots")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to list Telegram bots"


class TestGet:
    def test_success(self, client, manager):
        bot = _bot()
        manager.get_bot.return_value = bot
        resp = client.get(f"/telegram-bots/{bot.id}")
        assert resp.status_code == 200
        assert resp.json()["id"] == str(bot.id)

    @pytest.mark.parametrize(
        "bot",
        [None, _bot(tenant_id=uuid.uuid4()), _bot(deleted_at=datetime(2025, 1, 2, tzinfo=UTC))],
        ids=["missing", "other-tenant", "deleted"],
    )
    def test_not_found(self, client, manager, bot):
        manager.get_bot.return_value = bot
        resp = client.get(f"/telegram-bots/{uuid.uuid4()}")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Telegram bot not found"

    def test_error(self, client, manager):
        manager.get_bot.side_effect = RuntimeError("db")
        resp = client.get(f"/telegram-bots/{uuid.uuid4()}")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to get Telegram bot"


class TestUpdate:
    def test_success(self, client, manager):
        bot = _bot()
        manager.get_bot.return_value = bot
        manager.update_bot.return_value = _bot(id=bot.id, bot_name="Renamed", is_active=False)

        resp = client.put(f"/telegram-bots/{bot.id}", json={"bot_name": "Renamed", "is_active": False})

        assert resp.status_code == 200
        assert resp.json()["bot_name"] == "Renamed"
        kwargs = manager.update_bot.call_args.kwargs
        assert kwargs["bot_id"] == bot.id
        assert kwargs["bot_name"] == "Renamed"
        assert kwargs["is_active"] is False
        assert kwargs["bot_token"] is None

    def test_not_found(self, client, manager):
        manager.get_bot.return_value = None
        resp = client.put(f"/telegram-bots/{uuid.uuid4()}", json={"bot_name": "x"})
        assert resp.status_code == 404
        manager.update_bot.assert_not_called()

    def test_value_error(self, client, manager):
        manager.get_bot.return_value = _bot()
        manager.update_bot.side_effect = ValueError("bad token")
        resp = client.put(f"/telegram-bots/{uuid.uuid4()}", json={"bot_name": "x"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "bad token"

    def test_error(self, client, manager):
        manager.get_bot.return_value = _bot()
        manager.update_bot.side_effect = RuntimeError("db")
        resp = client.put(f"/telegram-bots/{uuid.uuid4()}", json={"bot_name": "x"})
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to update Telegram bot"


class TestDelete:
    def test_success(self, client, manager):
        bot = _bot()
        manager.get_bot.return_value = bot
        manager.delete_bot.return_value = True
        resp = client.delete(f"/telegram-bots/{bot.id}")
        assert resp.status_code == 200
        assert resp.json() == {"message": "Telegram bot deleted successfully"}
        manager.delete_bot.assert_awaited_once_with(bot.id)

    def test_not_found(self, client, manager):
        manager.get_bot.return_value = _bot(tenant_id=uuid.uuid4())
        resp = client.delete(f"/telegram-bots/{uuid.uuid4()}")
        assert resp.status_code == 404
        manager.delete_bot.assert_not_called()

    def test_delete_failed(self, client, manager):
        manager.get_bot.return_value = _bot()
        manager.delete_bot.return_value = False
        resp = client.delete(f"/telegram-bots/{uuid.uuid4()}")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to delete bot"

    def test_error(self, client, manager):
        manager.get_bot.side_effect = RuntimeError("db")
        resp = client.delete(f"/telegram-bots/{uuid.uuid4()}")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to delete Telegram bot"


class TestStart:
    def test_polling_success(self, client, manager):
        bot = _bot()
        manager.get_bot.return_value = bot
        manager.start_bot.return_value = True
        with patch.object(app_settings, "webhook_base_url", None):
            resp = client.post(f"/telegram-bots/{bot.id}/start")
        assert resp.status_code == 200
        assert resp.json() == {
            "message": "Telegram bot started successfully (polling mode)",
            "connection_status": "connected",
        }
        manager.start_bot.assert_awaited_once_with(bot.id, webhook_base_url=None)

    def test_webhook_success(self, client, manager):
        bot = _bot(use_webhook=True)
        manager.get_bot.return_value = bot
        manager.start_bot.return_value = True
        with patch.object(app_settings, "webhook_base_url", "https://hooks.example.com"):
            resp = client.post(f"/telegram-bots/{bot.id}/start")
        assert resp.status_code == 200
        assert "(webhook mode)" in resp.json()["message"]
        manager.start_bot.assert_awaited_once_with(bot.id, webhook_base_url="https://hooks.example.com")

    def test_webhook_requires_base_url(self, client, manager):
        manager.get_bot.return_value = _bot(use_webhook=True)
        with patch.object(app_settings, "webhook_base_url", None):
            resp = client.post(f"/telegram-bots/{uuid.uuid4()}/start")
        assert resp.status_code == 400
        assert "WEBHOOK_BASE_URL" in resp.json()["detail"]
        manager.start_bot.assert_not_called()

    def test_not_found(self, client, manager):
        manager.get_bot.return_value = None
        resp = client.post(f"/telegram-bots/{uuid.uuid4()}/start")
        assert resp.status_code == 404

    def test_start_failed(self, client, manager):
        manager.get_bot.return_value = _bot()
        manager.start_bot.return_value = False
        resp = client.post(f"/telegram-bots/{uuid.uuid4()}/start")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to start bot"

    def test_value_error(self, client, manager):
        manager.get_bot.return_value = _bot()
        manager.start_bot.side_effect = ValueError("already running")
        resp = client.post(f"/telegram-bots/{uuid.uuid4()}/start")
        assert resp.status_code == 400
        assert resp.json()["detail"] == "already running"

    def test_error(self, client, manager):
        manager.get_bot.return_value = _bot()
        manager.start_bot.side_effect = RuntimeError("x")
        resp = client.post(f"/telegram-bots/{uuid.uuid4()}/start")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to start Telegram bot"


class TestStopRestart:
    @pytest.mark.parametrize(
        ("action", "method", "status_value"),
        [("stop", "stop_bot", "disconnected"), ("restart", "restart_bot", "connected")],
    )
    def test_success(self, client, manager, action, method, status_value):
        bot = _bot()
        manager.get_bot.return_value = bot
        getattr(manager, method).return_value = True
        resp = client.post(f"/telegram-bots/{bot.id}/{action}")
        assert resp.status_code == 200
        assert resp.json()["connection_status"] == status_value
        getattr(manager, method).assert_awaited_once_with(bot.id)

    @pytest.mark.parametrize("action", ["stop", "restart"])
    def test_not_found(self, client, manager, action):
        manager.get_bot.return_value = None
        resp = client.post(f"/telegram-bots/{uuid.uuid4()}/{action}")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Telegram bot not found"

    @pytest.mark.parametrize(("action", "method"), [("stop", "stop_bot"), ("restart", "restart_bot")])
    def test_action_failed(self, client, manager, action, method):
        manager.get_bot.return_value = _bot()
        getattr(manager, method).return_value = False
        resp = client.post(f"/telegram-bots/{uuid.uuid4()}/{action}")
        assert resp.status_code == 500
        assert resp.json()["detail"] == f"Failed to {action} bot"

    @pytest.mark.parametrize(("action", "method"), [("stop", "stop_bot"), ("restart", "restart_bot")])
    def test_error(self, client, manager, action, method):
        manager.get_bot.return_value = _bot()
        getattr(manager, method).side_effect = RuntimeError("x")
        resp = client.post(f"/telegram-bots/{uuid.uuid4()}/{action}")
        assert resp.status_code == 500
        assert resp.json()["detail"] == f"Failed to {action} Telegram bot"


class TestStatus:
    def _status(self, bot):
        return {
            "bot_id": str(bot.id),
            "bot_name": bot.bot_name,
            "bot_username": bot.bot_username,
            "telegram_bot_id": bot.telegram_bot_id,
            "agent_id": str(bot.agent_id),
            "agent_name": "Agent",
            "use_webhook": False,
            "is_active": True,
            "connection_status": "connected",
            "is_running": True,
            "last_connected_at": None,
            "last_error": None,
            "created_at": "2025-01-01T00:00:00+00:00",
            "updated_at": "2025-01-01T00:00:00+00:00",
        }

    def test_success(self, client, manager):
        bot = _bot()
        manager.get_bot.return_value = bot
        manager.get_bot_status.return_value = self._status(bot)
        resp = client.get(f"/telegram-bots/{bot.id}/status")
        assert resp.status_code == 200
        assert resp.json()["is_running"] is True
        assert resp.json()["agent_name"] == "Agent"

    def test_not_found(self, client, manager):
        manager.get_bot.return_value = None
        resp = client.get(f"/telegram-bots/{uuid.uuid4()}/status")
        assert resp.status_code == 404

    def test_status_error_key(self, client, manager):
        manager.get_bot.return_value = _bot()
        manager.get_bot_status.return_value = {"error": "Bot vanished"}
        resp = client.get(f"/telegram-bots/{uuid.uuid4()}/status")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Bot vanished"

    def test_error(self, client, manager):
        manager.get_bot.return_value = _bot()
        manager.get_bot_status.side_effect = RuntimeError("x")
        resp = client.get(f"/telegram-bots/{uuid.uuid4()}/status")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to get bot status"


class TestWebhook:
    @pytest.fixture
    def service(self):
        with patch("src.services.telegram.telegram_webhook_service.TelegramWebhookService") as cls:
            svc = cls.return_value
            svc.verify_webhook_secret = MagicMock(return_value=True)
            svc.process_update = AsyncMock(return_value={"status": "queued"})
            yield svc

    def _url(self, bot_id=None):
        return f"/api/webhooks/telegram/{bot_id or uuid.uuid4()}"

    def test_success(self, client, db, service):
        bot = _bot(use_webhook=True)
        db.execute.return_value.scalar_one_or_none.return_value = bot

        resp = client.post(
            self._url(bot.id), json={"update_id": 1}, headers={"X-Telegram-Bot-Api-Secret-Token": "s3cret"}
        )

        assert resp.status_code == 200
        assert resp.json() == {"ok": True, "status": "queued"}
        service.verify_webhook_secret.assert_called_once_with(bot, "s3cret")
        service.process_update.assert_awaited_once_with(bot, {"update_id": 1})

    def test_rate_limited(self, client, db, monkeypatch):
        monkeypatch.setattr(tb, "telegram_webhook_rate_limiter", tb.TelegramWebhookRateLimiter(requests_per_minute=0))
        resp = client.post(self._url(), json={})
        assert resp.status_code == 429
        assert "requests per minute" in resp.json()["detail"]
        db.execute.assert_not_called()

    def test_invalid_bot_id(self, client):
        resp = client.post("/api/webhooks/telegram/not-a-uuid", json={})
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Invalid bot ID"

    def test_bot_not_found(self, client, db):
        db.execute.return_value.scalar_one_or_none.return_value = None
        resp = client.post(self._url(), json={})
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Bot not found"

    def test_inactive(self, client, db):
        db.execute.return_value.scalar_one_or_none.return_value = _bot(is_active=False, use_webhook=True)
        resp = client.post(self._url(), json={})
        assert resp.status_code == 403
        assert resp.json()["detail"] == "Bot is inactive"

    def test_not_webhook_mode(self, client, db):
        db.execute.return_value.scalar_one_or_none.return_value = _bot(use_webhook=False)
        resp = client.post(self._url(), json={})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Bot is not configured for webhooks"

    def test_invalid_secret(self, client, db, service):
        db.execute.return_value.scalar_one_or_none.return_value = _bot(use_webhook=True)
        service.verify_webhook_secret.return_value = False
        resp = client.post(self._url(), json={})
        assert resp.status_code == 401
        assert resp.json()["detail"] == "Invalid secret token"
        service.process_update.assert_not_called()

    def test_invalid_json(self, client, db, service):
        db.execute.return_value.scalar_one_or_none.return_value = _bot(use_webhook=True)
        resp = client.post(self._url(), content=b"{not json", headers={"Content-Type": "application/json"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid JSON body"
        service.process_update.assert_not_called()
