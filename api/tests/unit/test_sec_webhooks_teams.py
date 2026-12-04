"""Teams webhook: Bot Framework JWT validation, serviceUrl allowlist, scoped feedback."""

import time
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from src.services.teams import teams_webhook_service as tws

APP_ID = "11111111-2222-3333-4444-555555555555"
SERVICE_URL = "https://smba.trafficmanager.net/amer/"

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _token(key=_KEY, **overrides):
    now = int(time.time())
    claims = {
        "iss": tws.BOT_FRAMEWORK_ISSUER,
        "aud": APP_ID,
        "exp": now + 600,
        "nbf": now - 10,
        "serviceurl": SERVICE_URL,
    }
    claims.update(overrides)
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": "k1"})


@pytest.fixture
def fake_jwks():
    client = MagicMock()
    client.get_signing_key_from_jwt.return_value = SimpleNamespace(key=_KEY.public_key())
    with patch.object(tws, "_get_jwks_client", AsyncMock(return_value=client)):
        yield client


@pytest.mark.asyncio
async def test_valid_token_accepted(fake_jwks):
    claims = await tws.verify_bot_framework_token(f"Bearer {_token()}", APP_ID, SERVICE_URL)
    assert claims["aud"] == APP_ID


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "header",
    [
        None,
        "",
        "Basic abc",
        "Bearer ",
        f"Bearer {_token(aud='someone-else')}",
        f"Bearer {_token(iss='https://evil.example')}",
        f"Bearer {_token(exp=int(time.time()) - 3600)}",
        f"Bearer {_token(nbf=int(time.time()) + 3600)}",
        f"Bearer {_token(key=_OTHER_KEY)}",
        f"Bearer {_token(serviceurl='https://evil.example/')}",
        f"Bearer {_token(exp=None)}",
    ],
)
async def test_invalid_tokens_rejected(fake_jwks, header):
    with pytest.raises(tws.TeamsAuthError):
        await tws.verify_bot_framework_token(header, APP_ID, SERVICE_URL)


@pytest.mark.asyncio
async def test_hs256_token_rejected(fake_jwks):
    forged = jwt.encode(
        {"iss": tws.BOT_FRAMEWORK_ISSUER, "aud": APP_ID, "exp": int(time.time()) + 60}, "x" * 32, algorithm="HS256"
    )
    with pytest.raises(tws.TeamsAuthError):
        await tws.verify_bot_framework_token(f"Bearer {forged}", APP_ID, SERVICE_URL)


@pytest.mark.asyncio
async def test_service_url_must_match_token_claim(fake_jwks):
    with pytest.raises(tws.TeamsAuthError):
        await tws.verify_bot_framework_token(f"Bearer {_token()}", APP_ID, "https://evil.botframework.com.attacker.io/")


@pytest.mark.parametrize(
    "url,ok",
    [
        ("https://smba.trafficmanager.net/amer/", True),
        ("https://webchat.botframework.com/", True),
        ("https://smba.infra.gov.teams.microsoft.us/", False),
        ("https://botframework.azure.us/", True),
        ("http://smba.trafficmanager.net/amer/", False),
        ("https://evil.example/", False),
        ("https://trafficmanager.net.evil.example/", False),
        ("https://eviltrafficmanager.net/", False),
        ("https://user:pw@smba.trafficmanager.net/", False),
        (None, False),
        ("", False),
    ],
)
def test_service_url_allowlist(url, ok):
    assert tws.is_allowed_service_url(url) is ok


def _bot(**kw):
    defaults = {
        "id": uuid.uuid4(),
        "tenant_id": uuid.uuid4(),
        "agent_id": uuid.uuid4(),
        "app_id": APP_ID,
        "app_password": "enc",
        "is_active": True,
        "deleted_at": None,
        "bot_id": "28:bot",
        "welcome_message": None,
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


@pytest.mark.asyncio
async def test_send_message_never_sends_token_to_untrusted_url():
    service = tws.TeamsWebhookService(MagicMock())
    service._get_bot_token = AsyncMock(return_value="secret-token")
    with pytest.raises(ValueError):
        await service._send_message(_bot(), "https://attacker.example", "conv", "hi")
    await service._send_typing(_bot(), "https://attacker.example", "conv")
    service._get_bot_token.assert_not_awaited()


@pytest.mark.asyncio
async def test_authenticate_activity(fake_jwks):
    bot = _bot()
    db = MagicMock()
    db.get = AsyncMock(return_value=bot)
    service = tws.TeamsWebhookService(db)
    activity = {"type": "message", "serviceUrl": SERVICE_URL}
    assert await service.authenticate_activity(bot.id, f"Bearer {_token()}", activity) is True
    assert await service.authenticate_activity(bot.id, None, activity) is False
    assert await service.authenticate_activity(bot.id, f"Bearer {_token(aud='other')}", activity) is False


def test_webhook_route_rejects_unauthenticated_request():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.controllers import teams_bots
    from src.core.database import get_async_db

    bot = _bot()
    db = MagicMock()
    db.get = AsyncMock(return_value=bot)
    app = FastAPI()
    app.include_router(teams_bots.teams_router)
    app.dependency_overrides[get_async_db] = lambda: db
    handle = AsyncMock()
    with (
        patch.object(tws, "_get_jwks_client", AsyncMock(side_effect=AssertionError("no network"))),
        patch.object(tws.TeamsWebhookService, "handle_activity", handle),
    ):
        resp = TestClient(app).post(f"/teams-bots/{bot.id}/webhook", json={"type": "message", "text": "hi"})
    assert resp.status_code == 401
    handle.assert_not_awaited()


@pytest.mark.asyncio
async def test_feedback_lookup_is_scoped_to_this_bot_conversation():
    bot = _bot()
    db = MagicMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    db.execute = AsyncMock(return_value=result)
    service = tws.TeamsWebhookService(db)
    activity = {"text": "👍", "conversation": {"id": "c1"}, "from": {"id": "u1"}, "serviceUrl": SERVICE_URL}
    await service._handle_message(bot, activity)
    sql = str(db.execute.await_args.args[0])
    assert "teams_conversations" in sql
    assert "teams_bot_id" in sql and "teams_conversation_id" in sql
