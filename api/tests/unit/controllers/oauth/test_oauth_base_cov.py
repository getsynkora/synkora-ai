"""Coverage tests for the shared OAuth helpers and the generic /initiate endpoint."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException, Response
from fastapi.responses import RedirectResponse

from src.controllers.oauth import base as mod
from src.controllers.oauth.base import InitiateOAuthRequest

TENANT_ID = uuid.uuid4()
BASE_URL = "https://app.example.com"


def _one(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


def _oauth_app(**overrides):
    defaults = {
        "id": 7,
        "tenant_id": TENANT_ID,
        "provider": "github",
        "app_name": "App",
        "auth_method": "oauth",
        "client_id": "cid",
        "client_secret": "enc-secret",
        "redirect_uri": "https://api.example.com/cb",
        "scopes": None,
        "config": None,
        "is_platform_app": False,
        "description": "d",
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


@pytest.fixture
def db():
    session = AsyncMock()
    session.add = MagicMock()
    return session


class TestGetOAuthAppSecure:
    async def test_require_tenant_without_tenant_is_401(self, db):
        with pytest.raises(HTTPException) as exc:
            await mod._get_oauth_app_secure(db, 7, tenant_id=None, require_tenant=True)
        assert exc.value.status_code == 401
        db.execute.assert_not_awaited()

    async def test_platform_app_disabled_for_tenant_is_hidden(self, db):
        app = _oauth_app(is_platform_app=True, provider="GitHub", tenant_id=None)
        tenant = SimpleNamespace(disabled_platform_oauth_providers=["github"])
        db.execute.side_effect = [_one(app), _one(tenant)]
        assert await mod._get_oauth_app_secure(db, 7, tenant_id=TENANT_ID) is None

    async def test_platform_app_enabled_for_tenant_is_returned(self, db):
        app = _oauth_app(is_platform_app=True, tenant_id=None)
        tenant = SimpleNamespace(disabled_platform_oauth_providers=None)
        db.execute.side_effect = [_one(app), _one(tenant)]
        assert await mod._get_oauth_app_secure(db, 7, tenant_id=TENANT_ID) is app

    async def test_platform_app_not_allowed(self, db):
        db.execute.return_value = _one(_oauth_app(is_platform_app=True, tenant_id=None))
        assert await mod._get_oauth_app_secure(db, 7, tenant_id=TENANT_ID, allow_platform_apps=False) is None

    async def test_other_tenants_app_is_hidden(self, db):
        db.execute.return_value = _one(_oauth_app(tenant_id=uuid.uuid4()))
        assert await mod._get_oauth_app_secure(db, 7, tenant_id=TENANT_ID) is None


class TestBrowserBinding:
    async def test_missing_state_is_left_to_endpoint(self):
        with patch.object(mod, "get_oauth_state") as lookup:
            assert await mod.require_oauth_browser_binding(MagicMock(), None) is None
        lookup.assert_not_called()

    async def test_unknown_state_is_left_to_endpoint(self):
        with patch.object(mod, "get_oauth_state", return_value=None) as lookup:
            assert await mod.require_oauth_browser_binding(MagicMock(), "abc") is None
        lookup.assert_called_once_with("abc", delete=False)

    async def test_state_from_another_browser_is_rejected(self):
        request = MagicMock()
        request.cookies = {mod.OAUTH_BINDING_COOKIE: "n" * 40}
        with (
            patch.object(mod, "get_oauth_state", return_value={"browser_binding": mod._binding_hash("x" * 40)}),
            pytest.raises(HTTPException) as exc,
        ):
            await mod.require_oauth_browser_binding(request, "abc")
        assert exc.value.status_code == 400

    async def test_matching_browser_passes(self):
        nonce = "n" * 40
        request = MagicMock()
        request.cookies = {mod.OAUTH_BINDING_COOKIE: nonce}
        with patch.object(mod, "get_oauth_state", return_value={"browser_binding": mod._binding_hash(nonce)}):
            assert await mod.require_oauth_browser_binding(request, "abc") is None

    def test_binding_reuses_valid_cookie_and_replaces_invalid(self):
        request = MagicMock()
        request.cookies = {mod.OAUTH_BINDING_COOKIE: "n" * 40}
        assert mod.oauth_browser_binding(request) == ("n" * 40, mod._binding_hash("n" * 40))

        request.cookies = {mod.OAUTH_BINDING_COOKIE: "short"}
        nonce, digest = mod.oauth_browser_binding(request)
        assert nonce != "short"
        assert 32 <= len(nonce) <= 128
        assert digest == mod._binding_hash(nonce)


class TestCallbackOAuthApp:
    async def test_non_boolean_user_level_requires_restart(self, db):
        state = {"account_id": str(uuid.uuid4()), "tenant_id": str(TENANT_ID), "auth_version": 0, "user_level": "yes"}
        with pytest.raises(HTTPException) as exc:
            await mod._get_callback_oauth_app(db, state)
        assert exc.value.status_code == 401
        db.execute.assert_not_awaited()


class TestSafeRedirects:
    def test_error_redirect_rejects_foreign_url_and_encodes_message(self):
        response = mod._safe_error_redirect(
            "https://evil.example.net/steal", "/oauth-apps", BASE_URL, "github", ValueError("bad thing & more")
        )
        location = response.headers["location"]
        assert isinstance(response, RedirectResponse)
        assert location.startswith(f"{BASE_URL}/oauth-apps?oauth=error&provider=github&message=")
        assert "evil.example.net" not in location
        assert " " not in location.split("message=")[1]
        assert "&" not in location.split("message=")[1]

    def test_error_redirect_without_error_uses_unknown(self):
        response = mod._safe_error_redirect(None, "/oauth-apps", BASE_URL, "github", "")
        assert "Unknown" in response.headers["location"]

    def test_success_redirect_keeps_same_origin_url(self):
        response = mod._safe_success_redirect(f"{BASE_URL}/agents/1", "/oauth-apps", BASE_URL, "slack", team="A B")
        assert response.headers["location"] == f"{BASE_URL}/agents/1?oauth=success&provider=slack&team=A%20B"


class TestTenantClone:
    async def test_existing_clone_is_reused(self, db):
        clone = _oauth_app(id=99)
        db.execute.return_value = _one(clone)
        result = await mod._get_or_create_tenant_clone(db, _oauth_app(is_platform_app=True), TENANT_ID)
        assert result is clone
        db.add.assert_not_called()

    async def test_clone_is_created_and_agent_tools_remapped(self, db):
        platform_app = _oauth_app(id=42, is_platform_app=True, tenant_id=None, config={"region": "eu"})
        db.execute.side_effect = [_one(None), MagicMock()]

        clone = await mod._get_or_create_tenant_clone(db, platform_app, TENANT_ID)

        db.add.assert_called_once_with(clone)
        db.flush.assert_awaited_once()
        assert clone.tenant_id == TENANT_ID
        assert clone.provider == "github"
        assert clone.client_id == "cid"
        assert clone.client_secret == "enc-secret"
        assert clone.config == {"region": "eu", "platform_app_id": "42"}
        assert clone.is_default is True
        # lookup + AgentTool remap update
        assert db.execute.await_count == 2
        remap_sql = str(db.execute.await_args_list[1].args[0])
        assert remap_sql.startswith("UPDATE agent_tools")


class TestGetOAuthAppFromDb:
    async def test_app_id_found(self, db):
        app = _oauth_app()
        with patch.object(mod, "_get_oauth_app_secure", new=AsyncMock(return_value=app)) as lookup:
            assert await mod.get_oauth_app_from_db(db, "GitHub", tenant_id=TENANT_ID, app_id=7) is app
        lookup.assert_awaited_once_with(db, 7, tenant_id=TENANT_ID, allow_platform_apps=True)

    async def test_app_id_not_found(self, db):
        with (
            patch.object(mod, "_get_oauth_app_secure", new=AsyncMock(return_value=None)),
            pytest.raises(HTTPException) as exc,
        ):
            await mod.get_oauth_app_from_db(db, "github", tenant_id=TENANT_ID, app_id=7)
        assert exc.value.status_code == 404
        assert exc.value.detail == "Github OAuth app not found."

    async def test_default_oauth_app_wins(self, db):
        app = _oauth_app()
        db.execute.return_value = _one(app)
        assert await mod.get_oauth_app_from_db(db, "github", tenant_id=TENANT_ID) is app
        assert db.execute.await_count == 1

    async def test_falls_back_to_any_default_then_stops(self, db):
        app = _oauth_app(auth_method="api_token")
        db.execute.side_effect = [_one(None), _one(app)]
        assert await mod.get_oauth_app_from_db(db, "github", tenant_id=TENANT_ID) is app
        assert db.execute.await_count == 2

    async def test_falls_back_to_any_active_app(self, db):
        app = _oauth_app()
        # default oauth, any default, any oauth, any active
        db.execute.side_effect = [_one(None), _one(None), _one(None), _one(app)]
        assert await mod.get_oauth_app_from_db(db, "github", tenant_id=TENANT_ID) is app
        assert db.execute.await_count == 4

    async def test_auth_method_filter_non_default(self, db):
        app = _oauth_app(auth_method="api_token")
        db.execute.side_effect = [_one(None), _one(app)]
        result = await mod.get_oauth_app_from_db(db, "github", tenant_id=TENANT_ID, auth_method="api_token")
        assert result is app
        assert db.execute.await_count == 2

    async def test_platform_fallback(self, db):
        platform_app = _oauth_app(is_platform_app=True, tenant_id=None)
        tenant = SimpleNamespace(disabled_platform_oauth_providers=["slack"])
        db.execute.side_effect = [_one(None), _one(None), _one(tenant), _one(platform_app)]
        result = await mod.get_oauth_app_from_db(db, "github", tenant_id=TENANT_ID, auth_method="oauth")
        assert result is platform_app

    async def test_platform_fallback_disabled_for_tenant(self, db):
        tenant = SimpleNamespace(disabled_platform_oauth_providers=["GitHub"])
        db.execute.side_effect = [_one(None), _one(None), _one(tenant)]
        with pytest.raises(HTTPException) as exc:
            await mod.get_oauth_app_from_db(db, "github", tenant_id=TENANT_ID, auth_method="oauth")
        assert exc.value.status_code == 404
        assert "Github OAuth not configured" in exc.value.detail
        assert db.execute.await_count == 3

    async def test_no_tenant_uses_platform_app_directly(self, db):
        platform_app = _oauth_app(is_platform_app=True, tenant_id=None)
        db.execute.return_value = _one(platform_app)
        assert await mod.get_oauth_app_from_db(db, "github") is platform_app
        assert db.execute.await_count == 1

    async def test_platform_apps_excluded(self, db):
        db.execute.side_effect = [_one(None), _one(None), _one(None), _one(None)]
        with pytest.raises(HTTPException) as exc:
            await mod.get_oauth_app_from_db(db, "github", tenant_id=TENANT_ID, include_platform_apps=False)
        assert exc.value.status_code == 404
        assert db.execute.await_count == 4


@pytest.fixture
def account():
    return SimpleNamespace(id=uuid.uuid4(), auth_version=3)


@pytest.fixture
def flow(db):
    """Patch everything /initiate touches besides the provider client itself."""
    with (
        patch.object(mod, "_authorize_oauth_connection", new=AsyncMock()) as authorize,
        patch.object(mod, "_get_oauth_app_secure", new=AsyncMock()) as lookup,
        patch.object(mod, "get_app_base_url", new=AsyncMock(return_value=BASE_URL)),
        patch.object(mod, "decrypt_value", return_value="plain-secret") as decrypt,
        patch.object(mod, "create_oauth_state", return_value="state-123") as create_state,
    ):
        yield SimpleNamespace(authorize=authorize, lookup=lookup, decrypt=decrypt, create_state=create_state)


async def _initiate(db, account, response=None, **data):
    return await mod.initiate_oauth(
        data=InitiateOAuthRequest(oauth_app_id=7, **data),
        current_account=account,
        tenant_id=TENANT_ID,
        db=db,
        request=None,
        response=response,
    )


def _provider_client(auth_url="https://provider.example.com/authorize"):
    cls = MagicMock()
    cls.return_value.get_authorization_url.return_value = auth_url
    return cls


CREDS = {"client_id": "cid", "client_secret": "plain-secret", "redirect_uri": "https://api.example.com/cb"}


class TestInitiateOAuth:
    async def test_app_not_found(self, db, account, flow):
        flow.lookup.return_value = None
        with pytest.raises(HTTPException) as exc:
            await _initiate(db, account)
        assert exc.value.status_code == 404
        flow.authorize.assert_awaited_once_with(db, account, TENANT_ID, False)

    async def test_unexpected_error_is_masked(self, db, account, flow):
        flow.lookup.side_effect = RuntimeError("boom")
        with pytest.raises(HTTPException) as exc:
            await _initiate(db, account)
        assert exc.value.status_code == 500
        assert exc.value.detail == "Internal server error"

    async def test_provider_specific_handler_is_delegated_to(self, db, account, flow):
        flow.lookup.return_value = _oauth_app(provider="HubSpot")
        handler_response = RedirectResponse(url="https://hubspot.example.com/auth")
        handler_response.set_cookie("oauth_binding", "nonce")
        response = Response()

        with patch(
            "src.controllers.oauth.hubspot.hubspot_authorize", new=AsyncMock(return_value=handler_response)
        ) as handler:
            result = await _initiate(db, account, response=response, user_level=True, redirect_url="https://x/y")

        assert result == {"auth_url": "https://hubspot.example.com/auth", "provider": "hubspot"}
        assert "oauth_binding=nonce" in response.headers["set-cookie"]
        kwargs = handler.await_args.kwargs
        assert kwargs["oauth_app_id"] == 7
        assert kwargs["user_level"] is True
        assert kwargs["redirect_url"] == "https://x/y"
        assert kwargs["tenant_id"] == TENANT_ID
        flow.create_state.assert_not_called()

    async def test_api_token_app_skips_browser_flow(self, db, account, flow):
        flow.lookup.return_value = _oauth_app(provider="jira", auth_method="api_token")
        result = await _initiate(db, account)
        assert result == {
            "auth_url": f"{BASE_URL}/oauth-apps?oauth=success&provider=jira&method=api_token",
            "method": "api_token",
        }
        flow.decrypt.assert_not_called()
        db.commit.assert_not_awaited()

    async def test_platform_github_app_creates_tenant_clone(self, db, account, flow):
        app = _oauth_app(auth_method="github_app", is_platform_app=True, tenant_id=None)
        flow.lookup.return_value = app
        with patch.object(mod, "_get_or_create_tenant_clone", new=AsyncMock()) as clone:
            result = await _initiate(db, account, redirect_url=f"{BASE_URL}/custom")
        assert result["method"] == "github_app"
        assert result["auth_url"].startswith(f"{BASE_URL}/custom?oauth=success")
        clone.assert_awaited_once_with(db, app, TENANT_ID)
        db.commit.assert_awaited_once()

    async def test_decrypt_failure(self, db, account, flow):
        flow.lookup.return_value = _oauth_app()
        flow.decrypt.side_effect = ValueError("bad key")
        with pytest.raises(HTTPException) as exc:
            await _initiate(db, account)
        assert exc.value.status_code == 500
        assert exc.value.detail == "Failed to decrypt OAuth credentials"
        flow.create_state.assert_not_called()

    async def test_state_creation_failure(self, db, account, flow):
        flow.lookup.return_value = _oauth_app()
        flow.create_state.return_value = None
        with pytest.raises(HTTPException) as exc:
            await _initiate(db, account)
        assert exc.value.status_code == 500
        assert exc.value.detail == "Failed to create OAuth state"

    async def test_unsupported_provider(self, db, account, flow):
        flow.lookup.return_value = _oauth_app(provider="myspace")
        with pytest.raises(HTTPException) as exc:
            await _initiate(db, account)
        assert exc.value.status_code == 400
        assert exc.value.detail == "Unsupported provider: myspace"

    async def test_github_binds_state_to_account_and_browser(self, db, account, flow):
        flow.lookup.return_value = _oauth_app()
        response = Response()
        client = _provider_client()

        with patch.object(mod, "GitHubOAuth", client):
            result = await _initiate(db, account, response=response, user_level=True)

        assert result == {
            "auth_url": "https://provider.example.com/authorize",
            "state": "state-123",
            "provider": "github",
        }
        state = flow.create_state.call_args.args[0]
        assert state["oauth_app_id"] == 7
        assert state["redirect_url"] == f"{BASE_URL}/oauth-apps"
        assert state["user_level"] is True
        assert state["account_id"] == str(account.id)
        assert state["auth_version"] == 3
        assert state["tenant_id"] == str(TENANT_ID)
        cookie = response.headers["set-cookie"]
        assert cookie.startswith(f"{mod.OAUTH_BINDING_COOKIE}=")
        assert "HttpOnly" in cookie
        nonce = cookie.split("=", 1)[1].split(";")[0]
        assert state["browser_binding"] == mod._binding_hash(nonce)
        client.assert_called_once_with(**CREDS)
        client.return_value.get_authorization_url.assert_called_once_with(
            state="state-123", scopes=["repo", "user", "read:org"]
        )

    @pytest.mark.parametrize(
        ("provider", "target", "default_scopes"),
        [
            ("slack", "src.controllers.oauth.base.SlackOAuth", ["chat:write", "users:read", "channels:read"]),
            ("zoom", "src.services.oauth.zoom_oauth.ZoomOAuth", None),
            ("google_calendar", "src.services.oauth.google_calendar_oauth.GoogleCalendarOAuth", None),
            ("google_drive", "src.services.oauth.google_drive_oauth.GoogleDriveOAuth", None),
            ("gmail", "src.controllers.oauth.base.GmailOAuth", None),
            ("clickup", "src.controllers.oauth.base.ClickUpOAuth", None),
            (
                "linkedin",
                "src.services.oauth.linkedin_oauth.LinkedInOAuth",
                ["openid", "profile", "email", "w_member_social"],
            ),
        ],
    )
    async def test_simple_providers(self, db, account, flow, provider, target, default_scopes):
        flow.lookup.return_value = _oauth_app(provider=provider)
        client = _provider_client()

        with patch(target, client):
            result = await _initiate(db, account)

        assert result["provider"] == provider
        assert result["auth_url"] == "https://provider.example.com/authorize"
        client.assert_called_once_with(**CREDS)
        if default_scopes is None:
            client.return_value.get_authorization_url.assert_called_once_with(state="state-123")
        else:
            client.return_value.get_authorization_url.assert_called_once_with(state="state-123", scopes=default_scopes)

    async def test_jira_default_scopes_include_offline_access(self, db, account, flow):
        flow.lookup.return_value = _oauth_app(provider="jira")
        client = _provider_client()
        with patch.object(mod, "JiraOAuth", client):
            await _initiate(db, account)
        scopes = client.return_value.get_authorization_url.call_args.kwargs["scopes"]
        assert "offline_access" in scopes
        assert "read:jira-work" in scopes

    async def test_app_scopes_override_defaults(self, db, account, flow):
        flow.lookup.return_value = _oauth_app(provider="slack", scopes=["custom"])
        client = _provider_client()
        with patch.object(mod, "SlackOAuth", client):
            await _initiate(db, account)
        client.return_value.get_authorization_url.assert_called_once_with(state="state-123", scopes=["custom"])

    @pytest.mark.parametrize(
        ("config", "expected_base"),
        [(None, "https://gitlab.com"), ({"base_url": "https://git.corp.example"}, "https://git.corp.example")],
    )
    async def test_gitlab_base_url(self, db, account, flow, config, expected_base):
        flow.lookup.return_value = _oauth_app(provider="gitlab", config=config)
        client = _provider_client()
        with patch("src.services.oauth.gitlab_oauth.GitLabOAuth", client):
            await _initiate(db, account)
        client.assert_called_once_with(**CREDS, base_url=expected_base)
        client.return_value.get_authorization_url.assert_called_once_with(
            state="state-123", scopes=["api", "read_user", "read_repository", "write_repository"]
        )

    async def test_twitter_stores_pkce_verifier_in_state(self, db, account, flow):
        flow.lookup.return_value = _oauth_app(provider="twitter")
        client = _provider_client(("https://twitter.example.com/auth", "verifier-1"))
        with (
            patch("src.services.oauth.twitter_oauth.TwitterOAuth", client),
            patch("src.services.security.oauth_state_service.update_oauth_state") as update_state,
        ):
            result = await _initiate(db, account)
        assert result["auth_url"] == "https://twitter.example.com/auth"
        update_state.assert_called_once_with("state-123", {"code_verifier": "verifier-1"})

    async def test_zendesk_requires_subdomain(self, db, account, flow):
        flow.lookup.return_value = _oauth_app(provider="zendesk", config={"subdomain": "  "})
        with pytest.raises(HTTPException) as exc:
            await _initiate(db, account)
        assert exc.value.status_code == 400
        assert "subdomain" in exc.value.detail

    async def test_zendesk_passes_subdomain(self, db, account, flow):
        flow.lookup.return_value = _oauth_app(provider="zendesk", config={"subdomain": " acme "})
        client = _provider_client()
        with patch("src.services.oauth.zendesk_oauth.ZendeskOAuth", client):
            await _initiate(db, account)
        client.assert_called_once_with(**CREDS, subdomain="acme")
        client.return_value.get_authorization_url.assert_called_once_with(state="state-123", scopes=["read", "write"])

    @pytest.mark.parametrize(("config", "dc"), [(None, "com"), ({"data_center": "eu"}, "eu")])
    async def test_zoho_data_center(self, db, account, flow, config, dc):
        flow.lookup.return_value = _oauth_app(provider="zoho_crm", config=config)
        client = _provider_client()
        with patch("src.services.oauth.zoho_crm_oauth.ZohoCRMOAuth", client):
            await _initiate(db, account)
        client.assert_called_once_with(**CREDS, data_center=dc)
        assert "ZohoCRM.modules.ALL" in client.return_value.get_authorization_url.call_args.kwargs["scopes"]
