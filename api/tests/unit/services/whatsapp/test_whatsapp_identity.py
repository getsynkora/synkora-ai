"""WhatsApp sender identity: fetched from the business's server, verified like the widget's, minted for MCP."""

import json
import time
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import jwt
import pytest

from src.services.whatsapp import whatsapp_identity as identity

SECRET = "app-widget-identity-secret"
WIDGET_ID = uuid.uuid4()
ORG = "11111111-1111-1111-1111-111111111111"
PHONE = "15551234567"


class FakeRedis:
    def __init__(self):
        self.store, self.ttl = {}, {}

    async def get(self, key):
        return self.store.get(key)

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.store:
            return None
        self.store[key], self.ttl[key] = value, ex
        return True

    async def delete(self, key):
        self.store.pop(key, None)


def _bot(**overrides):
    values = {
        "id": uuid.uuid4(),
        "tenant_id": uuid.uuid4(),
        "identity_widget_id": WIDGET_ID,
        "identity_token_url": "https://api.example.com/whatsapp/identity",
        "identity_token_headers": json.dumps({"X-Api-Key": "api-key"}),
        "app_secret": "meta-app-secret",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _identity_token(user_id="user-1", secret=SECRET, aud=f"synkora-widget:{WIDGET_ID}", lifetime=3600):
    now = int(time.time())
    claims = {"sub": user_id, "aud": aud, "organization_id": ORG, "iat": now, "exp": now + lifetime}
    return jwt.encode(claims, secret, algorithm="HS256")


@pytest.fixture(autouse=True)
def plain_secrets():
    """Secrets are stored encrypted; in these tests they are stored as they are."""
    with (
        patch("src.services.security.widget_identity.decrypt_value", side_effect=lambda v: v),
        patch.object(identity, "decrypt_value", side_effect=lambda v: v),
        patch.object(identity, "encrypt_value", side_effect=lambda v: v),
    ):
        yield


@pytest.fixture
def widget():
    w = SimpleNamespace(id=WIDGET_ID, identity_secret=SECRET)
    with patch.object(identity, "_load_widget", AsyncMock(return_value=w)):
        yield w


async def test_bot_without_identity_settings_does_not_use_identity(widget):
    result = await identity.resolve_sender(_bot(identity_token_url=None), PHONE, AsyncMock())
    assert result is identity.NOT_CONFIGURED


async def test_registered_rider_gets_an_mcp_token_like_the_widget_mints(widget):
    answer = {"registered": True, "user_id": "user-1", "identity_token": _identity_token()}
    with patch.object(identity, "_request_identity", AsyncMock(return_value=answer)) as request:
        result = await identity.resolve_sender(_bot(), PHONE, AsyncMock(), FakeRedis())

    assert request.await_args.args[1] == PHONE
    assert (result.registered, result.user_id, result.organization_id) == (True, "user-1", ORG)
    claims = jwt.decode(result.mcp_user_token, SECRET, algorithms=["HS256"])
    assert claims["user_id"] == "user-1"
    assert claims["organization_id"] == ORG
    assert claims["widget_id"] == str(WIDGET_ID)
    assert claims["exp"] - claims["iat"] == 300


async def test_identity_is_cached_until_shortly_before_it_runs_out(widget):
    redis = FakeRedis()
    answer = {"registered": True, "user_id": "user-1", "identity_token": _identity_token(lifetime=3600)}
    with patch.object(identity, "_request_identity", AsyncMock(return_value=answer)) as request:
        first = await identity.resolve_sender(_bot(id="bot-1"), PHONE, AsyncMock(), redis)
        second = await identity.resolve_sender(_bot(id="bot-1"), PHONE, AsyncMock(), redis)

    assert request.await_count == 1
    assert first.user_id == second.user_id == "user-1"
    ttl = redis.ttl[f"whatsapp:identity:bot-1:{PHONE}"]
    assert 3600 - identity.REFRESH_MARGIN_SECONDS - 5 <= ttl <= 3600 - identity.REFRESH_MARGIN_SECONDS


async def test_number_without_an_account_is_a_guest_for_a_minute(widget):
    redis = FakeRedis()
    with patch.object(identity, "_request_identity", AsyncMock(return_value={"registered": False})) as request:
        result = await identity.resolve_sender(_bot(id="bot-1"), PHONE, AsyncMock(), redis)
        await identity.resolve_sender(_bot(id="bot-1"), PHONE, AsyncMock(), redis)

    assert result.configured and not result.registered and result.mcp_user_token is None
    assert request.await_count == 1
    assert redis.ttl[f"whatsapp:identity:bot-1:{PHONE}"] == identity.UNREGISTERED_CACHE_SECONDS


@pytest.mark.parametrize(
    "token",
    [
        _identity_token(secret="someone-elses-secret"),
        _identity_token(aud="synkora-widget:another-widget"),
        _identity_token(user_id="user-2"),  # names another user than user_id
        _identity_token(lifetime=-60),  # expired
    ],
)
async def test_identity_token_that_does_not_verify_gives_no_mcp_token(widget, token):
    redis = FakeRedis()
    answer = {"registered": True, "user_id": "user-1", "identity_token": token}
    with patch.object(identity, "_request_identity", AsyncMock(return_value=answer)):
        result = await identity.resolve_sender(_bot(), PHONE, AsyncMock(), redis)

    assert not result.registered and result.mcp_user_token is None
    assert redis.store == {}


async def test_unreachable_identity_server_is_retried_next_message(widget):
    redis = FakeRedis()
    with patch.object(identity, "_request_identity", AsyncMock(return_value=None)) as request:
        await identity.resolve_sender(_bot(), PHONE, AsyncMock(), redis)
        await identity.resolve_sender(_bot(), PHONE, AsyncMock(), redis)
    assert request.await_count == 2
    assert redis.store == {}


async def test_cached_identity_that_stops_verifying_is_asked_for_again(widget):
    redis = FakeRedis()
    bot = _bot(id="bot-1")
    stale = {"registered": True, "user_id": "user-1", "identity_token": _identity_token(secret="old-secret")}
    redis.store[f"whatsapp:identity:bot-1:{PHONE}"] = json.dumps(stale)
    fresh = {"registered": True, "user_id": "user-1", "identity_token": _identity_token()}
    with patch.object(identity, "_request_identity", AsyncMock(return_value=fresh)) as request:
        result = await identity.resolve_sender(bot, PHONE, AsyncMock(), redis)
    assert request.await_count == 1
    assert result.registered


async def test_missing_widget_gives_no_identity():
    with patch.object(identity, "_load_widget", AsyncMock(return_value=None)):
        result = await identity.resolve_sender(_bot(), PHONE, AsyncMock(), FakeRedis())
    assert result.configured and not result.registered


async def test_request_posts_the_phone_with_the_configured_headers():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"], seen["headers"], seen["body"] = str(request.url), request.headers, json.loads(request.content)
        return httpx.Response(200, json={"registered": False})

    def factory(url):
        def create(headers=None, timeout=None, **_):
            return httpx.AsyncClient(headers=headers, timeout=timeout, transport=httpx.MockTransport(handler))

        return create

    bot = _bot()
    with patch.object(identity, "mcp_http_client_factory", side_effect=factory):
        data = await identity._request_identity(bot, PHONE)

    assert data == {"registered": False}
    assert seen["url"] == bot.identity_token_url
    assert seen["headers"]["X-Api-Key"] == "api-key"
    assert seen["body"] == {"phone": PHONE}


async def test_request_error_answers_are_not_identities():
    def factory(status_code, body):
        def outer(url):
            def create(headers=None, timeout=None, **_):
                transport = httpx.MockTransport(lambda r: httpx.Response(status_code, content=body))
                return httpx.AsyncClient(headers=headers, timeout=timeout, transport=transport)

            return create

        return outer

    for status_code, body in ((500, b"{}"), (401, b'{"detail":"Invalid API key."}'), (200, b"not json")):
        with patch.object(identity, "mcp_http_client_factory", side_effect=factory(status_code, body)):
            assert await identity._request_identity(_bot(), PHONE) is None


async def test_provisional_identity_for_a_number_without_an_account(widget):
    """The business may vouch for the number itself (e.g. so a tool can sign the sender up)."""
    redis = FakeRedis()
    token = _identity_token(user_id="phone:+15551234567")
    answer = {"registered": False, "user_id": "phone:+15551234567", "identity_token": token}
    with patch.object(identity, "_request_identity", AsyncMock(return_value=answer)) as request:
        first = await identity.resolve_sender(_bot(id="bot-1"), PHONE, AsyncMock(), redis)
        second = await identity.resolve_sender(_bot(id="bot-1"), PHONE, AsyncMock(), redis)

    assert (first.registered, first.provisional, first.user_id) == (False, True, "phone:+15551234567")
    claims = jwt.decode(first.mcp_user_token, SECRET, algorithms=["HS256"])
    assert claims["user_id"] == "phone:+15551234567"
    assert second.provisional and request.await_count == 1
    # asked for again within a minute, so a sender who just signed up is recognised quickly
    assert redis.ttl[f"whatsapp:identity:bot-1:{PHONE}"] == identity.UNREGISTERED_CACHE_SECONDS


async def test_provisional_identity_that_does_not_verify_is_a_plain_guest(widget):
    answer = {"registered": False, "user_id": "phone:+1555", "identity_token": _identity_token("phone:+1555", "wrong")}
    with patch.object(identity, "_request_identity", AsyncMock(return_value=answer)):
        result = await identity.resolve_sender(_bot(), PHONE, AsyncMock(), FakeRedis())
    assert not result.provisional and result.mcp_user_token is None
