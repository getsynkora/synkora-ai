"""Coverage tests for src/services/oauth/oauth_app_service.py."""

from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from src.services.oauth.oauth_app_service import OAuthAppService


def _one(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


def _many(values):
    result = MagicMock()
    result.scalars.return_value.all.return_value = values
    return result


def _tenant(disabled=None):
    return MagicMock(disabled_platform_oauth_providers=disabled)


def _app(provider="github", tenant_id=None, is_platform_app=False):
    app = MagicMock()
    app.provider = provider
    app.tenant_id = tenant_id
    app.is_platform_app = is_platform_app
    app.to_dict.return_value = {"provider": provider}
    return app


@pytest.fixture
def db():
    session = MagicMock()
    session.execute = AsyncMock()
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    session.delete = AsyncMock()
    return session


@pytest.fixture
def svc(db):
    return OAuthAppService(db)


class TestGetOAuthApp:
    async def test_by_id_owned_by_tenant(self, svc, db):
        tenant_id = uuid4()
        app = _app(tenant_id=tenant_id)
        db.execute.side_effect = [_one(app)]
        assert await svc.get_oauth_app(tenant_id, "GitHub", app_id=3) is app
        assert db.execute.await_count == 1

    async def test_by_id_platform_app_enabled(self, svc, db):
        app = _app(is_platform_app=True)
        db.execute.side_effect = [_one(app), _one(_tenant([]))]
        assert await svc.get_oauth_app(uuid4(), "github", app_id=3) is app

    async def test_by_id_platform_app_disabled(self, svc, db):
        app = _app(is_platform_app=True)
        db.execute.side_effect = [_one(app), _one(_tenant(["GitHub"]))]
        assert await svc.get_oauth_app(uuid4(), "github", app_id=3) is None

    async def test_by_id_other_tenants_app(self, svc, db):
        db.execute.side_effect = [_one(_app(tenant_id=uuid4()))]
        assert await svc.get_oauth_app(uuid4(), "github", app_id=3) is None

    async def test_by_id_not_found(self, svc, db):
        db.execute.side_effect = [_one(None)]
        assert await svc.get_oauth_app(uuid4(), "github", app_id=3) is None

    async def test_tenant_default_app(self, svc, db):
        app = _app()
        db.execute.side_effect = [_one(app)]
        assert await svc.get_oauth_app(uuid4(), "github", auth_method="oauth") is app
        assert db.execute.await_count == 1

    async def test_tenant_non_default_app(self, svc, db):
        app = _app()
        db.execute.side_effect = [_one(None), _one(app)]
        assert await svc.get_oauth_app(uuid4(), "github") is app

    async def test_falls_back_to_platform_app(self, svc, db):
        platform = _app(is_platform_app=True)
        db.execute.side_effect = [_one(None), _one(None), _one(None), _one(platform)]
        assert await svc.get_oauth_app(uuid4(), "github", auth_method="oauth") is platform

    async def test_platform_fallback_disabled_for_tenant(self, svc, db):
        db.execute.side_effect = [_one(None), _one(None), _one(_tenant(["github"]))]
        assert await svc.get_oauth_app(uuid4(), "github") is None
        assert db.execute.await_count == 3

    async def test_platform_fallback_not_requested(self, svc, db):
        db.execute.side_effect = [_one(None), _one(None)]
        assert await svc.get_oauth_app(uuid4(), "github", include_platform_apps=False) is None
        assert db.execute.await_count == 2


class TestListing:
    async def test_list_available_apps_filters_disabled_platform_apps(self, svc, db):
        db.execute.side_effect = [
            _many([_app("github")]),
            _one(_tenant(["Slack"])),
            _many([_app("slack", is_platform_app=True), _app("gitlab", is_platform_app=True)]),
        ]
        apps = await svc.list_available_apps(uuid4(), provider="GitHub")
        assert apps == [
            {"provider": "github", "source": "tenant"},
            {"provider": "gitlab", "source": "platform"},
        ]

    async def test_list_available_apps_without_provider_or_tenant(self, svc, db):
        db.execute.side_effect = [_many([]), _one(None), _many([_app("zoom", is_platform_app=True)])]
        assert await svc.list_available_apps(uuid4()) == [{"provider": "zoom", "source": "platform"}]

    async def test_list_platform_apps(self, svc, db):
        apps = [_app("zoom", is_platform_app=True)]
        db.execute.side_effect = [_many(apps), _many(apps)]
        assert await svc.list_platform_apps() == apps
        assert await svc.list_platform_apps(provider="Zoom") == apps

    async def test_get_platform_app_status(self, svc, db):
        db.execute.side_effect = [
            _many([_app("zoom", is_platform_app=True), _app("slack", is_platform_app=True)]),
            _one(_tenant(["slack"])),
        ]
        assert await svc.get_platform_app_status(uuid4()) == {"zoom": True, "slack": False}


class TestTogglePlatformApp:
    async def test_tenant_not_found(self, svc, db):
        db.execute.side_effect = [_one(None)]
        assert await svc.toggle_platform_app(uuid4(), "github", enabled=False) is False
        db.commit.assert_not_awaited()

    async def test_disable_adds_provider(self, svc, db):
        tenant = _tenant(None)
        db.execute.side_effect = [_one(tenant)]
        assert await svc.toggle_platform_app(uuid4(), "GitHub", enabled=False) is True
        assert tenant.disabled_platform_oauth_providers == ["github"]
        db.commit.assert_awaited_once()

    async def test_disable_is_idempotent(self, svc, db):
        tenant = _tenant(["github"])
        db.execute.side_effect = [_one(tenant)]
        assert await svc.toggle_platform_app(uuid4(), "github", enabled=False) is True
        assert tenant.disabled_platform_oauth_providers == ["github"]

    async def test_enable_removes_provider(self, svc, db):
        tenant = _tenant(["github", "slack"])
        db.execute.side_effect = [_one(tenant)]
        assert await svc.toggle_platform_app(uuid4(), "github", enabled=True) is True
        assert tenant.disabled_platform_oauth_providers == ["slack"]

    async def test_enable_when_not_disabled(self, svc, db):
        tenant = _tenant(["slack"])
        db.execute.side_effect = [_one(tenant)]
        assert await svc.toggle_platform_app(uuid4(), "github", enabled=True) is True
        assert tenant.disabled_platform_oauth_providers == ["slack"]


class TestPlatformAppCrud:
    async def test_delete_platform_app(self, svc, db):
        app = _app(is_platform_app=True)
        db.execute.side_effect = [_one(app), _one(None)]
        assert await svc.delete_platform_app(1) is True
        db.delete.assert_awaited_once_with(app)
        db.commit.assert_awaited_once()
        assert await svc.delete_platform_app(2) is False
        db.delete.assert_awaited_once()
