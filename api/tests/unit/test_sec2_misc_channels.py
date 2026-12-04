"""Share page payload, widget guards, WhatsApp/Teams/Vapi webhooks, GDPR tasks, tenant-scoped WebSocket broadcast."""

import hashlib
import hmac
import inspect
import json
import time
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException

# --- 6. public share payload -----------------------------------------------------------------------------------


def _msg(role, **kw):
    defaults = {
        "id": uuid.uuid4(),
        "role": SimpleNamespace(value=role),
        "content": "hello",
        "created_at": datetime(2026, 1, 1, tzinfo=UTC),
        "message_metadata": {"tool_calls": [{"name": "secret_tool"}], "sources": ["internal.pdf"]},
        "attachments": [{"url": "s3://private"}],
        "error": "stack trace",
        "token_count": 9,
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


def test_share_message_exposes_only_role_content_and_time():
    from src.controllers.agents.share_public import _public_message

    data = _public_message(_msg("ASSISTANT"))
    assert set(data) == {"id", "role", "content", "created_at"}
    assert data["role"] == "assistant"
    assert _public_message(_msg("USER"))["role"] == "user"
    for role in ("SYSTEM", "OPERATOR", "TOOL"):
        assert _public_message(_msg(role)) is None


def test_share_message_keeps_only_the_scorecard_result_from_metadata():
    from src.controllers.agents.share_public import _public_message

    metadata = {"mindset_result": {"classification": "Builder"}, "tool_calls": ["x"], "account_id": "a"}
    assert _public_message(_msg("ASSISTANT", message_metadata=metadata))["metadata"] == {
        "mindset_result": {"classification": "Builder"}
    }
    assert "metadata" not in _public_message(_msg("USER", message_metadata=metadata))


@pytest.mark.asyncio
async def test_share_endpoint_returns_title_and_time_for_the_conversation():
    from src.controllers.agents import share_public

    conversation = MagicMock()
    conversation.name = "My chat"
    conversation.created_at = datetime(2026, 1, 1, tzinfo=UTC)
    conversation.to_dict.return_value = {"account_id": "leak", "context_summary": "leak"}
    share = SimpleNamespace(id=uuid.uuid4(), expires_at=datetime(2027, 1, 1, tzinfo=UTC))
    payload = (share, conversation, [_msg("USER"), _msg("SYSTEM"), _msg("ASSISTANT")], {"name": "Agent"})
    with patch.object(share_public, "_load_shared_conversation_payload", AsyncMock(return_value=payload)):
        data = (await share_public.get_shared_conversation("tok", db=AsyncMock()))["data"]

    assert data["conversation"] == {"title": "My chat", "name": "My chat", "created_at": "2026-01-01T00:00:00+00:00"}
    assert [m["role"] for m in data["messages"]] == ["user", "assistant"]
    assert "leak" not in json.dumps(data) and "secret_tool" not in json.dumps(data)


# --- 7. widget guards ------------------------------------------------------------------------------------------


def _widget(**kw):
    defaults = {"id": uuid.uuid4(), "allowed_domains": ["shop.example.com"], "mobile_allowed": False, "rate_limit": 100}
    defaults.update(kw)
    return SimpleNamespace(**defaults)


def _http(headers=None, ip="203.0.113.9"):
    return SimpleNamespace(
        headers=headers or {}, client=SimpleNamespace(host=ip), url=SimpleNamespace(path="/widgets/config")
    )


def test_widget_origin_check_matches_chat():
    from src.controllers import widgets

    widgets._require_widget_origin(_widget(), _http({"Origin": "https://shop.example.com"}))
    widgets._require_widget_origin(_widget(mobile_allowed=True), _http())  # mobile SDK: no Origin
    widgets._require_widget_origin(_widget(allowed_domains=None), _http())  # no restriction configured
    for request in (_http({"Origin": "https://evil.example"}), _http()):
        with pytest.raises(HTTPException) as exc:
            widgets._require_widget_origin(_widget(), request)
        assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_widget_read_guard_rate_limits_per_visitor_and_survives_redis_outage():
    from src.controllers import widgets

    request = _http({"Origin": "https://shop.example.com"})
    with patch.object(widgets, "_visitor_within_limit", AsyncMock(return_value=False)) as limit:
        with pytest.raises(HTTPException) as exc:
            await widgets._guard_widget_read(_widget(), request)
        assert exc.value.status_code == 429
        assert limit.await_args.args[2:] == ("read", widgets._VISITOR_READS_PER_HOUR)
    with patch.object(widgets, "_visitor_within_limit", AsyncMock(side_effect=RuntimeError("no redis"))):
        await widgets._guard_widget_read(_widget(), request)


@pytest.mark.asyncio
async def test_visitor_bucket_is_keyed_by_widget_and_client_ip():
    from src.controllers import widgets

    redis = MagicMock()
    redis.eval = AsyncMock(return_value=1)
    widget = _widget()
    with patch("src.middleware.widget_auth._get_async_redis_rate_limiter", AsyncMock(return_value=redis)):
        assert await widgets._visitor_within_limit(widget, _http(ip="203.0.113.9"), "visitor", 50) is True
    args = redis.eval.await_args.args
    assert args[2] == f"widget:rate_limit:visitor:{widget.id}:203.0.113.9" and args[3] == 50


def test_one_visitor_cannot_use_the_whole_widget_limit():
    from src.controllers.widgets import _visitor_chat_limit

    assert _visitor_chat_limit(_widget(rate_limit=100)) == 50
    assert _visitor_chat_limit(_widget(rate_limit=1000)) == 500
    assert _visitor_chat_limit(_widget(rate_limit=30)) == 20
    assert _visitor_chat_limit(_widget(rate_limit=5)) == 5  # never above the widget-wide cap


def test_widget_public_endpoints_are_guarded_and_bounded():
    from src.controllers import widgets

    for endpoint in (
        widgets.get_widget_config,
        widgets.get_widget_chat_history,
        widgets.list_widget_sessions,
        widgets.register_push_token,
    ):
        assert "_guard_widget_read(widget, http_request)" in inspect.getsource(endpoint)
    assert "_visitor_chat_allowed(widget, http_request)" in inspect.getsource(widgets.widget_chat)

    def max_of(endpoint, name):
        return next(m.le for m in inspect.signature(endpoint).parameters[name].default.metadata if hasattr(m, "le"))

    assert max_of(widgets.get_widget_chat_history, "limit") == 100
    assert max_of(widgets.list_widget_sessions, "page_size") == 100


# --- 8. WhatsApp -----------------------------------------------------------------------------------------------


def _wa_bot(**kw):
    defaults = {
        "id": uuid.uuid4(),
        "is_active": True,
        "app_secret": None,
        "deleted_at": None,
        "identity_widget_id": None,
        "identity_token_url": None,
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


def _wa_post(bot, platform_secret, body=b'{"entry": []}', signed_with=None, allowed=True):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.controllers import whatsapp_bots as ctrl
    from src.core.database import get_async_db

    db = MagicMock()
    db.get = AsyncMock(return_value=bot)
    app = FastAPI()
    app.include_router(ctrl.whatsapp_router)
    app.dependency_overrides[get_async_db] = lambda: db
    headers = {}
    if signed_with:
        headers["X-Hub-Signature-256"] = "sha256=" + hmac.new(signed_with.encode(), body, hashlib.sha256).hexdigest()
    with (
        patch.object(ctrl, "platform_app_secret", return_value=platform_secret),
        patch.object(ctrl, "decrypt_value", lambda v: v),
        patch.object(ctrl, "unsigned_webhook_allowed", AsyncMock(return_value=allowed)) as rate,
        patch.object(ctrl, "_process_webhook_background", AsyncMock()) as background,
    ):
        response = TestClient(app).post(f"/whatsapp-bots/{bot.id}/webhook", content=body, headers=headers)
    return response, background, rate


def test_whatsapp_own_meta_app_bot_keeps_working_when_platform_secret_is_set():
    """Bring-your-own-Meta-app bot, no per-bot secret: signed with a secret we do not hold."""
    response, background, rate = _wa_post(_wa_bot(), "platform-secret", signed_with="customers-own-secret")
    assert response.status_code == 200
    assert background.call_args.kwargs["signature_verified"] is False  # processed, never as verified
    rate.assert_awaited_once()


def test_whatsapp_platform_signature_verifies_bot_without_own_secret():
    response, background, rate = _wa_post(_wa_bot(), "platform-secret", signed_with="platform-secret")
    assert response.status_code == 200
    assert background.call_args.kwargs["signature_verified"] is True
    rate.assert_not_awaited()


@pytest.mark.parametrize("signed_with", [None, "platform-secret", "wrong"])
def test_whatsapp_bot_with_own_secret_fails_closed(signed_with):
    response, background, _ = _wa_post(_wa_bot(app_secret="bot-secret"), "platform-secret", signed_with=signed_with)
    assert response.status_code == 403
    background.assert_not_called()


def test_whatsapp_bot_with_own_secret_accepts_its_signature():
    response, background, _ = _wa_post(_wa_bot(app_secret="bot-secret"), "platform-secret", signed_with="bot-secret")
    assert response.status_code == 200
    assert background.call_args.kwargs["signature_verified"] is True


def test_whatsapp_unsigned_call_is_refused_when_sender_identity_is_on():
    bot = _wa_bot(identity_widget_id=uuid.uuid4(), identity_token_url="https://host.example/identity")
    response, background, _ = _wa_post(bot, "platform-secret", signed_with="customers-own-secret")
    assert response.status_code == 403
    background.assert_not_called()


def test_whatsapp_unsigned_calls_are_rate_limited_per_bot():
    response, background, _ = _wa_post(_wa_bot(), None, allowed=False)
    assert response.status_code == 429
    background.assert_not_called()


@pytest.mark.asyncio
async def test_whatsapp_unsigned_rate_limit_counts_per_bot():
    from src.services.whatsapp import whatsapp_webhook_service as svc

    class Redis:
        def __init__(self):
            self.counts = {}

        async def incr(self, key):
            self.counts[key] = self.counts.get(key, 0) + 1
            return self.counts[key]

        async def expire(self, key, seconds):
            assert seconds == 60

    redis = Redis()
    with patch.object(svc, "_redis", return_value=redis), patch.object(svc, "UNSIGNED_WEBHOOKS_PER_MINUTE", 2):
        assert [await svc.unsigned_webhook_allowed("bot-a") for _ in range(3)] == [True, True, False]
        assert await svc.unsigned_webhook_allowed("bot-b") is True  # another bot has its own bucket
    with patch.object(svc, "_redis", return_value=None):
        assert await svc.unsigned_webhook_allowed("bot-a") is True  # the bot still answers without Redis


@pytest.mark.asyncio
async def test_whatsapp_unsigned_messages_are_deduplicated_and_must_carry_an_id():
    from src.services.whatsapp import whatsapp_webhook_service as svc

    class Redis:
        def __init__(self):
            self.seen = set()

        async def set(self, key, value, nx=False, ex=None):
            if key in self.seen:
                return None
            self.seen.add(key)
            return True

    service = svc.WhatsAppWebhookService(MagicMock())
    service.signature_verified = False
    bot, redis = _wa_bot(), Redis()
    assert await service._first_delivery(redis, bot, "wamid.1") is True
    assert await service._first_delivery(redis, bot, "wamid.1") is False
    assert await service._first_delivery(redis, bot, None) is False
    service.signature_verified = True
    assert await service._first_delivery(redis, bot, None) is True  # signed calls behave as before


@pytest.mark.asyncio
async def test_whatsapp_unsigned_call_never_resolves_a_sender_identity():
    from src.services.whatsapp import whatsapp_identity as identity

    bot = _wa_bot(identity_widget_id=uuid.uuid4(), identity_token_url="https://host.example/identity", app_secret="s")
    with patch.object(identity, "_load_widget", AsyncMock()) as load_widget:
        result = await identity.resolve_sender(bot, "15551234567", AsyncMock(), None, signature_verified=False)
    assert result.configured and not result.registered and not result.mcp_user_token
    load_widget.assert_not_awaited()


# --- 9. Teams --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url,allowed",
    [
        ("https://smba.trafficmanager.net/amer/", True),
        ("https://emea.smba.trafficmanager.net/", True),
        ("https://attacker.trafficmanager.net/", False),
        ("https://trafficmanager.net/", False),
        ("https://evilsmba.trafficmanager.net/", False),
        ("https://smba.trafficmanager.net.evil.example/", False),
        ("https://api.botframework.com/", True),
        ("https://teams.microsoft.com/", True),
    ],
)
def test_teams_service_url_allowlist(url, allowed):
    from src.services.teams.teams_webhook_service import is_allowed_service_url

    assert is_allowed_service_url(url) is allowed


_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
APP_ID = "11111111-2222-3333-4444-555555555555"
SERVICE_URL = "https://smba.trafficmanager.net/amer/"


def _teams_token(**claims):
    from src.services.teams import teams_webhook_service as tws

    now = int(time.time())
    base = {"iss": tws.BOT_FRAMEWORK_ISSUER, "aud": APP_ID, "exp": now + 600, "nbf": now - 10}
    return jwt.encode({**base, **claims}, _KEY, algorithm="RS256", headers={"kid": "k1"})


@pytest.mark.asyncio
async def test_teams_token_serviceurl_claim_must_match_when_present():
    from src.services.teams import teams_webhook_service as tws

    client = MagicMock()
    client.get_signing_key_from_jwt.return_value = SimpleNamespace(key=_KEY.public_key())
    with patch.object(tws, "_get_jwks_client", AsyncMock(return_value=client)):
        await tws.verify_bot_framework_token(f"Bearer {_teams_token(serviceurl=SERVICE_URL)}", APP_ID, SERVICE_URL)
        # a different serviceurl is refused; a token without the claim is accepted (existing bots), with a warning
        with pytest.raises(tws.TeamsAuthError):
            await tws.verify_bot_framework_token(
                f"Bearer {_teams_token(serviceurl='https://x.example/')}", APP_ID, SERVICE_URL
            )
        await tws.verify_bot_framework_token(f"Bearer {_teams_token()}", APP_ID, SERVICE_URL)


@pytest.mark.asyncio
async def test_teams_jwks_refetch_for_unknown_kid_is_rate_limited():
    from src.services.teams import teams_webhook_service as tws

    response = MagicMock()
    response.json.return_value = {"jwks_uri": "https://login.botframework.com/v1/.well-known/keys"}
    http = MagicMock()
    http.__aenter__ = AsyncMock(return_value=SimpleNamespace(get=AsyncMock(return_value=response)))
    http.__aexit__ = AsyncMock(return_value=False)
    with (
        patch.object(tws, "_jwks_client", None),
        patch.object(tws.httpx, "AsyncClient", return_value=http),
        patch.object(tws, "PyJWKClient") as jwk_client,
    ):
        await tws._get_jwks_client()
    assert jwk_client.call_args.kwargs["cooldown_duration"] == tws._JWKS_REFETCH_MIN_INTERVAL_SECONDS >= 300


def test_pyjwt_enforces_the_refetch_cooldown():
    """The installed PyJWKClient must really skip a second forced refresh inside the cooldown."""
    from jwt import PyJWKClient
    from jwt.exceptions import PyJWKClientError

    public = jwt.algorithms.RSAAlgorithm.to_jwk(_KEY.public_key(), as_dict=True)
    client = PyJWKClient("https://login.botframework.com/keys", cache_keys=True, lifespan=3600, cooldown_duration=300)
    with patch.object(client, "fetch_data", return_value={"keys": [{**public, "kid": "k1", "use": "sig"}]}) as fetch:
        client.get_signing_key("k1")
        for _ in range(5):
            with pytest.raises(PyJWKClientError):
                client.get_signing_key("unknown-kid")
    assert fetch.call_count <= 2


# --- 10. Vapi --------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_vapi_webhook_looks_up_the_number_with_the_calls_assistant_id(monkeypatch):
    from src.controllers import phone_calls
    from src.services.phone.phone_config_service import PhoneConfigService
    from src.services.voice.inbound.vapi_provider import VapiProvider

    # Two active rows for one number; the second belongs to the agent configured with this assistant.
    wrong = SimpleNamespace(id=uuid.uuid4(), is_active=True, phone_config={"vapi_assistant_id": "other"})
    right = SimpleNamespace(
        id=uuid.uuid4(), is_active=True, phone_config={"vapi_assistant_id": "asst_right", "webhook_secret": "s3cret"}
    )
    agents = {wrong.id: wrong, right.id: right}
    rows = MagicMock()
    rows.scalars.return_value.all.return_value = [
        SimpleNamespace(agent_id=wrong.id),
        SimpleNamespace(agent_id=right.id),
    ]
    rows.scalar_one_or_none.return_value = None  # no existing PhoneCall
    db = SimpleNamespace(execute=AsyncMock(return_value=rows), get=AsyncMock(side_effect=lambda _m, key: agents[key]))
    provider = VapiProvider()
    provider.handle_webhook = AsyncMock(return_value={})
    monkeypatch.setattr(phone_calls, "get_call_provider", lambda name: provider)
    call = {"id": "call-1", "phoneNumber": {"number": "+15555550123"}, "assistantId": "asst_right"}
    body = json.dumps({"message": {"type": "call-started", "call": call}}).encode()
    request = SimpleNamespace(body=AsyncMock(return_value=body), headers={"x-vapi-secret": "s3cret"})

    with patch.object(
        PhoneConfigService, "find_active_phone_number", wraps=PhoneConfigService.find_active_phone_number
    ) as find:
        await phone_calls.vapi_webhook(request, db=db, x_vapi_secret="s3cret")

    assert find.await_args.args[2] == "asst_right"
    provider.handle_webhook.assert_awaited_once()  # not refused as "assistant mismatch"


# --- 11. GDPR --------------------------------------------------------------------------------------------------


def test_gdpr_export_returns_a_reference_not_the_data():
    from src.tasks import gdpr_tasks

    export = {
        "request_id": "req-1",
        "account_id": "acc-1",
        "tenant_id": "ten-1",
        "exported_at": "2026-01-01T00:00:00+00:00",
        "profile": {"email": "person@example.com"},
        "conversations": [{"messages": [{"content": "private words"}]}],
        "activity_logs": [{"ip_address": "198.51.100.7"}],
        "agents_owned": [],
        "oauth_connections": [],
        "billing_history": [],
    }
    storage = MagicMock()
    with patch("src.services.storage.s3_storage.get_s3_storage", return_value=storage):
        reference = gdpr_tasks._store_export(export)

    assert reference["storage_key"] == "gdpr-exports/ten-1/acc-1/req-1.json"
    assert reference["counts"] == {"conversations": 1, "activity_logs": 1, "agents_owned": 0, "oauth_connections": 0}
    dumped = json.dumps(reference)
    assert "person@example.com" not in dumped and "private words" not in dumped and "198.51.100.7" not in dumped
    uploaded, key = storage.upload_file.call_args.args[:2]
    assert key == reference["storage_key"] and b"person@example.com" in uploaded
    assert "return _store_export(export)" in inspect.getsource(gdpr_tasks.export_account_data)


def test_gdpr_erase_keeps_audit_rows_attributed_and_chained_fields_untouched():
    from src.tasks import gdpr_tasks

    db = MagicMock()
    with patch.object(gdpr_tasks, "_purge_redis_sessions"):
        gdpr_tasks._do_erase(db, str(uuid.uuid4()), str(uuid.uuid4()), None)

    updates = [str(c.args[0]) for c in db.execute.call_args_list if str(c.args[0]).startswith("UPDATE activity_logs")]
    assert len(updates) == 1
    set_clause, where_clause = updates[0].split(" WHERE ", 1)
    assert "ip_address" in set_clause and "user_agent" in set_clause
    for chained in ("account_id", "activity_metadata", "description", "entry_hash", "action"):
        assert chained not in set_clause
    # Only rows outside the signed (version 2) chain are touched
    assert "_audit" in str(db.execute.call_args_list[0].args[0].compile(compile_kwargs={"literal_binds": True}))
    assert "account_id" in where_clause


# --- 12. WebSocket broadcast -----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_broadcast_reaches_only_the_given_tenant():
    from src.core.websocket import ConnectionManager

    manager = ConnectionManager()
    tenant_a, tenant_b = uuid.uuid4(), uuid.uuid4()
    ws_a, ws_a2, ws_b = AsyncMock(), AsyncMock(), AsyncMock()
    user_a = uuid.uuid4()
    await manager.connect(ws_a, user_a, tenant_a)
    await manager.connect(ws_a2, uuid.uuid4(), tenant_a)
    await manager.connect(ws_b, uuid.uuid4(), tenant_b)
    for ws in (ws_a, ws_a2, ws_b):
        ws.send_json.reset_mock()

    message = {"type": "pending_approval", "data": {"approval_id": "x"}}
    await manager.broadcast(message, tenant_id=str(tenant_a), exclude={user_a})
    ws_a.send_json.assert_not_called()
    ws_a2.send_json.assert_awaited_once_with(message)
    ws_b.send_json.assert_not_called()


@pytest.mark.asyncio
async def test_broadcast_without_a_tenant_sends_nothing():
    from src.core.websocket import DistributedConnectionManager

    manager = DistributedConnectionManager()
    manager._publish_to_redis = AsyncMock()
    ws = AsyncMock()
    await manager.connect(ws, uuid.uuid4(), uuid.uuid4())
    ws.send_json.reset_mock()

    await manager.broadcast({"type": "handoff_user_message", "data": {}})
    ws.send_json.assert_not_called()
    manager._publish_to_redis.assert_not_awaited()

    # A cross-pod broadcast with no tenant (e.g. published by an older pod) is dropped as well
    await manager._handle_distributed_message("ws:all", {"type": "broadcast", "payload": {"type": "x"}})
    ws.send_json.assert_not_called()


@pytest.mark.asyncio
async def test_distributed_broadcast_carries_the_tenant_across_pods():
    from src.core.websocket import DistributedConnectionManager

    manager = DistributedConnectionManager()
    manager._publish_to_redis = AsyncMock()
    tenant_a, tenant_b = uuid.uuid4(), uuid.uuid4()
    ws_a, ws_b = AsyncMock(), AsyncMock()
    await manager.connect(ws_a, uuid.uuid4(), tenant_a)
    await manager.connect(ws_b, uuid.uuid4(), tenant_b)
    await manager.broadcast({"type": "x"}, tenant_id=tenant_a)
    published = manager._publish_to_redis.await_args.args[1]
    assert published["tenant_id"] == str(tenant_a)

    ws_a.send_json.reset_mock()
    ws_b.send_json.reset_mock()
    await manager._handle_distributed_message("ws:all", {**published, "payload": {"type": "x"}})
    ws_a.send_json.assert_awaited_once()
    ws_b.send_json.assert_not_called()


def test_widget_handoff_broadcast_names_the_widgets_tenant():
    from src.controllers import widgets

    assert "tenant_id=widget.tenant_id" in inspect.getsource(widgets.widget_chat)
