"""Tool-local credential lookups: personal tokens only for their owner, OAuth apps only for the tenant."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest

TENANT = uuid4()
AGENT = uuid4()
USER = uuid4()


class _Result:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value

    def scalars(self):
        return SimpleNamespace(first=lambda: self._value)


class _FakeDB:
    """Answers by the table a statement selects from and records every statement."""

    def __init__(self, app, personal_token=None):
        self.app = app
        self.personal_token = personal_token
        self.statements: list[str] = []

    async def execute(self, stmt):
        sql = str(stmt)
        self.statements.append(sql)
        source = sql.split("FROM", 1)[1].split()[0]
        if source == "agent_tools":
            return _Result(SimpleNamespace(oauth_app_id=1, config={}))
        if source == "oauth_apps":
            return _Result(self.app)
        if source == "user_oauth_tokens":
            return _Result(self.personal_token)
        raise AssertionError(f"unexpected query: {sql}")

    async def commit(self):
        pass

    def of(self, table):
        return [s for s in self.statements if s.split("FROM", 1)[1].split()[0] == table]


def _app(**overrides):
    values = {
        "id": 1,
        "app_name": "app",
        "tenant_id": TENANT,
        "access_token": None,
        "api_token": None,
        "refresh_token": None,
        "token_expires_at": None,
        "client_id": "cid",
        "client_secret": None,
        "redirect_uri": "https://example.test/cb",
        "config": {},
        "is_active": True,
        "is_default": False,
        "provider": "x",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _ctx(db, user_id=None):
    return SimpleNamespace(tenant_id=TENANT, agent_id=AGENT, user_id=user_id, db_session=db, shared_state={})


def _token(value="personal-token"):
    return SimpleNamespace(access_token=value, refresh_token=None, token_expires_at=None, account_id=USER)


async def _drive(ctx):
    from src.services.agents.internal_tools.google_drive_tools import _get_google_drive_access_token

    return await _get_google_drive_access_token(ctx, "internal_google_drive_list_files")


async def _linkedin(ctx):
    from src.services.agents.internal_tools.linkedin_tools import _get_linkedin_credentials

    return (await _get_linkedin_credentials(ctx))["access_token"]


async def _twitter(ctx):
    from src.services.agents.internal_tools.twitter_tools import _get_twitter_credentials

    return (await _get_twitter_credentials(ctx))["bearer_token"]


async def _youtube(ctx):
    from src.services.agents.internal_tools.youtube_tools import _get_youtube_api_key

    return await _get_youtube_api_key(ctx)


async def _news(ctx):
    from src.services.agents.internal_tools.news_tools import _get_newsapi_key

    return await _get_newsapi_key(ctx)


OAUTH_RESOLVERS = [
    pytest.param(_drive, "access_token", id="google_drive"),
    pytest.param(_linkedin, "access_token", id="linkedin"),
    pytest.param(_twitter, "access_token", id="twitter"),
    pytest.param(_youtube, "api_token", id="youtube"),
    pytest.param(_news, "api_token", id="news"),
]


@pytest.fixture(autouse=True)
def _plain_decrypt():
    with patch("src.services.agents.security.decrypt_value", lambda v: v):
        yield


@pytest.mark.asyncio
@pytest.mark.parametrize("resolve,app_field", OAUTH_RESOLVERS)
async def test_anonymous_caller_never_gets_a_personal_token(resolve, app_field):
    db = _FakeDB(_app(**{app_field: "tenant-token"}), personal_token=_token())

    assert await resolve(_ctx(db, user_id=None)) == "tenant-token"
    assert db.of("user_oauth_tokens") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("resolve,app_field", OAUTH_RESOLVERS)
async def test_anonymous_caller_without_app_token_is_not_connected(resolve, app_field):
    db = _FakeDB(_app(), personal_token=_token())

    with pytest.raises(ValueError):
        await resolve(_ctx(db, user_id=None))
    assert db.of("user_oauth_tokens") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("resolve,app_field", OAUTH_RESOLVERS)
async def test_signed_in_user_gets_only_their_own_token(resolve, app_field):
    db = _FakeDB(_app(**{app_field: "tenant-token"}), personal_token=_token())

    assert await resolve(_ctx(db, user_id=USER)) == "personal-token"
    (token_sql,) = db.of("user_oauth_tokens")
    assert "user_oauth_tokens.account_id =" in token_sql
    assert "tenant_account_joins.tenant_id =" in token_sql
    assert "LIMIT" not in token_sql.upper()


@pytest.mark.asyncio
@pytest.mark.parametrize("resolve,app_field", OAUTH_RESOLVERS)
async def test_oauth_app_lookup_is_tenant_scoped(resolve, app_field):
    db = _FakeDB(_app(**{app_field: "tenant-token"}))

    await resolve(_ctx(db, user_id=USER))
    (app_sql,) = db.of("oauth_apps")
    assert "oauth_apps.tenant_id =" in app_sql


@pytest.mark.asyncio
@pytest.mark.parametrize("user_id", [None, USER])
async def test_gmail_service_lookup_is_tenant_and_owner_scoped(user_id):
    from src.services.agents.internal_tools.gmail_tools import _get_gmail_service

    db = _FakeDB(_app(), personal_token=None)
    with pytest.raises(ValueError):
        await _get_gmail_service(_ctx(db, user_id=user_id))

    assert "oauth_apps.tenant_id =" in db.of("oauth_apps")[0]
    token_queries = db.of("user_oauth_tokens")
    if user_id is None:
        assert token_queries == []
    else:
        assert "tenant_account_joins.tenant_id =" in token_queries[0]


async def _cloud(ctx):
    from src.services.agents.internal_tools.cloud_shared import get_cloud_provider_config

    return await get_cloud_provider_config(ctx, "internal_aws_list_alerts", "aws")


async def _events(ctx):
    from src.services.agents.internal_tools.events_tools import _get_provider_config

    return await _get_provider_config(ctx, "internal_get_predicthq_events", "predicthq")


async def _higgsfield(ctx):
    from src.services.agents.internal_tools.higgsfield_tools import _get_higgsfield_config

    return await _get_higgsfield_config(ctx, "internal_higgsfield_generate_image")


async def _mailisk(ctx):
    from src.services.agents.internal_tools.mailisk_tools import _resolve_mailisk_oauth_app

    return await _resolve_mailisk_oauth_app(ctx, "internal_mailisk_list_namespaces")


async def _mapbox(ctx):
    from src.services.agents.internal_tools.mapbox_tools import _get_mapbox_config

    return await _get_mapbox_config(ctx, "internal_get_directions")


async def _openweather(ctx):
    from src.services.agents.internal_tools.openweather_tools import _get_openweather_config

    return await _get_openweather_config(ctx, "internal_get_current_weather")


@pytest.mark.asyncio
@pytest.mark.parametrize("resolve", [_cloud, _events, _higgsfield, _mailisk, _mapbox, _openweather])
async def test_api_key_tools_scope_the_oauth_app_to_the_tenant(resolve):
    db = _FakeDB(_app(api_token="key:secret"))

    @asynccontextmanager
    async def _session():
        yield db

    with (
        patch("src.core.database.get_async_session_factory", lambda: _session),
        patch("src.services.agents.internal_tools.cloud_shared.get_async_session_factory", lambda: _session),
        patch("src.services.agents.internal_tools.cloud_shared.decrypt_value", lambda v: v),
    ):
        assert await resolve(_ctx(None))

    (app_sql,) = db.of("oauth_apps")
    assert "oauth_apps.tenant_id =" in app_sql


def test_resolver_app_query_excludes_other_tenants_secrets():
    from src.services.agents.credential_resolver import CredentialResolver

    sql = str(CredentialResolver(_ctx(None)).oauth_apps_query())
    # The tenant's own apps, or platform apps (shared on purpose) — never another tenant's.
    assert "oauth_apps.tenant_id =" in sql
    assert "oauth_apps.is_platform_app IS true" in sql

    no_tenant = SimpleNamespace(tenant_id=None, agent_id=AGENT, user_id=None, db_session=None)
    assert "false" in str(CredentialResolver(no_tenant).oauth_apps_query()).lower()
