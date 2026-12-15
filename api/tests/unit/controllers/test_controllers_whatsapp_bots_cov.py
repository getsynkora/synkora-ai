"""Additional coverage tests for the WhatsApp bots controller (device-link/QR flow, error paths)."""

import asyncio
import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import src.controllers.whatsapp_bots as wa_mod
from src.controllers.whatsapp_bots import (
    UpdateWhatsAppBotRequest,
    _apply_security_settings,
    _process_webhook_background,
    stream_qr_session,
    whatsapp_router,
)
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.models.whatsapp_bot import WhatsAppBot
from src.services.auth_service import AuthService

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def res(one=None, items=None):
    r = MagicMock()
    r.scalar_one_or_none.return_value = one
    r.scalars.return_value.all.return_value = items or []
    return r


@pytest.fixture(autouse=True)
def admin_role(monkeypatch):
    check = AsyncMock(return_value=True)
    monkeypatch.setattr(AuthService, "check_permission", check)
    return check


@pytest.fixture
def db():
    mock_db = AsyncMock()
    mock_db.add = MagicMock()
    return mock_db


@pytest.fixture
def tenant_id():
    return uuid.uuid4()


@pytest.fixture
def client(db, tenant_id):
    app = FastAPI()
    app.include_router(whatsapp_router)

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: tenant_id
    app.dependency_overrides[get_current_account] = lambda: MagicMock(id=uuid.uuid4())
    return TestClient(app)


@pytest.fixture
def web(monkeypatch):
    """The WhatsApp Web (QR) session service."""
    service = MagicMock()
    service.start_session = AsyncMock()
    service.stop_session = AsyncMock()
    service.session_belongs_to.return_value = True
    service.get_status.return_value = "connected"
    service.get_phone_number.return_value = "+15550001"
    service.get_session_data.return_value = "raw-session"
    monkeypatch.setattr(wa_mod, "WhatsAppWebService", service)
    return service


@pytest.fixture
def deployment(monkeypatch):
    """The bot worker pool, reached through Redis."""
    instance = MagicMock()
    instance.activate_whatsapp_bot = AsyncMock()
    instance.deactivate_whatsapp_bot = AsyncMock()
    cls = MagicMock(return_value=instance)
    monkeypatch.setattr("src.services.bot_worker.bot_deployment_service.BotDeploymentService", cls)
    monkeypatch.setattr("src.config.redis.get_redis", MagicMock(return_value="redis-client"))
    return SimpleNamespace(cls=cls, instance=instance)


def _bot(**values):
    base = {
        "id": uuid.uuid4(),
        "bot_name": "Support line",
        "access_token": "enc-old",
        "verify_token": "saved-token",
        "webhook_url": None,
        "is_active": True,
        "app_secret": None,
        "identity_widget_id": None,
        "identity_token_url": None,
        "identity_token_headers": None,
        "connection_type": "device_link",
        "connection_status": "connected",
        "session_data": "enc-session",
        "linked_phone_number": "+15550001",
        "updated_at": NOW,
        "created_at": NOW,
    }
    base.update(values)
    return SimpleNamespace(**base)


# ── _apply_security_settings ────────────────────────────────────────────────────


class TestApplySecuritySettings:
    async def test_blank_widget_id_clears_the_identity_widget(self, db):
        bot = _bot(identity_widget_id=uuid.uuid4())
        await _apply_security_settings(bot, UpdateWhatsAppBotRequest(identity_widget_id="  "), uuid.uuid4(), db)

        assert bot.identity_widget_id is None
        db.execute.assert_not_awaited()

    async def test_malformed_widget_id(self, db):
        with pytest.raises(HTTPException) as exc:
            await _apply_security_settings(
                _bot(), UpdateWhatsAppBotRequest(identity_widget_id="nope"), uuid.uuid4(), db
            )

        assert exc.value.status_code == 400
        assert exc.value.detail == "Invalid identity widget ID"

    async def test_widget_of_another_tenant_is_not_found(self, db):
        db.execute.return_value = res(one=None)
        bot = _bot()
        with pytest.raises(HTTPException) as exc:
            await _apply_security_settings(
                bot, UpdateWhatsAppBotRequest(identity_widget_id=str(uuid.uuid4())), uuid.uuid4(), db
            )

        assert exc.value.status_code == 404
        assert bot.identity_widget_id is None

    @pytest.mark.parametrize("url", ["ftp://example.com/token", "https://user:pw@example.com/token"])
    async def test_token_url_must_be_plain_http(self, db, url):
        bot = _bot()
        with pytest.raises(HTTPException) as exc:
            await _apply_security_settings(bot, UpdateWhatsAppBotRequest(identity_token_url=url), uuid.uuid4(), db)

        assert exc.value.status_code == 400
        assert "identity_token_url" in exc.value.detail
        assert bot.identity_token_url is None


# ── CRUD failure paths ──────────────────────────────────────────────────────────


class TestCrudErrors:
    def test_create_db_failure_rolls_back(self, client, db):
        db.execute.side_effect = RuntimeError("boom")
        response = client.post(
            "/whatsapp-bots",
            json={
                "agent_id": str(uuid.uuid4()),
                "bot_name": "B",
                "phone_number_id": "1",
                "business_account_id": "2",
                "access_token": "t",
            },
        )

        assert response.status_code == 500
        assert response.json()["detail"] == "Failed to create WhatsApp bot"
        db.rollback.assert_awaited_once()

    def test_list_db_failure(self, client, db):
        db.execute.side_effect = RuntimeError("boom")
        response = client.get("/whatsapp-bots")

        assert response.status_code == 500
        assert response.json()["detail"] == "Failed to list WhatsApp bots"

    def test_get_db_failure(self, client, db):
        db.execute.side_effect = RuntimeError("boom")
        response = client.get(f"/whatsapp-bots/{uuid.uuid4()}")

        assert response.status_code == 500
        assert response.json()["detail"] == "Failed to get WhatsApp bot details"

    @pytest.mark.parametrize(("method", "suffix"), [("put", ""), ("delete", ""), ("post", "/unlink")])
    def test_invalid_bot_id(self, client, method, suffix):
        kwargs = {"json": {}} if method == "put" else {}
        response = getattr(client, method)(f"/whatsapp-bots/not-a-uuid{suffix}", **kwargs)

        assert response.status_code == 400
        assert response.json()["detail"] == "Invalid bot ID format"

    @pytest.mark.parametrize(
        ("method", "suffix", "detail"),
        [
            ("put", "", "Failed to update WhatsApp bot"),
            ("delete", "", "Failed to delete WhatsApp bot"),
            ("post", "/unlink", "Failed to unlink WhatsApp bot"),
        ],
    )
    def test_db_failure_rolls_back(self, client, db, method, suffix, detail):
        db.execute.side_effect = RuntimeError("boom")
        kwargs = {"json": {}} if method == "put" else {}
        response = getattr(client, method)(f"/whatsapp-bots/{uuid.uuid4()}{suffix}", **kwargs)

        assert response.status_code == 500
        assert response.json()["detail"] == detail
        db.rollback.assert_awaited_once()

    def test_update_applies_verify_token_webhook_url_and_active_flag(self, client, db):
        bot = _bot()
        db.execute.return_value = res(one=bot)
        response = client.put(
            f"/whatsapp-bots/{bot.id}",
            json={"verify_token": "  fresh-token ", "webhook_url": "https://hooks.example/wa", "is_active": False},
        )

        assert response.status_code == 200
        assert bot.verify_token == "fresh-token"
        assert bot.webhook_url == "https://hooks.example/wa"
        assert bot.is_active is False
        assert bot.access_token == "enc-old"
        assert response.json()["data"]["is_active"] is False
        db.commit.assert_awaited_once()


# ── device-link unlink ──────────────────────────────────────────────────────────


class TestUnlink:
    def test_bot_not_found(self, client, db):
        db.execute.return_value = res(one=None)
        response = client.post(f"/whatsapp-bots/{uuid.uuid4()}/unlink")

        assert response.status_code == 404
        assert response.json()["detail"] == "WhatsApp bot not found"

    def test_cloud_api_bot_cannot_be_unlinked(self, client, db):
        bot = _bot(connection_type="cloud_api")
        db.execute.return_value = res(one=bot)
        response = client.post(f"/whatsapp-bots/{bot.id}/unlink")

        assert response.status_code == 400
        assert response.json()["detail"] == "Only device_link bots can be unlinked"
        assert bot.session_data == "enc-session"
        db.commit.assert_not_awaited()

    def test_unlink_stops_worker_and_clears_session(self, client, db, deployment):
        bot = _bot()
        db.execute.return_value = res(one=bot)
        response = client.post(f"/whatsapp-bots/{bot.id}/unlink")

        assert response.status_code == 200
        assert response.json()["message"] == "WhatsApp bot 'Support line' unlinked successfully"
        deployment.cls.assert_called_once_with(db, "redis-client")
        deployment.instance.deactivate_whatsapp_bot.assert_awaited_once_with(bot.id)
        assert (bot.session_data, bot.linked_phone_number) == (None, None)
        assert (bot.is_active, bot.connection_status) == (False, "disconnected")
        db.commit.assert_awaited_once()

    def test_unlink_still_clears_session_when_worker_pool_is_down(self, client, db, deployment):
        deployment.instance.deactivate_whatsapp_bot.side_effect = RuntimeError("redis down")
        bot = _bot()
        db.execute.return_value = res(one=bot)
        response = client.post(f"/whatsapp-bots/{bot.id}/unlink")

        assert response.status_code == 200
        assert bot.session_data is None
        assert bot.is_active is False
        db.commit.assert_awaited_once()


# ── QR linking ──────────────────────────────────────────────────────────────────


class TestStartQrSession:
    def test_starts_a_session_for_the_tenant(self, client, db, web, tenant_id):
        db.execute.return_value = res(one=MagicMock())
        response = client.post("/whatsapp-bots/qr/start", json={"agent_id": str(uuid.uuid4()), "bot_name": "B"})

        assert response.status_code == 200
        session_id = response.json()["data"]["session_id"]
        assert uuid.UUID(session_id)
        web.start_session.assert_awaited_once_with(session_id, tenant_id=str(tenant_id))

    def test_agent_not_found(self, client, db, web):
        db.execute.return_value = res(one=None)
        response = client.post("/whatsapp-bots/qr/start", json={"agent_id": str(uuid.uuid4()), "bot_name": "B"})

        assert response.status_code == 404
        web.start_session.assert_not_awaited()

    def test_invalid_agent_id(self, client, web):
        response = client.post("/whatsapp-bots/qr/start", json={"agent_id": "nope", "bot_name": "B"})

        assert response.status_code == 400
        assert response.json()["detail"] == "Invalid agent ID format"

    def test_bridge_unavailable_is_503(self, client, db, web):
        db.execute.return_value = res(one=MagicMock())
        web.start_session.side_effect = RuntimeError("WhatsApp bridge is not installed")
        response = client.post("/whatsapp-bots/qr/start", json={"agent_id": str(uuid.uuid4()), "bot_name": "B"})

        assert response.status_code == 503
        assert response.json()["detail"] == "WhatsApp bridge is not installed"

    def test_unexpected_failure_is_500(self, client, db, web):
        db.execute.side_effect = OSError("boom")
        response = client.post("/whatsapp-bots/qr/start", json={"agent_id": str(uuid.uuid4()), "bot_name": "B"})

        assert response.status_code == 500
        assert response.json()["detail"] == "Failed to start QR session"


async def _stream_events(session_id="sess-1"):
    response = await stream_qr_session(session_id)
    assert response.media_type == "text/event-stream"
    events = []
    async for chunk in response.body_iterator:
        events.append(json.loads(chunk.split("data: ", 1)[1]))
    return events


class TestStreamQrSession:
    @pytest.fixture
    def no_sleep(self, monkeypatch):
        sleep = AsyncMock()
        monkeypatch.setattr(wa_mod.asyncio, "sleep", sleep)
        # These tests cover the event generator; the open-once claim has its own tests.
        monkeypatch.setattr(wa_mod, "_claim_qr_stream", lambda _session_id: True)
        return sleep

    async def test_unknown_session(self, web, no_sleep):
        web.get_status.return_value = "not_found"

        events = await _stream_events()

        assert events == [{"type": "error", "message": "Session not found or expired"}]
        no_sleep.assert_not_awaited()

    async def test_qr_updates_then_scanning_then_connected(self, web, no_sleep):
        web.get_status.side_effect = ["pending", "qr_ready", "qr_ready", "qr_ready", "scanning", "connected"]
        web.get_qr_data.side_effect = [None, "qr-1", "qr-1", "qr-2"]

        events = await _stream_events("sess-9")

        assert events == [
            {"type": "qr", "qr_data": "qr-1"},  # the unchanged code is not sent twice
            {"type": "qr", "qr_data": "qr-2"},
            {"type": "status", "status": "scanning"},
            {"type": "connected", "phone_number": "+15550001"},
        ]
        web.get_phone_number.assert_called_once_with("sess-9")
        assert no_sleep.await_count == 5

    async def test_disconnected_session(self, web, no_sleep):
        web.get_status.return_value = "disconnected"

        assert await _stream_events() == [{"type": "error", "message": "Session disconnected"}]

    async def test_times_out_after_five_minutes(self, web, no_sleep):
        web.get_status.return_value = "pending"
        web.get_qr_data.return_value = None

        events = await _stream_events()

        assert events == [{"type": "error", "message": "QR linking timed out. Please try again."}]
        assert no_sleep.await_count == 150  # 300 seconds in 2-second steps
        no_sleep.assert_awaited_with(2)

    async def test_client_disconnect_stops_the_session(self, web, no_sleep):
        web.get_status.return_value = "scanning"
        no_sleep.side_effect = asyncio.CancelledError()

        events = await _stream_events("sess-3")

        assert events == [{"type": "status", "status": "scanning"}]
        web.stop_session.assert_awaited_once_with("sess-3")


class TestSaveQrBot:
    BODY = {"bot_name": "Linked phone"}

    def _save(self, client, agent_id=None):
        return client.post(
            "/whatsapp-bots/qr/sess-1/save", json={**self.BODY, "agent_id": agent_id or str(uuid.uuid4())}
        )

    def test_session_of_another_tenant(self, client, web, tenant_id):
        web.session_belongs_to.return_value = False
        response = self._save(client)

        assert response.status_code == 404
        assert response.json()["detail"] == "QR session not found"
        web.session_belongs_to.assert_called_once_with("sess-1", tenant_id)

    def test_session_not_connected_yet(self, client, web):
        web.get_status.return_value = "scanning"
        response = self._save(client)

        assert response.status_code == 400
        assert response.json()["detail"] == "Session is not connected (current status: scanning)"

    def test_invalid_agent_id(self, client, web):
        response = self._save(client, agent_id="nope")

        assert response.status_code == 400
        assert response.json()["detail"] == "Invalid agent ID format"

    def test_agent_not_found(self, client, db, web):
        db.execute.return_value = res(one=None)
        response = self._save(client)

        assert response.status_code == 404
        db.add.assert_not_called()
        web.stop_session.assert_not_awaited()

    @pytest.fixture
    def saved(self, db):
        db.execute.return_value = res(one=SimpleNamespace(agent_name="Muse"))

        def _refresh(bot):
            bot.id = uuid.uuid4()
            bot.created_at = NOW

        db.refresh.side_effect = _refresh

    def test_saves_encrypted_session_and_activates_the_bot(self, client, db, web, deployment, saved, tenant_id):
        agent_id = str(uuid.uuid4())
        with patch.object(wa_mod, "encrypt_value", side_effect=lambda v: f"enc({v})"):
            response = self._save(client, agent_id=agent_id)

        assert response.status_code == 201
        bot = db.add.call_args.args[0]
        assert isinstance(bot, WhatsAppBot)
        assert (str(bot.agent_id), bot.tenant_id, bot.bot_name) == (agent_id, tenant_id, "Linked phone")
        assert (bot.connection_type, bot.connection_status) == ("device_link", "connected")
        assert bot.session_data == "enc(raw-session)"
        assert bot.linked_phone_number == "+15550001"
        web.stop_session.assert_awaited_once_with("sess-1")
        deployment.instance.activate_whatsapp_bot.assert_awaited_once_with(bot.id)
        data = response.json()["data"]
        assert data["bot_id"] == str(bot.id)
        assert data["agent_name"] == "Muse"
        assert data["linked_phone_number"] == "+15550001"
        assert data["created_at"] == NOW.isoformat()

    def test_bot_is_saved_even_when_activation_fails(self, client, db, web, deployment, saved):
        web.get_session_data.return_value = None
        deployment.instance.activate_whatsapp_bot.side_effect = RuntimeError("no workers")
        response = self._save(client)

        assert response.status_code == 201
        assert db.add.call_args.args[0].session_data is None
        db.commit.assert_awaited_once()
        db.rollback.assert_not_awaited()

    def test_db_failure_rolls_back(self, client, db, web):
        db.execute.side_effect = RuntimeError("boom")
        response = self._save(client)

        assert response.status_code == 500
        assert response.json()["detail"] == "Failed to save WhatsApp bot"
        db.rollback.assert_awaited_once()
        web.stop_session.assert_not_awaited()


class TestCancelQrSession:
    def test_cancels_own_session(self, client, web, tenant_id):
        response = client.delete("/whatsapp-bots/qr/sess-1")

        assert response.status_code == 200
        assert response.json()["message"] == "QR session cancelled"
        web.session_belongs_to.assert_called_once_with("sess-1", tenant_id)
        web.stop_session.assert_awaited_once_with("sess-1")

    def test_session_of_another_tenant(self, client, web):
        web.session_belongs_to.return_value = False
        response = client.delete("/whatsapp-bots/qr/sess-1")

        assert response.status_code == 404
        web.stop_session.assert_not_awaited()


# ── webhooks ────────────────────────────────────────────────────────────────────


class TestWebhooks:
    def test_verification_failure_in_the_service_is_500(self, client):
        service = MagicMock()
        service.verify_webhook = AsyncMock(side_effect=RuntimeError("db down"))
        with patch.object(wa_mod, "WhatsAppWebhookService", return_value=service):
            response = client.get(
                f"/whatsapp-bots/{uuid.uuid4()}/webhook?hub.mode=subscribe&hub.verify_token=t&hub.challenge=42"
            )

        assert response.status_code == 500
        assert response.json()["detail"] == "Webhook verification failed"
        assert service.verify_webhook.await_args.kwargs["challenge"] == "42"

    def test_payload_that_is_not_an_object_is_refused(self, client, db):
        db.get.return_value = None
        response = client.post(
            f"/whatsapp-bots/{uuid.uuid4()}/webhook", content=b"[1, 2]", headers={"Content-Type": "application/json"}
        )

        assert response.status_code == 400
        assert response.json()["detail"] == "Invalid payload"


class TestProcessWebhookBackground:
    @pytest.fixture
    def session(self, monkeypatch, db):
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=db)
        ctx.__aexit__ = AsyncMock(return_value=False)
        monkeypatch.setattr(wa_mod, "get_async_session_factory", MagicMock(return_value=MagicMock(return_value=ctx)))
        return ctx

    async def test_hands_the_payload_to_the_webhook_service(self, session, db):
        bot_id = uuid.uuid4()
        service = MagicMock()
        service.handle_webhook = AsyncMock()
        with patch.object(wa_mod, "WhatsAppWebhookService", return_value=service) as cls:
            await _process_webhook_background(bot_id, {"entry": []}, signature_verified=True)

        cls.assert_called_once_with(db)
        service.handle_webhook.assert_awaited_once_with(bot_id, {"entry": []}, signature_verified=True)
        session.__aexit__.assert_awaited_once()

    async def test_processing_failure_does_not_escape_the_task(self, session):
        service = MagicMock()
        service.handle_webhook = AsyncMock(side_effect=RuntimeError("agent crashed"))
        with patch.object(wa_mod, "WhatsAppWebhookService", return_value=service):
            assert await _process_webhook_background(uuid.uuid4(), {}) is None

        service.handle_webhook.assert_awaited_once()
        session.__aexit__.assert_awaited_once()
