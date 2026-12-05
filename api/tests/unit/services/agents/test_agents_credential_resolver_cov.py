"""Coverage tests for CredentialResolver: shared lookups, GitHub, GitLab, Gmail, YouTube, SerpAPI."""

import json
import sys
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


RECALL_NONE = (None, "us-east-1", None)
OAUTH_METHODS = [
    ("get_github_client", None),
    ("get_gitlab_token", (None, None)),
    ("get_gmail_token", None),
    ("get_gmail_service", None),
    ("get_zoom_token", None),
    ("get_google_calendar_token", None),
    ("get_google_drive_token", None),
    ("get_clickup_token", None),
    ("get_jira_credentials", None),
    ("get_zendesk_credentials", None),
    ("get_zoho_crm_credentials", None),
    ("get_freshdesk_credentials", None),
    ("get_hubspot_credentials", None),
    ("get_salesforce_credentials", None),
    ("get_intercom_credentials", None),
    ("get_twitter_token", None),
    ("get_linkedin_token", None),
    ("get_recall_credentials", RECALL_NONE),
]


class TestSharedLookupFailures:
    @pytest.mark.parametrize(("method", "empty"), OAUTH_METHODS)
    async def test_no_agent_tool(self, method, empty):
        resolver, db = make_resolver(None)
        assert await getattr(resolver, method)("tool") == empty
        assert db.execute.await_count == 1

    @pytest.mark.parametrize(("method", "empty"), OAUTH_METHODS)
    async def test_tool_without_oauth_app(self, method, empty):
        resolver, db = make_resolver(make_tool(oauth_app_id=None))
        assert await getattr(resolver, method)("tool") == empty
        assert db.execute.await_count == 1

    @pytest.mark.parametrize(("method", "empty"), OAUTH_METHODS)
    async def test_oauth_app_missing_or_inactive(self, method, empty):
        resolver, db = make_resolver(make_tool(), None)
        assert await getattr(resolver, method)("tool") == empty
        assert db.execute.await_count == 2
        resolver._get_personal_provider_token_record.assert_not_awaited()

    @pytest.mark.parametrize(("method", "empty"), [m for m in OAUTH_METHODS if m[0] != "get_github_client"])
    async def test_db_error_is_swallowed(self, method, empty):
        resolver, db = make_resolver()
        db.execute = AsyncMock(side_effect=RuntimeError("db down"))
        assert await getattr(resolver, method)("tool") == empty


def _sql(stmt):
    return str(stmt.compile(compile_kwargs={"literal_binds": True}))


class TestTenantScopedQueries:
    def _resolver(self, **ctx):
        db = AsyncMock()
        db.execute = AsyncMock(return_value=_result("record"))
        return CredentialResolver(SimpleNamespace(db_session=db, **ctx)), db

    @pytest.mark.parametrize("builder", ["_oauth_apps", "oauth_apps_query"])
    def test_no_tenant_matches_nothing(self, builder):
        resolver, _ = self._resolver(tenant_id=None)
        where = _sql(getattr(resolver, builder)()).split("WHERE")[1].strip().lower()
        assert where in {"false", "0 = 1"}

    def test_oauth_apps_query_allows_tenant_and_platform_apps(self):
        tenant_id = uuid.uuid4()
        resolver, _ = self._resolver(tenant_id=tenant_id)
        where = _sql(resolver.oauth_apps_query()).split("WHERE")[1]
        assert tenant_id.hex in where.replace("-", "")
        assert "is_platform_app IS true" in where
        assert "access_token" not in where

    @pytest.mark.parametrize("ctx", [{"tenant_id": uuid.uuid4()}, {"user_id": uuid.uuid4()}, {}])
    async def test_personal_record_requires_user_and_tenant(self, ctx):
        resolver, db = self._resolver(**ctx)
        assert await resolver.get_personal_token_record(1) is None
        db.execute.assert_not_awaited()

    async def test_personal_record_scoped_to_member_and_tenant(self):
        user_id, tenant_id, app_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        resolver, db = self._resolver(tenant_id=tenant_id, user_id=user_id)
        assert await resolver._get_user_token_record(app_id) == "record"
        where = _sql(db.execute.await_args.args[0]).split("WHERE")[1].replace("-", "")
        for value in (user_id, tenant_id, app_id):
            assert value.hex in where

    async def test_personal_record_uses_explicit_session(self):
        resolver, db = self._resolver(tenant_id=uuid.uuid4(), user_id=uuid.uuid4())
        other = AsyncMock()
        other.execute = AsyncMock(return_value=_result("other-record"))
        assert await resolver.get_personal_token_record(uuid.uuid4(), db=other) == "other-record"
        db.execute.assert_not_awaited()


class TestGetUserToken:
    async def test_returns_plain_access_token(self):
        resolver, _ = make_resolver(user=make_user(access_token="plain"))
        assert await resolver._get_user_token(7) == "plain"
        resolver._get_personal_provider_token_record.assert_awaited_once_with(7)

    async def test_unwraps_legacy_double_encrypted_token(self):
        resolver, _ = make_resolver(user=make_user(access_token="enc:legacy"))
        assert await resolver._get_user_token(7) == "legacy"

    @pytest.mark.parametrize("user", [None, make_user(access_token=None)])
    async def test_none_without_record_or_token(self, user):
        resolver, _ = make_resolver(user=user)
        assert await resolver._get_user_token(7) is None


class TestGithubClient:
    async def test_user_token_wins(self):
        resolver, _ = make_resolver(make_tool(), make_app(), user=make_user(access_token="ghu_user"))
        with patch("github.Github") as gh:
            client = await resolver.get_github_client("tool")
        assert client is gh.return_value
        gh.assert_called_once_with("ghu_user")

    async def test_user_token_error_falls_back_to_app_token(self):
        resolver, _ = make_resolver(make_tool(), make_app())
        resolver._get_personal_provider_token_record = AsyncMock(side_effect=RuntimeError("boom"))
        with patch("github.Github") as gh:
            client = await resolver.get_github_client("tool")
        assert client is gh.return_value
        gh.assert_called_once_with("app-access")

    async def test_api_token_auth_method(self):
        resolver, _ = make_resolver(make_tool(), make_app(auth_method="api_token", api_token="enc:pat"))
        with patch("github.Github") as gh:
            assert await resolver.get_github_client("tool") is gh.return_value
        gh.assert_called_once_with("pat")

    async def test_github_app_uses_installation_token(self):
        app = make_app(auth_method="github_app")
        resolver, _ = make_resolver(make_tool(), app)
        resolver._get_github_app_installation_token = AsyncMock(return_value="ghs_inst")
        with patch("github.Github") as gh:
            assert await resolver.get_github_client("tool", owner="o", repo="r") is gh.return_value
        resolver._get_github_app_installation_token.assert_awaited_once_with(app, "tool", owner="o", repo="r")
        gh.assert_called_once_with("ghs_inst")

    async def test_no_token_returns_none(self):
        resolver, _ = make_resolver(make_tool(), make_app(access_token=None))
        with patch("github.Github") as gh:
            assert await resolver.get_github_client("tool") is None
        gh.assert_not_called()

    async def test_client_construction_failure_returns_none(self):
        resolver, _ = make_resolver(make_tool(), make_app())
        with patch("github.Github", side_effect=RuntimeError("bad")):
            assert await resolver.get_github_client("tool") is None


def _resp(status, payload=None, text=""):
    resp = MagicMock()
    resp.status_code = status
    resp.json.return_value = payload
    resp.text = text
    return resp


class TestGithubAppInstallationToken:
    @pytest.fixture
    def http(self):
        client = MagicMock()
        client.get = AsyncMock()
        client.post = AsyncMock(return_value=_resp(201, {"token": "ghs_tok"}))
        with (
            patch("src.core.http_client.get_http_client", return_value=client),
            patch("jwt.encode", return_value="app.jwt") as encode,
            patch(f"{SECURITY}.normalize_pem_private_key", side_effect=lambda k: f"pem:{k}"),
        ):
            client.encode = encode
            yield client

    @pytest.mark.parametrize("app", [make_app(client_id=None), make_app(client_secret=None)])
    async def test_missing_app_id_or_key(self, http, app):
        resolver, _ = make_resolver()
        assert await resolver._get_github_app_installation_token(app, "tool") is None
        http.get.assert_not_awaited()

    async def test_repo_installation_lookup_success(self, http):
        http.get.return_value = _resp(200, {"id": 42})
        resolver, _ = make_resolver()
        token = await resolver._get_github_app_installation_token(make_app(client_id=99), "tool", owner="o", repo="r")
        assert token == "ghs_tok"
        assert http.get.await_args.args[0] == "https://api.github.com/repos/o/r/installation"
        assert http.get.await_args.kwargs["headers"]["Authorization"] == "Bearer app.jwt"
        assert http.post.await_args.args[0] == "https://api.github.com/app/installations/42/access_tokens"
        claims, key = http.encode.call_args.args
        assert claims["iss"] == "99"
        assert claims["exp"] - claims["iat"] == 660
        assert key == "pem:secret"
        assert http.encode.call_args.kwargs == {"algorithm": "RS256"}

    @pytest.mark.parametrize("status", [404, 401])
    async def test_repo_installation_lookup_failure(self, http, status):
        http.get.return_value = _resp(status, text="nope")
        resolver, _ = make_resolver()
        assert await resolver._get_github_app_installation_token(make_app(), "tool", owner="o", repo="r") is None
        http.post.assert_not_awaited()

    async def test_first_installation_used_without_repo_context(self, http):
        http.get.return_value = _resp(200, [{"id": 5}, {"id": 6}])
        resolver, _ = make_resolver()
        assert await resolver._get_github_app_installation_token(make_app(), "tool") == "ghs_tok"
        assert http.get.await_args.args[0] == "https://api.github.com/app/installations"
        assert http.post.await_args.args[0].endswith("/installations/5/access_tokens")

    @pytest.mark.parametrize("resp", [_resp(200, []), _resp(500, None)])
    async def test_no_installations(self, http, resp):
        http.get.return_value = resp
        resolver, _ = make_resolver()
        assert await resolver._get_github_app_installation_token(make_app(), "tool") is None
        http.post.assert_not_awaited()

    async def test_access_token_request_rejected(self, http):
        http.get.return_value = _resp(200, [{"id": 5}])
        http.post.return_value = _resp(403, text="forbidden")
        resolver, _ = make_resolver()
        assert await resolver._get_github_app_installation_token(make_app(), "tool") is None

    async def test_http_error_returns_none(self, http):
        http.get.side_effect = RuntimeError("network")
        resolver, _ = make_resolver()
        assert await resolver._get_github_app_installation_token(make_app(), "tool") is None


class TestGithubContext:
    DEFAULT = {"organization": None, "username": None, "default_branch": "main"}

    @pytest.mark.parametrize("results", [(None,), (make_tool(oauth_app_id=None),), (make_tool(), None)])
    async def test_defaults_when_not_configured(self, results):
        resolver, _ = make_resolver(*results)
        assert await resolver.get_github_context("tool") == self.DEFAULT

    async def test_db_error_returns_defaults(self):
        resolver, db = make_resolver()
        db.execute = AsyncMock(side_effect=RuntimeError("db"))
        assert await resolver.get_github_context("tool") == self.DEFAULT

    async def test_user_lookup_failure_keeps_config_values(self):
        resolver, _ = make_resolver(make_tool(), make_app(config={"organization": "acme"}))
        resolver.get_github_client = AsyncMock(side_effect=RuntimeError("api"))
        assert await resolver.get_github_context("tool") == {
            "organization": "acme",
            "username": None,
            "default_branch": "main",
        }


class TestGitlabToken:
    @pytest.fixture
    def oauth(self):
        with patch("src.services.oauth.gitlab_oauth.GitLabOAuth") as cls:
            cls.return_value.refresh_token = AsyncMock(return_value={"access_token": "new", "expires_in": 60})
            cls.return_value.calculate_token_expiry.return_value = "expiry"
            yield cls

    async def test_valid_user_token_with_naive_expiry(self, oauth):
        app = make_app(config={"base_url": "https://git.corp"})
        resolver, _ = make_resolver(make_tool(), app, user=make_user(token_expires_at=future(naive=True)))
        assert await resolver.get_gitlab_token("tool") == ("user-access", "https://git.corp")
        oauth.assert_not_called()

    async def test_user_refresh_rotates_refresh_token(self, oauth):
        oauth.return_value.refresh_token.return_value = {"access_token": "new", "refresh_token": "rot"}
        user = make_user(token_expires_at=past())
        resolver, db = make_resolver(make_tool(), make_app(), user=user)
        assert await resolver.get_gitlab_token("tool") == ("new", "https://gitlab.com")
        oauth.assert_called_once_with(
            client_id="cid",
            client_secret="secret",
            redirect_uri="https://app.example.com/cb",
            base_url="https://gitlab.com",
        )
        oauth.return_value.refresh_token.assert_awaited_once_with("user-refresh")
        assert (user.access_token, user.refresh_token, user.token_expires_at) == ("new", "rot", "expiry")
        oauth.return_value.calculate_token_expiry.assert_called_once_with(None)
        db.commit.assert_awaited_once()

    async def test_user_refresh_failure_falls_back_to_app_token(self, oauth):
        oauth.return_value.refresh_token.side_effect = RuntimeError("down")
        resolver, db = make_resolver(make_tool(), make_app(), user=make_user(token_expires_at=past()))
        assert await resolver.get_gitlab_token("tool") == ("app-access", "https://gitlab.com")
        db.commit.assert_not_awaited()

    async def test_expired_user_token_without_refresh_token_falls_back(self, oauth):
        user = make_user(token_expires_at=past(), refresh_token=None)
        resolver, _ = make_resolver(make_tool(), make_app(), user=user)
        assert await resolver.get_gitlab_token("tool") == ("app-access", "https://gitlab.com")
        oauth.assert_not_called()

    async def test_api_token(self):
        app = make_app(auth_method="api_token", api_token="enc:glpat", client_secret=None, config=None)
        resolver, _ = make_resolver(make_tool(), app)
        assert await resolver.get_gitlab_token("tool") == ("glpat", "https://gitlab.com")

    @pytest.mark.parametrize("app", [make_app(access_token=None), make_app(auth_method="api_token")])
    async def test_no_valid_token(self, app):
        resolver, _ = make_resolver(make_tool(), app)
        assert await resolver.get_gitlab_token("tool") == (None, None)

    async def test_app_token_with_naive_future_expiry(self):
        resolver, _ = make_resolver(make_tool(), make_app(token_expires_at=future(naive=True)))
        assert await resolver.get_gitlab_token("tool") == ("app-access", "https://gitlab.com")

    async def test_expired_app_token_missing_client_credentials(self, oauth):
        app = make_app(token_expires_at=past(), refresh_token="enc:r", client_secret=None)
        resolver, _ = make_resolver(make_tool(), app)
        assert await resolver.get_gitlab_token("tool") == (None, None)
        oauth.assert_not_called()

    @pytest.mark.parametrize("retry", [True, False])
    async def test_expired_app_token_not_refreshable(self, oauth, retry):
        app = make_app(token_expires_at=past(), refresh_token=None if retry else "enc:r")
        resolver, _ = make_resolver(make_tool(), app)
        assert await resolver.get_gitlab_token("tool", retry_refresh=retry) == (None, None)
        oauth.assert_not_called()

    async def test_generic_refresh_error_keeps_stored_token(self, oauth):
        oauth.return_value.refresh_token.side_effect = RuntimeError("timeout")
        app = make_app(token_expires_at=past(), refresh_token="enc:r")
        resolver, db = make_resolver(make_tool(), app)
        assert await resolver.get_gitlab_token("tool") == (None, None)
        assert app.access_token == "enc:app-access"
        db.commit.assert_not_awaited()


def _creds(**kw):
    return "enc:" + json.dumps(kw)


class TestGmailToken:
    @pytest.fixture
    def oauth(self):
        with patch("src.services.oauth.gmail_oauth.GmailOAuth") as cls:
            cls.return_value.refresh_access_token = AsyncMock(return_value={"access_token": "fresh"})
            yield cls

    async def test_user_json_credentials(self, oauth):
        resolver, _ = make_resolver(make_tool(), make_app(), user=make_user(access_token=_creds(access_token="u-tok")))
        assert await resolver.get_gmail_token("tool") == "u-tok"
        oauth.assert_not_called()

    async def test_user_plain_token(self):
        resolver, _ = make_resolver(make_tool(), make_app(), user=make_user(access_token="enc:plain-tok"))
        assert await resolver.get_gmail_token("tool") == "plain-tok"

    async def test_unparseable_user_token_falls_back_to_app(self):
        app = make_app(access_token=_creds(access_token="a-tok"))
        resolver, _ = make_resolver(make_tool(), app, user=make_user(access_token="not-ciphertext"))
        assert await resolver.get_gmail_token("tool") == "a-tok"

    async def test_app_token_refreshed_and_persisted(self, oauth):
        app = make_app(access_token=_creds(access_token="old", refresh_token="r1", client_secret="cs"))
        resolver, db = make_resolver(make_tool(), app)
        assert await resolver.get_gmail_token("tool") == "fresh"
        oauth.assert_called_once_with(client_id="cid", client_secret="cs", redirect_uri="https://app.example.com/cb")
        oauth.return_value.refresh_access_token.assert_awaited_once_with("r1")
        stored = json.loads(app.access_token.removeprefix("enc:"))
        assert stored == {"access_token": "fresh", "refresh_token": "r1", "client_secret": "cs"}
        db.commit.assert_awaited_once()

    async def test_refresh_uses_app_client_secret(self, oauth):
        app = make_app(access_token=_creds(access_token="old", refresh_token="r1", client_id="json-cid"))
        resolver, _ = make_resolver(make_tool(), app)
        assert await resolver.get_gmail_token("tool") == "fresh"
        assert oauth.call_args.kwargs["client_id"] == "json-cid"
        assert oauth.call_args.kwargs["client_secret"] == "secret"

    async def test_missing_client_credentials_returns_stored_token(self, oauth):
        app = make_app(access_token=_creds(access_token="old", refresh_token="r1"), client_secret=None)
        resolver, db = make_resolver(make_tool(), app)
        assert await resolver.get_gmail_token("tool") == "old"
        oauth.assert_not_called()
        db.commit.assert_not_awaited()

    async def test_refresh_failure_returns_stored_token(self, oauth):
        oauth.return_value.refresh_access_token.side_effect = RuntimeError("google down")
        app = make_app(access_token=_creds(access_token="old", refresh_token="r1"))
        resolver, _ = make_resolver(make_tool(), app)
        assert await resolver.get_gmail_token("tool") == "old"

    async def test_retry_refresh_disabled(self, oauth):
        app = make_app(access_token=_creds(access_token="old", refresh_token="r1"))
        resolver, _ = make_resolver(make_tool(), app)
        assert await resolver.get_gmail_token("tool", retry_refresh=False) == "old"
        oauth.assert_not_called()

    @pytest.mark.parametrize("access_token", [None, _creds(scope="x"), "garbage"])
    async def test_no_usable_token(self, access_token):
        resolver, _ = make_resolver(make_tool(), make_app(access_token=access_token))
        assert await resolver.get_gmail_token("tool") is None


@pytest.fixture
def real_google_modules(monkeypatch):
    """Drop MagicMock stand-ins that other test modules leave in sys.modules for the google packages.

    Several pre-existing test files replace ``google*`` / ``googleapiclient*`` in ``sys.modules`` at import
    time and never restore them, so without this the code under test would import a mock instead of the
    library, depending on collection order.
    """
    for name in list(sys.modules):
        if name.split(".")[0] in {"google", "googleapiclient"} and isinstance(sys.modules[name], MagicMock):
            monkeypatch.delitem(sys.modules, name)


@pytest.mark.usefixtures("real_google_modules")
class TestGmailService:
    async def test_user_credentials_preferred(self):
        user = make_user(access_token=_creds(access_token="u-tok", refresh_token="u-r", client_secret="u-cs"))
        resolver, _ = make_resolver(make_tool(), make_app(), user=user)
        with patch("googleapiclient.discovery.build") as build:
            assert await resolver.get_gmail_service("tool") is build.return_value
        creds = build.call_args.kwargs["credentials"]
        assert build.call_args.args == ("gmail", "v1")
        assert (creds.token, creds.refresh_token, creds.client_id, creds.client_secret) == (
            "u-tok",
            "u-r",
            "cid",
            "u-cs",
        )

    async def test_app_secret_used_when_credentials_lack_one(self):
        resolver, _ = make_resolver(make_tool(), make_app(access_token=_creds(access_token="a-tok")))
        with patch("googleapiclient.discovery.build") as build:
            assert await resolver.get_gmail_service("tool") is build.return_value
        creds = build.call_args.kwargs["credentials"]
        assert creds.client_secret == "secret"
        assert creds.token_uri == "https://oauth2.googleapis.com/token"

    @pytest.mark.parametrize("access_token", ["enc:not-json", "undecryptable", None])
    async def test_invalid_credentials_return_none(self, access_token):
        resolver, _ = make_resolver(make_tool(), make_app(access_token=access_token))
        with patch("googleapiclient.discovery.build") as build:
            assert await resolver.get_gmail_service("tool") is None
        build.assert_not_called()

    async def test_build_failure_returns_none(self):
        resolver, _ = make_resolver(make_tool(), make_app(access_token=_creds(access_token="a-tok")))
        with patch("googleapiclient.discovery.build", side_effect=RuntimeError("discovery")):
            assert await resolver.get_gmail_service("tool") is None


class TestApiKeyTools:
    @pytest.mark.parametrize("method", ["get_youtube_service", "get_serpapi_key"])
    async def test_no_tool(self, method):
        resolver, _ = make_resolver(None)
        assert await getattr(resolver, method)("tool") is None

    @pytest.mark.parametrize("method", ["get_youtube_service", "get_serpapi_key"])
    @pytest.mark.parametrize("config", [None, {}, {"OTHER": "enc:x"}])
    async def test_no_key_configured(self, method, config):
        resolver, _ = make_resolver(make_tool(config=config))
        with patch("googleapiclient.discovery.build") as build:
            assert await getattr(resolver, method)("tool") is None
        build.assert_not_called()

    async def test_youtube_undecryptable_key(self):
        resolver, _ = make_resolver(make_tool(config={"YOUTUBE_API_KEY": "garbage"}))
        with patch("googleapiclient.discovery.build") as build:
            assert await resolver.get_youtube_service("tool") is None
        build.assert_not_called()

    async def test_serpapi_undecryptable_key(self):
        resolver, _ = make_resolver(make_tool(config={"SERPAPI_KEY": "garbage"}))
        assert await resolver.get_serpapi_key("tool") is None

    async def test_serpapi_key_decrypted(self):
        resolver, _ = make_resolver(make_tool(config={"SERPAPI_KEY": "enc:serp"}))
        assert await resolver.get_serpapi_key("tool") == "serp"
