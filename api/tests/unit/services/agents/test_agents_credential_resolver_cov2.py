"""Coverage tests for CredentialResolver: refreshable OAuth tokens, Slack, ClickUp, Jira, CRM/helpdesk, Recall."""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.credential_resolver import CredentialResolver

SECURITY = "src.services.agents.security"


def _dec(value):
    """Fake decrypt: only values carrying the fake 'enc:' prefix are ciphertext."""
    if isinstance(value, str) and value.startswith("enc:"):
        return value[4:]
    raise ValueError("not ciphertext")


@pytest.fixture(autouse=True)
def fake_crypto():
    with (
        patch(f"{SECURITY}.decrypt_value", side_effect=_dec),
        patch(f"{SECURITY}.encrypt_value", side_effect=lambda v: f"enc:{v}"),
    ):
        yield


def _result(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


def make_tool(**kw):
    defaults = {"oauth_app_id": uuid.uuid4(), "slack_bot_id": None, "config": {}}
    return SimpleNamespace(**{**defaults, **kw})


def make_app(**kw):
    defaults = {
        "id": uuid.uuid4(),
        "app_name": "My App",
        "provider": "x",
        "auth_method": "oauth",
        "access_token": "enc:app-access",
        "refresh_token": None,
        "api_token": None,
        "client_id": "cid",
        "client_secret": "enc:secret",
        "redirect_uri": "https://app.example.com/cb",
        "config": {},
        "token_expires_at": None,
        "is_platform_app": False,
    }
    return SimpleNamespace(**{**defaults, **kw})


def make_user(**kw):
    defaults = {
        "access_token": "user-access",
        "refresh_token": "user-refresh",
        "token_expires_at": None,
        "provider_config": {},
    }
    return SimpleNamespace(**{**defaults, **kw})


def make_resolver(*results, user=None):
    """Resolver whose db.execute yields `results` in order and whose personal token record is `user`."""
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[_result(r) for r in results])
    ctx = SimpleNamespace(tenant_id=uuid.uuid4(), agent_id=uuid.uuid4(), user_id=uuid.uuid4(), db_session=db)
    resolver = CredentialResolver(ctx)
    resolver._get_personal_provider_token_record = AsyncMock(return_value=user)
    return resolver, db


def past(naive=False):
    value = datetime.now(UTC) - timedelta(hours=1)
    return value.replace(tzinfo=None) if naive else value


def future(naive=False):
    value = datetime.now(UTC) + timedelta(hours=1)
    return value.replace(tzinfo=None) if naive else value


OAUTH = "src.services.oauth"
ZOOM = ("get_zoom_token", f"{OAUTH}.zoom_oauth.ZoomOAuth", "refresh_access_token")
GCAL = ("get_google_calendar_token", f"{OAUTH}.google_calendar_oauth.GoogleCalendarOAuth", "refresh_token")
GDRIVE = ("get_google_drive_token", f"{OAUTH}.google_drive_oauth.GoogleDriveOAuth", "refresh_token")
TWITTER = ("get_twitter_token", f"{OAUTH}.twitter_oauth.TwitterOAuth", "refresh_access_token")
LINKEDIN = ("get_linkedin_token", f"{OAUTH}.linkedin_oauth.LinkedInOAuth", "refresh_access_token")

ALL = [ZOOM, GCAL, GDRIVE, TWITTER, LINKEDIN]
APP_REFRESH = [ZOOM, GCAL, GDRIVE]
IDS = {"ids": lambda p: p[0]}


@pytest.fixture
def provider(request):
    """Patch the provider's OAuth class; yields (resolver method name, patched class, refresh AsyncMock)."""
    method, target, refresh_name = request.param
    with patch(target) as cls:
        refresh = AsyncMock(return_value={"access_token": "new", "refresh_token": "rotated", "expires_in": 3600})
        setattr(cls.return_value, refresh_name, refresh)
        yield method, cls, refresh


class TestRefreshableUserTokens:
    @pytest.mark.parametrize("provider", ALL, indirect=True, **IDS)
    @pytest.mark.parametrize("expires_at", [None, "naive-future"])
    async def test_valid_user_token_returned(self, provider, expires_at):
        method, cls, _ = provider
        user = make_user(token_expires_at=future(naive=True) if expires_at else None)
        resolver, db = make_resolver(make_tool(), make_app(), user=user)
        assert await getattr(resolver, method)("tool") == "user-access"
        cls.assert_not_called()
        db.commit.assert_not_awaited()

    @pytest.mark.parametrize("provider", ALL, indirect=True, **IDS)
    async def test_expired_user_token_refreshed(self, provider):
        method, cls, refresh = provider
        user = make_user(token_expires_at=past(naive=True))
        resolver, db = make_resolver(make_tool(), make_app(), user=user)
        before = datetime.now(UTC)
        assert await getattr(resolver, method)("tool") == "new"
        cls.assert_called_once_with(client_id="cid", client_secret="secret", redirect_uri="https://app.example.com/cb")
        refresh.assert_awaited_once_with("user-refresh")
        # Plaintext assigned: UserOAuthToken's properties encrypt on their own.
        assert (user.access_token, user.refresh_token) == ("new", "rotated")
        assert user.token_expires_at.tzinfo is UTC
        assert user.token_expires_at >= before + timedelta(seconds=3600)
        db.commit.assert_awaited_once()

    @pytest.mark.parametrize("provider", ALL, indirect=True, **IDS)
    async def test_refresh_response_without_optional_fields(self, provider):
        method, _, refresh = provider
        refresh.return_value = {"access_token": "new"}
        expired = past()
        user = make_user(token_expires_at=expired)
        resolver, _ = make_resolver(make_tool(), make_app(), user=user)
        assert await getattr(resolver, method)("tool") == "new"
        assert (user.refresh_token, user.token_expires_at) == ("user-refresh", expired)

    @pytest.mark.parametrize("provider", ALL, indirect=True, **IDS)
    async def test_user_refresh_failure_falls_back_to_app_token(self, provider):
        method, _, refresh = provider
        refresh.side_effect = RuntimeError("provider down")
        user = make_user(token_expires_at=past())
        resolver, db = make_resolver(make_tool(), make_app(), user=user)
        assert await getattr(resolver, method)("tool") == "app-access"
        assert user.access_token == "user-access"
        db.commit.assert_not_awaited()

    @pytest.mark.parametrize("provider", ALL, indirect=True, **IDS)
    async def test_user_refresh_skipped_without_client_secret(self, provider):
        method, cls, _ = provider
        app = make_app(client_secret=None)
        resolver, _ = make_resolver(make_tool(), app, user=make_user(token_expires_at=past()))
        assert await getattr(resolver, method)("tool") == "app-access"
        cls.assert_not_called()

    @pytest.mark.parametrize("provider", ALL, indirect=True, **IDS)
    @pytest.mark.parametrize("retry", [True, False])
    async def test_expired_user_token_not_refreshable_falls_back(self, provider, retry):
        method, cls, _ = provider
        user = make_user(token_expires_at=past(), refresh_token=None if retry else "user-refresh")
        resolver, _ = make_resolver(make_tool(), make_app(), user=user)
        assert await getattr(resolver, method)("tool", retry_refresh=retry) == "app-access"
        cls.assert_not_called()


class TestRefreshableAppTokens:
    @pytest.mark.parametrize("provider", [ZOOM, TWITTER, LINKEDIN], indirect=True, **IDS)
    async def test_api_token_auth_method(self, provider):
        method, _, _ = provider
        app = make_app(auth_method="api_token", api_token="enc:static", token_expires_at=past())
        resolver, _ = make_resolver(make_tool(), app)
        assert await getattr(resolver, method)("tool") == "static"

    @pytest.mark.parametrize("provider", [GCAL, GDRIVE], indirect=True, **IDS)
    async def test_google_providers_reject_api_token_auth(self, provider):
        method, _, _ = provider
        resolver, _ = make_resolver(make_tool(), make_app(auth_method="api_token", api_token="enc:static"))
        assert await getattr(resolver, method)("tool") is None

    @pytest.mark.parametrize("provider", ALL, indirect=True, **IDS)
    async def test_no_token_stored(self, provider):
        method, _, _ = provider
        resolver, _ = make_resolver(make_tool(), make_app(access_token=None))
        assert await getattr(resolver, method)("tool") is None

    @pytest.mark.parametrize("provider", APP_REFRESH, indirect=True, **IDS)
    async def test_unexpired_app_token_with_naive_expiry(self, provider):
        method, cls, _ = provider
        resolver, _ = make_resolver(make_tool(), make_app(token_expires_at=future(naive=True), refresh_token="enc:r"))
        assert await getattr(resolver, method)("tool") == "app-access"
        cls.assert_not_called()

    @pytest.mark.parametrize("provider", APP_REFRESH, indirect=True, **IDS)
    async def test_expired_app_token_refreshed_and_persisted(self, provider):
        method, cls, refresh = provider
        app = make_app(token_expires_at=past(naive=True), refresh_token="enc:old-refresh")
        resolver, db = make_resolver(make_tool(), app)
        assert await getattr(resolver, method)("tool") == "new"
        cls.assert_called_once_with(client_id="cid", client_secret="secret", redirect_uri="https://app.example.com/cb")
        refresh.assert_awaited_once_with("old-refresh")
        assert (app.access_token, app.refresh_token) == ("enc:new", "enc:rotated")
        # OAuthApp.token_expires_at is a naive column; a tz-aware value breaks the asyncpg write.
        assert app.token_expires_at.tzinfo is None
        assert app.token_expires_at > datetime.now(UTC).replace(tzinfo=None)
        db.commit.assert_awaited_once()

    @pytest.mark.parametrize("provider", APP_REFRESH, indirect=True, **IDS)
    async def test_app_refresh_without_rotation_or_expiry(self, provider):
        method, _, refresh = provider
        refresh.return_value = {"access_token": "new"}
        expired = past()
        app = make_app(token_expires_at=expired, refresh_token="enc:old-refresh")
        resolver, _ = make_resolver(make_tool(), app)
        assert await getattr(resolver, method)("tool") == "new"
        assert (app.access_token, app.refresh_token, app.token_expires_at) == ("enc:new", "enc:old-refresh", expired)

    @pytest.mark.parametrize("provider", [GCAL, GDRIVE], indirect=True, **IDS)
    async def test_google_unchanged_refresh_token_not_rewritten(self, provider):
        method, _, refresh = provider
        refresh.return_value = {"access_token": "new", "refresh_token": "old-refresh"}
        app = make_app(token_expires_at=past(), refresh_token="enc:old-refresh")
        resolver, _ = make_resolver(make_tool(), app)
        with patch(f"{SECURITY}.encrypt_value", side_effect=lambda v: f"enc:{v}") as encrypt:
            assert await getattr(resolver, method)("tool") == "new"
        encrypt.assert_called_once_with("new")
        assert app.refresh_token == "enc:old-refresh"

    @pytest.mark.parametrize("provider", APP_REFRESH, indirect=True, **IDS)
    @pytest.mark.parametrize("missing", ["client_id", "client_secret"])
    async def test_expired_app_token_missing_client_credentials(self, provider, missing):
        method, cls, _ = provider
        app = make_app(token_expires_at=past(), refresh_token="enc:r", **{missing: None})
        resolver, db = make_resolver(make_tool(), app)
        assert await getattr(resolver, method)("tool") is None
        cls.assert_not_called()
        db.commit.assert_not_awaited()

    @pytest.mark.parametrize("provider", APP_REFRESH, indirect=True, **IDS)
    async def test_generic_refresh_failure_keeps_stored_token(self, provider):
        method, _, refresh = provider
        refresh.side_effect = RuntimeError("timeout")
        app = make_app(token_expires_at=past(), refresh_token="enc:r")
        resolver, db = make_resolver(make_tool(), app)
        assert await getattr(resolver, method)("tool") is None
        assert app.access_token == "enc:app-access"
        db.commit.assert_not_awaited()

    @pytest.mark.parametrize("provider", [ZOOM], indirect=True, **IDS)
    async def test_zoom_invalid_grant_clears_stored_token(self, provider):
        method, _, refresh = provider
        refresh.side_effect = RuntimeError("invalid_grant: rotated")
        app = make_app(token_expires_at=past(), refresh_token="enc:r")
        resolver, db = make_resolver(make_tool(), app)
        assert await getattr(resolver, method)("tool") is None
        assert (app.access_token, app.token_expires_at) == (None, None)
        db.commit.assert_awaited_once()

    @pytest.mark.parametrize("provider", APP_REFRESH, indirect=True, **IDS)
    @pytest.mark.parametrize("retry", [True, False])
    async def test_expired_app_token_not_refreshable(self, provider, retry):
        method, cls, _ = provider
        app = make_app(token_expires_at=past(), refresh_token=None if retry else "enc:r")
        resolver, _ = make_resolver(make_tool(), app)
        assert await getattr(resolver, method)("tool", retry_refresh=retry) is None
        cls.assert_not_called()


def make_bot(**kw):
    return SimpleNamespace(**{"bot_name": "bot", "slack_bot_token": "enc:xoxb", **kw})


class TestSlackToken:
    async def test_user_token_preferred(self):
        resolver, db = make_resolver(make_tool(), make_app(), user=make_user(access_token="xoxp-user"))
        assert await resolver.get_slack_token("tool") == "xoxp-user"
        assert db.execute.await_count == 2

    async def test_app_oauth_token(self):
        resolver, _ = make_resolver(make_tool(), make_app(access_token="enc:xoxb-app"))
        assert await resolver.get_slack_token("tool") == "xoxb-app"

    async def test_app_api_token(self):
        resolver, _ = make_resolver(make_tool(), make_app(auth_method="api_token", api_token="enc:xoxb-api"))
        assert await resolver.get_slack_token("tool") == "xoxb-api"

    async def test_app_without_token_falls_back_to_discovered_bot(self):
        resolver, db = make_resolver(make_tool(), make_app(access_token=None), make_bot())
        assert await resolver.get_slack_token("tool") == "xoxb"
        assert db.execute.await_count == 3

    async def test_pinned_bot(self):
        tool = make_tool(oauth_app_id=None, slack_bot_id=uuid.uuid4())
        resolver, db = make_resolver(tool, make_bot(slack_bot_token="enc:pinned"))
        assert await resolver.get_slack_token("tool") == "pinned"
        assert db.execute.await_count == 2

    @pytest.mark.parametrize("pinned", [None, make_bot(slack_bot_token=None)])
    async def test_unusable_pinned_bot_falls_back_to_discovery(self, pinned):
        tool = make_tool(oauth_app_id=None, slack_bot_id=uuid.uuid4())
        resolver, db = make_resolver(tool, pinned, make_bot(slack_bot_token="enc:auto"))
        assert await resolver.get_slack_token("tool") == "auto"
        assert db.execute.await_count == 3

    async def test_discovered_bot_without_agent_tool(self):
        resolver, _ = make_resolver(None, make_bot())
        assert await resolver.get_slack_token("tool") == "xoxb"

    @pytest.mark.parametrize(
        "results", [(None, None), (make_tool(), None, None), (None, make_bot(slack_bot_token=None))]
    )
    async def test_nothing_configured(self, results):
        resolver, _ = make_resolver(*results)
        assert await resolver.get_slack_token("tool") is None

    async def test_db_error_returns_none(self):
        resolver, db = make_resolver()
        db.execute = AsyncMock(side_effect=RuntimeError("db"))
        assert await resolver.get_slack_token("tool") is None


class TestClickupToken:
    async def test_user_token_preferred(self):
        resolver, _ = make_resolver(make_tool(), make_app(), user=make_user(access_token="pk_user"))
        assert await resolver.get_clickup_token("tool") == "pk_user"

    async def test_app_oauth_token(self):
        resolver, _ = make_resolver(make_tool(), make_app())
        assert await resolver.get_clickup_token("tool") == "app-access"

    async def test_app_api_token(self):
        resolver, _ = make_resolver(make_tool(), make_app(auth_method="api_token", api_token="enc:pk_api"))
        assert await resolver.get_clickup_token("tool") == "pk_api"

    @pytest.mark.parametrize("app", [make_app(access_token=None), make_app(auth_method="api_token")])
    async def test_no_token(self, app):
        resolver, _ = make_resolver(make_tool(), app)
        assert await resolver.get_clickup_token("tool") is None


JIRA_CONFIG = {"cloud_id": "app-cloud", "cloud_url": "https://appteam.atlassian.net"}
JIRA_PERSONAL = {"cloud_id": "my-cloud", "cloud_url": "https://myteam.atlassian.net"}


class TestJiraCredentials:
    @pytest.fixture
    def oauth(self):
        with patch("src.services.oauth.jira_oauth.JiraOAuth") as cls:
            cls.return_value.refresh_token = AsyncMock(
                return_value={"access_token": "new", "refresh_token": "rotated", "expires_in": 3600}
            )
            yield cls

    async def test_api_token_basic_auth(self):
        app = make_app(
            auth_method="api_token",
            api_token="enc:jira-pat",
            config={"base_url": "https://acme.atlassian.net", "email": "a@acme.io"},
        )
        resolver, _ = make_resolver(make_tool(), app)
        assert await resolver.get_jira_credentials("tool") == {
            "auth_type": "basic",
            "domain": "acme",
            "email": "a@acme.io",
            "api_token": "jira-pat",
        }

    @pytest.mark.parametrize(
        ("api_token", "config"),
        [
            (None, {"base_url": "https://acme.atlassian.net", "email": "a@acme.io"}),
            ("enc:t", {"base_url": "https://acme.atlassian.net"}),
            ("enc:t", {"email": "a@acme.io"}),
            ("enc:t", None),
        ],
    )
    async def test_api_token_incomplete_configuration(self, api_token, config):
        resolver, _ = make_resolver(make_tool(), make_app(auth_method="api_token", api_token=api_token, config=config))
        assert await resolver.get_jira_credentials("tool") is None

    async def test_personal_connection_without_cloud_id_rejected(self):
        resolver, _ = make_resolver(make_tool(), make_app(config=JIRA_CONFIG), user=make_user(provider_config=None))
        assert await resolver.get_jira_credentials("tool") is None

    async def test_valid_personal_token_uses_personal_destination(self, oauth):
        user = make_user(provider_config=JIRA_PERSONAL, token_expires_at=future(naive=True))
        resolver, _ = make_resolver(make_tool(), make_app(config=JIRA_CONFIG), user=user)
        assert await resolver.get_jira_credentials("tool") == {
            "auth_type": "oauth",
            "cloud_id": "my-cloud",
            "access_token": "user-access",
            "domain": "myteam",
        }
        oauth.assert_not_called()

    async def test_expired_personal_token_refreshed(self, oauth):
        user = make_user(provider_config=JIRA_PERSONAL, token_expires_at=past())
        resolver, db = make_resolver(make_tool(), make_app(config=JIRA_CONFIG), user=user)
        creds = await resolver.get_jira_credentials("tool")
        assert creds == {"auth_type": "oauth", "cloud_id": "my-cloud", "access_token": "new", "domain": "myteam"}
        oauth.assert_called_once_with(
            client_id="cid", client_secret="secret", redirect_uri="https://app.example.com/cb"
        )
        oauth.return_value.refresh_token.assert_awaited_once_with("user-refresh")
        assert (user.access_token, user.refresh_token) == ("new", "rotated")
        assert user.token_expires_at > datetime.now(UTC)
        db.commit.assert_awaited_once()

    async def test_personal_refresh_failure_falls_back_to_app_destination(self, oauth):
        oauth.return_value.refresh_token.side_effect = RuntimeError("atlassian down")
        user = make_user(provider_config=JIRA_PERSONAL, token_expires_at=past())
        resolver, _ = make_resolver(make_tool(), make_app(config=JIRA_CONFIG), user=user)
        assert await resolver.get_jira_credentials("tool") == {
            "auth_type": "oauth",
            "cloud_id": "app-cloud",
            "access_token": "app-access",
            "domain": "appteam",
        }

    async def test_expired_personal_token_without_refresh_token_falls_back(self, oauth):
        user = make_user(provider_config=JIRA_PERSONAL, token_expires_at=past(), refresh_token=None)
        resolver, _ = make_resolver(make_tool(), make_app(config=JIRA_CONFIG), user=user)
        creds = await resolver.get_jira_credentials("tool")
        assert (creds["cloud_id"], creds["access_token"]) == ("app-cloud", "app-access")
        oauth.assert_not_called()

    @pytest.mark.parametrize(
        "app",
        [
            make_app(config=JIRA_CONFIG, is_platform_app=True),
            make_app(config={"cloud_url": "https://appteam.atlassian.net"}),
            make_app(config=JIRA_CONFIG, access_token=None),
        ],
        ids=["platform-app", "no-cloud-id", "no-access-token"],
    )
    async def test_app_level_token_unavailable(self, app):
        resolver, _ = make_resolver(make_tool(), app)
        assert await resolver.get_jira_credentials("tool") is None

    async def test_app_token_with_naive_future_expiry(self):
        resolver, _ = make_resolver(make_tool(), make_app(config=JIRA_CONFIG, token_expires_at=future(naive=True)))
        creds = await resolver.get_jira_credentials("tool")
        assert creds == {
            "auth_type": "oauth",
            "cloud_id": "app-cloud",
            "access_token": "app-access",
            "domain": "appteam",
        }

    async def test_expired_app_token_missing_client_credentials(self, oauth):
        app = make_app(config=JIRA_CONFIG, token_expires_at=past(), refresh_token="enc:r", client_secret=None)
        resolver, _ = make_resolver(make_tool(), app)
        assert await resolver.get_jira_credentials("tool") is None
        oauth.assert_not_called()

    @pytest.mark.parametrize(("error", "cleared"), [("invalid_grant", True), ("timeout", False)])
    async def test_app_refresh_failure(self, oauth, error, cleared):
        oauth.return_value.refresh_token.side_effect = RuntimeError(error)
        app = make_app(config=JIRA_CONFIG, token_expires_at=past(), refresh_token="enc:r")
        resolver, db = make_resolver(make_tool(), app)
        assert await resolver.get_jira_credentials("tool") is None
        assert (app.access_token is None) is cleared
        assert db.commit.await_count == (1 if cleared else 0)


class TestHelpdeskAndCrmCredentials:
    # --- Zendesk ---
    async def test_zendesk_api_token(self):
        app = make_app(auth_method="api_token", api_token="enc:zd", config={"subdomain": " acme ", "email": " a@b.c "})
        resolver, _ = make_resolver(make_tool(), app)
        assert await resolver.get_zendesk_credentials("tool") == {
            "auth_type": "api_token",
            "subdomain": "acme",
            "email": "a@b.c",
            "api_token": "zd",
        }

    @pytest.mark.parametrize(
        "app",
        [
            make_app(config=None),
            make_app(config={"subdomain": "  "}),
            make_app(auth_method="api_token", api_token=None, config={"subdomain": "acme", "email": "a@b.c"}),
            make_app(auth_method="api_token", api_token="enc:zd", config={"subdomain": "acme"}),
            make_app(access_token=None, config={"subdomain": "acme"}),
        ],
        ids=["no-config", "blank-subdomain", "no-api-token", "no-email", "no-oauth-token"],
    )
    async def test_zendesk_incomplete(self, app):
        resolver, _ = make_resolver(make_tool(), app)
        assert await resolver.get_zendesk_credentials("tool") is None

    @pytest.mark.parametrize(("user", "token"), [(make_user(), "user-access"), (None, "app-access")])
    async def test_zendesk_oauth(self, user, token):
        resolver, _ = make_resolver(make_tool(), make_app(config={"subdomain": "acme"}), user=user)
        assert await resolver.get_zendesk_credentials("tool") == {
            "auth_type": "oauth",
            "subdomain": "acme",
            "access_token": token,
        }

    # --- Zoho CRM ---
    @pytest.mark.parametrize(
        ("user", "config", "expected"),
        [
            (
                make_user(),
                {"data_center": "eu"},
                {"auth_type": "oauth", "data_center": "eu", "access_token": "user-access"},
            ),
            (None, None, {"auth_type": "oauth", "data_center": "com", "access_token": "app-access"}),
        ],
        ids=["user", "app"],
    )
    async def test_zoho(self, user, config, expected):
        resolver, _ = make_resolver(make_tool(), make_app(config=config), user=user)
        assert await resolver.get_zoho_crm_credentials("tool") == expected

    async def test_zoho_no_token(self):
        resolver, _ = make_resolver(make_tool(), make_app(access_token=None))
        assert await resolver.get_zoho_crm_credentials("tool") is None

    # --- Freshdesk ---
    async def test_freshdesk_api_key(self):
        app = make_app(api_token="enc:fd-key", config={"subdomain": " acme "})
        resolver, _ = make_resolver(make_tool(), app)
        assert await resolver.get_freshdesk_credentials("tool") == {
            "auth_type": "api_key",
            "subdomain": "acme",
            "api_key": "fd-key",
        }

    @pytest.mark.parametrize(
        "app", [make_app(api_token="enc:k", config=None), make_app(api_token=None, config={"subdomain": "acme"})]
    )
    async def test_freshdesk_incomplete(self, app):
        resolver, _ = make_resolver(make_tool(), app)
        assert await resolver.get_freshdesk_credentials("tool") is None

    # --- HubSpot / Intercom share the same shape ---
    @pytest.mark.parametrize("method", ["get_hubspot_credentials", "get_intercom_credentials"])
    async def test_private_token(self, method):
        resolver, _ = make_resolver(make_tool(), make_app(auth_method="api_token", api_token="enc:pat"))
        assert await getattr(resolver, method)("tool") == {"auth_type": "api_token", "access_token": "pat"}
        resolver._get_personal_provider_token_record.assert_not_awaited()

    @pytest.mark.parametrize("method", ["get_hubspot_credentials", "get_intercom_credentials"])
    @pytest.mark.parametrize("app", [make_app(auth_method="api_token"), make_app(access_token=None)])
    async def test_token_missing(self, method, app):
        resolver, _ = make_resolver(make_tool(), app)
        assert await getattr(resolver, method)("tool") is None

    @pytest.mark.parametrize("method", ["get_hubspot_credentials", "get_intercom_credentials"])
    @pytest.mark.parametrize(("user", "token"), [(make_user(), "user-access"), (None, "app-access")])
    async def test_oauth_token(self, method, user, token):
        resolver, _ = make_resolver(make_tool(), make_app(), user=user)
        assert await getattr(resolver, method)("tool") == {"auth_type": "oauth", "access_token": token}

    # --- Salesforce ---
    async def test_salesforce_personal_connection(self):
        user = make_user(
            access_token="enc:legacy-sf", provider_config={"instance_url": " https://me.my.salesforce.com "}
        )
        app = make_app(config={"instance_url": "https://app.my.salesforce.com"})
        resolver, _ = make_resolver(make_tool(), app, user=user)
        assert await resolver.get_salesforce_credentials("tool") == {
            "auth_type": "oauth",
            "instance_url": "https://me.my.salesforce.com",
            "access_token": "legacy-sf",
        }

    async def test_salesforce_personal_connection_without_instance_rejected(self):
        app = make_app(config={"instance_url": "https://app.my.salesforce.com"})
        resolver, _ = make_resolver(make_tool(), app, user=make_user(provider_config=None))
        assert await resolver.get_salesforce_credentials("tool") is None

    async def test_salesforce_app_token(self):
        app = make_app(config={"instance_url": "https://app.my.salesforce.com"})
        resolver, _ = make_resolver(make_tool(), app, user=make_user(access_token=None))
        assert await resolver.get_salesforce_credentials("tool") == {
            "auth_type": "oauth",
            "instance_url": "https://app.my.salesforce.com",
            "access_token": "app-access",
        }

    @pytest.mark.parametrize(
        "app",
        [
            make_app(config={"instance_url": "https://app.my.salesforce.com"}, is_platform_app=True),
            make_app(config=None),
            make_app(config={"instance_url": "https://app.my.salesforce.com"}, access_token=None),
        ],
        ids=["platform-app", "no-instance-url", "no-access-token"],
    )
    async def test_salesforce_app_token_unavailable(self, app):
        resolver, _ = make_resolver(make_tool(), app)
        assert await resolver.get_salesforce_credentials("tool") is None


class TestRecallCredentials:
    async def test_user_token_with_encrypted_webhook_secret(self):
        app = make_app(config={"region": "eu-central-1", "webhook_secret": "enc:whsec"})
        resolver, _ = make_resolver(make_tool(), app, user=make_user(access_token="recall-user"))
        assert await resolver.get_recall_credentials("tool") == ("recall-user", "eu-central-1", "whsec")

    async def test_app_api_token_with_plain_webhook_secret(self):
        app = make_app(api_token="enc:recall-key", config={"webhook_secret": "plain"})
        resolver, _ = make_resolver(make_tool(), app)
        assert await resolver.get_recall_credentials("tool") == ("recall-key", "us-east-1", "plain")

    async def test_user_token_error_falls_back_to_app_token(self):
        resolver, _ = make_resolver(make_tool(), make_app(api_token="enc:recall-key", config=None))
        resolver._get_personal_provider_token_record = AsyncMock(side_effect=RuntimeError("boom"))
        assert await resolver.get_recall_credentials("tool") == ("recall-key", "us-east-1", None)

    async def test_no_api_token_keeps_region(self):
        resolver, _ = make_resolver(make_tool(), make_app(config={"region": "ap-northeast-1"}))
        assert await resolver.get_recall_credentials("tool") == (None, "ap-northeast-1", None)


class TestTypesafeCredentials:
    @pytest.fixture
    def service(self):
        with patch("src.services.integrations.integration_config_service.IntegrationConfigService") as cls:
            cls.return_value.get_active_config_data = AsyncMock()
            yield cls

    async def test_resolves_with_defaults(self, service):
        service.return_value.get_active_config_data.return_value = {"api_key": " key "}
        resolver, db = make_resolver()
        assert await resolver.get_typesafe_credentials() == {
            "api_key": "key",
            "base_url": "https://api.typesafe.ai/v1",
            "model": "jev-latest",
        }
        service.assert_called_once_with(db)
        service.return_value.get_active_config_data.assert_awaited_once_with(
            tenant_id=resolver.context.tenant_id, integration_type="ai_evaluation", provider="typesafe"
        )

    async def test_custom_base_url_and_model(self, service):
        service.return_value.get_active_config_data.return_value = {
            "api_key": "key",
            "base_url": "https://ts.corp/v2/",
            "model": "jev-2",
        }
        resolver, _ = make_resolver()
        assert await resolver.get_typesafe_credentials() == {
            "api_key": "key",
            "base_url": "https://ts.corp/v2",
            "model": "jev-2",
        }

    @pytest.mark.parametrize("data", [None, {}, {"api_key": "   "}])
    async def test_missing_configuration(self, service, data):
        service.return_value.get_active_config_data.return_value = data
        resolver, _ = make_resolver()
        assert await resolver.get_typesafe_credentials() is None

    async def test_service_error_returns_none(self, service):
        service.return_value.get_active_config_data.side_effect = RuntimeError("db")
        resolver, _ = make_resolver()
        assert await resolver.get_typesafe_credentials() is None
