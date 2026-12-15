"""Social login: browser-bound OAuth state, query merging, PKCE for the mobile flow."""

import base64
import hashlib
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.controllers import social_auth

BASE = "https://app.example.com/signin"
VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()


@pytest.fixture
def mobile_scheme(monkeypatch):
    monkeypatch.setattr(social_auth.settings, "mobile_oauth_redirect_scheme", "synkora", raising=False)
    return "synkora://auth-callback"


# ---------------------------------------------------------------------------
# 5. Query merging
# ---------------------------------------------------------------------------


def test_with_query_merges_into_an_existing_query_string():
    url = social_auth._with_query(f"{BASE}?next=%2Fagents&login=old", login="success", exchange_code="a b&c")
    parsed = urlparse(url)
    assert url.count("?") == 1 and parsed.path == "/signin"
    assert parse_qs(parsed.query) == {"next": ["/agents"], "login": ["success"], "exchange_code": ["a b&c"]}


def test_with_query_encodes_values_and_keeps_the_mobile_scheme(mobile_scheme):
    url = social_auth._with_query(mobile_scheme, login="error", message="<script>&x=1")
    assert url.startswith("synkora://auth-callback?") and "<" not in url
    assert parse_qs(urlparse(url).query)["message"] == ["<script>&x=1"]


# ---------------------------------------------------------------------------
# 5. OAuth state is bound to the browser that started the flow
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_web_login_binds_state_to_a_cookie_nonce(monkeypatch):
    store = AsyncMock()
    monkeypatch.setattr(social_auth, "_store_oauth_state", store)

    state, nonce = await social_auth._start_social_login("google", BASE)

    stored = store.await_args.args[1]
    assert store.await_args.args[0] == state and nonce
    assert stored["nonce_hash"] == hashlib.sha256(nonce.encode()).hexdigest()
    assert nonce not in str(stored)  # only the hash is kept server-side

    response = social_auth._authorization_redirect("https://accounts.google.com/o/oauth2/auth", "google", nonce)
    cookie = response.headers["set-cookie"]
    assert f"social_login_nonce_google={nonce}" in cookie
    assert "HttpOnly" in cookie and "samesite=lax" in cookie.lower() and "Path=/api/v1/auth" in cookie


def test_apple_nonce_cookie_survives_the_cross_site_form_post():
    cookie = social_auth._authorization_redirect("https://appleid.apple.com/auth", "apple", "n").headers["set-cookie"]
    assert "samesite=none" in cookie.lower() and "Secure" in cookie and "HttpOnly" in cookie


@pytest.mark.asyncio
async def test_mobile_login_is_not_cookie_bound(monkeypatch, mobile_scheme):
    store = AsyncMock()
    monkeypatch.setattr(social_auth, "_store_oauth_state", store)
    _, nonce = await social_auth._start_social_login("google", mobile_scheme, CHALLENGE)
    assert nonce is None
    assert "nonce_hash" not in store.await_args.args[1] and store.await_args.args[1]["code_challenge"] == CHALLENGE
    assert "set-cookie" not in social_auth._authorization_redirect("https://idp", "google", None).headers


def _callback_request(cookies):
    return SimpleNamespace(cookies=cookies)


def test_callback_requires_the_matching_browser_nonce():
    state = {"redirect_url": f"{BASE}?next=%2Fx", "nonce_hash": hashlib.sha256(b"nonce-1").hexdigest()}

    ok = _callback_request({"social_login_nonce_google": "nonce-1"})
    assert social_auth._browser_binding_error(ok, state, "google") is None

    for cookies in ({}, {"social_login_nonce_google": "other"}, {"social_login_nonce_microsoft": "nonce-1"}):
        response = social_auth._browser_binding_error(_callback_request(cookies), state, "google")
        query = parse_qs(urlparse(response.headers["location"]).query)
        assert query["login"] == ["error"] and query["code"] == ["state_mismatch"] and query["next"] == ["/x"]

    # Mobile flow state carries no nonce and is not cookie-checked
    assert social_auth._browser_binding_error(_callback_request({}), {"redirect_url": BASE}, "google") is None


@pytest.mark.asyncio
async def test_google_callback_from_another_browser_never_reaches_the_provider(monkeypatch):
    state = {"redirect_url": BASE, "nonce_hash": hashlib.sha256(b"victim-never-had-this").hexdigest()}
    monkeypatch.setattr(social_auth, "_get_oauth_state", AsyncMock(return_value=state))
    provider_config = AsyncMock()
    monkeypatch.setattr(social_auth, "_get_provider_config", provider_config)

    response = await social_auth.google_callback(
        SimpleNamespace(cookies={}, client=None, headers={}), code="attacker-code", state="s", db=MagicMock()
    )

    assert parse_qs(urlparse(response.headers["location"]).query)["code"] == ["state_mismatch"]
    provider_config.assert_not_awaited()


# ---------------------------------------------------------------------------
# 6. PKCE on the mobile flow + POST token exchange
# ---------------------------------------------------------------------------


def test_code_challenge_validation():
    assert social_auth._validated_code_challenge(None, None) is None
    assert social_auth._validated_code_challenge(CHALLENGE, None) == CHALLENGE
    assert social_auth._validated_code_challenge(CHALLENGE, "S256") == CHALLENGE
    for challenge, method in ((CHALLENGE, "plain"), ("short", "S256"), ("x" * 42 + "!", "S256")):
        with pytest.raises(HTTPException) as exc:
            social_auth._validated_code_challenge(challenge, method)
        assert exc.value.status_code == 400


def _exchange_client(monkeypatch, stored):
    consume = AsyncMock(side_effect=[stored, None])  # single use
    monkeypatch.setattr(social_auth, "_consume_exchange_tokens", consume)
    app = FastAPI()
    app.include_router(social_auth.router)
    return TestClient(app)


TOKENS = {"access_token": "at", "refresh_token": "rt"}


def test_exchange_over_get_sets_the_refresh_cookie_and_is_single_use(monkeypatch):
    client = _exchange_client(monkeypatch, {**TOKENS, "code_challenge": CHALLENGE})
    params = {"code": "c", "code_verifier": VERIFIER}
    response = client.get("/api/v1/auth/token-exchange", params=params)
    assert response.status_code == 200 and response.json() == TOKENS
    assert "refresh_token=rt" in response.headers["set-cookie"]
    assert client.get("/api/v1/auth/token-exchange", params=params).status_code == 400


def test_exchange_code_bound_to_nothing_is_refused(monkeypatch):
    client = _exchange_client(monkeypatch, dict(TOKENS))
    response = client.get("/api/v1/auth/token-exchange", params={"code": "c"})
    assert response.status_code == 400 and "access_token" not in response.text


def test_exchange_accepts_the_code_in_a_post_body(monkeypatch):
    client = _exchange_client(monkeypatch, {**TOKENS, "code_challenge": CHALLENGE})
    response = client.post("/api/v1/auth/token-exchange", json={"code": "c", "code_verifier": VERIFIER})
    assert response.status_code == 200 and response.json() == TOKENS


@pytest.mark.parametrize("verifier", [None, "w" * 64, "short"])
def test_exchange_with_challenge_requires_the_matching_verifier(monkeypatch, verifier):
    client = _exchange_client(monkeypatch, {**TOKENS, "code_challenge": CHALLENGE})
    body = {"code": "c"} | ({"code_verifier": verifier} if verifier else {})
    response = client.post("/api/v1/auth/token-exchange", json=body)
    assert response.status_code == 400 and "access_token" not in response.text
    # The intercepted code is burnt by the failed attempt
    assert client.post("/api/v1/auth/token-exchange", json={"code": "c", "code_verifier": VERIFIER}).status_code == 400


def test_exchange_with_challenge_and_correct_verifier(monkeypatch):
    client = _exchange_client(monkeypatch, {**TOKENS, "code_challenge": CHALLENGE})
    response = client.post("/api/v1/auth/token-exchange", json={"code": "c", "code_verifier": VERIFIER})
    assert response.status_code == 200 and response.json() == TOKENS  # challenge is not echoed


@pytest.mark.asyncio
async def test_challenge_travels_from_login_state_to_the_exchange_code(monkeypatch, mobile_scheme):
    tenant_id = uuid.uuid4()
    monkeypatch.setattr(social_auth, "select_login_tenant", AsyncMock(return_value=(tenant_id, False)))
    monkeypatch.setattr(
        social_auth.SessionService,
        "create_session",
        AsyncMock(return_value={"access_token": "at", "refresh_token": "rt"}),
    )
    store = AsyncMock()
    monkeypatch.setattr(social_auth, "_store_exchange_tokens", store)
    account = SimpleNamespace(id=uuid.uuid4(), two_factor_enabled=False, two_factor_secret=None)
    request = SimpleNamespace(client=None, headers={})

    response = await social_auth._complete_social_login(
        MagicMock(), request, account, None, {"redirect_url": mobile_scheme, "code_challenge": CHALLENGE}, "google"
    )

    assert store.await_args.kwargs["code_challenge"] == CHALLENGE
    assert response.headers["location"].startswith("synkora://auth-callback?login=success")


# ---------------------------------------------------------------------------
# 4. mfa_required workspace, no TOTP yet: social sign-in gets a 2FA-setup session
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_social_login_into_mfa_tenant_without_totp_gets_setup_session(monkeypatch):
    monkeypatch.setattr(social_auth, "select_login_tenant", AsyncMock(return_value=(None, True)))
    create = AsyncMock(return_value={"access_token": "at", "refresh_token": "rt"})
    monkeypatch.setattr(social_auth.SessionService, "create_session", create)
    monkeypatch.setattr(social_auth, "_store_exchange_tokens", AsyncMock())
    account = SimpleNamespace(id=uuid.uuid4(), two_factor_enabled=False, two_factor_secret=None)
    request = SimpleNamespace(client=None, headers={})

    response = await social_auth._complete_social_login(
        MagicMock(), request, account, None, {"redirect_url": BASE, "nonce_hash": "h" * 64}, "google"
    )

    query = parse_qs(urlparse(response.headers["location"]).query)
    assert query["login"] == ["success"] and query["mfa_setup_required"] == ["1"]
    assert create.await_args.kwargs["mfa_setup_required"] is True and create.await_args.args[2] is None
