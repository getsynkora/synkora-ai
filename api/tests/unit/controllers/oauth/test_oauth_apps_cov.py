"""Coverage tests for the OAuth apps CRUD controller."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from src.controllers.oauth import apps as mod
from src.controllers.oauth.base import OAuthAppCreate, OAuthAppUpdate

TENANT_ID = uuid.uuid4()


def _one(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


def _many(values):
    result = MagicMock()
    result.scalars.return_value.all.return_value = values
    return result


def _app(app_id=1, provider="github", config=None, **overrides):
    app = MagicMock()
    app.id = app_id
    app.provider = provider
    app.app_name = f"{provider} app"
    app.auth_method = "oauth"
    app.client_id = "cid"
    app.config = config
    app.is_platform_app = False
    app.to_dict.side_effect = lambda include_tokens=False: {"id": app_id, "provider": provider}
    for key, value in overrides.items():
        setattr(app, key, value)
    return app


@pytest.fixture
def db():
    session = AsyncMock()
    session.add = MagicMock()
    return session


@pytest.fixture
def account():
    return SimpleNamespace(id=uuid.uuid4())


@pytest.fixture
def crypto():
    with (
        patch.object(mod, "encrypt_value", side_effect=lambda v: f"enc:{v}") as encrypt,
        patch.object(mod, "normalize_pem_private_key", side_effect=lambda v: f"pem:{v}") as normalize,
    ):
        yield SimpleNamespace(encrypt=encrypt, normalize=normalize)


class TestValidateMailiskConfig:
    def test_non_mailisk_is_ignored(self):
        assert mod._validate_mailisk_config("github", "api_token", None) is None

    def test_mailisk_requires_namespace(self):
        with pytest.raises(HTTPException) as exc:
            mod._validate_mailisk_config("Mailisk", "api_token", {"namespace": "  "})
        assert exc.value.status_code == 400

    def test_mailisk_with_namespace_passes(self):
        assert mod._validate_mailisk_config("mailisk", "api_token", {"namespace": "ns"}) is None


class TestCloudProviderConfigSkips:
    """Incomplete credentials skip the live check instead of calling the cloud provider."""

    @pytest.mark.parametrize(
        ("provider", "validator", "client_id", "api_token"),
        [
            ("aws", "validate_aws_credentials", None, "secret"),
            ("gcp", "validate_gcp_credentials", None, None),
            ("azure", "validate_azure_credentials", "cid", None),
            ("digitalocean", "validate_digitalocean_credentials", None, ""),
        ],
    )
    async def test_missing_credentials_skip_validation(self, provider, validator, client_id, api_token):
        with patch.object(mod, validator, new=AsyncMock()) as check:
            result = await mod._validate_cloud_provider_config(provider, "api_token", client_id, api_token, None)
        assert result is None
        check.assert_not_awaited()


class TestListOAuthApps:
    async def test_tenant_apps_with_user_status(self, db, account):
        own = _app(1)
        unconnected = _app(2, provider="slack")
        clone_in_tenant_list = _app(3, config={"platform_app_id": "9"})
        token = SimpleNamespace(provider_email="me@example.com", provider_username="me")
        db.execute.side_effect = [_many([own, unconnected, clone_in_tenant_list]), _one(token), _one(None)]

        result = await mod.list_oauth_apps(
            provider="github",
            include_user_status=True,
            include_platform_apps=False,
            tenant_id=TENANT_ID,
            current_account=account,
            db=db,
        )

        assert result == [
            {
                "id": 1,
                "provider": "github",
                "source": "tenant",
                "user_connected": True,
                "user_provider_email": "me@example.com",
                "user_provider_username": "me",
            },
            {"id": 2, "provider": "slack", "source": "tenant", "user_connected": False},
        ]
        own.to_dict.assert_called_once_with(include_tokens=True)

    async def test_platform_clones_respect_disabled_providers(self, db, account):
        tenant = SimpleNamespace(disabled_platform_oauth_providers=["Slack"])
        enabled_clone = _app(5, provider="GitHub", config={"platform_app_id": "9"})
        connected_clone = _app(7, provider="jira", config={"platform_app_id": "8"})
        disabled_clone = _app(6, provider="slack", config={"platform_app_id": "10"})
        token = SimpleNamespace(provider_email="me@example.com", provider_username="me")
        db.execute.side_effect = [
            _many([]),
            _one(tenant),
            _many([enabled_clone, disabled_clone, connected_clone]),
            _one(None),
            _one(token),
        ]

        result = await mod.list_oauth_apps(
            provider="github",
            include_user_status=True,
            include_platform_apps=True,
            tenant_id=TENANT_ID,
            current_account=account,
            db=db,
        )

        assert result == [
            {"id": 5, "provider": "GitHub", "source": "platform", "user_connected": False},
            {
                "id": 7,
                "provider": "jira",
                "source": "platform",
                "user_connected": True,
                "user_provider_email": "me@example.com",
                "user_provider_username": "me",
            },
        ]
        disabled_clone.to_dict.assert_not_called()

    async def test_without_account_skips_user_status(self, db):
        db.execute.side_effect = [_many([_app(1)]), _one(None), _many([])]
        result = await mod.list_oauth_apps(
            provider=None,
            include_user_status=True,
            include_platform_apps=True,
            tenant_id=TENANT_ID,
            current_account=None,
            db=db,
        )
        assert result == [{"id": 1, "provider": "github", "source": "tenant"}]
        assert db.execute.await_count == 3

    async def test_error_is_masked(self, db):
        db.execute.side_effect = RuntimeError("db down")
        with pytest.raises(HTTPException) as exc:
            await mod.list_oauth_apps(
                provider=None,
                include_user_status=False,
                include_platform_apps=True,
                tenant_id=TENANT_ID,
                current_account=None,
                db=db,
            )
        assert exc.value.status_code == 500
        assert exc.value.detail == "Internal server error"


class TestGetOAuthApp:
    @pytest.mark.parametrize(("is_platform", "source"), [(True, "platform"), (False, "tenant")])
    async def test_success_reports_source(self, db, is_platform, source):
        app = _app(4, is_platform_app=is_platform)
        with patch.object(mod, "_get_oauth_app_secure", new=AsyncMock(return_value=app)) as lookup:
            result = await mod.get_oauth_app(app_id=4, tenant_id=TENANT_ID, db=db)
        assert result == {"id": 4, "provider": "github", "source": source}
        lookup.assert_awaited_once_with(db, 4, tenant_id=TENANT_ID, allow_platform_apps=True)

    async def test_not_found(self, db):
        with (
            patch.object(mod, "_get_oauth_app_secure", new=AsyncMock(return_value=None)),
            pytest.raises(HTTPException) as exc,
        ):
            await mod.get_oauth_app(app_id=4, tenant_id=TENANT_ID, db=db)
        assert exc.value.status_code == 404

    async def test_error_is_masked(self, db):
        with (
            patch.object(mod, "_get_oauth_app_secure", new=AsyncMock(side_effect=RuntimeError("boom"))),
            pytest.raises(HTTPException) as exc,
        ):
            await mod.get_oauth_app(app_id=4, tenant_id=TENANT_ID, db=db)
        assert exc.value.status_code == 500


class TestCreateOAuthApp:
    @pytest.mark.parametrize(
        ("payload", "detail"),
        [
            ({"auth_method": "magic"}, "auth_method must be"),
            ({"auth_method": "oauth", "client_id": "cid"}, "required for OAuth method"),
            ({"auth_method": "api_token"}, "api_token is required"),
            ({"auth_method": "basic_auth"}, "password (api_token field) is required"),
            ({"auth_method": "github_app", "client_id": "123"}, "required for GitHub App method"),
        ],
    )
    async def test_required_fields_per_auth_method(self, db, payload, detail):
        data = OAuthAppCreate(provider="github", app_name="App", **payload)
        with pytest.raises(HTTPException) as exc:
            await mod.create_oauth_app(data=data, tenant_id=TENANT_ID, db=db)
        assert exc.value.status_code == 400
        assert detail in exc.value.detail
        db.add.assert_not_called()

    async def test_duplicate_name_rejected(self, db):
        db.execute.return_value = _one(_app())
        data = OAuthAppCreate(provider="jira", app_name="App", auth_method="api_token", api_token="tok")
        with pytest.raises(HTTPException) as exc:
            await mod.create_oauth_app(data=data, tenant_id=TENANT_ID, db=db)
        assert exc.value.status_code == 400
        assert "already exists" in exc.value.detail

    async def test_github_app_normalises_and_encrypts_private_key(self, db, crypto):
        db.execute.return_value = _one(None)
        data = OAuthAppCreate(
            provider="github",
            app_name="GH App",
            auth_method="github_app",
            client_id="123",
            client_secret="KEY",
            is_default=True,
        )

        result = await mod.create_oauth_app(data=data, tenant_id=TENANT_ID, db=db)

        created = db.add.call_args.args[0]
        assert created.client_secret == "enc:pem:KEY"
        assert created.api_token is None
        assert created.tenant_id == TENANT_ID
        assert created.is_default is True
        assert created.tags == []
        assert result["provider"] == "github"
        assert result["auth_method"] == "github_app"
        # duplicate check + unset-other-defaults update
        assert db.execute.await_count == 2
        db.commit.assert_awaited_once()

    async def test_basic_auth_encrypts_password(self, db, crypto):
        db.execute.return_value = _one(None)
        data = OAuthAppCreate(provider="jira", app_name="Jira", auth_method="basic_auth", api_token="pw")

        await mod.create_oauth_app(data=data, tenant_id=TENANT_ID, db=db)

        created = db.add.call_args.args[0]
        assert created.api_token == "enc:pw"
        assert created.client_secret is None
        crypto.normalize.assert_not_called()
        assert db.execute.await_count == 1

    async def test_error_rolls_back(self, db, crypto):
        db.execute.return_value = _one(None)
        db.commit.side_effect = RuntimeError("boom")
        data = OAuthAppCreate(provider="jira", app_name="Jira", auth_method="api_token", api_token="tok")
        with pytest.raises(HTTPException) as exc:
            await mod.create_oauth_app(data=data, tenant_id=TENANT_ID, db=db)
        assert exc.value.status_code == 500
        db.rollback.assert_awaited_once()


class TestUpdateOAuthApp:
    async def test_not_found(self, db):
        db.execute.return_value = _one(None)
        with pytest.raises(HTTPException) as exc:
            await mod.update_oauth_app(app_id=1, data=OAuthAppUpdate(app_name="x"), tenant_id=TENANT_ID, db=db)
        assert exc.value.status_code == 404

    async def test_invalid_auth_method(self, db):
        db.execute.return_value = _one(_app())
        with pytest.raises(HTTPException) as exc:
            await mod.update_oauth_app(app_id=1, data=OAuthAppUpdate(auth_method="magic"), tenant_id=TENANT_ID, db=db)
        assert exc.value.status_code == 400
        db.commit.assert_not_awaited()

    async def test_updates_all_fields_and_sets_default(self, db, crypto):
        app = _app()
        db.execute.return_value = _one(app)
        data = OAuthAppUpdate(
            app_name="Renamed",
            auth_method="github_app",
            client_id="new-cid",
            client_secret="KEY",
            redirect_uri="https://app.example.com/cb",
            scopes=["repo"],
            api_token="tok",
            config={"k": "v"},
            is_active=False,
            is_default=True,
            description="desc",
            tags=["a"],
            is_internal_tool=True,
        )

        result = await mod.update_oauth_app(app_id=1, data=data, tenant_id=TENANT_ID, db=db)

        assert result == {"id": 1, "provider": "github"}
        assert app.app_name == "Renamed"
        assert app.auth_method == "github_app"
        assert app.client_id == "new-cid"
        assert app.client_secret == "enc:pem:KEY"
        assert app.redirect_uri == "https://app.example.com/cb"
        assert app.scopes == ["repo"]
        assert app.api_token == "enc:tok"
        assert app.config == {"k": "v"}
        assert app.is_active is False
        assert app.is_default is True
        assert app.description == "desc"
        assert app.tags == ["a"]
        assert app.is_internal_tool is True
        # lookup + unset-other-defaults update
        assert db.execute.await_count == 2
        db.commit.assert_awaited_once()

    async def test_oauth_secret_is_not_pem_normalised_and_default_can_be_cleared(self, db, crypto):
        app = _app(is_default=True)
        db.execute.return_value = _one(app)

        await mod.update_oauth_app(
            app_id=1, data=OAuthAppUpdate(client_secret="s3cret", is_default=False), tenant_id=TENANT_ID, db=db
        )

        assert app.client_secret == "enc:s3cret"
        crypto.normalize.assert_not_called()
        assert app.is_default is False
        assert db.execute.await_count == 1

    async def test_error_rolls_back(self, db):
        db.execute.return_value = _one(_app())
        db.commit.side_effect = RuntimeError("boom")
        with pytest.raises(HTTPException) as exc:
            await mod.update_oauth_app(app_id=1, data=OAuthAppUpdate(app_name="x"), tenant_id=TENANT_ID, db=db)
        assert exc.value.status_code == 500
        db.rollback.assert_awaited_once()


class TestDeleteOAuthApp:
    async def test_deletes_user_tokens_then_app(self, db):
        app = _app(app_name="My App")
        tokens = [MagicMock(), MagicMock()]
        db.execute.side_effect = [_one(app), _many(tokens)]

        result = await mod.delete_oauth_app(app_id=1, tenant_id=TENANT_ID, db=db)

        assert result == {"success": True, "message": "OAuth app 'My App' deleted successfully"}
        assert [c.args[0] for c in db.delete.await_args_list] == [*tokens, app]
        db.commit.assert_awaited_once()

    async def test_not_found(self, db):
        db.execute.return_value = _one(None)
        with pytest.raises(HTTPException) as exc:
            await mod.delete_oauth_app(app_id=1, tenant_id=TENANT_ID, db=db)
        assert exc.value.status_code == 404
        db.delete.assert_not_awaited()

    async def test_error_rolls_back(self, db):
        db.execute.side_effect = [_one(_app()), _many([])]
        db.delete.side_effect = RuntimeError("fk violation")
        with pytest.raises(HTTPException) as exc:
            await mod.delete_oauth_app(app_id=1, tenant_id=TENANT_ID, db=db)
        assert exc.value.status_code == 500
        assert "Failed to delete OAuth app" in exc.value.detail
        db.rollback.assert_awaited_once()
