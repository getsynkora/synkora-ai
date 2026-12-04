"""Coverage for the Slack Event Mode webhook controller: rate limiting, background processing, event routing."""

import json
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers import slack_webhooks
from src.core.database import get_async_db

SIG = {"X-Slack-Request-Timestamp": "1234567890", "X-Slack-Signature": "v0=abc"}


@pytest.fixture(autouse=True)
def clean_rate_limit_cache(monkeypatch):
    monkeypatch.setattr(slack_webhooks, "_rate_limit_cache", {})


class TestCheckRateLimit:
    def test_requests_within_limits_are_recorded(self):
        assert slack_webhooks._check_rate_limit("bot") is True
        assert slack_webhooks._check_rate_limit("bot") is True
        assert len(slack_webhooks._rate_limit_cache["bot"]) == 2

    def test_per_minute_limit(self):
        assert slack_webhooks._check_rate_limit("bot", max_per_minute=2) is True
        assert slack_webhooks._check_rate_limit("bot", max_per_minute=2) is True
        assert slack_webhooks._check_rate_limit("bot", max_per_minute=2) is False
        assert len(slack_webhooks._rate_limit_cache["bot"]) == 2  # the refused request is not recorded

    def test_per_hour_limit_counts_older_requests(self):
        now = time.time()
        slack_webhooks._rate_limit_cache["bot"] = [now - 600, now - 900]
        assert slack_webhooks._check_rate_limit("bot", max_per_minute=60, max_per_hour=2) is False

    def test_entries_older_than_an_hour_are_dropped(self):
        slack_webhooks._rate_limit_cache["bot"] = [time.time() - 7200]
        assert slack_webhooks._check_rate_limit("bot", max_per_hour=1) is True
        assert len(slack_webhooks._rate_limit_cache["bot"]) == 1

    def test_stale_bots_are_evicted_when_the_cache_grows_too_large(self):
        now = time.time()
        cache = {f"stale-{i}": [now - 7200] for i in range(10001)}
        cache["fresh"] = [now - 10, now - 7200]
        slack_webhooks._rate_limit_cache = cache
        assert slack_webhooks._check_rate_limit("new-bot") is True
        assert set(slack_webhooks._rate_limit_cache) == {"fresh", "new-bot"}
        assert len(slack_webhooks._rate_limit_cache["fresh"]) == 1


def _session_factory(db):
    @asynccontextmanager
    async def session():
        yield db

    return lambda: session


class TestBackgroundProcessing:
    @pytest.fixture
    def db(self, monkeypatch):
        session = AsyncMock()
        monkeypatch.setattr(slack_webhooks, "get_async_session_factory", _session_factory(session))
        return session

    async def test_event_for_unknown_bot_is_dropped(self, db):
        db.get.return_value = None
        with patch.object(slack_webhooks, "SlackEventService") as service_cls:
            await slack_webhooks._process_event_background(uuid4(), {"type": "event_callback"})
        service_cls.assert_not_called()

    async def test_event_is_processed_with_a_shared_agent_manager(self, db):
        bot, payload, bot_id = SimpleNamespace(id=uuid4()), {"type": "event_callback"}, uuid4()
        db.get.return_value = bot
        with (
            patch.object(slack_webhooks, "SlackEventService") as service_cls,
            patch("src.services.agents.agent_manager.AgentManager") as manager_cls,
        ):
            service_cls.return_value.process_event = AsyncMock()
            await slack_webhooks._process_event_background(bot_id, payload)
        db.get.assert_awaited_once_with(slack_webhooks.SlackBot, bot_id)
        service_cls.assert_called_once_with(db, manager_cls.return_value)
        service_cls.return_value.process_event.assert_awaited_once_with(bot, payload)

    async def test_event_processing_errors_are_swallowed(self, db):
        db.get.return_value = SimpleNamespace(id=uuid4())
        with (
            patch.object(slack_webhooks, "SlackEventService") as service_cls,
            patch("src.services.agents.agent_manager.AgentManager"),
        ):
            service_cls.return_value.process_event = AsyncMock(side_effect=RuntimeError("slack down"))
            result = await slack_webhooks._process_event_background(uuid4(), {})
        assert result is None
        service_cls.return_value.process_event.assert_awaited_once()

    async def test_interaction_for_unknown_bot_is_dropped(self, db):
        db.get.return_value = None
        with patch.object(slack_webhooks, "SlackEventService") as service_cls:
            await slack_webhooks._process_interaction_background(uuid4(), {"type": "block_actions"})
        service_cls.assert_not_called()

    async def test_interaction_is_processed(self, db):
        bot, payload = SimpleNamespace(id=uuid4()), {"type": "block_actions"}
        db.get.return_value = bot
        with patch.object(slack_webhooks, "SlackEventService") as service_cls:
            service_cls.return_value.process_interaction = AsyncMock()
            await slack_webhooks._process_interaction_background(uuid4(), payload)
        service_cls.assert_called_once_with(db)
        service_cls.return_value.process_interaction.assert_awaited_once_with(bot, payload)

    async def test_interaction_errors_are_swallowed(self, db):
        db.get.return_value = SimpleNamespace(id=uuid4())
        with patch.object(slack_webhooks, "SlackEventService") as service_cls:
            service_cls.return_value.process_interaction = AsyncMock(side_effect=RuntimeError("boom"))
            result = await slack_webhooks._process_interaction_background(uuid4(), {})
        assert result is None
        service_cls.return_value.process_interaction.assert_awaited_once()


@pytest.fixture
def bot():
    return SimpleNamespace(id=uuid4(), deleted_at=None, is_active=True, is_event_mode=True, connection_mode="event")


@pytest.fixture
def db(bot):
    session = AsyncMock()
    session.get = AsyncMock(return_value=bot)
    return session


@pytest.fixture
def service():
    with patch.object(slack_webhooks, "SlackEventService") as cls:
        instance = MagicMock()
        instance.verify_request.return_value = True
        instance.handle_url_verification = AsyncMock(return_value={"challenge": "abc"})
        cls.return_value = instance
        yield instance


@pytest.fixture
def client(db, service):
    app = FastAPI()
    app.include_router(slack_webhooks.public_router)

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    return TestClient(app)


def _events_url(bot):
    return f"/api/webhooks/slack/{bot.id}/events"


class TestHandleSlackEvent:
    def test_unknown_bot(self, client, db, bot):
        db.get.return_value = None
        resp = client.post(_events_url(bot), json={"type": "event_callback"})
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Slack bot not found"

    def test_deleted_bot(self, client, bot):
        bot.deleted_at = "2026-01-01"
        resp = client.post(_events_url(bot), json={"type": "event_callback"})
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Slack bot has been deleted"

    def test_inactive_bot(self, client, bot):
        bot.is_active = False
        resp = client.post(_events_url(bot), json={"type": "event_callback"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Slack bot is not active"

    def test_socket_mode_bot(self, client, bot):
        bot.is_event_mode = False
        resp = client.post(_events_url(bot), json={"type": "event_callback"})
        assert resp.status_code == 400
        assert "Socket Mode" in resp.json()["detail"]

    def test_rate_limited(self, client, bot, service):
        with patch.object(slack_webhooks, "_check_rate_limit", return_value=False) as check:
            resp = client.post(_events_url(bot), json={"type": "event_callback"})
        assert resp.status_code == 429
        check.assert_called_once_with(str(bot.id))
        service.verify_request.assert_not_called()

    def test_invalid_json(self, client, bot):
        resp = client.post(_events_url(bot), content=b"{nope", headers={"Content-Type": "application/json"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid JSON payload"

    def test_url_verification_returns_the_challenge(self, client, bot, service):
        payload = {"type": "url_verification", "challenge": "abc"}
        resp = client.post(_events_url(bot), json=payload, headers=SIG)
        assert resp.status_code == 200
        assert resp.json() == {"challenge": "abc"}
        service.handle_url_verification.assert_awaited_once_with(payload)
        args = service.verify_request.call_args.args
        assert args[0] is bot
        assert json.loads(args[1]) == payload
        assert args[2:] == ("1234567890", "v0=abc")

    def test_url_verification_with_bad_signature(self, client, bot, service):
        service.verify_request.return_value = False
        resp = client.post(_events_url(bot), json={"type": "url_verification", "challenge": "abc"}, headers=SIG)
        assert resp.status_code == 401
        service.handle_url_verification.assert_not_called()

    def test_event_callback_is_acked_and_processed_in_background(self, client, bot):
        payload = {"type": "event_callback", "event": {"type": "message"}}
        with patch.object(slack_webhooks, "_process_event_background", new_callable=AsyncMock) as process:
            resp = client.post(_events_url(bot), json=payload, headers=SIG)
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}
        process.assert_called_once_with(bot.id, payload)

    def test_event_callback_with_bad_signature(self, client, bot, service):
        service.verify_request.return_value = False
        with patch.object(slack_webhooks, "_process_event_background", new_callable=AsyncMock) as process:
            resp = client.post(_events_url(bot), json={"type": "event_callback"}, headers=SIG)
        assert resp.status_code == 401
        assert resp.json()["detail"] == "Invalid signature"
        process.assert_not_called()

    def test_unknown_event_type_is_acked_without_processing(self, client, bot, service):
        with patch.object(slack_webhooks, "_process_event_background", new_callable=AsyncMock) as process:
            resp = client.post(_events_url(bot), json={"type": "app_rate_limited"}, headers=SIG)
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}
        process.assert_not_called()
        service.verify_request.assert_not_called()


class TestInteractions:
    FORM = {"Content-Type": "application/x-www-form-urlencoded", **SIG}

    def test_missing_payload_field(self, client, bot, service):
        resp = client.post(_events_url(bot), content="other=1", headers=self.FORM)
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Missing payload field"
        service.verify_request.assert_not_called()

    def test_bad_signature(self, client, bot, service):
        service.verify_request.return_value = False
        with patch.object(slack_webhooks, "_process_interaction_background", new_callable=AsyncMock) as process:
            resp = client.post(_events_url(bot), content="payload=%7B%7D", headers=self.FORM)
        assert resp.status_code == 401
        process.assert_not_called()

    def test_payload_that_is_not_json(self, client, bot):
        with patch.object(slack_webhooks, "_process_interaction_background", new_callable=AsyncMock) as process:
            resp = client.post(_events_url(bot), content="payload=not-json", headers=self.FORM)
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid interaction payload"
        process.assert_not_called()


class TestHealth:
    def test_unknown_bot(self, client, db, bot):
        db.get.return_value = None
        resp = client.get(f"/api/webhooks/slack/{bot.id}/health")
        assert resp.status_code == 404

    def test_socket_mode_bot_has_no_webhook(self, client, bot):
        bot.is_event_mode = False
        resp = client.get(f"/api/webhooks/slack/{bot.id}/health")
        assert resp.status_code == 400
        assert resp.json()["detail"] == "This bot is not configured for Event Mode"

    def test_healthy(self, client, bot):
        resp = client.get(f"/api/webhooks/slack/{bot.id}/health")
        assert resp.status_code == 200
        assert resp.json() == {
            "status": "healthy",
            "bot_id": str(bot.id),
            "connection_mode": "event",
            "is_active": True,
        }
