"""Data-driven coverage tests for the per-provider OAuth authorize/callback controllers.

Every provider controller follows the same shape (authorize -> provider redirect, callback -> token
storage at user or app level), so the flows are described once in ``FLOWS`` and exercised by the same
parametrized tests. Provider-specific endpoints (GitHub/GitLab listings, LinkedIn error params, ...)
are tested separately at the bottom.
"""

import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.oauth import clickup, github, gitlab, google, hubspot, intercom, jira, linkedin, salesforce, slack
from src.controllers.oauth.base import OAUTH_BINDING_COOKIE, require_oauth_browser_binding
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.models.user_oauth_token import UserOAuthToken

BASE_URL = "https://app.example.com"
REDIRECT_URL = f"{BASE_URL}/done"
AUTH_URL = "https://provider.example.com/authorize?state=state-123"
APP_ID = 7
EXPIRY = datetime(2030, 1, 1, tzinfo=UTC)

TOKEN_DATA = {
    "access_token": "tok-abc",
    "refresh_token": "ref-abc",
    "expires_in": 3600,
    "instance_url": "https://acme.my.salesforce.com",
    "team": {"name": "AcmeTeam"},
    "authed_user": {"id": "U1"},
    "scope": "chat:write",
}
USER_INFO = {
    "id": "42",
    "email": "user@example.com",
    "username": "uname",
    "login": "uname",
    "name": "UserName",
    "account_id": "jira-acc",
    "cloud_id": "cloud-1",
    "cloud_url": "https://acme.atlassian.net",
}


@dataclass(frozen=True)
class Flow:
    """Description of one provider's authorize/callback pair."""

    name: str  # URL segment and provider name used in redirects
    module: object  # controller module
    oauth_cls: str  # dotted patch target of the provider OAuth client class
    exchange: str = "get_access_token"  # method used to exchange the code
    api_token: bool = True  # authorize short-circuits for api_token apps
    token_is_str: bool = False  # GitHub returns the bare token string
    identity: str = "email=user%40example.com"  # identity fragment of the success redirect


FLOWS = [
    Flow("clickup", clickup, "src.controllers.oauth.clickup.ClickUpOAuth", identity="user=uname"),
    Flow("github", github, "src.controllers.oauth.github.GitHubOAuth", token_is_str=True, identity="user=uname"),
    Flow("gitlab", gitlab, "src.services.oauth.gitlab_oauth.GitLabOAuth", identity="user=uname"),
    Flow("gmail", google, "src.controllers.oauth.google.GmailOAuth", exchange="exchange_code"),
    Flow(
        "google_calendar",
        google,
        "src.services.oauth.google_calendar_oauth.GoogleCalendarOAuth",
        api_token=False,
    ),
    Flow("google_drive", google, "src.services.oauth.google_drive_oauth.GoogleDriveOAuth", api_token=False),
    Flow("hubspot", hubspot, "src.controllers.oauth.hubspot.HubSpotOAuth"),
    Flow("intercom", intercom, "src.controllers.oauth.intercom.IntercomOAuth"),
    Flow("jira", jira, "src.controllers.oauth.jira.JiraOAuth"),
    Flow("linkedin", linkedin, "src.services.oauth.linkedin_oauth.LinkedInOAuth", identity="user=UserName"),
    Flow("salesforce", salesforce, "src.controllers.oauth.salesforce.SalesforceOAuth", api_token=False),
    Flow(
        "slack",
        slack,
        "src.controllers.oauth.slack.SlackOAuth",
        exchange="exchange_code",
        identity="team=AcmeTeam",
    ),
]
FLOW_IDS = [f.name for f in FLOWS]
API_TOKEN_FLOWS = [f for f in FLOWS if f.api_token]


def _oauth_app(**overrides):
    app = MagicMock()
    app.id = APP_ID
    app.tenant_id = uuid.uuid4()
    app.auth_method = "oauth"
    app.client_id = "client-id"
    app.client_secret = "encrypted-secret"
    app.redirect_uri = "https://api.example.com/cb"
    app.scopes = ["scope_a", "scope_b"]
    app.config = {}
    app.is_platform_app = False
    for key, value in overrides.items():
        setattr(app, key, value)
    return app


def _db_returning(value):
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    db.execute.return_value = result
    db.add = MagicMock()
    return db


class Harness:
    """Bundles the TestClient with every collaborator the controller touches."""

    def __init__(self, flow: Flow, monkeypatch):
        self.flow = flow
        self.account = MagicMock()
        self.account.id = uuid.uuid4()
        self.account.auth_version = 3
        self.tenant_id = uuid.uuid4()
        self.db = _db_returning(None)
        self.oauth_app = _oauth_app()

        self.oauth = MagicMock()
        self.oauth.get_authorization_url.return_value = AUTH_URL
        token = "tok-abc" if flow.token_is_str else dict(TOKEN_DATA)
        self.exchange = AsyncMock(return_value=token)
        setattr(self.oauth, flow.exchange, self.exchange)
        self.oauth.get_user_info = AsyncMock(return_value=dict(USER_INFO))
        self.oauth.calculate_token_expiry.return_value = EXPIRY

        mod = flow.module
        self.authorize_connection = AsyncMock()
        self.get_app_secure = AsyncMock(return_value=self.oauth_app)
        self.get_callback_app = AsyncMock(return_value=self.oauth_app)
        self.get_base_url = AsyncMock(return_value=BASE_URL)
        self.decrypt = MagicMock(return_value="plain-secret")
        self.encrypt = MagicMock(side_effect=lambda value: f"enc:{value}")
        self.create_state = MagicMock(return_value="state-123")
        self.get_state = MagicMock(return_value=None)
        self.clone = _oauth_app()
        self.get_clone = AsyncMock(return_value=self.clone)
        monkeypatch.setattr(mod, "_authorize_oauth_connection", self.authorize_connection)
        monkeypatch.setattr(mod, "_get_oauth_app_secure", self.get_app_secure)
        monkeypatch.setattr(mod, "_get_callback_oauth_app", self.get_callback_app)
        monkeypatch.setattr(mod, "get_app_base_url", self.get_base_url)
        monkeypatch.setattr(mod, "decrypt_value", self.decrypt)
        monkeypatch.setattr(mod, "encrypt_value", self.encrypt)
        monkeypatch.setattr(mod, "create_oauth_state", self.create_state)
        monkeypatch.setattr(mod, "get_oauth_state", self.get_state)
        monkeypatch.setattr(mod, "_get_or_create_tenant_clone", self.get_clone)
        monkeypatch.delenv("APP_BASE_URL", raising=False)

        self.oauth_cls = MagicMock(return_value=self.oauth)
        monkeypatch.setattr(flow.oauth_cls, self.oauth_cls)

        app = FastAPI()
        app.include_router(mod.router)

        async def _db():
            yield self.db

        async def _no_binding_check():
            return None

        app.dependency_overrides[get_async_db] = _db
        app.dependency_overrides[get_current_account] = lambda: self.account
        app.dependency_overrides[get_current_tenant_id] = lambda: self.tenant_id
        app.dependency_overrides[require_oauth_browser_binding] = _no_binding_check
        self.client = TestClient(app, follow_redirects=False)

    def state(self, user_level=False):
        return {
            "oauth_app_id": APP_ID,
            "redirect_url": REDIRECT_URL,
            "user_level": user_level,
            "account_id": str(self.account.id),
            "auth_version": 3,
            "tenant_id": str(self.tenant_id),
        }

    def authorize(self, **params):
        return self.client.get(f"/{self.flow.name}/authorize", params={"oauth_app_id": APP_ID, **params})

    def callback(self, **params):
        return self.client.get(f"/{self.flow.name}/callback", params={"code": "the-code", "state": "st", **params})


@pytest.fixture(params=FLOWS, ids=FLOW_IDS)
def h(request, monkeypatch):
    return Harness(request.param, monkeypatch)


@pytest.fixture(params=API_TOKEN_FLOWS, ids=[f.name for f in API_TOKEN_FLOWS])
def h_api_token(request, monkeypatch):
    return Harness(request.param, monkeypatch)


def _harness(module_name, monkeypatch):
    return Harness(next(f for f in FLOWS if f.name == module_name), monkeypatch)


# =============================================================================
# Authorize
# =============================================================================


class TestAuthorize:
    def test_success_redirects_to_provider_and_binds_browser(self, h):
        response = h.authorize(redirect_url=REDIRECT_URL, user_level="true")

        assert response.status_code == 307
        assert response.headers["location"] == AUTH_URL
        assert OAUTH_BINDING_COOKIE in response.headers["set-cookie"]
        h.authorize_connection.assert_awaited_once_with(h.db, h.account, h.tenant_id, True)
        h.get_app_secure.assert_awaited_once_with(h.db, APP_ID, tenant_id=h.tenant_id, require_tenant=True)
        h.decrypt.assert_called_once_with("encrypted-secret")

        payload = h.create_state.call_args.args[0]
        assert payload["oauth_app_id"] == APP_ID
        assert payload["redirect_url"] == REDIRECT_URL
        assert payload["user_level"] is True
        assert payload["account_id"] == str(h.account.id)
        assert payload["auth_version"] == 3
        assert payload["tenant_id"] == str(h.tenant_id)
        assert len(payload["browser_binding"]) == 64

        cls_kwargs = h.oauth_cls.call_args.kwargs
        assert cls_kwargs["client_id"] == "client-id"
        assert cls_kwargs["client_secret"] == "plain-secret"
        assert cls_kwargs["redirect_uri"] == "https://api.example.com/cb"
        assert h.oauth.get_authorization_url.call_args.kwargs["state"] == "state-123"

    def test_default_redirect_url_uses_app_base_url(self, h):
        response = h.authorize()

        assert response.status_code == 307
        assert h.create_state.call_args.args[0]["redirect_url"] == f"{BASE_URL}/oauth-apps"
        assert h.create_state.call_args.args[0]["user_level"] is False
        h.get_base_url.assert_awaited_once_with(h.db, h.oauth_app.tenant_id)

    def test_app_not_found_returns_404(self, h):
        h.get_app_secure.return_value = None

        response = h.authorize()

        assert response.status_code == 404
        assert response.json()["detail"] == "OAuth app not found"
        h.create_state.assert_not_called()

    def test_decrypt_failure_returns_500(self, h):
        h.decrypt.side_effect = ValueError("bad key")

        response = h.authorize()

        assert response.status_code == 500
        assert response.json()["detail"] == "Failed to decrypt OAuth credentials"
        h.create_state.assert_not_called()

    def test_state_creation_failure_returns_500(self, h):
        h.create_state.return_value = None

        response = h.authorize()

        assert response.status_code == 500
        assert response.json()["detail"] == "Failed to create OAuth state"

    def test_unexpected_error_is_masked(self, h):
        h.authorize_connection.side_effect = RuntimeError("db exploded")

        response = h.authorize()

        assert response.status_code == 500
        assert response.json()["detail"] == "Internal server error"
        h.get_app_secure.assert_not_awaited()

    def test_user_level_without_account_returns_401(self, h):
        h.account = None

        response = h.authorize(user_level="true")

        assert response.status_code == 401
        assert response.json()["detail"] == "Authentication required for user-level OAuth"
        h.authorize_connection.assert_not_awaited()

    def test_api_token_app_skips_oauth_dance(self, h_api_token):
        h = h_api_token
        h.oauth_app.auth_method = "api_token"

        response = h.authorize(redirect_url=REDIRECT_URL)

        assert response.status_code == 307
        location = response.headers["location"]
        assert location.startswith(f"{REDIRECT_URL}?oauth=success")
        assert f"provider={h.flow.name}" in location
        assert "method=api_token" in location
        h.decrypt.assert_not_called()
        h.create_state.assert_not_called()


# =============================================================================
# Callback
# =============================================================================


def _stored_access_token(flow, value):
    """Gmail stores a JSON credential blob; every other provider stores the bare token."""
    if flow.name == "gmail":
        blob = json.loads(value)
        assert blob["refresh_token"] == "ref-abc"
        assert blob["client_id"] == "client-id"
        assert "client_secret" not in blob
        return blob["access_token"]
    return value


class TestCallback:
    def test_invalid_state_returns_400(self, h):
        response = h.callback()

        assert response.status_code == 400
        assert response.json()["detail"] == "Invalid or expired state parameter"
        h.get_callback_app.assert_not_awaited()

    def test_app_not_found_returns_404(self, h):
        h.get_state.return_value = h.state()
        h.get_callback_app.return_value = None

        response = h.callback()

        assert response.status_code == 404
        assert response.json()["detail"] == "OAuth app not found"
        h.exchange.assert_not_awaited()

    def test_missing_access_token_returns_400(self, h):
        h.get_state.return_value = h.state()
        h.exchange.return_value = "" if h.flow.token_is_str else {}

        response = h.callback()

        assert response.status_code == 400
        assert response.json()["detail"] == "Failed to get access token"
        h.db.commit.assert_not_awaited()

    def test_user_level_creates_new_user_token(self, h):
        h.get_state.return_value = h.state(user_level=True)

        response = h.callback()

        assert response.status_code == 307
        location = response.headers["location"]
        assert location.startswith(f"{REDIRECT_URL}?oauth=success&provider={h.flow.name}")
        assert h.flow.identity in location
        assert "user_level=True" in location
        h.exchange.assert_awaited_once_with("the-code")

        h.db.add.assert_called_once()
        token = h.db.add.call_args.args[0]
        assert isinstance(token, UserOAuthToken)
        assert token.account_id == h.account.id
        assert token.oauth_app_id == APP_ID
        assert _stored_access_token(h.flow, token.access_token) == "tok-abc"
        h.db.commit.assert_awaited_once()
        h.encrypt.assert_not_called()
        h.get_clone.assert_not_awaited()

    def test_user_level_updates_existing_user_token(self, h):
        h.get_state.return_value = h.state(user_level=True)
        existing = MagicMock()
        h.db.execute.return_value.scalar_one_or_none.return_value = existing

        response = h.callback()

        assert response.status_code == 307
        assert "oauth=success" in response.headers["location"]
        assert _stored_access_token(h.flow, existing.access_token) == "tok-abc"
        h.db.add.assert_not_called()
        h.db.commit.assert_awaited_once()

    def test_app_level_stores_encrypted_token_on_app(self, h):
        h.get_state.return_value = h.state()

        response = h.callback()

        assert response.status_code == 307
        location = response.headers["location"]
        assert location.startswith(f"{REDIRECT_URL}?oauth=success&provider={h.flow.name}")
        assert "user_level=False" in location
        assert h.oauth_app.access_token.startswith("enc:")
        assert _stored_access_token(h.flow, h.oauth_app.access_token.removeprefix("enc:")) == "tok-abc"
        h.get_clone.assert_not_awaited()
        h.db.add.assert_not_called()
        h.db.commit.assert_awaited_once()
        h.get_base_url.assert_awaited_once_with(h.db, h.oauth_app.tenant_id)

    def test_app_level_platform_app_stores_token_on_tenant_clone(self, h):
        h.get_state.return_value = h.state()
        h.oauth_app.is_platform_app = True
        h.oauth_app.access_token = None

        response = h.callback()

        assert response.status_code == 307
        h.get_clone.assert_awaited_once_with(h.db, h.oauth_app, h.tenant_id)
        assert h.clone.access_token.startswith("enc:")
        assert h.oauth_app.access_token is None
        h.get_base_url.assert_awaited_once_with(h.db, h.clone.tenant_id)

    def test_unexpected_error_redirects_with_error(self, h):
        h.get_state.return_value = h.state()
        h.decrypt.side_effect = RuntimeError("boom")

        response = h.callback()

        assert response.status_code == 307
        location = response.headers["location"]
        assert location.startswith(f"{REDIRECT_URL}?oauth=error&provider={h.flow.name}")
        assert "message=" in location
        h.get_state.assert_called_with("st", delete=False)
        h.get_app_secure.assert_awaited_once_with(h.db, APP_ID)
        h.db.commit.assert_not_awaited()

    def test_unexpected_error_without_state_falls_back_to_default_path(self, h):
        h.get_state.side_effect = [h.state(), None]
        h.decrypt.side_effect = RuntimeError("boom")

        response = h.callback()

        assert response.status_code == 307
        location = response.headers["location"]
        assert REDIRECT_URL not in location
        assert "/oauth-apps?oauth=error" in location
        assert f"provider={h.flow.name}" in location
        h.get_app_secure.assert_not_awaited()


# =============================================================================
# Provider-specific token storage details
# =============================================================================


class TestProviderSpecificStorage:
    def test_gitlab_passes_self_hosted_base_url_and_stores_expiry(self, monkeypatch):
        h = _harness("gitlab", monkeypatch)
        h.oauth_app.config = {"base_url": "https://git.acme.io"}
        h.get_state.return_value = h.state()

        response = h.callback()

        assert response.status_code == 307
        assert h.oauth_cls.call_args.kwargs["base_url"] == "https://git.acme.io"
        h.oauth.calculate_token_expiry.assert_called_once_with(3600)
        assert h.oauth_app.refresh_token == "enc:ref-abc"
        assert h.oauth_app.token_expires_at == EXPIRY.replace(tzinfo=None)

    def test_gitlab_authorize_defaults_to_gitlab_com_and_default_scopes(self, monkeypatch):
        h = _harness("gitlab", monkeypatch)
        h.oauth_app.config = None
        h.oauth_app.scopes = None

        response = h.authorize()

        assert response.status_code == 307
        assert h.oauth_cls.call_args.kwargs["base_url"] == "https://gitlab.com"
        assert h.oauth.get_authorization_url.call_args.kwargs["scopes"] == [
            "api",
            "read_user",
            "read_repository",
            "write_repository",
        ]

    def test_github_authorize_uses_default_scopes(self, monkeypatch):
        h = _harness("github", monkeypatch)
        h.oauth_app.scopes = None

        response = h.authorize()

        assert response.status_code == 307
        h.oauth.get_authorization_url.assert_called_once_with(state="state-123", scopes=["repo", "user", "read:org"])

    def test_github_user_token_records_identity_and_scopes(self, monkeypatch):
        h = _harness("github", monkeypatch)
        h.get_state.return_value = h.state(user_level=True)

        h.callback()

        token = h.db.add.call_args.args[0]
        assert token.provider_user_id == "42"
        assert token.provider_username == "uname"
        assert token.provider_email == "user@example.com"
        assert token.scopes == "scope_a,scope_b"

    @pytest.mark.parametrize("name", ["google_calendar", "google_drive"])
    def test_google_app_level_stores_naive_expiry_and_refresh_token(self, name, monkeypatch):
        h = _harness(name, monkeypatch)
        h.get_state.return_value = h.state()

        response = h.callback()

        assert response.status_code == 307
        assert h.oauth_app.refresh_token == "enc:ref-abc"
        assert h.oauth_app.token_expires_at.tzinfo is None
        assert h.oauth_app.token_expires_at > datetime.now(UTC).replace(tzinfo=None)

    @pytest.mark.parametrize("name", ["google_calendar", "google_drive"])
    def test_google_without_expiry_clears_expiration(self, name, monkeypatch):
        h = _harness(name, monkeypatch)
        h.get_state.return_value = h.state()
        h.exchange.return_value = {"access_token": "tok-abc"}
        h.oauth_app.refresh_token = "untouched"

        response = h.callback()

        assert response.status_code == 307
        assert h.oauth_app.token_expires_at is None
        assert h.oauth_app.refresh_token == "untouched"

    def test_jira_app_level_merges_cloud_id_into_config(self, monkeypatch):
        h = _harness("jira", monkeypatch)
        h.oauth_app.config = {"keep": "me", "cloud_id": "old"}
        h.get_state.return_value = h.state()

        response = h.callback()

        assert response.status_code == 307
        assert h.oauth_app.config == {"keep": "me", "cloud_id": "cloud-1", "cloud_url": "https://acme.atlassian.net"}
        assert h.oauth_app.refresh_token == "enc:ref-abc"
        assert h.oauth_app.token_expires_at.tzinfo is None

    def test_jira_user_token_keeps_cloud_config(self, monkeypatch):
        h = _harness("jira", monkeypatch)
        h.get_state.return_value = h.state(user_level=True)

        h.callback()

        token = h.db.add.call_args.args[0]
        assert token.provider_config == {"cloud_id": "cloud-1", "cloud_url": "https://acme.atlassian.net"}
        assert token.provider_user_id == "jira-acc"
        assert token.refresh_token == "ref-abc"

    def test_salesforce_passes_sandbox_flag_and_stores_instance_url(self, monkeypatch):
        h = _harness("salesforce", monkeypatch)
        h.oauth_app.config = {"existing": 1}
        h.get_state.return_value = {**h.state(), "is_sandbox": True}

        response = h.callback()

        assert response.status_code == 307
        assert h.oauth_cls.call_args.kwargs["is_sandbox"] is True
        h.oauth.get_user_info.assert_awaited_once_with("tok-abc", instance_url="https://acme.my.salesforce.com")
        assert h.oauth_app.config == {
            "existing": 1,
            "instance_url": "https://acme.my.salesforce.com",
            "is_sandbox": True,
        }
        assert h.oauth_app.refresh_token == "enc:ref-abc"

    def test_salesforce_authorize_records_sandbox_in_state(self, monkeypatch):
        h = _harness("salesforce", monkeypatch)
        h.oauth_app.config = {"is_sandbox": True}

        response = h.authorize()

        assert response.status_code == 307
        assert h.create_state.call_args.args[0]["is_sandbox"] is True
        assert h.oauth_cls.call_args.kwargs["is_sandbox"] is True

    def test_salesforce_user_level_platform_app_is_not_cloned(self, monkeypatch):
        h = _harness("salesforce", monkeypatch)
        h.oauth_app.is_platform_app = True
        h.get_state.return_value = h.state(user_level=True)

        response = h.callback()

        assert response.status_code == 307
        h.get_clone.assert_not_awaited()
        assert h.db.add.call_args.args[0].provider_config == {
            "instance_url": "https://acme.my.salesforce.com",
            "is_sandbox": False,
        }

    def test_hubspot_user_token_stores_refresh_and_expiry(self, monkeypatch):
        h = _harness("hubspot", monkeypatch)
        h.get_state.return_value = h.state(user_level=True)

        h.callback()

        token = h.db.add.call_args.args[0]
        assert token.refresh_token == "ref-abc"
        assert token.token_expires_at > datetime.now(UTC)
        assert token.provider_email == "user@example.com"

    def test_intercom_tokens_never_expire(self, monkeypatch):
        h = _harness("intercom", monkeypatch)
        h.oauth_app.token_expires_at = "stale"
        h.get_state.return_value = h.state()

        response = h.callback()

        assert response.status_code == 307
        assert h.oauth_app.token_expires_at is None

    def test_slack_user_token_records_team_and_scope(self, monkeypatch):
        h = _harness("slack", monkeypatch)
        h.get_state.return_value = h.state(user_level=True)

        h.callback()

        token = h.db.add.call_args.args[0]
        assert token.provider_user_id == "U1"
        assert token.provider_display_name == "AcmeTeam"
        assert token.scopes == "chat:write"
        h.oauth.get_user_info.assert_not_called()

    def test_clickup_callback_requires_state(self, monkeypatch):
        h = _harness("clickup", monkeypatch)

        response = h.client.get("/clickup/callback", params={"code": "the-code"})

        assert response.status_code == 400
        assert response.json()["detail"] == "Missing state parameter"
        h.get_state.assert_not_called()

    def test_clickup_user_token_records_identity(self, monkeypatch):
        h = _harness("clickup", monkeypatch)
        h.get_state.return_value = h.state(user_level=True)

        h.callback()

        token = h.db.add.call_args.args[0]
        assert token.provider_user_id == "42"
        assert token.provider_username == "uname"
        assert token.provider_email == "user@example.com"


# =============================================================================
# LinkedIn specifics
# =============================================================================


class TestLinkedInCallback:
    def test_provider_error_redirects_with_description(self, monkeypatch):
        h = _harness("linkedin", monkeypatch)
        h.get_state.return_value = h.state()

        response = h.callback(error="access_denied", error_description="User said no")

        assert response.status_code == 307
        location = response.headers["location"]
        assert location.startswith(f"{REDIRECT_URL}?oauth=error&provider=linkedin")
        assert "message=" in location
        h.get_app_secure.assert_awaited_once_with(h.db, APP_ID)
        h.get_callback_app.assert_not_awaited()

    def test_provider_error_with_unknown_state_uses_default_path(self, monkeypatch):
        h = _harness("linkedin", monkeypatch)

        response = h.callback(error="access_denied")

        assert response.status_code == 307
        assert "/oauth-apps?oauth=error&provider=linkedin" in response.headers["location"]
        h.get_app_secure.assert_not_awaited()

    def test_missing_code_returns_400(self, monkeypatch):
        h = _harness("linkedin", monkeypatch)
        h.get_state.return_value = h.state()

        response = h.client.get("/linkedin/callback", params={"state": "st"})

        assert response.status_code == 400
        assert response.json()["detail"] == "Authorization code is required"

    def test_app_level_stores_refresh_token_and_expiry(self, monkeypatch):
        h = _harness("linkedin", monkeypatch)
        h.get_state.return_value = h.state()

        response = h.callback()

        assert response.status_code == 307
        assert h.oauth_app.refresh_token == "enc:ref-abc"
        assert isinstance(h.oauth_app.token_expires_at, datetime)

    def test_error_path_rolls_back_and_prefers_env_base_url(self, monkeypatch):
        h = _harness("linkedin", monkeypatch)
        monkeypatch.setenv("APP_BASE_URL", f"{BASE_URL}/")
        h.get_state.return_value = h.state()
        h.decrypt.side_effect = RuntimeError("boom")

        response = h.callback()

        assert response.status_code == 307
        assert response.headers["location"].startswith(f"{REDIRECT_URL}?oauth=error&provider=linkedin")
        h.db.rollback.assert_awaited_once()
        h.get_app_secure.assert_not_awaited()

    def test_error_path_survives_rollback_and_lookup_failures(self, monkeypatch):
        h = _harness("linkedin", monkeypatch)
        h.get_state.return_value = h.state()
        h.decrypt.side_effect = RuntimeError("boom")
        h.db.rollback.side_effect = RuntimeError("no transaction")
        h.get_app_secure.side_effect = RuntimeError("db down")

        response = h.callback()

        assert response.status_code == 307
        assert "oauth=error&provider=linkedin" in response.headers["location"]
        h.get_app_secure.assert_awaited_once_with(h.db, APP_ID)


# =============================================================================
# GitHub disconnect / status / repositories and GitLab projects
# =============================================================================


class _FakeResponse:
    def __init__(self, status, payload, text=""):
        self.status = status
        self._payload = payload
        self._text = text

    async def json(self):
        return self._payload

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeSession:
    def __init__(self, response):
        self._response = response
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self._response

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _patch_aiohttp(response):
    session = _FakeSession(response)
    return session, patch("aiohttp.ClientSession", return_value=session)


def _gitlab_request(h, status, payload, base_url="https://gitlab.com"):
    """The GitLab listing goes through the guarded GitLab client (the harness's fake), not raw aiohttp."""
    import httpx

    h.oauth.base_url = base_url
    h.oauth._request = AsyncMock(return_value=httpx.Response(status, json=payload))
    return h.oauth._request


class TestGitHubDisconnect:
    def _tool(self, config):
        tool = MagicMock()
        tool.config = config
        tool.enabled = True
        return tool

    def test_revokes_token_and_disables_empty_tool(self, monkeypatch):
        h = _harness("github", monkeypatch)
        tool = self._tool({"GITHUB_OAUTH_TOKEN": "enc-token", "GITHUB_USER": "octo", "GITHUB_USER_NAME": "Octo"})
        h.db.execute.return_value.scalar_one_or_none.return_value = tool
        h.oauth.revoke_token = AsyncMock()
        get_app = AsyncMock(return_value=h.oauth_app)
        monkeypatch.setattr(github, "get_oauth_app_from_db", get_app)

        response = h.client.post("/github/disconnect", json={"agent_id": str(uuid.uuid4()), "tool_name": "github"})

        assert response.status_code == 200
        assert response.json() == {"success": True, "message": "GitHub OAuth disconnected successfully"}
        get_app.assert_awaited_once_with(h.db, "github", tenant_id=h.tenant_id)
        h.oauth.revoke_token.assert_awaited_once_with("plain-secret")
        assert tool.config == {}
        assert tool.enabled is False
        h.db.commit.assert_awaited_once()

    def test_revoke_failure_still_removes_token_and_keeps_other_config(self, monkeypatch):
        h = _harness("github", monkeypatch)
        tool = self._tool({"GITHUB_OAUTH_TOKEN": "enc-token", "OTHER": "x"})
        h.db.execute.return_value.scalar_one_or_none.return_value = tool
        h.decrypt.side_effect = ValueError("wrong key")

        response = h.client.post("/github/disconnect", json={"agent_id": str(uuid.uuid4()), "tool_name": "github"})

        assert response.status_code == 200
        assert tool.config == {"OTHER": "x"}
        assert tool.enabled is True
        h.db.commit.assert_awaited_once()

    def test_tool_not_found_returns_404(self, monkeypatch):
        h = _harness("github", monkeypatch)

        response = h.client.post("/github/disconnect", json={"agent_id": str(uuid.uuid4()), "tool_name": "github"})

        assert response.status_code == 404
        h.db.commit.assert_not_awaited()

    def test_invalid_agent_id_is_masked_as_500(self, monkeypatch):
        h = _harness("github", monkeypatch)

        response = h.client.post("/github/disconnect", json={"agent_id": "not-a-uuid", "tool_name": "github"})

        assert response.status_code == 500
        assert response.json()["detail"] == "Internal server error"
        h.db.execute.assert_not_awaited()


class TestGitHubStatus:
    def test_reports_connected_user(self, monkeypatch):
        h = _harness("github", monkeypatch)
        tool = MagicMock()
        tool.config = {"GITHUB_OAUTH_TOKEN": "t", "GITHUB_USER": "octo", "GITHUB_USER_NAME": "Octo Cat"}
        h.db.execute.return_value.scalar_one_or_none.return_value = tool

        response = h.client.get("/github/status", params={"agent_id": str(uuid.uuid4()), "tool_name": "github"})

        assert response.status_code == 200
        assert response.json() == {"connected": True, "user": "octo", "user_name": "Octo Cat"}

    def test_missing_tool_is_not_connected(self, monkeypatch):
        h = _harness("github", monkeypatch)

        response = h.client.get("/github/status", params={"agent_id": str(uuid.uuid4()), "tool_name": "github"})

        assert response.json() == {"connected": False, "user": None}

    def test_database_error_returns_500(self, monkeypatch):
        h = _harness("github", monkeypatch)
        h.db.execute.side_effect = RuntimeError("db down")

        response = h.client.get("/github/status", params={"agent_id": str(uuid.uuid4()), "tool_name": "github"})

        assert response.status_code == 500
        assert response.json()["detail"] == "Internal server error"


REPO = {
    "id": 1,
    "full_name": "acme/widgets",
    "name": "widgets",
    "owner": {"login": "acme"},
    "description": "Widgets",
    "private": True,
    "html_url": "https://github.com/acme/widgets",
    "updated_at": "2024-01-01T00:00:00Z",
}
PROJECT = {
    "id": 9,
    "path_with_namespace": "acme/widgets",
    "name": "widgets",
    "namespace": {"name": "acme"},
    "visibility": "private",
    "web_url": "https://gitlab.com/acme/widgets",
    "wiki_enabled": True,
    "last_activity_at": "2024-01-01T00:00:00Z",
}

LISTINGS = [("github", "/github/repositories"), ("gitlab", "/gitlab/projects")]


class TestRepositoryListings:
    def test_github_lists_repositories_with_oauth_token(self, monkeypatch):
        h = _harness("github", monkeypatch)
        h.oauth_app.access_token = "enc-access"
        h.db.execute.return_value.scalar_one_or_none.return_value = h.oauth_app
        session, aiohttp_patch = _patch_aiohttp(_FakeResponse(200, [REPO]))

        with aiohttp_patch:
            response = h.client.get("/github/repositories", params={"oauth_app_id": APP_ID})

        assert response.status_code == 200
        body = response.json()
        assert body["count"] == 1
        assert body["repositories"][0] == {
            "id": 1,
            "full_name": "acme/widgets",
            "name": "widgets",
            "owner": "acme",
            "description": "Widgets",
            "private": True,
            "url": "https://github.com/acme/widgets",
            "default_branch": "main",
            "has_wiki": False,
            "updated_at": "2024-01-01T00:00:00Z",
        }
        h.decrypt.assert_called_once_with("enc-access")
        url, kwargs = session.calls[0]
        assert url == "https://api.github.com/user/repos"
        assert kwargs["headers"]["Authorization"] == "Bearer plain-secret"

    def test_github_uses_api_token_when_configured(self, monkeypatch):
        h = _harness("github", monkeypatch)
        h.oauth_app.auth_method = "api_token"
        h.oauth_app.api_token = "enc-pat"
        h.db.execute.return_value.scalar_one_or_none.return_value = h.oauth_app
        _, aiohttp_patch = _patch_aiohttp(_FakeResponse(200, []))

        with aiohttp_patch:
            response = h.client.get("/github/repositories", params={"oauth_app_id": APP_ID})

        assert response.json() == {"repositories": [], "count": 0}
        h.decrypt.assert_called_once_with("enc-pat")

    def test_github_api_error_is_propagated(self, monkeypatch):
        h = _harness("github", monkeypatch)
        h.db.execute.return_value.scalar_one_or_none.return_value = h.oauth_app
        _, aiohttp_patch = _patch_aiohttp(_FakeResponse(403, {"message": "rate limited"}))

        with aiohttp_patch:
            response = h.client.get("/github/repositories", params={"oauth_app_id": APP_ID})

        assert response.status_code == 403
        assert response.json()["detail"] == "GitHub API error: rate limited"

    def test_gitlab_lists_projects_with_oauth_token_on_self_hosted_instance(self, monkeypatch):
        h = _harness("gitlab", monkeypatch)
        h.oauth_app.config = {"base_url": "https://git.acme.io/"}
        h.db.execute.return_value.scalar_one_or_none.return_value = h.oauth_app
        request = _gitlab_request(h, 200, [PROJECT, {**PROJECT, "namespace": None}], "https://git.acme.io")

        response = h.client.get("/gitlab/projects", params={"oauth_app_id": APP_ID})

        assert response.status_code == 200
        body = response.json()
        assert body["count"] == 2
        assert body["projects"][0] == {
            "id": 9,
            "full_name": "acme/widgets",
            "name": "widgets",
            "owner": "acme",
            "description": None,
            "private": True,
            "url": "https://gitlab.com/acme/widgets",
            "default_branch": "main",
            "has_wiki": True,
            "updated_at": "2024-01-01T00:00:00Z",
        }
        assert body["projects"][1]["owner"] is None
        (method, url), kwargs = request.await_args
        assert method == "GET"
        assert url.startswith("https://git.acme.io/api/v4/projects?")
        assert h.oauth_cls.call_args.kwargs["base_url"] == "https://git.acme.io/"
        assert kwargs["headers"] == {"Authorization": "Bearer plain-secret"}

    def test_gitlab_uses_private_token_header_for_api_token_apps(self, monkeypatch):
        h = _harness("gitlab", monkeypatch)
        h.oauth_app.auth_method = "api_token"
        h.oauth_app.api_token = "enc-pat"
        h.oauth_app.config = None
        h.db.execute.return_value.scalar_one_or_none.return_value = h.oauth_app
        request = _gitlab_request(h, 200, [])

        response = h.client.get("/gitlab/projects", params={"oauth_app_id": APP_ID})

        assert response.json() == {"projects": [], "count": 0}
        (_, url), kwargs = request.await_args
        assert url.startswith("https://gitlab.com/api/v4/projects?")
        assert h.oauth_cls.call_args.kwargs["base_url"] == "https://gitlab.com"
        assert kwargs["headers"] == {"PRIVATE-TOKEN": "plain-secret"}

    def test_gitlab_api_error_reports_status_without_upstream_body(self, monkeypatch):
        h = _harness("gitlab", monkeypatch)
        h.db.execute.return_value.scalar_one_or_none.return_value = h.oauth_app
        _gitlab_request(h, 401, {"message": "unauthorized"})

        response = h.client.get("/gitlab/projects", params={"oauth_app_id": APP_ID})

        assert response.status_code == 502
        assert response.json()["detail"] == "GitLab API returned status 401"

    @pytest.mark.parametrize(("name", "path"), LISTINGS)
    def test_app_not_found_returns_404(self, name, path, monkeypatch):
        h = _harness(name, monkeypatch)

        response = h.client.get(path, params={"oauth_app_id": APP_ID})

        assert response.status_code == 404
        assert response.json()["detail"] == "OAuth app not found"

    @pytest.mark.parametrize(("name", "path"), LISTINGS)
    def test_missing_api_token_returns_400(self, name, path, monkeypatch):
        h = _harness(name, monkeypatch)
        h.oauth_app.auth_method = "api_token"
        h.oauth_app.api_token = None
        h.db.execute.return_value.scalar_one_or_none.return_value = h.oauth_app

        response = h.client.get(path, params={"oauth_app_id": APP_ID})

        assert response.status_code == 400
        assert "No API token configured" in response.json()["detail"]

    @pytest.mark.parametrize(("name", "path"), LISTINGS)
    def test_missing_oauth_token_returns_400(self, name, path, monkeypatch):
        h = _harness(name, monkeypatch)
        h.oauth_app.access_token = None
        h.db.execute.return_value.scalar_one_or_none.return_value = h.oauth_app

        response = h.client.get(path, params={"oauth_app_id": APP_ID})

        assert response.status_code == 400
        assert "No OAuth access token available" in response.json()["detail"]

    @pytest.mark.parametrize(("name", "path"), LISTINGS)
    @pytest.mark.parametrize(
        ("auth_method", "detail"),
        [("api_token", "Failed to decrypt API token"), ("oauth", "Failed to decrypt access token")],
    )
    def test_undecryptable_token_returns_500(self, name, path, auth_method, detail, monkeypatch):
        h = _harness(name, monkeypatch)
        h.oauth_app.auth_method = auth_method
        h.db.execute.return_value.scalar_one_or_none.return_value = h.oauth_app
        h.decrypt.side_effect = ValueError("wrong key")

        response = h.client.get(path, params={"oauth_app_id": APP_ID})

        assert response.status_code == 500
        assert response.json()["detail"] == detail

    @pytest.mark.parametrize(("name", "path"), LISTINGS)
    def test_unexpected_error_is_masked(self, name, path, monkeypatch):
        h = _harness(name, monkeypatch)
        h.db.execute.side_effect = RuntimeError("db down")

        response = h.client.get(path, params={"oauth_app_id": APP_ID})

        assert response.status_code == 500
        assert response.json()["detail"] == "Internal server error"
