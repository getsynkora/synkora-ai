"""Coverage tests for the OAuth user-token / platform-app controller."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.oauth import tokens as mod
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id, get_optional_account

TENANT_ID = uuid.uuid4()


@pytest.fixture(autouse=True)
def _caller_is_tenant_admin():
    """Managing shared OAuth apps needs the ADMIN role; these tests exercise the handlers as an admin."""
    with patch("src.middleware.auth_middleware.AuthService.check_permission", new=AsyncMock(return_value=True)):
        yield


def _one(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


def _many(values):
    result = MagicMock()
    result.scalars.return_value.all.return_value = values
    return result


def _oauth_app(**overrides):
    defaults = {
        "id": 7,
        "tenant_id": TENANT_ID,
        "provider": "github",
        "app_name": "GitHub App",
        "auth_method": "oauth",
        "api_token": None,
        "client_id": None,
        "client_secret": None,
        "access_token": None,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


@pytest.fixture
def account():
    return SimpleNamespace(id=uuid.uuid4(), email="user@example.com", name="User")


@pytest.fixture
def db():
    session = AsyncMock()
    session.add = MagicMock()
    return session


@pytest.fixture
def app(db, account):
    application = FastAPI()
    application.include_router(mod.router)

    async def mock_db():
        yield db

    application.dependency_overrides[get_async_db] = mock_db
    application.dependency_overrides[get_current_tenant_id] = lambda: TENANT_ID
    application.dependency_overrides[get_current_account] = lambda: account
    application.dependency_overrides[get_optional_account] = lambda: account
    return application


@pytest.fixture
def client(app):
    return TestClient(app)


@pytest.fixture
def secure_app():
    with patch.object(mod, "_get_oauth_app_secure", new=AsyncMock()) as lookup:
        yield lookup


class TestListUserTokens:
    def test_skips_other_tenant_and_enriches_with_app(self, client, db):
        own = MagicMock()
        own.oauth_app = _oauth_app()
        own.to_dict.return_value = {"id": "own"}
        foreign = MagicMock()
        foreign.oauth_app = _oauth_app(tenant_id=uuid.uuid4())
        foreign.to_dict.return_value = {"id": "foreign"}
        orphan = MagicMock()
        orphan.oauth_app = None
        orphan.to_dict.return_value = {"id": "orphan"}
        db.execute.return_value = _many([own, foreign, orphan])

        response = client.get("/user-tokens")

        assert response.status_code == 200
        assert response.json() == [{"id": "own", "provider": "github", "app_name": "GitHub App"}, {"id": "orphan"}]

    def test_error(self, client, db):
        db.execute.side_effect = RuntimeError("db down")
        response = client.get("/user-tokens")
        assert response.status_code == 500
        assert response.json()["detail"] == "Internal server error"


class TestDeleteUserToken:
    def test_success(self, client, db, secure_app):
        token = MagicMock(oauth_app_id=7)
        db.execute.return_value = _one(token)
        secure_app.return_value = _oauth_app(provider="slack")

        response = client.delete(f"/user-tokens/{uuid.uuid4()}")

        assert response.status_code == 200
        assert response.json() == {"success": True, "message": "Successfully disconnected slack account"}
        db.delete.assert_awaited_once_with(token)
        secure_app.assert_awaited_once_with(db, 7, tenant_id=TENANT_ID)

    def test_unknown_app_reports_unknown_provider(self, client, db, secure_app):
        db.execute.return_value = _one(MagicMock(oauth_app_id=7))
        secure_app.return_value = None
        response = client.delete(f"/user-tokens/{uuid.uuid4()}")
        assert response.json()["message"] == "Successfully disconnected unknown account"

    def test_not_found(self, client, db):
        db.execute.return_value = _one(None)
        response = client.delete(f"/user-tokens/{uuid.uuid4()}")
        assert response.status_code == 404
        db.delete.assert_not_awaited()

    def test_error_rolls_back(self, client, db, secure_app):
        db.execute.return_value = _one(MagicMock(oauth_app_id=7))
        secure_app.return_value = _oauth_app()
        db.delete.side_effect = RuntimeError("boom")
        response = client.delete(f"/user-tokens/{uuid.uuid4()}")
        assert response.status_code == 500
        db.rollback.assert_awaited_once()


class TestSaveUserApiToken:
    def test_app_not_found(self, client, secure_app):
        secure_app.return_value = None
        response = client.post("/user-tokens/api-token", json={"oauth_app_id": 7, "api_token": "tok"})
        assert response.status_code == 404

    def test_rejects_non_api_token_app(self, client, db, secure_app):
        secure_app.return_value = _oauth_app(auth_method="oauth")
        response = client.post("/user-tokens/api-token", json={"oauth_app_id": 7, "api_token": "tok"})
        assert response.status_code == 400
        db.execute.assert_not_awaited()

    def test_updates_existing_token(self, client, db, secure_app):
        secure_app.return_value = _oauth_app(auth_method="api_token", provider="jira")
        existing = SimpleNamespace(access_token="old", refresh_token="r")
        db.execute.return_value = _one(existing)

        response = client.post("/user-tokens/api-token", json={"oauth_app_id": 7, "api_token": "tok"})

        assert response.status_code == 200
        assert response.json() == {"success": True, "message": "API token saved for jira"}
        assert existing.access_token == "tok"
        assert existing.refresh_token is None
        db.add.assert_not_called()
        db.commit.assert_awaited_once()

    def test_creates_new_token(self, client, db, secure_app, account):
        secure_app.return_value = _oauth_app(auth_method="api_token", provider="jira")
        db.execute.return_value = _one(None)

        response = client.post("/user-tokens/api-token", json={"oauth_app_id": 7, "api_token": "tok"})

        assert response.status_code == 200
        created = db.add.call_args.args[0]
        assert created.account_id == account.id
        assert created.oauth_app_id == 7
        # stored encrypted at rest, readable through the property
        assert created._access_token_enc != "tok"
        assert created.access_token == "tok"
        assert created.refresh_token is None
        assert created.provider_email == "user@example.com"
        assert created.provider_username == "User"
        db.commit.assert_awaited_once()

    def test_error_rolls_back(self, client, db, secure_app):
        secure_app.side_effect = RuntimeError("boom")
        response = client.post("/user-tokens/api-token", json={"oauth_app_id": 7, "api_token": "tok"})
        assert response.status_code == 500
        db.rollback.assert_awaited_once()


class TestConnectionStatus:
    def test_app_not_found(self, client, secure_app):
        secure_app.return_value = None
        response = client.get("/apps/7/connection-status")
        assert response.status_code == 404

    @pytest.mark.parametrize(("api_token", "connected"), [("secret", True), (None, False)])
    def test_api_token_app_uses_shared_credentials(self, client, db, secure_app, api_token, connected):
        secure_app.return_value = _oauth_app(auth_method="api_token", api_token=api_token)
        response = client.get("/apps/7/connection-status")
        body = response.json()
        assert response.status_code == 200
        assert body["auth_method"] == "api_token"
        assert body["connected"] is connected
        assert body["admin_connected"] is connected
        assert body["app_has_token"] is connected
        db.execute.assert_not_awaited()

    @pytest.mark.parametrize(("secret", "connected"), [("pem", True), (None, False)])
    def test_github_app_uses_shared_credentials(self, client, db, secure_app, secret, connected):
        secure_app.return_value = _oauth_app(auth_method="github_app", client_id="123", client_secret=secret)
        body = client.get("/apps/7/connection-status").json()
        assert body["connected"] is connected
        assert body["admin_connected"] is connected
        db.execute.assert_not_awaited()

    def test_oauth_app_with_user_token(self, client, db, secure_app):
        secure_app.return_value = _oauth_app(auth_method=None, access_token="enc")
        created = datetime(2026, 1, 2, tzinfo=UTC)
        token_id = uuid.uuid4()
        db.execute.return_value = _one(
            SimpleNamespace(
                id=token_id,
                provider_email="me@example.com",
                provider_username="me",
                provider_display_name="Me",
                created_at=created,
            )
        )

        body = client.get("/apps/7/connection-status").json()

        assert body["auth_method"] == "oauth"
        assert body["connected"] is True
        assert body["admin_connected"] is False
        assert body["app_has_token"] is True
        assert body["user_token"] == {
            "id": str(token_id),
            "provider_email": "me@example.com",
            "provider_username": "me",
            "provider_display_name": "Me",
            "created_at": created.isoformat(),
        }

    def test_oauth_app_without_user_token(self, client, db, secure_app):
        secure_app.return_value = _oauth_app()
        db.execute.return_value = _one(None)
        body = client.get("/apps/7/connection-status").json()
        assert body["connected"] is False
        assert body["user_token"] is None

    def test_anonymous_caller_is_not_connected(self, app, db, secure_app):
        app.dependency_overrides[get_optional_account] = lambda: None
        secure_app.return_value = _oauth_app()
        body = TestClient(app).get("/apps/7/connection-status").json()
        assert body["connected"] is False
        db.execute.assert_not_awaited()

    def test_error(self, client, secure_app):
        secure_app.side_effect = RuntimeError("boom")
        response = client.get("/apps/7/connection-status")
        assert response.status_code == 500


def _platform_app(provider, app_id=1):
    app = MagicMock()
    app.id = app_id
    app.provider = provider
    app.app_name = f"{provider} platform"
    app.to_dict.return_value = {"id": app_id, "provider": provider}
    return app


class TestListPlatformApps:
    def test_marks_disabled_providers(self, client, db):
        tenant = SimpleNamespace(disabled_platform_oauth_providers=["Slack"])
        db.execute.side_effect = [_one(tenant), _many([_platform_app("GitHub", 1), _platform_app("slack", 2)])]

        response = client.get("/platform-apps?provider=github")

        assert response.status_code == 200
        assert response.json() == [
            {"id": 1, "provider": "GitHub", "source": "platform", "enabled_for_tenant": True},
            {"id": 2, "provider": "slack", "source": "platform", "enabled_for_tenant": False},
        ]

    def test_error(self, client, db):
        db.execute.side_effect = RuntimeError("db down")
        assert client.get("/platform-apps").status_code == 500


class TestTogglePlatformApp:
    def test_platform_app_missing(self, client, db):
        db.execute.return_value = _one(None)
        response = client.put("/platform-apps/GitHub/toggle?enabled=false")
        assert response.status_code == 404
        assert response.json()["detail"] == "No platform OAuth app found for provider: github"

    def test_tenant_missing(self, client, db):
        db.execute.side_effect = [_one(_platform_app("github")), _one(None)]
        response = client.put("/platform-apps/github/toggle?enabled=false")
        assert response.status_code == 404
        assert response.json()["detail"] == "Tenant not found"
        db.commit.assert_not_awaited()

    def test_disable_adds_provider(self, client, db):
        tenant = SimpleNamespace(disabled_platform_oauth_providers=None)
        db.execute.side_effect = [_one(_platform_app("github")), _one(tenant)]

        response = client.put("/platform-apps/GitHub/toggle?enabled=false")

        assert response.status_code == 200
        assert response.json() == {
            "provider": "github",
            "enabled": False,
            "message": "Platform app for github disabled for this tenant",
        }
        assert tenant.disabled_platform_oauth_providers == ["github"]
        db.commit.assert_awaited_once()

    def test_enable_removes_provider(self, client, db):
        tenant = SimpleNamespace(disabled_platform_oauth_providers=["github", "slack"])
        db.execute.side_effect = [_one(_platform_app("github")), _one(tenant)]

        response = client.put("/platform-apps/github/toggle?enabled=true")

        assert response.json()["enabled"] is True
        assert tenant.disabled_platform_oauth_providers == ["slack"]

    def test_error(self, client, db):
        db.execute.side_effect = RuntimeError("db down")
        assert client.put("/platform-apps/github/toggle?enabled=true").status_code == 500


class TestPlatformAppsStatus:
    def test_status_map(self, client, db):
        tenant = SimpleNamespace(disabled_platform_oauth_providers=["SLACK"])
        db.execute.side_effect = [_one(tenant), _many([_platform_app("github", 1), _platform_app("slack", 2)])]

        response = client.get("/platform-apps/status")

        assert response.status_code == 200
        assert response.json() == {
            "github": {"id": 1, "app_name": "github platform", "enabled": True},
            "slack": {"id": 2, "app_name": "slack platform", "enabled": False},
        }

    def test_error(self, client, db):
        db.execute.side_effect = RuntimeError("db down")
        assert client.get("/platform-apps/status").status_code == 500
