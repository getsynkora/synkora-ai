"""Additional unit tests for the social auth controller.

Covers the Redis-backed state helpers, platform provider config loading, the
Google/Microsoft/Apple login and callback flows, and linked-provider management.
"""

import hashlib
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.responses import RedirectResponse
from fastapi.testclient import TestClient

from src.controllers import social_auth
from src.controllers.social_auth import (
    _check_2fa_required,
    _complete_social_login,
    _consume_exchange_tokens,
    _get_oauth_state,
    _get_provider_config,
    _get_redis_client,
    _store_exchange_tokens,
    _store_oauth_state,
    router,
)
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, require_unpinned_session

BASE_URL = "https://app.example.com"
SIGNIN = f"{BASE_URL}/signin"
AUTH_URL = "https://idp.example.com/authorize?state=abc"
PROVIDER_CONFIG = {
    "client_id": "cid",
    "client_secret": "plain-secret",
    "redirect_uri": "https://api.example.com/cb",
    "config": {},
}

PROVIDERS = {
    "google": SimpleNamespace(
        cls_attr="GoogleOAuth",
        user_info={"id": "g-1", "email": "jane@example.com", "name": "Jane", "picture": "p", "email_verified": True},
        linked_name="Jane",
    ),
    "microsoft": SimpleNamespace(
        cls_attr="MicrosoftOAuth",
        user_info={"id": "m-1", "userPrincipalName": "jane@example.com", "displayName": "Jane", "jobTitle": "Eng"},
        linked_name="Jane",
    ),
    "apple": SimpleNamespace(
        cls_attr="AppleOAuth",
        user_info={"sub": "a-1", "email": "jane@example.com"},
        linked_name=None,
    ),
}


def _query(response):
    parsed = urlparse(response.headers["location"])
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}", {k: v[0] for k, v in parse_qs(parsed.query).items()}


def _result(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


# ---------------------------------------------------------------------------
# Redis-backed helpers
# ---------------------------------------------------------------------------


class TestRedisHelpers:
    def test_get_redis_client_returns_client(self, monkeypatch):
        client = MagicMock()
        monkeypatch.setattr("src.config.redis.get_redis_async", lambda: client)

        assert _get_redis_client() is client

    def test_get_redis_client_fails_closed_when_unavailable(self, monkeypatch):
        monkeypatch.setattr("src.config.redis.get_redis_async", lambda: None)

        with pytest.raises(RuntimeError, match="temporarily unavailable"):
            _get_redis_client()

    async def test_store_oauth_state_uses_ttl(self, monkeypatch):
        redis = AsyncMock()
        monkeypatch.setattr(social_auth, "_get_redis_client", lambda: redis)

        await _store_oauth_state("abc", {"provider": "google"})

        redis.setex.assert_awaited_once_with("oauth_state:abc", 600, json.dumps({"provider": "google"}))

    async def test_get_oauth_state_is_single_use(self, monkeypatch):
        redis = AsyncMock()
        redis.getdel.side_effect = [json.dumps({"provider": "google"}), None]
        monkeypatch.setattr(social_auth, "_get_redis_client", lambda: redis)

        assert await _get_oauth_state("abc") == {"provider": "google"}
        assert await _get_oauth_state("abc") is None
        redis.getdel.assert_awaited_with("oauth_state:abc")

    async def test_get_oauth_state_redis_down_is_invalid_state(self, monkeypatch):
        def down():
            raise RuntimeError("OAuth service temporarily unavailable")

        monkeypatch.setattr(social_auth, "_get_redis_client", down)

        assert await _get_oauth_state("abc") is None
        assert await _consume_exchange_tokens("abc") is None

    async def test_store_exchange_tokens_with_and_without_challenge(self, monkeypatch):
        redis = AsyncMock()
        monkeypatch.setattr(social_auth, "_get_redis_client", lambda: redis)

        await _store_exchange_tokens("code-1", "at", "rt")
        await _store_exchange_tokens("code-2", "at", "rt", code_challenge="challenge")

        first, second = redis.setex.await_args_list
        assert first.args[:2] == ("oauth_exchange:code-1", 60)
        assert json.loads(first.args[2]) == {"access_token": "at", "refresh_token": "rt"}
        assert json.loads(second.args[2]) == {
            "access_token": "at",
            "refresh_token": "rt",
            "code_challenge": "challenge",
        }


class TestCheck2faRequired:
    @pytest.mark.parametrize(
        ("enabled", "secret", "expected"),
        [
            ("true", "S3CRET", True),
            ("TRUE", "S3CRET", True),
            ("false", "S3CRET", False),
            (1, "S3CRET", True),
            (0, "S3CRET", False),
            (True, None, False),
        ],
    )
    def test_strict_coercion(self, enabled, secret, expected):
        account = SimpleNamespace(two_factor_enabled=enabled, two_factor_secret=secret)

        assert _check_2fa_required(account) is expected


# ---------------------------------------------------------------------------
# _get_provider_config
# ---------------------------------------------------------------------------


def _provider_row(enabled=True):
    return SimpleNamespace(
        client_id="cid",
        client_secret="encrypted",
        redirect_uri="https://api.example.com/cb",
        config=None,
        enabled=enabled,
    )


class TestGetProviderConfig:
    def _db(self, provider_row):
        db = AsyncMock()
        db.execute.side_effect = [_result(SimpleNamespace(id=uuid.uuid4())), _result(provider_row)]
        return db

    @pytest.mark.parametrize("enabled", [True, "true", "TRUE"])
    async def test_returns_decrypted_config(self, monkeypatch, enabled):
        monkeypatch.setattr(social_auth, "decrypt_value", MagicMock(return_value="plain-secret"))

        config = await _get_provider_config(self._db(_provider_row(enabled)), "google")

        assert config == PROVIDER_CONFIG

    async def test_unconfigured_provider_is_404(self):
        with pytest.raises(HTTPException) as exc:
            await _get_provider_config(self._db(None), "google")

        assert exc.value.status_code == 404
        assert "Google social login is not configured" in exc.value.detail

    @pytest.mark.parametrize("enabled", [False, "false", None])
    async def test_disabled_provider_is_403(self, monkeypatch, enabled):
        decrypt = MagicMock()
        monkeypatch.setattr(social_auth, "decrypt_value", decrypt)

        with pytest.raises(HTTPException) as exc:
            await _get_provider_config(self._db(_provider_row(enabled)), "microsoft")

        assert exc.value.status_code == 403
        assert "Microsoft social login is currently disabled" in exc.value.detail
        decrypt.assert_not_called()

    async def test_undecryptable_secret_is_500(self, monkeypatch):
        monkeypatch.setattr(social_auth, "decrypt_value", MagicMock(side_effect=ValueError("bad key")))

        with pytest.raises(HTTPException) as exc:
            await _get_provider_config(self._db(_provider_row()), "google")

        assert exc.value.status_code == 500
        assert exc.value.detail == "Error loading provider configuration"

    async def test_db_failure_is_500(self):
        db = AsyncMock()
        db.execute.side_effect = RuntimeError("db down")

        with pytest.raises(HTTPException) as exc:
            await _get_provider_config(db, "apple")

        assert exc.value.status_code == 500
        assert exc.value.detail == "Error loading apple configuration"


# ---------------------------------------------------------------------------
# login / callback endpoints
# ---------------------------------------------------------------------------


@pytest.fixture(params=sorted(PROVIDERS))
def flow(request, monkeypatch):
    """A TestClient with one provider's OAuth client and all collaborators mocked."""
    name = request.param
    spec = PROVIDERS[name]

    oauth = MagicMock()
    oauth.get_authorization_url.return_value = AUTH_URL
    oauth.get_access_token = AsyncMock(return_value={"access_token": "provider-access"})
    oauth.get_user_info = AsyncMock(return_value=dict(spec.user_info))
    oauth_cls = MagicMock(return_value=oauth)
    monkeypatch.setattr(social_auth, spec.cls_attr, oauth_cls)

    f = SimpleNamespace(
        name=name,
        spec=spec,
        oauth=oauth,
        oauth_cls=oauth_cls,
        db=AsyncMock(),
        provider_config=AsyncMock(return_value=dict(PROVIDER_CONFIG)),
        store_state=AsyncMock(),
        get_state=AsyncMock(return_value={"provider": name, "redirect_url": SIGNIN, "flow_type": "social_login"}),
        link=AsyncMock(return_value=(MagicMock(name="account"), MagicMock(name="tenant"), False)),
        complete=AsyncMock(),
    )
    monkeypatch.setattr(social_auth, "_get_provider_config", f.provider_config)
    monkeypatch.setattr(social_auth, "_store_oauth_state", f.store_state)
    monkeypatch.setattr(social_auth, "_get_oauth_state", f.get_state)
    monkeypatch.setattr(social_auth, "get_app_base_url", AsyncMock(return_value=BASE_URL))
    monkeypatch.setattr(social_auth.AccountLinkingService, "link_or_create_account", f.link)
    monkeypatch.setattr(social_auth, "_complete_social_login", f.complete)

    app = FastAPI()
    app.include_router(router)

    async def mock_db():
        yield f.db

    app.dependency_overrides[get_async_db] = mock_db
    f.client = TestClient(app, follow_redirects=False)

    def callback(cookies=None, **params):
        if cookies:
            for key, value in cookies.items():
                f.client.cookies.set(key, value)
        if name == "apple":
            return f.client.post("/api/v1/auth/apple/callback", data=params)
        return f.client.get(f"/api/v1/auth/{name}/callback", params=params)

    f.callback = callback
    return f


class TestLogin:
    def test_redirects_to_provider_with_browser_bound_state(self, flow):
        response = flow.client.get(f"/api/v1/auth/{flow.name}/login", params={"redirect_url": "/dashboard"})

        assert response.status_code == 307
        assert response.headers["location"] == AUTH_URL
        flow.provider_config.assert_awaited_once_with(flow.db, flow.name)
        flow.oauth_cls.assert_called_once_with(
            client_id="cid", client_secret="plain-secret", redirect_uri="https://api.example.com/cb"
        )

        state, data = flow.store_state.await_args.args
        flow.oauth.get_authorization_url.assert_called_once_with(state=state)
        assert data["provider"] == flow.name
        assert data["redirect_url"] == f"{BASE_URL}/dashboard"
        assert data["flow_type"] == "social_login"
        assert "code_challenge" not in data

        cookie_header = response.headers["set-cookie"]
        cookie_name = f"social_login_nonce_{flow.name}"
        nonce = response.cookies[cookie_name]
        assert data["nonce_hash"] == hashlib.sha256(nonce.encode()).hexdigest()
        assert "HttpOnly" in cookie_header
        # Apple returns with a cross-site form POST, which needs SameSite=None; Secure.
        expected_samesite = "samesite=none" if flow.name == "apple" else "samesite=lax"
        assert expected_samesite in cookie_header.lower()

    def test_foreign_redirect_falls_back_to_signin_and_keeps_pkce_challenge(self, flow):
        challenge = "c" * 43

        flow.client.get(
            f"/api/v1/auth/{flow.name}/login",
            params={
                "redirect_url": "https://evil.example.com/steal",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
        )

        data = flow.store_state.await_args.args[1]
        assert data["redirect_url"] == SIGNIN
        assert data["code_challenge"] == challenge

    def test_rejects_non_s256_pkce_method(self, flow):
        response = flow.client.get(
            f"/api/v1/auth/{flow.name}/login", params={"code_challenge": "c" * 43, "code_challenge_method": "plain"}
        )

        assert response.status_code == 400
        flow.store_state.assert_not_awaited()

    def test_state_store_failure_is_generic_500(self, flow):
        flow.store_state.side_effect = RuntimeError("OAuth service temporarily unavailable")

        response = flow.client.get(f"/api/v1/auth/{flow.name}/login")

        assert response.status_code == 500
        assert response.json()["detail"] == "Internal server error"


class TestCallback:
    def test_success_links_account_and_completes_login(self, flow):
        flow.complete.return_value = RedirectResponse(url=f"{SIGNIN}?login=success", status_code=302)

        response = flow.callback(code="auth-code", state="state-1")

        assert response.status_code == 302
        assert response.headers["location"] == f"{SIGNIN}?login=success"
        flow.get_state.assert_awaited_once_with("state-1")
        flow.oauth.get_access_token.assert_awaited_once_with("auth-code")
        flow.oauth.get_user_info.assert_awaited_once_with("provider-access")

        link_kwargs = flow.link.await_args.kwargs
        assert link_kwargs["db"] is flow.db
        assert link_kwargs["provider"] == flow.name
        assert link_kwargs["provider_user_id"] == flow.spec.user_info.get("id", flow.spec.user_info.get("sub"))
        assert link_kwargs["provider_email"] == "jane@example.com"
        assert link_kwargs["provider_name"] == flow.spec.linked_name
        if flow.name == "microsoft":
            # Graph addresses are tenant-admin controlled and must never be trusted as verified.
            assert link_kwargs["provider_data"]["email_verified"] is False

        account, tenant, _is_new = flow.link.return_value
        args = flow.complete.await_args.args
        assert args[0] is flow.db
        assert args[2:] == (account, tenant, flow.get_state.return_value, flow.name)

    def test_invalid_state_is_400(self, flow):
        flow.get_state.return_value = None

        response = flow.callback(code="auth-code", state="state-1")

        assert response.status_code == 400
        assert response.json()["detail"] == "Invalid or expired state parameter"
        flow.oauth.get_access_token.assert_not_awaited()

    def test_state_from_another_browser_is_refused(self, flow):
        flow.get_state.return_value["nonce_hash"] = hashlib.sha256(b"the-real-nonce").hexdigest()

        response = flow.callback(
            cookies={f"social_login_nonce_{flow.name}": "attacker-nonce"}, code="auth-code", state="state-1"
        )

        assert response.status_code == 302
        url, query = _query(response)
        assert url == SIGNIN
        assert query["login"] == "error"
        assert query["code"] == "state_mismatch"
        flow.provider_config.assert_not_awaited()
        flow.link.assert_not_awaited()

    def test_matching_browser_nonce_is_accepted(self, flow):
        flow.complete.return_value = RedirectResponse(url=SIGNIN, status_code=302)
        flow.get_state.return_value["nonce_hash"] = hashlib.sha256(b"the-real-nonce").hexdigest()

        response = flow.callback(
            cookies={f"social_login_nonce_{flow.name}": "the-real-nonce"}, code="auth-code", state="state-1"
        )

        assert response.status_code == 302
        flow.complete.assert_awaited_once()

    def test_missing_access_token_is_400(self, flow):
        flow.oauth.get_access_token.return_value = {}

        response = flow.callback(code="auth-code", state="state-1")

        assert response.status_code == 400
        assert response.json()["detail"] == "Failed to get access token"
        flow.oauth.get_user_info.assert_not_awaited()

    def test_incomplete_user_info_is_400(self, flow):
        flow.oauth.get_user_info.return_value = {"name": "No Id Or Email"}

        response = flow.callback(code="auth-code", state="state-1")

        assert response.status_code == 400
        assert "Failed to get user information" in response.json()["detail"]
        flow.link.assert_not_awaited()

    def test_unlinkable_existing_account_redirects_with_account_exists(self, flow):
        flow.link.side_effect = ValueError("An account with this email already exists")

        response = flow.callback(code="auth-code", state="state-1")

        assert response.status_code == 302
        url, query = _query(response)
        assert url == SIGNIN
        assert query == {"login": "account_exists", "message": "An account with this email already exists"}
        flow.complete.assert_not_awaited()

    def test_provider_failure_redirects_with_generic_error(self, flow):
        flow.oauth.get_access_token.side_effect = RuntimeError("secret upstream detail")

        response = flow.callback(code="auth-code", state="state-1")

        url, query = _query(response)
        assert url == SIGNIN
        assert query == {"login": "error", "message": "Sign-in failed. Please try again."}
        flow.complete.assert_not_awaited()


class TestAppleCallbackForm:
    @pytest.mark.parametrize("flow", ["apple"], indirect=True)
    def test_missing_code_or_state_is_400(self, flow):
        response = flow.client.post("/api/v1/auth/apple/callback", data={"state": "state-1"})

        assert response.status_code == 400
        assert response.json()["detail"] == "Missing code or state parameter"
        flow.get_state.assert_not_awaited()


class TestMicrosoftEmailSource:
    @pytest.mark.parametrize("flow", ["microsoft"], indirect=True)
    def test_mail_is_preferred_over_user_principal_name(self, flow):
        flow.complete.return_value = RedirectResponse(url=SIGNIN, status_code=302)
        flow.oauth.get_user_info.return_value = {
            "id": "m-1",
            "mail": "jane.doe@example.com",
            "userPrincipalName": "jdoe@corp.onmicrosoft.com",
        }

        flow.callback(code="auth-code", state="state-1")

        assert flow.link.await_args.kwargs["provider_email"] == "jane.doe@example.com"


# ---------------------------------------------------------------------------
# _complete_social_login
# ---------------------------------------------------------------------------


class TestCompleteSocialLogin:
    async def test_account_without_any_tenant_is_500(self, monkeypatch):
        monkeypatch.setattr(social_auth, "select_login_tenant", AsyncMock(return_value=(None, False)))
        create_session = AsyncMock()
        monkeypatch.setattr(social_auth.SessionService, "create_session", create_session)
        request = MagicMock()
        request.client.host = "203.0.113.9"
        request.headers = {}
        account = SimpleNamespace(id=uuid.uuid4(), two_factor_enabled=False, two_factor_secret=None)

        with pytest.raises(HTTPException) as exc:
            await _complete_social_login(AsyncMock(), request, account, None, {"redirect_url": SIGNIN}, "google")

        assert exc.value.status_code == 500
        assert exc.value.detail == "User account has no tenant association"
        create_session.assert_not_awaited()


# ---------------------------------------------------------------------------
# account management
# ---------------------------------------------------------------------------


@pytest.fixture
def account_client(monkeypatch):
    app = FastAPI()
    app.include_router(router)
    db = AsyncMock()
    account = MagicMock(id=uuid.uuid4())

    async def mock_db():
        yield db

    app.dependency_overrides[get_async_db] = mock_db
    app.dependency_overrides[get_current_account] = lambda: account
    app.dependency_overrides[require_unpinned_session] = lambda: None
    return SimpleNamespace(client=TestClient(app), db=db, account=account)


class TestLinkedProviders:
    def test_no_linked_providers(self, account_client, monkeypatch):
        get_linked = AsyncMock(return_value=[])
        monkeypatch.setattr(social_auth.AccountLinkingService, "get_linked_providers", get_linked)

        response = account_client.client.get("/api/v1/auth/linked-providers")

        assert response.status_code == 200
        assert response.json() == {"providers": []}
        get_linked.assert_awaited_once_with(account_client.db, account_client.account.id)

    def test_service_failure_is_500(self, account_client, monkeypatch):
        monkeypatch.setattr(
            social_auth.AccountLinkingService, "get_linked_providers", AsyncMock(side_effect=RuntimeError("db down"))
        )

        response = account_client.client.get("/api/v1/auth/linked-providers")

        assert response.status_code == 500
        assert response.json()["detail"] == "Internal server error"


class TestUnlinkProvider:
    def test_unlinks_provider(self, account_client, monkeypatch):
        unlink = AsyncMock(return_value=True)
        monkeypatch.setattr(social_auth.AccountLinkingService, "unlink_provider", unlink)

        response = account_client.client.delete("/api/v1/auth/unlink-provider/google")

        assert response.status_code == 200
        assert response.json() == {"success": True, "message": "Google account unlinked successfully"}
        unlink.assert_awaited_once_with(account_client.db, account_client.account.id, "google")

    def test_refusal_is_400_with_reason(self, account_client, monkeypatch):
        monkeypatch.setattr(
            social_auth.AccountLinkingService,
            "unlink_provider",
            AsyncMock(side_effect=ValueError("Cannot unlink the only login method")),
        )

        response = account_client.client.delete("/api/v1/auth/unlink-provider/google")

        assert response.status_code == 400
        assert response.json()["detail"] == "Cannot unlink the only login method"

    def test_unexpected_failure_is_500(self, account_client, monkeypatch):
        monkeypatch.setattr(
            social_auth.AccountLinkingService, "unlink_provider", AsyncMock(side_effect=RuntimeError("db down"))
        )

        response = account_client.client.delete("/api/v1/auth/unlink-provider/google")

        assert response.status_code == 500
        assert response.json()["detail"] == "Internal server error"

    def test_link_provider_is_gone(self, account_client):
        response = account_client.client.post(
            "/api/v1/auth/link-provider",
            json={"provider": "google", "provider_user_id": "g-1", "provider_email": "jane@example.com"},
        )

        assert response.status_code == 410
