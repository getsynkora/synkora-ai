"""Social login from the mobile app: the sign-in is bound to the app that started it through PKCE."""

import base64
import hashlib
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from src.controllers import social_auth
from src.core.database import get_async_db

pytestmark = pytest.mark.unit

MOBILE = "synkora://auth-callback"
WEB = "https://app.example.com/signin"
VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
PROVIDER_CONFIG = {"client_id": "cid", "client_secret": "secret", "redirect_uri": "https://api.example.com/cb"}


class FakeRedis:
    def __init__(self):
        self.data: dict[str, str] = {}

    async def setex(self, key, _seconds, value):
        self.data[key] = value

    async def getdel(self, key):
        return self.data.pop(key, None)


@pytest.fixture
def redis(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(social_auth, "_get_redis_client", lambda: fake)
    monkeypatch.setattr(social_auth.settings, "mobile_oauth_redirect_scheme", "synkora", raising=False)
    return fake


@pytest.fixture
def client(redis, monkeypatch):
    monkeypatch.setattr(social_auth, "_get_provider_config", AsyncMock(return_value=PROVIDER_CONFIG))
    monkeypatch.setattr(social_auth, "get_app_base_url", AsyncMock(return_value="https://app.example.com"))
    app = FastAPI()
    app.include_router(social_auth.router)

    async def _get_db():
        yield MagicMock()

    app.dependency_overrides[get_async_db] = _get_db
    return TestClient(app, raise_server_exceptions=False, follow_redirects=False)


def _request(cookies: dict | None = None) -> Request:
    cookie_header = "; ".join(f"{k}={v}" for k, v in (cookies or {}).items())
    headers = [(b"cookie", cookie_header.encode())] if cookie_header else []
    return Request({"type": "http", "method": "GET", "path": "/", "headers": headers, "client": ("203.0.113.5", 1)})


async def _finish(state_data, provider="google"):
    """Run the end of a provider callback and return the redirect response."""
    session = {"access_token": "ACCESS", "refresh_token": "REFRESH"}
    account = SimpleNamespace(id=uuid.uuid4(), two_factor_enabled=False, two_factor_secret=None)
    create_session = AsyncMock(return_value=session)
    with (
        patch.object(social_auth, "select_login_tenant", AsyncMock(return_value=(uuid.uuid4(), False))),
        patch.object(social_auth.SessionService, "create_session", create_session),
    ):
        response = await social_auth._complete_social_login(
            MagicMock(), _request(), account, None, state_data, provider
        )
    return response, create_session


def _exchange_code(response) -> str:
    return response.headers["location"].split("exchange_code=")[1].split("&")[0]


def _stored_state(redis) -> dict:
    (key,) = [k for k in redis.data if k.startswith("oauth_state:")]
    return json.loads(redis.data[key])


# --- start of the flow -------------------------------------------------------------------------


@pytest.mark.parametrize("provider", ["google", "microsoft", "apple"])
def test_mobile_login_without_a_challenge_is_refused_before_the_provider(client, redis, provider):
    response = client.get(f"/api/v1/auth/{provider}/login", params={"redirect_url": MOBILE})

    assert response.status_code == 400
    assert "location" not in response.headers
    assert not redis.data  # no state to finish the sign-in with


@pytest.mark.parametrize(
    ("challenge", "method"),
    [
        ("short", "S256"),
        ("a" * 42, "S256"),
        ("a" * 129, "S256"),
        ("a" * 42 + "!", "S256"),
        ("a" * 42 + ".", "S256"),  # allowed in a verifier, never produced by base64url
        ("a" * 42 + "=", "S256"),
        (CHALLENGE, "plain"),
        (CHALLENGE, "s256"),
        ("", "S256"),
    ],
)
def test_mobile_login_with_a_malformed_challenge_is_refused(client, redis, challenge, method):
    response = client.get(
        "/api/v1/auth/google/login",
        params={"redirect_url": MOBILE, "code_challenge": challenge, "code_challenge_method": method},
    )

    assert response.status_code == 400
    assert not redis.data


@pytest.mark.parametrize("provider", ["google", "microsoft", "apple"])
def test_mobile_login_with_a_challenge_starts_and_remembers_it(client, redis, provider):
    response = client.get(
        f"/api/v1/auth/{provider}/login",
        params={"redirect_url": MOBILE, "code_challenge": CHALLENGE, "code_challenge_method": "S256"},
    )

    assert response.status_code == 307
    state = _stored_state(redis)
    assert state["code_challenge"] == CHALLENGE and state["redirect_url"] == MOBILE
    assert "nonce_hash" not in state and "set-cookie" not in response.headers


def test_web_login_still_starts_without_a_challenge(client, redis):
    response = client.get("/api/v1/auth/google/login", params={"redirect_url": WEB})

    assert response.status_code == 307
    state = _stored_state(redis)
    assert state["nonce_hash"] and "code_challenge" not in state
    assert "social_login_nonce_google=" in response.headers["set-cookie"]


# --- end of the flow ---------------------------------------------------------------------------


async def test_mobile_callback_without_a_stored_challenge_opens_no_session(redis):
    """A state that reached the callback with neither browser nor PKCE binding gets no exchange code."""
    response, create_session = await _finish({"redirect_url": MOBILE})

    assert response.headers["location"].startswith(f"{MOBILE}?login=error")
    assert "exchange_code" not in response.headers["location"]
    create_session.assert_not_awaited()
    assert not redis.data


@pytest.mark.parametrize("verifier", [None, "", "w" * 64, CHALLENGE, "short"])
async def test_mobile_exchange_without_the_right_verifier_is_refused_and_spends_the_code(redis, verifier):
    response, _ = await _finish({"redirect_url": MOBILE, "code_challenge": CHALLENGE})
    code = _exchange_code(response)

    with pytest.raises(HTTPException) as refused:
        await social_auth._exchange_code_for_tokens(code, verifier, _request())
    assert refused.value.status_code == 400
    assert not redis.data  # single use: the code is gone

    # ... so even the right verifier cannot redeem it afterwards
    with pytest.raises(HTTPException) as spent:
        await social_auth._exchange_code_for_tokens(code, VERIFIER, _request())
    assert spent.value.status_code == 400


async def test_mobile_exchange_with_the_right_verifier_works_once(redis):
    response, _ = await _finish({"redirect_url": MOBILE, "code_challenge": CHALLENGE})
    code = _exchange_code(response)
    assert "set-cookie" not in response.headers

    tokens = await social_auth._exchange_code_for_tokens(code, VERIFIER, _request())
    assert json.loads(tokens.body) == {"access_token": "ACCESS", "refresh_token": "REFRESH"}

    with pytest.raises(HTTPException):
        await social_auth._exchange_code_for_tokens(code, VERIFIER, _request())


@pytest.mark.parametrize("verifier", [None, VERIFIER])
async def test_exchange_code_with_no_binding_at_all_is_never_redeemable(redis, verifier):
    """A stored code carrying neither a browser nonce nor a challenge must not fall through unchecked."""
    await social_auth._store_exchange_tokens("orphan", "ACCESS", "REFRESH")

    with pytest.raises(HTTPException) as refused:
        await social_auth._exchange_code_for_tokens("orphan", verifier, _request())
    assert refused.value.status_code == 400
    assert not redis.data


def test_mobile_exchange_over_http_needs_the_verifier(client, redis):
    """Both the GET and the POST form of /token-exchange enforce the verifier."""
    for attempt, expected in (({}, 400), ({"code_verifier": "w" * 64}, 400), ({"code_verifier": VERIFIER}, 200)):
        for method in ("get", "post"):
            redis.data["oauth_exchange:c"] = json.dumps(
                {"access_token": "ACCESS", "refresh_token": "REFRESH", "code_challenge": CHALLENGE}
            )
            payload = {"code": "c", **attempt}
            if method == "get":
                response = client.get("/api/v1/auth/token-exchange", params=payload)
            else:
                response = client.post("/api/v1/auth/token-exchange", json=payload)
            assert response.status_code == expected, (method, attempt)
            assert "oauth_exchange:c" not in redis.data


async def test_web_flow_still_works_with_its_cookie_and_no_verifier(redis):
    response, _ = await _finish({"redirect_url": WEB, "nonce_hash": "h" * 64})
    code = _exchange_code(response)
    nonce = response.headers["set-cookie"].split("social_login_exchange=")[1].split(";")[0]

    tokens = await social_auth._exchange_code_for_tokens(code, None, _request({"social_login_exchange": nonce}))
    assert json.loads(tokens.body)["access_token"] == "ACCESS"


async def test_web_code_is_still_refused_in_another_browser(redis):
    response, _ = await _finish({"redirect_url": WEB, "nonce_hash": "h" * 64})

    with pytest.raises(HTTPException) as refused:
        await social_auth._exchange_code_for_tokens(_exchange_code(response), VERIFIER, _request())
    assert refused.value.status_code == 400
    assert not redis.data


# --- Microsoft sign-in reads the profile the OAuth client actually returns -------------------


async def test_microsoft_callback_reads_the_normalized_profile(redis, monkeypatch):
    """MicrosoftOAuth.get_user_info returns id/email/name; the callback used to look for Graph's keys."""
    await social_auth._store_oauth_state("st", {"redirect_url": MOBILE, "code_challenge": CHALLENGE})
    monkeypatch.setattr(social_auth, "_get_provider_config", AsyncMock(return_value=PROVIDER_CONFIG))
    oauth = MagicMock()
    oauth.get_access_token = AsyncMock(return_value={"access_token": "ms-token"})
    oauth.get_user_info = AsyncMock(return_value={"id": "oid-1", "email": "user@example.com", "name": "User One"})
    monkeypatch.setattr(social_auth, "MicrosoftOAuth", MagicMock(return_value=oauth))
    link = AsyncMock(return_value=(SimpleNamespace(id=uuid.uuid4()), None, False))
    monkeypatch.setattr(social_auth.AccountLinkingService, "link_or_create_account", link)
    done = AsyncMock(return_value="DONE")
    monkeypatch.setattr(social_auth, "_complete_social_login", done)

    result = await social_auth.microsoft_callback(_request(), code="c", state="st", db=MagicMock())

    assert result == "DONE"
    linked = link.await_args.kwargs
    assert linked["provider_user_id"] == "oid-1"
    assert linked["provider_email"] == "user@example.com"
    assert linked["provider_name"] == "User One"
    assert linked["provider_data"]["email_verified"] is False


class TestAppleUserField:
    """Apple posts `user` as a JSON string on the first sign-in; reading it as a dict made that sign-in fail."""

    def test_name_is_read_from_the_json_string(self):
        from src.controllers.social_auth import _apple_display_name

        assert _apple_display_name('{"name": {"firstName": "Ada", "lastName": "Lovelace"}}') == "Ada Lovelace"
        assert _apple_display_name('{"name": {"firstName": "Ada"}}') == "Ada"

    @pytest.mark.parametrize("value", [None, "", "not json", "[]", '{"name": "x"}', '{"email": "a@b.c"}', {}])
    def test_missing_or_malformed_field_gives_no_name_and_no_error(self, value):
        from src.controllers.social_auth import _apple_display_name

        assert _apple_display_name(value) == ""
