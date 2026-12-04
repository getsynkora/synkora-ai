"""Unit tests for the Twitter, Zendesk, Zoho CRM and Zoom OAuth controllers.

The four controllers share one shape (authorize -> provider redirect, callback -> token
storage), so the tests are parametrized over a small per-provider spec. Endpoint
functions are called directly with all collaborators (DB, state store, provider client)
mocked; the real redirect helpers are kept so the Location headers can be asserted.
"""

import uuid
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import HTTPException

from src.controllers.oauth import twitter, zendesk, zoho, zoom
from src.controllers.oauth.base import OAUTH_BINDING_COOKIE, _binding_hash
from src.models.user_oauth_token import UserOAuthToken

BASE_URL = "https://app.example.com"
REDIRECT = f"{BASE_URL}/oauth-apps"
AUTH_URL = "https://provider.example.com/authorize?state=state-123"
NONCE = "n" * 40

SPECS = {
    "twitter": SimpleNamespace(
        name="twitter",
        mod=twitter,
        authorize=twitter.twitter_authorize,
        callback=twitter.twitter_callback,
        oauth_cls_target="src.services.oauth.twitter_oauth.TwitterOAuth",
        exchange="get_access_token",
        provider="twitter",
        api_token_shortcut=True,
        user_info={"id": "u-1", "username": "birdy"},
        identity=("user", "birdy"),
        display_name="@birdy",
    ),
    "zendesk": SimpleNamespace(
        name="zendesk",
        mod=zendesk,
        authorize=zendesk.zendesk_authorize,
        callback=zendesk.zendesk_callback,
        oauth_cls_target="src.controllers.oauth.zendesk.ZendeskOAuth",
        exchange="get_access_token",
        provider="zendesk",
        api_token_shortcut=True,
        user_info={"id": "u-1", "email": "agent@example.com", "name": "Agent Smith"},
        identity=("email", "agent@example.com"),
        display_name="Agent Smith",
    ),
    "zoho": SimpleNamespace(
        name="zoho",
        mod=zoho,
        authorize=zoho.zoho_authorize,
        callback=zoho.zoho_callback,
        oauth_cls_target="src.controllers.oauth.zoho.ZohoCRMOAuth",
        exchange="get_access_token",
        provider="zoho_crm",
        api_token_shortcut=False,
        user_info={"id": "u-1", "email": "agent@example.com", "name": "Agent Smith"},
        identity=("email", "agent@example.com"),
        display_name="Agent Smith",
    ),
    "zoom": SimpleNamespace(
        name="zoom",
        mod=zoom,
        authorize=zoom.zoom_authorize,
        callback=zoom.zoom_callback,
        oauth_cls_target="src.services.oauth.zoom_oauth.ZoomOAuth",
        exchange="exchange_code",
        provider="zoom",
        api_token_shortcut=True,
        user_info={"id": "u-1", "email": "agent@example.com", "first_name": "Agent", "last_name": "Smith"},
        identity=("email", "agent@example.com"),
        display_name="Agent Smith",
    ),
}


def _oauth_app(**overrides):
    app = MagicMock()
    app.id = 7
    app.tenant_id = uuid.uuid4()
    app.auth_method = "oauth"
    app.client_id = "client-id"
    app.client_secret = "encrypted-secret"
    app.redirect_uri = "https://api.example.com/cb"
    app.scopes = None
    app.config = {"subdomain": "acme", "data_center": "eu"}
    app.is_platform_app = False
    app.access_token = None
    app.refresh_token = None
    app.token_expires_at = None
    for key, value in overrides.items():
        setattr(app, key, value)
    return app


def _query(response):
    parsed = urlparse(response.headers["location"])
    return parsed, {k: v[0] for k, v in parse_qs(parsed.query).items()}


@pytest.fixture(params=sorted(SPECS))
def env(request, monkeypatch):
    """Patch every collaborator of one provider's controller module."""
    spec = SPECS[request.param]
    mod = spec.mod
    monkeypatch.delenv("APP_BASE_URL", raising=False)

    oauth = MagicMock()
    if spec.name == "twitter":
        oauth.get_authorization_url.return_value = (AUTH_URL, "pkce-verifier")
    else:
        oauth.get_authorization_url.return_value = AUTH_URL
    exchange = AsyncMock(
        return_value={"access_token": "access-1", "refresh_token": "refresh-1", "expires_in": 3600},
    )
    setattr(oauth, spec.exchange, exchange)
    oauth.get_user_info = AsyncMock(return_value=dict(spec.user_info))
    oauth_cls = MagicMock(return_value=oauth)
    monkeypatch.setattr(spec.oauth_cls_target, oauth_cls)

    app = _oauth_app()
    state_data = {
        "oauth_app_id": 7,
        "redirect_url": REDIRECT,
        "user_level": False,
        "account_id": str(uuid.uuid4()),
        "tenant_id": str(uuid.uuid4()),
        "code_verifier": "pkce-verifier",
    }
    e = SimpleNamespace(
        spec=spec,
        mod=mod,
        app=app,
        oauth=oauth,
        oauth_cls=oauth_cls,
        exchange=exchange,
        state_data=state_data,
        db=AsyncMock(),
        tenant_id=uuid.uuid4(),
        account=MagicMock(id=uuid.uuid4(), auth_version=3),
        request=MagicMock(cookies={OAUTH_BINDING_COOKIE: NONCE}),
        authorize_connection=AsyncMock(),
        get_app_secure=AsyncMock(return_value=app),
        get_callback_app=AsyncMock(return_value=app),
        get_base_url=AsyncMock(return_value=BASE_URL),
        decrypt=MagicMock(return_value="plain-secret"),
        encrypt=MagicMock(side_effect=lambda v: f"enc({v})"),
        create_state=MagicMock(return_value="state-123"),
        get_state=MagicMock(return_value=state_data),
        update_state=MagicMock(),
        tenant_clone=AsyncMock(),
    )
    e.db.add = MagicMock()
    monkeypatch.setattr(mod, "_authorize_oauth_connection", e.authorize_connection)
    monkeypatch.setattr(mod, "_get_oauth_app_secure", e.get_app_secure)
    monkeypatch.setattr(mod, "_get_callback_oauth_app", e.get_callback_app)
    monkeypatch.setattr(mod, "_get_or_create_tenant_clone", e.tenant_clone)
    monkeypatch.setattr(mod, "get_app_base_url", e.get_base_url)
    monkeypatch.setattr(mod, "decrypt_value", e.decrypt)
    monkeypatch.setattr(mod, "encrypt_value", e.encrypt)
    monkeypatch.setattr(mod, "create_oauth_state", e.create_state)
    monkeypatch.setattr(mod, "get_oauth_state", e.get_state)
    if spec.name == "twitter":
        monkeypatch.setattr(mod, "update_oauth_state", e.update_state)
    return e


async def _authorize(e, **kwargs):
    params = {
        "request": e.request,
        "oauth_app_id": 7,
        "redirect_url": None,
        "user_level": False,
        "current_account": e.account,
        "tenant_id": e.tenant_id,
        "db": e.db,
    }
    params.update(kwargs)
    return await e.spec.authorize(**params)


async def _callback(e):
    return await e.spec.callback(code="auth-code", state="state-123", db=e.db)


def _existing_token_result(e, token):
    result = MagicMock()
    result.scalar_one_or_none.return_value = token
    e.db.execute = AsyncMock(return_value=result)


# ---------------------------------------------------------------------------
# authorize
# ---------------------------------------------------------------------------


class TestAuthorize:
    async def test_user_level_requires_account(self, env):
        with pytest.raises(HTTPException) as exc:
            await _authorize(env, user_level=True, current_account=None)

        assert exc.value.status_code == 401
        env.get_app_secure.assert_not_awaited()

    async def test_unknown_app_is_404(self, env):
        env.get_app_secure.return_value = None

        with pytest.raises(HTTPException) as exc:
            await _authorize(env)

        assert exc.value.status_code == 404
        env.authorize_connection.assert_awaited_once_with(env.db, env.account, env.tenant_id, False)
        env.get_app_secure.assert_awaited_once_with(env.db, 7, tenant_id=env.tenant_id, require_tenant=True)

    async def test_api_token_app_skips_oauth_flow(self, env):
        if not env.spec.api_token_shortcut:
            pytest.skip("provider has no api_token shortcut")
        env.app.auth_method = "api_token"

        response = await _authorize(env)

        parsed, query = _query(response)
        assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == REDIRECT
        assert query == {"oauth": "success", "provider": env.spec.provider, "method": "api_token"}
        env.create_state.assert_not_called()

    async def test_secret_decrypt_failure_is_500(self, env):
        env.decrypt.side_effect = ValueError("bad key")

        with pytest.raises(HTTPException) as exc:
            await _authorize(env)

        assert exc.value.status_code == 500
        assert exc.value.detail == "Failed to decrypt OAuth credentials"
        env.create_state.assert_not_called()

    async def test_state_store_failure_is_500(self, env):
        env.create_state.return_value = None

        with pytest.raises(HTTPException) as exc:
            await _authorize(env)

        assert exc.value.status_code == 500
        assert exc.value.detail == "Failed to create OAuth state"

    async def test_success_redirects_to_provider_with_bound_state(self, env):
        response = await _authorize(env, user_level=True)

        assert response.headers["location"] == AUTH_URL
        assert f"{OAUTH_BINDING_COOKIE}={NONCE}" in response.headers["set-cookie"]
        env.create_state.assert_called_once_with(
            {
                "oauth_app_id": 7,
                "redirect_url": REDIRECT,
                "user_level": True,
                "account_id": str(env.account.id),
                "auth_version": 3,
                "tenant_id": str(env.tenant_id),
                "browser_binding": _binding_hash(NONCE),
            }
        )
        ctor_kwargs = env.oauth_cls.call_args.kwargs
        assert ctor_kwargs["client_id"] == "client-id"
        assert ctor_kwargs["client_secret"] == "plain-secret"
        assert ctor_kwargs["redirect_uri"] == "https://api.example.com/cb"
        assert env.oauth.get_authorization_url.call_args.kwargs["state"] == "state-123"

    async def test_success_uses_explicit_redirect_and_app_scopes(self, env):
        env.app.scopes = ["custom.scope"]
        env.account.auth_version = None

        await _authorize(env, redirect_url=f"{BASE_URL}/custom", tenant_id=None)

        state_payload = env.create_state.call_args.args[0]
        assert state_payload["redirect_url"] == f"{BASE_URL}/custom"
        assert state_payload["auth_version"] == 0
        assert state_payload["tenant_id"] is None
        if env.spec.name != "zoom":
            assert env.oauth.get_authorization_url.call_args.kwargs["scopes"] == ["custom.scope"]

    async def test_unexpected_error_is_generic_500(self, env):
        env.get_base_url.side_effect = RuntimeError("db down")

        with pytest.raises(HTTPException) as exc:
            await _authorize(env)

        assert exc.value.status_code == 500
        assert exc.value.detail == "Internal server error"


# ---------------------------------------------------------------------------
# callback
# ---------------------------------------------------------------------------


class TestCallback:
    async def test_unknown_state_is_400(self, env):
        env.get_state.return_value = None

        with pytest.raises(HTTPException) as exc:
            await _callback(env)

        assert exc.value.status_code == 400
        assert exc.value.detail == "Invalid or expired state parameter"
        env.get_callback_app.assert_not_awaited()

    async def test_missing_app_is_404(self, env):
        env.get_callback_app.return_value = None

        with pytest.raises(HTTPException) as exc:
            await _callback(env)

        assert exc.value.status_code == 404
        env.exchange.assert_not_awaited()

    async def test_missing_access_token_is_400(self, env):
        env.exchange.return_value = {"error": "invalid_grant"}

        with pytest.raises(HTTPException) as exc:
            await _callback(env)

        assert exc.value.status_code == 400
        assert exc.value.detail == "Failed to get access token"
        env.db.commit.assert_not_awaited()

    async def test_app_level_stores_encrypted_tokens_on_app(self, env):
        response = await _callback(env)

        assert env.app.access_token == "enc(access-1)"
        if env.spec.name == "zendesk":
            # Zendesk tokens never expire and have no refresh token.
            assert env.app.token_expires_at is None
        else:
            assert env.app.refresh_token == "enc(refresh-1)"
            assert isinstance(env.app.token_expires_at, datetime)
        env.tenant_clone.assert_not_awaited()
        env.db.commit.assert_awaited_once()
        env.get_callback_app.assert_awaited_once_with(env.db, env.state_data)

        parsed, query = _query(response)
        assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == REDIRECT
        key, value = env.spec.identity
        assert query == {"oauth": "success", "provider": env.spec.provider, key: value, "user_level": "False"}

    async def test_app_level_without_refresh_or_expiry(self, env):
        env.exchange.return_value = {"access_token": "access-2"}

        await _callback(env)

        assert env.app.access_token == "enc(access-2)"
        assert env.app.refresh_token is None
        assert env.app.token_expires_at is None
        env.encrypt.assert_called_once_with("access-2")

    async def test_platform_app_tokens_go_to_tenant_clone(self, env):
        env.app.is_platform_app = True
        clone = _oauth_app()
        env.tenant_clone.return_value = clone

        await _callback(env)

        env.tenant_clone.assert_awaited_once_with(env.db, env.app, uuid.UUID(env.state_data["tenant_id"]))
        assert clone.access_token == "enc(access-1)"
        # The shared platform app must never receive a tenant's token.
        assert env.app.access_token is None
        env.get_base_url.assert_awaited_once_with(env.db, clone.tenant_id)

    async def test_user_level_updates_existing_token(self, env):
        env.state_data["user_level"] = True
        existing = MagicMock(refresh_token="old-refresh")
        _existing_token_result(env, existing)

        response = await _callback(env)

        # Plaintext is assigned: the model property encrypts on assignment.
        assert existing.access_token == "access-1"
        assert existing.provider_user_id == "u-1"
        assert existing.provider_display_name == env.spec.display_name
        if env.spec.name == "zendesk":
            assert existing.token_expires_at is None
        else:
            assert existing.refresh_token == "refresh-1"
        env.db.add.assert_not_called()
        env.encrypt.assert_not_called()
        assert env.app.access_token is None
        env.db.commit.assert_awaited_once()
        assert _query(response)[1]["user_level"] == "True"

    async def test_user_level_creates_token_when_none_exists(self, env):
        env.state_data["user_level"] = True
        _existing_token_result(env, None)

        await _callback(env)

        env.db.add.assert_called_once()
        token = env.db.add.call_args.args[0]
        assert isinstance(token, UserOAuthToken)
        assert token.account_id == uuid.UUID(env.state_data["account_id"])
        assert token.oauth_app_id == 7
        # The model encrypts on assignment and decrypts on read: a round trip proves
        # the controller handed it plaintext (no double encryption).
        assert token.access_token == "access-1"
        assert token._access_token_enc != "access-1"
        assert token.provider_user_id == "u-1"
        assert token.provider_display_name == env.spec.display_name
        if env.spec.name != "zendesk":
            assert token.refresh_token == "refresh-1"
        env.encrypt.assert_not_called()
        env.db.commit.assert_awaited_once()

    async def test_provider_failure_redirects_with_error(self, env):
        env.exchange.side_effect = RuntimeError("provider exploded")

        response = await _callback(env)

        parsed, query = _query(response)
        assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == REDIRECT
        assert query == {"oauth": "error", "provider": env.spec.provider, "message": "provider exploded"}
        env.get_state.assert_called_with("state-123", delete=False)
        env.get_app_secure.assert_awaited_once_with(env.db, 7)
        env.db.commit.assert_not_awaited()


# ---------------------------------------------------------------------------
# provider-specific behaviour
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("env", ["twitter"], indirect=True)
class TestTwitterSpecifics:
    async def test_authorize_stores_pkce_verifier_and_default_scopes(self, env):
        await _authorize(env)

        env.update_state.assert_called_once_with("state-123", {"code_verifier": "pkce-verifier"})
        scopes = env.oauth.get_authorization_url.call_args.kwargs["scopes"]
        assert "tweet.read" in scopes
        assert "offline.access" in scopes

    async def test_callback_without_verifier_is_400(self, env):
        del env.state_data["code_verifier"]

        with pytest.raises(HTTPException) as exc:
            await _callback(env)

        assert exc.value.status_code == 400
        assert exc.value.detail == "Missing code_verifier for PKCE"
        env.get_callback_app.assert_not_awaited()

    async def test_callback_exchanges_code_with_verifier(self, env):
        await _callback(env)

        env.exchange.assert_awaited_once_with("auth-code", "pkce-verifier")
        env.oauth.get_user_info.assert_awaited_once_with("access-1")

    async def test_error_redirect_prefers_env_base_url(self, env, monkeypatch):
        monkeypatch.setenv("APP_BASE_URL", f"{BASE_URL}/")
        env.exchange.side_effect = RuntimeError("boom")
        env.db.rollback.side_effect = RuntimeError("rollback failed")

        response = await _callback(env)

        parsed, query = _query(response)
        assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == REDIRECT
        assert query["oauth"] == "error"
        # Base URL came from the environment, so the DB was not consulted again.
        env.get_app_secure.assert_not_awaited()

    async def test_error_redirect_survives_app_lookup_failure(self, env, monkeypatch):
        monkeypatch.setenv("APP_BASE_URL", "")
        env.exchange.side_effect = RuntimeError("boom")
        env.get_app_secure.side_effect = RuntimeError("db down")

        response = await _callback(env)

        assert _query(response)[1] == {"oauth": "error", "provider": "twitter", "message": "boom"}
        env.db.rollback.assert_awaited_once()


@pytest.mark.parametrize("env", ["zendesk"], indirect=True)
class TestZendeskSpecifics:
    async def test_authorize_requires_subdomain(self, env):
        env.app.config = {"subdomain": "   "}

        with pytest.raises(HTTPException) as exc:
            await _authorize(env)

        assert exc.value.status_code == 400
        assert "subdomain" in exc.value.detail

    async def test_authorize_passes_subdomain_and_default_scopes(self, env):
        await _authorize(env)

        assert env.oauth_cls.call_args.kwargs["subdomain"] == "acme"
        env.oauth.get_authorization_url.assert_called_once_with(state="state-123", scopes=["read", "write"])

    async def test_callback_requires_subdomain(self, env):
        env.app.config = None

        with pytest.raises(HTTPException) as exc:
            await _callback(env)

        assert exc.value.status_code == 400
        env.exchange.assert_not_awaited()

    async def test_callback_rejects_empty_token_response(self, env):
        env.exchange.return_value = None

        with pytest.raises(HTTPException) as exc:
            await _callback(env)

        assert exc.value.status_code == 400


@pytest.mark.parametrize("env", ["zoho"], indirect=True)
class TestZohoSpecifics:
    async def test_authorize_uses_configured_data_center(self, env):
        await _authorize(env)

        assert env.oauth_cls.call_args.kwargs["data_center"] == "eu"
        scopes = env.oauth.get_authorization_url.call_args.kwargs["scopes"]
        assert "ZohoCRM.modules.ALL" in scopes

    async def test_data_center_defaults_to_com(self, env):
        env.app.config = {"data_center": "  "}

        await _authorize(env)
        assert env.oauth_cls.call_args.kwargs["data_center"] == "com"

        env.app.config = None
        await _callback(env)
        assert env.oauth_cls.call_args.kwargs["data_center"] == "com"

    async def test_callback_rejects_empty_token_response(self, env):
        env.exchange.return_value = None

        with pytest.raises(HTTPException) as exc:
            await _callback(env)

        assert exc.value.status_code == 400


@pytest.mark.parametrize("env", ["zoom"], indirect=True)
class TestZoomSpecifics:
    async def test_app_level_expiry_is_stored_naive(self, env):
        await _callback(env)

        assert env.app.token_expires_at.tzinfo is None

    async def test_display_name_prefers_provider_display_name(self, env):
        env.state_data["user_level"] = True
        env.oauth.get_user_info.return_value = {"id": "u-9", "email": "z@example.com", "display_name": "Zed"}
        existing = MagicMock()
        _existing_token_result(env, existing)

        await _callback(env)

        assert existing.provider_display_name == "Zed"
        assert existing.provider_email == "z@example.com"
        assert isinstance(existing.token_expires_at, datetime)
