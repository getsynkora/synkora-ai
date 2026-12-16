"""Telegram webhook secrets, Recall signing-tenant binding, phone number ownership, Slack agent tenant check."""

import base64
import hashlib
import hmac
import json
import time
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from src.services.telegram import telegram_webhook_service as tg

# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------


def test_telegram_legacy_bot_without_secret_still_accepted():
    service = tg.TelegramWebhookService(MagicMock())
    assert service.verify_webhook_secret(SimpleNamespace(id=uuid.uuid4(), webhook_secret=None), None) is True


def test_telegram_secret_compared():
    service = tg.TelegramWebhookService(MagicMock())
    bot = SimpleNamespace(id=uuid.uuid4(), webhook_secret="enc")
    with patch.object(tg, "decrypt_value", return_value="s3cret"):
        assert service.verify_webhook_secret(bot, "s3cret")
        assert not service.verify_webhook_secret(bot, "wrong")
        assert not service.verify_webhook_secret(bot, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("set_webhook_fails", [False, True])
async def test_setup_webhook_generates_and_registers_secret(set_webhook_fails):
    db = MagicMock()
    db.commit = AsyncMock()
    bot_row = SimpleNamespace(
        id=uuid.uuid4(),
        bot_name="b",
        bot_token="enc",
        bot_username="b",
        telegram_bot_id=1,
        webhook_secret=None,
        webhook_url=None,
    )
    fake_bot = MagicMock()
    fake_bot.get_me = AsyncMock(return_value=SimpleNamespace(username="b", id=1))
    fake_bot.set_webhook = AsyncMock(side_effect=RuntimeError("down") if set_webhook_fails else None)
    with (
        patch.object(tg, "Bot", return_value=fake_bot),
        patch.object(tg, "decrypt_value", return_value="token"),
        patch.object(tg, "encrypt_value", side_effect=lambda v: "enc:" + v),
    ):
        ok = await tg.TelegramWebhookService(db).setup_webhook(bot_row, "https://api.example.com")

    sent_secret = fake_bot.set_webhook.await_args.kwargs["secret_token"]
    assert sent_secret and len(sent_secret) >= 32
    if set_webhook_fails:
        assert ok is False
        assert bot_row.webhook_secret is None  # Telegram didn't take it, so don't start demanding it
    else:
        assert ok is True
        assert bot_row.webhook_secret == "enc:" + sent_secret


@pytest.mark.asyncio
async def test_create_bot_generates_secret_when_none_given():
    from src.services.telegram import telegram_bot_manager as mgr_mod

    db = MagicMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    with patch.object(mgr_mod, "BotDeploymentService", MagicMock()), patch.object(mgr_mod, "get_redis", MagicMock()):
        manager = mgr_mod.TelegramBotManager(db)
    with (
        patch.object(mgr_mod.TelegramAuth, "validate_token", AsyncMock(return_value={"success": True})),
        patch.object(mgr_mod, "encrypt_value", side_effect=lambda v: "enc:" + v),
    ):
        bot = await manager.create_bot(
            agent_id=uuid.uuid4(), tenant_id=uuid.uuid4(), bot_name="b", bot_token="1:abc", use_webhook=True
        )
    assert bot.webhook_secret.startswith("enc:") and len(bot.webhook_secret) > 36


# ---------------------------------------------------------------------------
# Recall
# ---------------------------------------------------------------------------

SECRET = "whsec_" + base64.b64encode(b"tenant-secret").decode()


def _recall_request(agent_id):
    body = json.dumps(
        {"event": "bot.status_change", "data": {"bot": {"id": "b1", "metadata": {"synkora_agent_id": agent_id}}}}
    ).encode()
    ts = str(int(time.time()))
    sig = base64.b64encode(hmac.new(b"tenant-secret", f"m1.{ts}.".encode() + body, hashlib.sha256).digest()).decode()

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    headers = [
        (b"webhook-id", b"m1"),
        (b"webhook-timestamp", ts.encode()),
        (b"webhook-signature", f"v1,{sig}".encode()),
    ]
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/",
            "query_string": b"",
            "headers": headers,
            "client": ("1.1.1.1", 1),
        },
        receive,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("agent_in_tenant", [True, False])
async def test_recall_tenant_signed_webhook_only_routes_to_that_tenants_agent(agent_in_tenant):
    from src.controllers import recall_webhooks as rw

    tenant = uuid.uuid4()
    agent_id = str(uuid.uuid4())
    db = AsyncMock()
    db.execute.return_value = SimpleNamespace(scalar_one_or_none=lambda: "claimed")
    rate = SimpleNamespace(check=AsyncMock(return_value=SimpleNamespace(allowed=True)))
    with (
        patch.object(rw, "get_rate_limiter", return_value=rate),
        patch.object(rw, "_get_webhook_secret", AsyncMock(return_value=None)),
        patch.object(
            rw, "_get_tenant_webhook_secrets", AsyncMock(return_value=[("whsec_b3RoZXI=", None), (SECRET, tenant)])
        ),
        patch.object(rw, "_agent_in_tenant", AsyncMock(return_value=agent_in_tenant)) as in_tenant,
        patch.object(rw, "_handle_bot_status_change", AsyncMock()) as handler,
    ):
        resp = await rw.receive_recall_webhook(_recall_request(agent_id), db)
    assert resp["status"] == "ok"
    assert in_tenant.await_args.args[1:] == (agent_id, tenant)
    assert handler.await_args.args[2] == (agent_id if agent_in_tenant else None)


@pytest.mark.asyncio
async def test_recall_unknown_signer_rejected():
    from src.controllers import recall_webhooks as rw

    rate = SimpleNamespace(check=AsyncMock(return_value=SimpleNamespace(allowed=True)))
    with (
        patch.object(rw, "get_rate_limiter", return_value=rate),
        patch.object(rw, "_get_webhook_secret", AsyncMock(return_value="whsec_b3RoZXI=")),
        patch.object(rw, "_get_tenant_webhook_secrets", AsyncMock(return_value=[])),
        patch.object(rw, "_handle_bot_status_change", AsyncMock()) as handler,
    ):
        with pytest.raises(HTTPException) as err:
            await rw.receive_recall_webhook(_recall_request("a"), AsyncMock())
    assert err.value.status_code == 401
    handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_recall_platform_secret_from_settings():
    from src.controllers import recall_webhooks as rw

    with patch("src.config.settings.settings", SimpleNamespace(recall_webhook_secret="whsec_x")):
        assert await rw._get_webhook_secret(AsyncMock()) == "whsec_x"


# ---------------------------------------------------------------------------
# Phone numbers
# ---------------------------------------------------------------------------


def _result(value):
    r = MagicMock()
    r.scalar_one_or_none.return_value = value
    r.scalars.return_value.first.return_value = value
    r.scalars.return_value.all.return_value = value if isinstance(value, list) else []
    return r


@pytest.mark.asyncio
async def test_add_phone_number_rejects_foreign_agent():
    from src.services.phone.phone_config_service import PhoneConfigService, PhoneNumberAgentNotFoundError

    db = MagicMock()
    db.execute = AsyncMock(return_value=_result(None))
    db.commit = AsyncMock()
    with pytest.raises(PhoneNumberAgentNotFoundError):
        await PhoneConfigService.add_phone_number(uuid.uuid4(), uuid.uuid4(), "+14155550000", "vapi", db)
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_add_phone_number_rejects_number_of_other_tenant():
    from src.services.phone.phone_config_service import PhoneConfigService, PhoneNumberConflictError

    db = MagicMock()
    db.execute = AsyncMock(side_effect=[_result(uuid.uuid4()), _result(uuid.uuid4())])
    db.commit = AsyncMock()
    with pytest.raises(PhoneNumberConflictError):
        await PhoneConfigService.add_phone_number(uuid.uuid4(), uuid.uuid4(), "+14155550000", "vapi", db)
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_find_active_phone_number_handles_duplicates():
    from src.services.phone.phone_config_service import PhoneConfigService

    old = SimpleNamespace(agent_id="a-old")
    new = SimpleNamespace(agent_id="a-new")
    agents = {
        "a-old": SimpleNamespace(phone_config={"vapi_assistant_id": "asst-old"}),
        "a-new": SimpleNamespace(phone_config={"vapi_assistant_id": "asst-new"}),
    }
    db = MagicMock()
    db.execute = AsyncMock(return_value=_result([old, new]))
    db.get = AsyncMock(side_effect=lambda _m, agent_id: agents[agent_id])
    assert await PhoneConfigService.find_active_phone_number("+1", db, "asst-new") is new
    assert await PhoneConfigService.find_active_phone_number("+1", db, None) is old
    assert await PhoneConfigService.find_active_phone_number("", db) is None


def test_add_phone_number_route_maps_errors():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.controllers import phone_calls
    from src.core.database import get_async_db
    from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
    from src.services.auth_service import AuthService
    from src.services.phone.phone_config_service import PhoneNumberAgentNotFoundError, PhoneNumberConflictError

    app = FastAPI()
    app.include_router(phone_calls.router)
    app.dependency_overrides[get_async_db] = lambda: MagicMock()
    app.dependency_overrides[get_current_tenant_id] = lambda: uuid.uuid4()
    app.dependency_overrides[get_current_account] = lambda: MagicMock(id=uuid.uuid4())  # the route needs an admin
    client = TestClient(app)
    path = next(r.path for r in phone_calls.router.routes if r.path.endswith("/numbers") and "POST" in r.methods)
    body = {"agent_id": str(uuid.uuid4()), "phone_number": "+14155550000", "provider": "vapi"}
    for exc, code in ((PhoneNumberAgentNotFoundError(), 404), (PhoneNumberConflictError("taken"), 409)):
        with (
            patch.object(AuthService, "check_permission", AsyncMock(return_value=True)),
            patch.object(phone_calls.PhoneConfigService, "add_phone_number", AsyncMock(side_effect=exc)),
        ):
            assert client.post(path, json=body).status_code == code


# ---------------------------------------------------------------------------
# Slack
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_slack_create_bot_rejects_agent_of_other_tenant():
    from src.services.slack import slack_bot_manager as sbm

    db = MagicMock()
    db.execute = AsyncMock(return_value=_result(None))
    db.add = MagicMock()
    db.rollback = AsyncMock()
    with patch.object(sbm, "BotDeploymentService", MagicMock()), patch.object(sbm, "get_redis", MagicMock()):
        manager = sbm.SlackBotManager(db)
    manager._fetch_bot_user_id = AsyncMock(return_value=None)
    with pytest.raises(ValueError, match="not found"):
        await manager.create_bot(
            agent_id=uuid.uuid4(),
            tenant_id=uuid.uuid4(),
            bot_name="b",
            slack_app_id="A1",
            slack_bot_token="xoxb-1",
            slack_app_token="xapp-1",
        )
    db.add.assert_not_called()
