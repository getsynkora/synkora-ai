"""WhatsApp webhook: platform app-secret fallback, HITL refused on unsigned webhooks, QR session tenant binding."""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.whatsapp import whatsapp_webhook_service as svc
from src.services.whatsapp.whatsapp_web_service import WhatsAppWebService

PHONE = "15551234567"


class FakeRedis:
    def __init__(self, store=None):
        self.store = dict(store or {})

    async def get(self, key):
        return self.store.get(key)

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.store:
            return None
        self.store[key] = value
        return True

    async def delete(self, key):
        self.store.pop(key, None)


def _bot(**kw):
    defaults = {
        "id": uuid.uuid4(),
        "tenant_id": uuid.uuid4(),
        "agent_id": uuid.uuid4(),
        "app_secret": None,
        "deleted_at": None,
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


def test_resolve_app_secret_prefers_bot_then_platform():
    settings = SimpleNamespace(whatsapp_app_secret=None, meta_app_secret="platform")
    with patch("src.config.settings.settings", settings):
        assert svc.resolve_app_secret(_bot()) == "platform"
        with patch.object(svc, "decrypt_value", lambda v: "bot-" + v):
            assert svc.resolve_app_secret(_bot(app_secret="x")) == "bot-x"
    with patch("src.config.settings.settings", SimpleNamespace(whatsapp_app_secret=None, meta_app_secret=None)):
        assert svc.resolve_app_secret(_bot()) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("verified", [False, True])
async def test_hitl_reply_requires_signed_webhook(verified):
    bot = _bot()
    approval_id = str(uuid.uuid4())
    redis = FakeRedis({f"hitl:whatsapp:{bot.id}:{PHONE}": approval_id})
    service = svc.WhatsAppWebhookService(MagicMock())
    service.signature_verified = verified
    service._send_message = AsyncMock()
    approval = MagicMock()
    approval.parse_reply.return_value = "approve"
    approval.handle_reply = AsyncMock()
    with patch("src.services.human_approval_service.HumanApprovalService", return_value=approval):
        await service._answer(bot, PHONE, "wamid.1", "YES", {"message_type": "text"}, redis)

    if verified:
        approval.handle_reply.assert_awaited_once()
    else:
        approval.handle_reply.assert_not_awaited()
        assert service._send_message.await_args.args[2] == svc.UNVERIFIED_APPROVAL_TEXT
        assert redis.store  # the pending approval is left for the dashboard


@pytest.mark.asyncio
async def test_handle_webhook_skips_deleted_bot():
    bot = _bot(is_active=True, deleted_at="2026-01-01")
    db = MagicMock()
    db.get = AsyncMock(return_value=bot)
    service = svc.WhatsAppWebhookService(db)
    service._process_message = AsyncMock()
    payload = {"entry": [{"changes": [{"value": {"messages": [{"from": PHONE, "id": "m1"}]}}]}]}
    await service.handle_webhook(bot.id, payload, signature_verified=True)
    service._process_message.assert_not_awaited()


def _client(bot):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.controllers import whatsapp_bots
    from src.core.database import get_async_db

    db = MagicMock()
    db.get = AsyncMock(return_value=bot)
    app = FastAPI()
    app.include_router(whatsapp_bots.whatsapp_router)
    app.dependency_overrides[get_async_db] = lambda: db
    return TestClient(app), whatsapp_bots


def test_platform_secret_verifies_legacy_bot_and_mismatch_is_unsigned_not_refused():
    """A bot on the customer's own Meta app is not signed with the platform secret: it must keep working."""
    bot = _bot(is_active=True, identity_widget_id=None, identity_token_url=None)
    client, ctrl = _client(bot)
    body = json.dumps({"entry": []}).encode()
    with (
        patch("src.config.settings.settings", SimpleNamespace(whatsapp_app_secret="plat", meta_app_secret=None)),
        patch.object(ctrl, "unsigned_webhook_allowed", AsyncMock(return_value=True)),
        patch.object(ctrl, "_process_webhook_background", AsyncMock()) as bg,
    ):
        for headers in ({}, {"X-Hub-Signature-256": "sha256=" + "0" * 64}):
            assert client.post(f"/whatsapp-bots/{bot.id}/webhook", content=body, headers=headers).status_code == 200
            assert bg.call_args.kwargs["signature_verified"] is False
        import hashlib
        import hmac

        sig = "sha256=" + hmac.new(b"plat", body, hashlib.sha256).hexdigest()
        resp = client.post(f"/whatsapp-bots/{bot.id}/webhook", content=body, headers={"X-Hub-Signature-256": sig})
        assert resp.status_code == 200
    assert bg.call_args.kwargs["signature_verified"] is True


def test_legacy_bot_without_any_secret_still_processes_unverified():
    bot = _bot(is_active=True, identity_widget_id=None, identity_token_url=None)
    client, ctrl = _client(bot)
    with (
        patch("src.config.settings.settings", SimpleNamespace(whatsapp_app_secret=None, meta_app_secret=None)),
        patch.object(ctrl, "unsigned_webhook_allowed", AsyncMock(return_value=True)),
        patch.object(ctrl, "_process_webhook_background", AsyncMock()) as bg,
    ):
        resp = client.post(f"/whatsapp-bots/{bot.id}/webhook", content=b'{"entry": []}')
    assert resp.status_code == 200
    assert bg.call_args.kwargs["signature_verified"] is False


def test_qr_session_belongs_to_starting_tenant():
    tenant = uuid.uuid4()
    with patch.object(
        WhatsAppWebService, "_redis_read", return_value={"status": "connected", "tenant_id": str(tenant)}
    ):
        assert WhatsAppWebService.session_belongs_to("s", tenant)
        assert not WhatsAppWebService.session_belongs_to("s", uuid.uuid4())
    with patch.object(WhatsAppWebService, "_redis_read", return_value={"status": "connected"}):
        assert not WhatsAppWebService.session_belongs_to("s", tenant)
    with patch.object(WhatsAppWebService, "_redis_read", return_value=None):
        assert not WhatsAppWebService.session_belongs_to("s", tenant)
