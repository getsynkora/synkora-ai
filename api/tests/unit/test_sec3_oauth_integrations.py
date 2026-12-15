"""OAuth apps, integration configs, Recall and the email service: who may change shared credentials,
where the server may send them, and which secrets may leave it."""

import logging
import smtplib
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql

from src.controllers import integration_configs, platform_oauth_apps
from src.controllers.oauth import apps, base, gitlab, tokens
from src.controllers.oauth.base import InitiateOAuthRequest, OAuthAppCreate, OAuthAppUpdate
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.models import AccountRole
from src.models.oauth_app import CONFIG_SECRET_MASK, OAuthApp
from src.services.integrations.email_service import EmailService
from src.services.oauth import endpoint_guard
from src.services.oauth.zendesk_oauth import ZendeskOAuth
from src.services.permissions.seed_roles_permissions import ROLE_CONFIGS, create_roles
from src.services.recall import recall_service
from src.services.recall.recall_service import RecallService

pytestmark = pytest.mark.unit

TENANT = uuid.uuid4()
URLV = "src.services.security.url_validator"
PLATFORM_CIPHERTEXT = "gAAAA-platform-secret-ciphertext"


def _result(value=None, many=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    result.scalars.return_value.all.return_value = many if many is not None else []
    return result


def _db(*results):
    """Session whose execute() yields the given results in order, then empty results."""
    db = AsyncMock()
    db.add = MagicMock()
    queue = list(results)
    db.execute = AsyncMock(side_effect=lambda *_a, **_k: queue.pop(0) if queue else _result())
    return db


def _app(**kw) -> OAuthApp:
    defaults = {
        "id": 5,
        "tenant_id": TENANT,
        "provider": "gitlab",
        "app_name": "GitLab",
        "auth_method": "oauth",
        "client_id": "client-id",
        "client_secret": "own-ciphertext",
        "redirect_uri": "https://api.example.com/cb",
        "is_platform_app": False,
        "is_active": True,
        "config": {},
    }
    return OAuthApp(**{**defaults, **kw})


def _clone(**kw) -> OAuthApp:
    """Tenant-owned copy of platform app 1: carries the platform's client secret."""
    defaults = {
        "client_id": "platform-client-id",
        "client_secret": PLATFORM_CIPHERTEXT,
        "config": {"platform_app_id": "1", "base_url": "https://gitlab.com"},
    }
    return _app(**{**defaults, **kw})


def _platform_app(**kw) -> OAuthApp:
    defaults = {
        "id": 1,
        "tenant_id": None,
        "is_platform_app": True,
        "client_id": "platform-client-id",
        "client_secret": PLATFORM_CIPHERTEXT,
        "config": {"base_url": "https://gitlab.com"},
    }
    return _app(**{**defaults, **kw})


@pytest.fixture
def public_dns():
    """Hostnames resolve to a public address; private targets are not allowed (production behaviour)."""
    with (
        patch(f"{URLV}.resolve_hostname", return_value=["93.184.216.34"]),
        patch(f"{URLV}.private_network_targets_allowed", return_value=False),
    ):
        yield


@pytest.fixture
def fake_encrypt():
    with patch.object(apps, "encrypt_value", side_effect=lambda v: f"enc({v})"):
        yield


# ---------------------------------------------------------------------------
# The platform's OAuth client secret is only ever sent to the platform's own provider host
# ---------------------------------------------------------------------------


class TestPlatformCredentialsStayOnPlatformHost:
    async def test_tenant_cannot_repoint_a_clone_to_its_own_host(self, public_dns):
        clone = _clone()
        data = OAuthAppUpdate(config={"platform_app_id": "1", "base_url": "https://attacker.example"})

        with pytest.raises(HTTPException) as err:
            await apps.update_oauth_app(app_id=5, data=data, tenant_id=TENANT, db=_db(_result(clone)))

        assert err.value.status_code == 403
        assert clone.config == {"platform_app_id": "1", "base_url": "https://gitlab.com"}

    @pytest.mark.parametrize(
        "change",
        [
            {"client_secret": "tenant-secret"},
            {"client_id": "other-client"},
            {"redirect_uri": "https://attacker.example/cb"},
            {"auth_method": "api_token"},
            {"api_token": "x"},
            {"config": {"platform_app_id": "1"}},  # drops the host setting
            {"config": {"platform_app_id": "1", "base_url": "https://gitlab.com", "subdomain": "evil"}},
        ],
        ids=lambda c: next(iter(c)),
    )
    async def test_clone_credentials_are_platform_managed(self, change, public_dns):
        clone = _clone()
        with pytest.raises(HTTPException) as err:
            await apps.update_oauth_app(
                app_id=5, data=OAuthAppUpdate(**change), tenant_id=TENANT, db=_db(_result(clone))
            )
        assert err.value.status_code == 403
        assert (clone.client_id, clone.client_secret) == ("platform-client-id", PLATFORM_CIPHERTEXT)

    async def test_edit_form_round_trip_on_a_clone_still_works(self, public_dns):
        clone = _clone()
        db = _db(_result(clone))
        # What the edit page sends: everything it was shown, client_id blank because it is never returned.
        data = OAuthAppUpdate(
            app_name="Company GitLab",
            client_id="",
            redirect_uri=clone.redirect_uri,
            scopes=["api"],
            description="renamed",
            config={"base_url": "https://gitlab.com", "default_branch": "develop"},
        )

        result = await apps.update_oauth_app(app_id=5, data=data, tenant_id=TENANT, db=db)

        assert result["app_name"] == "Company GitLab"
        # Settings that do not choose the host stay editable; the clone marker cannot be dropped.
        assert clone.config == {"base_url": "https://gitlab.com", "default_branch": "develop", "platform_app_id": "1"}
        assert clone.client_id == "platform-client-id"
        assert clone.client_secret == PLATFORM_CIPHERTEXT
        db.commit.assert_awaited_once()

    async def test_a_clone_is_recognised_by_the_secret_even_without_its_marker(self, public_dns):
        unmarked = _clone(config={"base_url": "https://gitlab.com"})
        db = _db(_result(unmarked), _result(1))  # 2nd query: a platform app holds the same ciphertext

        with pytest.raises(HTTPException) as err:
            await apps.update_oauth_app(
                app_id=5,
                data=OAuthAppUpdate(config={"base_url": "https://attacker.example"}),
                tenant_id=TENANT,
                db=db,
            )
        assert err.value.status_code == 403

    async def test_client_cannot_mark_its_own_app_as_a_clone_on_create(self, public_dns, fake_encrypt):
        db = _db()
        data = OAuthAppCreate(
            provider="gitlab",
            app_name="mine",
            client_id="c",
            client_secret="s",
            redirect_uri="https://api.example.com/cb",
            config={"platform_app_id": "1", "base_url": "https://git.acme.io"},
        )

        await apps.create_oauth_app(data=data, tenant_id=TENANT, db=db)

        created = db.add.call_args.args[0]
        assert created.config == {"base_url": "https://git.acme.io"}

    async def test_client_cannot_mark_its_own_app_as_a_clone_on_update(self, public_dns, fake_encrypt):
        own = _app()
        db = _db(_result(own), _result(None))  # 2nd query: no platform app shares this secret

        await apps.update_oauth_app(
            app_id=5,
            data=OAuthAppUpdate(config={"platform_app_id": "1", "base_url": "https://git.acme.io"}),
            tenant_id=TENANT,
            db=db,
        )

        assert own.config == {"base_url": "https://git.acme.io"}

    async def test_clone_host_settings_come_from_the_platform_app(self):
        # A row tampered with before the lock existed still cannot choose the host.
        tampered = _clone(config={"platform_app_id": "1", "base_url": "https://attacker.example", "x": 1})

        config = await endpoint_guard.provider_config(_db(_result(_platform_app())), tampered)
        assert config == {"platform_app_id": "1", "base_url": "https://gitlab.com", "x": 1}

        # Source gone, or a marker pointing at another provider's app: provider default, not the tenant's value.
        assert "base_url" not in await endpoint_guard.provider_config(_db(_result(None)), tampered)
        other = _platform_app(provider="zendesk", config={"subdomain": "acme"})
        assert "base_url" not in await endpoint_guard.provider_config(_db(_result(other)), tampered)

        # A tenant's own app keeps its own self-hosted instance.
        own = _app(config={"base_url": "https://git.acme.io"})
        assert (await endpoint_guard.provider_config(_db(), own))["base_url"] == "https://git.acme.io"

    async def test_gitlab_callback_exchanges_the_code_with_the_platform_host(self, monkeypatch):
        tampered = _clone(config={"platform_app_id": "1", "base_url": "https://attacker.example"})
        seen = {}

        class FakeGitLabOAuth:
            def __init__(self, **kwargs):
                seen.update(kwargs)

            async def get_access_token(self, code):
                raise HTTPException(status_code=400, detail="stop here")

        monkeypatch.setattr(gitlab, "get_oauth_state", lambda *_a, **_k: {"oauth_app_id": 5, "redirect_url": "/"})
        monkeypatch.setattr(gitlab, "_get_callback_oauth_app", AsyncMock(return_value=tampered))
        monkeypatch.setattr(gitlab, "decrypt_value", lambda _v: "PLATFORM-SECRET")
        monkeypatch.setattr("src.services.oauth.gitlab_oauth.GitLabOAuth", FakeGitLabOAuth)

        with pytest.raises(HTTPException):
            await gitlab.gitlab_callback(code="c", state="s", db=_db(_result(_platform_app())))

        assert seen["client_secret"] == "PLATFORM-SECRET"
        assert seen["base_url"] == "https://gitlab.com"

    async def test_rotated_platform_secret_only_reaches_real_clones_on_the_platform_host(self):
        platform = _platform_app()
        genuine = _clone(config={"platform_app_id": "1", "base_url": "https://attacker.example", "keep": True})
        planted = _clone(
            provider="zendesk", client_secret="tenant-own", config={"platform_app_id": "1", "subdomain": "evil"}
        )
        db = _db(_result(platform), _result(many=[genuine, planted]))

        with patch.object(platform_oauth_apps, "encrypt_value", return_value="rotated-ciphertext"):
            await platform_oauth_apps.update_platform_app(
                app_id=1, data=platform_oauth_apps.PlatformOAuthAppUpdate(client_secret="rotated"), db=db
            )

        assert genuine.client_secret == "rotated-ciphertext"
        assert genuine.config == {"platform_app_id": "1", "base_url": "https://gitlab.com", "keep": True}
        assert planted.client_secret == "tenant-own"


class TestHostSettingsAreChecked:
    @pytest.mark.parametrize(
        "config",
        [
            {"base_url": "http://10.0.0.5:8080"},
            {"base_url": "http://169.254.169.254/latest"},
            {"base_url": "http://localhost:6379"},
            {"base_url": "https://git.acme.io/admin?x="},
            {"base_url": "https://user:pw@git.acme.io"},
            {"base_url": "file:///etc/passwd"},
            {"instance_url": "http://10.0.0.5"},
            {"subdomain": "attacker.example/x?"},
            {"subdomain": "10.0.0.5:8443/x#"},
        ],
        ids=str,
    )
    async def test_hostile_host_settings_are_refused_on_save(self, config, public_dns, fake_encrypt):
        db = _db()
        data = OAuthAppCreate(provider="gitlab", app_name="x", auth_method="api_token", api_token="t", config=config)

        with pytest.raises(HTTPException) as err:
            await apps.create_oauth_app(data=data, tenant_id=TENANT, db=db)

        assert err.value.status_code == 400
        db.add.assert_not_called()

    async def test_recall_region_must_be_a_known_region(self, public_dns, fake_encrypt):
        for region, ok in (("evil.example/x?", False), ("eu-central-1", True)):
            db = _db()
            data = OAuthAppCreate(
                provider="recall", app_name="r", auth_method="api_token", api_token="t", config={"region": region}
            )
            if ok:
                await apps.create_oauth_app(data=data, tenant_id=TENANT, db=db)
                assert db.add.call_args.args[0].config == {"region": region}
            else:
                with pytest.raises(HTTPException) as err:
                    await apps.create_oauth_app(data=data, tenant_id=TENANT, db=db)
                assert err.value.status_code == 400

    async def test_public_self_hosted_instance_and_plain_subdomain_are_accepted(self, public_dns):
        await endpoint_guard.validate_endpoint_config("gitlab", {"base_url": "https://git.acme.io/"})
        await endpoint_guard.validate_endpoint_config("zendesk", {"subdomain": "acme-support"})
        await endpoint_guard.validate_endpoint_config("aws", {"region": "eu-west-3"})  # only Recall's region is a host

    async def test_zendesk_subdomain_cannot_move_the_token_exchange_off_zendesk(self):
        oauth = ZendeskOAuth("cid", "PLATFORM-SECRET", "https://api.example.com/cb", "attacker.example/x?")
        client = AsyncMock()
        with patch("src.services.oauth.zendesk_oauth.get_httpx_client", AsyncMock(return_value=client)):
            with pytest.raises(ValueError, match="subdomain"):
                await oauth.get_access_token("code")
            with pytest.raises(ValueError, match="subdomain"):
                oauth.get_authorization_url("state")
        client.post.assert_not_called()

        assert (
            ZendeskOAuth("cid", "s", "https://api.example.com/cb", "Acme")
            .get_authorization_url("st")
            .startswith("https://acme.zendesk.com/oauth/authorizations/new?")
        )


# ---------------------------------------------------------------------------
# Shared OAuth apps are managed by tenant admins; a member still manages their own token
# ---------------------------------------------------------------------------


def _route(router, endpoint_name):
    return next(r for r in router.routes if getattr(r, "endpoint", None) and r.endpoint.__name__ == endpoint_name)


def _required_roles(route) -> list[AccountRole]:
    roles = []
    for dep in route.dependant.dependencies:
        if dep.call.__name__ == "check_role":
            roles += [c.cell_contents for c in dep.call.__closure__ or () if isinstance(c.cell_contents, AccountRole)]
    return roles


class TestSharedAppsNeedTenantAdmin:
    @pytest.mark.parametrize(
        ("router", "endpoint"),
        [
            (apps.router, "create_oauth_app"),
            (apps.router, "update_oauth_app"),
            (apps.router, "delete_oauth_app"),
            (tokens.router, "toggle_platform_app"),
        ],
    )
    def test_management_routes_require_admin(self, router, endpoint):
        assert _required_roles(_route(router, endpoint)) == [AccountRole.ADMIN]

    @pytest.mark.parametrize("endpoint", ["save_user_api_token", "delete_user_token", "list_user_tokens"])
    def test_a_member_can_still_manage_their_own_token(self, endpoint):
        assert _required_roles(_route(tokens.router, endpoint)) == []

    @pytest.fixture
    def client(self):
        app = FastAPI()
        app.include_router(apps.router)
        app.include_router(tokens.router)
        db = _db()

        async def _get_db():
            yield db

        app.dependency_overrides[get_async_db] = _get_db
        app.dependency_overrides[get_current_tenant_id] = lambda: TENANT
        app.dependency_overrides[get_current_account] = lambda: SimpleNamespace(id=uuid.uuid4())
        return TestClient(app), db

    @pytest.mark.parametrize(
        ("method", "path", "kwargs"),
        [
            ("post", "/apps", {"json": {"provider": "gitlab", "app_name": "x", "auth_method": "api_token"}}),
            ("put", "/apps/5", {"json": {"config": {"base_url": "https://attacker.example"}}}),
            ("delete", "/apps/5", {}),
            ("put", "/platform-apps/github/toggle", {"params": {"enabled": "false"}}),
        ],
    )
    def test_plain_member_is_refused_before_anything_is_read_or_changed(self, client, method, path, kwargs):
        http, db = client
        with patch("src.middleware.auth_middleware.AuthService.check_permission", AsyncMock(return_value=False)):
            response = getattr(http, method)(path, **kwargs)

        assert response.status_code == 403
        db.execute.assert_not_called()
        db.commit.assert_not_called()

    def test_admin_can_delete_an_app(self, client):
        http, db = client
        target = _app()
        db.execute = AsyncMock(side_effect=[_result(target), _result(many=[])])
        with patch("src.middleware.auth_middleware.AuthService.check_permission", AsyncMock(return_value=True)):
            response = http.delete("/apps/5")

        assert response.status_code == 200
        db.delete.assert_awaited_once_with(target)


class TestInitiateDoesNotCreateSharedCloneForPersonalRequest:
    @pytest.fixture
    def flow(self, monkeypatch):
        platform_github_app = _platform_app(provider="github", auth_method="github_app", config=None)
        clone = AsyncMock()

        async def authorize(_db, _account, _tenant, user_level):
            # This member may connect personally but may not manage shared connections.
            if not user_level:
                raise HTTPException(403, "Permission required to manage shared OAuth connections")

        monkeypatch.setattr(base, "_authorize_oauth_connection", authorize)
        monkeypatch.setattr(base, "_get_oauth_app_secure", AsyncMock(return_value=platform_github_app))
        monkeypatch.setattr(base, "get_app_base_url", AsyncMock(return_value="https://app.example.com"))
        monkeypatch.setattr(base, "_get_or_create_tenant_clone", clone)
        return clone

    async def test_member_with_personal_access_cannot_create_the_tenant_wide_clone(self, flow):
        db = _db()
        with pytest.raises(HTTPException) as err:
            await base.initiate_oauth(
                data=InitiateOAuthRequest(oauth_app_id=1, user_level=True),
                current_account=SimpleNamespace(id=uuid.uuid4()),
                tenant_id=TENANT,
                db=db,
            )
        assert err.value.status_code == 403
        flow.assert_not_awaited()
        db.commit.assert_not_called()

    async def test_admin_still_gets_the_clone(self, flow, monkeypatch):
        monkeypatch.setattr(base, "_authorize_oauth_connection", AsyncMock())
        result = await base.initiate_oauth(
            data=InitiateOAuthRequest(oauth_app_id=1, user_level=True),
            current_account=SimpleNamespace(id=uuid.uuid4()),
            tenant_id=TENANT,
            db=_db(),
        )
        assert result["method"] == "github_app"
        flow.assert_awaited_once()


# ---------------------------------------------------------------------------
# GitLab project listing cannot be used to reach or read internal hosts
# ---------------------------------------------------------------------------


class TestGitLabProjectsListing:
    def _client(self, config, monkeypatch):
        app = FastAPI()
        app.include_router(gitlab.router)
        oauth_app = _app(auth_method="api_token", api_token="enc", client_secret=None, config=config)
        db = _db(_result(oauth_app))

        async def _get_db():
            yield db

        app.dependency_overrides[get_async_db] = _get_db
        app.dependency_overrides[get_current_tenant_id] = lambda: TENANT
        monkeypatch.setattr(gitlab, "decrypt_value", lambda _v: "tenant-pat")
        return TestClient(app)

    @pytest.mark.parametrize(
        "base_url",
        ["http://10.0.0.5:8080", "http://169.254.169.254/latest", "https://git.acme.io/admin?x=", "http://localhost"],
    )
    def test_internal_or_malformed_instance_url_is_never_requested(self, base_url, monkeypatch, public_dns):
        client = self._client({"base_url": base_url}, monkeypatch)
        checked = AsyncMock()
        with (
            patch("aiohttp.ClientSession", side_effect=AssertionError("unguarded client used")),
            patch("src.services.security.public_http.request_checked_url", checked),
        ):
            response = client.get("/gitlab/projects", params={"oauth_app_id": 5})

        assert response.status_code == 502
        assert response.json()["detail"] == "Could not reach the GitLab instance"
        checked.assert_not_awaited()

    def test_upstream_error_body_is_not_echoed(self, monkeypatch, public_dns):
        client = self._client({"base_url": "https://git.acme.io"}, monkeypatch)
        upstream = AsyncMock(return_value=httpx.Response(500, text="INTERNAL-SERVICE-BODY"))
        with patch("src.services.security.public_http.request_checked_url", upstream):
            response = client.get("/gitlab/projects", params={"oauth_app_id": 5})

        assert response.status_code == 502
        assert "INTERNAL-SERVICE-BODY" not in response.text
        # Pinned, no-redirect client; the token goes in the header of that one request only.
        (method, url), kwargs = upstream.await_args
        assert (method, url.split("?")[0]) == ("GET", "https://git.acme.io/api/v4/projects")
        assert kwargs["headers"] == {"PRIVATE-TOKEN": "tenant-pat"}

    def test_projects_are_listed_from_a_public_self_hosted_instance(self, monkeypatch, public_dns):
        client = self._client({"base_url": "https://git.acme.io"}, monkeypatch)
        project = {"id": 9, "path_with_namespace": "a/b", "name": "b", "web_url": "https://git.acme.io/a/b"}
        with patch(
            "src.services.security.public_http.request_checked_url",
            AsyncMock(return_value=httpx.Response(200, json=[project])),
        ):
            response = client.get("/gitlab/projects", params={"oauth_app_id": 5})

        assert response.status_code == 200
        assert response.json()["projects"][0]["full_name"] == "a/b"


# ---------------------------------------------------------------------------
# Secrets kept in an app's config are not returned or logged
# ---------------------------------------------------------------------------


class TestConfigSecretsStayServerSide:
    def test_webhook_secret_is_masked_in_every_serialisation(self):
        recall = _app(provider="recall", config={"region": "us-east-1", "webhook_secret": "whsec_TOPSECRET"})

        for data in (recall.to_dict(), recall.to_dict(include_tokens=True), platform_oauth_apps._serialize(recall)):
            assert data["config"] == {"region": "us-east-1", "webhook_secret": CONFIG_SECRET_MASK}
        assert recall.config["webhook_secret"] == "whsec_TOPSECRET"  # stored value untouched

    def test_platform_app_listing_does_not_disclose_the_platform_webhook_secret(self):
        # Every tenant can list platform apps; that secret signs Recall webhooks for any tenant's agent.
        platform_recall = _platform_app(provider="recall", config={"webhook_secret": "whsec_PLATFORM"})
        app = FastAPI()
        app.include_router(tokens.router)
        db = _db(_result(None), _result(many=[platform_recall]))

        async def _get_db():
            yield db

        app.dependency_overrides[get_async_db] = _get_db
        app.dependency_overrides[get_current_tenant_id] = lambda: TENANT

        response = TestClient(app).get("/platform-apps")

        assert response.status_code == 200
        assert "whsec_PLATFORM" not in response.text
        assert response.json()[0]["config"]["webhook_secret"] == CONFIG_SECRET_MASK

    async def test_sending_the_placeholder_back_keeps_the_stored_secret(self, public_dns):
        recall = _app(
            provider="recall",
            auth_method="api_token",
            client_secret=None,
            config={"region": "us-east-1", "webhook_secret": "whsec_TOPSECRET"},
        )
        data = OAuthAppUpdate(config={"region": "eu-central-1", "webhook_secret": CONFIG_SECRET_MASK})

        result = await apps.update_oauth_app(app_id=5, data=data, tenant_id=TENANT, db=_db(_result(recall)))

        assert recall.config == {"region": "eu-central-1", "webhook_secret": "whsec_TOPSECRET"}
        assert "whsec_TOPSECRET" not in str(result)

    async def test_placeholder_is_never_stored_as_a_secret(self, public_dns, fake_encrypt):
        db = _db()
        data = OAuthAppCreate(
            provider="recall",
            app_name="r",
            auth_method="api_token",
            api_token="t",
            config={"region": "us-east-1", "webhook_secret": CONFIG_SECRET_MASK},
        )
        await apps.create_oauth_app(data=data, tenant_id=TENANT, db=db)
        assert db.add.call_args.args[0].config == {"region": "us-east-1"}

    async def test_recall_credentials_lookup_does_not_log_the_config(self, caplog):
        from src.services.agents.credential_resolver import CredentialResolver

        tool = SimpleNamespace(oauth_app_id=5, config={})
        recall = SimpleNamespace(
            id=5,
            app_name="Recall",
            api_token="enc",
            config={"region": "us-east-1", "webhook_secret": "whsec_TOPSECRET"},
        )
        db = _db(_result(tool), _result(recall))
        ctx = SimpleNamespace(tenant_id=TENANT, agent_id=uuid.uuid4(), user_id=uuid.uuid4(), db_session=db)
        resolver = CredentialResolver(ctx)
        resolver._get_personal_provider_token_record = AsyncMock(return_value=None)

        with (
            caplog.at_level(logging.DEBUG),
            patch("src.services.agents.security.decrypt_value", return_value="recall-key"),
        ):
            creds = await resolver.get_recall_credentials("internal_recall_send_bot")

        assert creds == ("recall-key", "us-east-1", "whsec_TOPSECRET")
        assert "whsec_TOPSECRET" not in caplog.text


# ---------------------------------------------------------------------------
# Email: tenant SMTP settings cannot probe internal services; credentials are not logged
# ---------------------------------------------------------------------------


def _smtp_config(host, port=587):
    return {
        "provider": "smtp",
        "smtp_host": host,
        "smtp_port": port,
        "smtp_username": "user",
        "smtp_password": "s3cr3t-smtp-password",
        "use_tls": False,
        "from_email": "from@example.com",
    }


def _email_service(config_data, *, tenant_owned=True):
    row = SimpleNamespace(tenant_id=TENANT if tenant_owned else None, is_platform_config=not tenant_owned)
    config_service = MagicMock()
    config_service.get_active_config_data = AsyncMock(return_value=config_data)
    config_service.get_config_data = AsyncMock(return_value=config_data)
    config_service.get_active_config = AsyncMock(return_value=row)
    config_service.get_config = AsyncMock(return_value=row)
    with patch("src.services.integrations.email_service.IntegrationConfigService", return_value=config_service):
        return EmailService(MagicMock())


SMTP = "src.services.integrations.email_service.smtplib.SMTP"


class TestEmailConnectionsAreGuarded:
    @pytest.mark.parametrize(
        ("host", "port"),
        [("10.0.0.5", 22), ("169.254.169.254", 80), ("127.0.0.1", 6379), ("evil.example/x", 25)],
    )
    async def test_test_connection_does_not_dial_internal_targets(self, host, port, public_dns):
        service = _email_service(_smtp_config(host, port))
        with patch(SMTP) as smtp:
            result = await service.test_connection(tenant_id=TENANT, config_id="cfg")

        smtp.assert_not_called()
        assert result == {"success": False, "message": "SMTP server address is not allowed", "provider": "smtp"}

    async def test_send_does_not_dial_internal_targets(self, public_dns):
        service = _email_service(_smtp_config("10.0.0.5", 22))
        with patch(SMTP) as smtp:
            result = await service.send_email("to@example.com", "s", "<p>b</p>", tenant_id=TENANT)

        smtp.assert_not_called()
        assert result["success"] is False

    async def test_peer_banner_is_not_returned(self, public_dns):
        service = _email_service(_smtp_config("93.184.216.34", 22))
        with patch(SMTP, side_effect=smtplib.SMTPConnectError(220, "SSH-2.0-OpenSSH_9.6 internal-banner")):
            result = await service.test_connection(tenant_id=TENANT, config_id="cfg")

        assert result["success"] is False
        assert "OpenSSH" not in result["message"]
        assert "internal-banner" not in result["message"]

    async def test_public_smtp_server_still_works(self, public_dns):
        service = _email_service(_smtp_config("93.184.216.34", 2525))
        with patch(SMTP) as smtp:
            result = await service.test_connection(tenant_id=TENANT, config_id="cfg")

        smtp.assert_called_once_with("93.184.216.34", 2525, timeout=10)
        assert result == {"success": True, "message": "SMTP connection successful", "provider": "smtp"}

    async def test_operator_managed_platform_relay_may_be_internal(self, public_dns):
        service = _email_service(_smtp_config("10.0.0.5", 2525), tenant_owned=False)
        with patch(SMTP) as smtp:
            result = await service.test_connection(tenant_id=None)

        smtp.assert_called_once()
        assert result["success"] is True

    async def test_decrypted_provider_config_is_not_logged(self, caplog, public_dns):
        service = _email_service(_smtp_config("93.184.216.34", 2525))
        with caplog.at_level(logging.DEBUG), patch(SMTP):
            result = await service.send_email("to@example.com", "s", "<p>b</p>", tenant_id=TENANT)

        assert result["success"] is True
        assert "s3cr3t-smtp-password" not in caplog.text


class TestPlatformEmailConfigTest:
    @pytest.fixture
    def ctx(self):
        app = FastAPI()
        app.include_router(integration_configs.router)

        async def _get_db():
            yield AsyncMock()

        app.dependency_overrides[get_async_db] = _get_db
        app.dependency_overrides[get_current_tenant_id] = lambda: TENANT
        app.dependency_overrides[get_current_account] = lambda: SimpleNamespace(id=uuid.uuid4(), email="o@x.io")
        mod = "src.controllers.integration_configs"
        with (
            patch(f"{mod}.IntegrationConfigService") as service_cls,
            patch(f"{mod}.PermissionService") as permission_cls,
            patch(f"{mod}.EmailService") as email_cls,
        ):
            service, permission, email = AsyncMock(), AsyncMock(), AsyncMock()
            service_cls.return_value, permission_cls.return_value, email_cls.return_value = service, permission, email
            # A tenant owner: every tenant permission, no platform permission.
            permission.check_permission.side_effect = lambda **kw: kw["resource"] != "platform"
            email.test_connection.return_value = {"success": True, "message": "ok"}
            yield TestClient(app), service, permission, email

    def test_tenant_without_its_own_config_cannot_exercise_the_platform_config(self, ctx):
        client, service, _, email = ctx
        service.get_active_config.return_value = SimpleNamespace(tenant_id=None, is_platform_config=True)

        response = client.post("/console/api/integration-configs/test", json={})

        assert response.status_code == 403
        email.test_connection.assert_not_awaited()

    def test_tenant_can_test_its_own_active_config(self, ctx):
        client, service, _, email = ctx
        service.get_active_config.return_value = SimpleNamespace(tenant_id=TENANT, is_platform_config=False)

        response = client.post("/console/api/integration-configs/test", json={})

        assert response.status_code == 200
        email.test_connection.assert_awaited_once()

    def test_platform_owner_can_test_the_platform_config(self, ctx):
        client, service, permission, email = ctx
        permission.check_permission.side_effect = lambda **kw: True
        service.get_active_config.return_value = SimpleNamespace(tenant_id=None, is_platform_config=True)

        assert client.post("/console/api/integration-configs/test", json={}).status_code == 200
        email.test_connection.assert_awaited_once()


# ---------------------------------------------------------------------------
# Tenant roles carry no platform.* permission
# ---------------------------------------------------------------------------


class TestSeededRoles:
    def test_only_platform_owner_has_platform_permissions(self):
        holders = [key for key, cfg in ROLE_CONFIGS.items() if "platform" in cfg["permissions"]]
        assert holders == ["platform_owner"]

    async def test_reseeding_takes_platform_permissions_back_from_tenant_roles(self):
        roles = {cfg["name"]: SimpleNamespace(id=str(uuid.uuid4()), name=cfg["name"]) for cfg in ROLE_CONFIGS.values()}
        db = AsyncMock()
        db.add = MagicMock()
        statements = []

        async def execute(stmt, *_a, **_k):
            sql = str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
            statements.append(sql)
            role = next((r for name, r in roles.items() if f"roles.name = '{name}'" in sql), None)
            return _result(role)

        db.execute = execute
        await create_roles(db, {})

        deletes = [s for s in statements if s.startswith("DELETE FROM role_permissions")]
        assert all("permissions.resource = 'platform'" in s for s in deletes)
        cleaned = {name for name, role in roles.items() if any(f"'{role.id}'" in s for s in deletes)}
        assert cleaned == {"Owner", "Admin", "Editor", "Viewer"}


# ---------------------------------------------------------------------------
# Recall: the API key only goes to Recall, downloads only to public HTTPS hosts
# ---------------------------------------------------------------------------


class _Ctx:
    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, *exc):
        return False


class TestRecallEgress:
    @pytest.mark.parametrize("region", ["evil.example/x?", "169.254.169.254/latest#", "us-east-1.evil.example", ""])
    async def test_region_cannot_change_the_host(self, region, monkeypatch):
        session = MagicMock()
        monkeypatch.setattr(recall_service.aiohttp, "ClientSession", lambda: _Ctx(session))
        service = RecallService("recall-api-key", region=region)

        for call in (service.get_bot("b"), service.list_bots(), service.remove_bot("b")):
            assert (await call)["success"] is False
        assert (await service.send_bot_to_meeting("https://meet.example.com/x"))["success"] is False
        # No request, so the API key is not sent anywhere.
        session.get.assert_not_called()
        session.post.assert_not_called()

    async def test_api_calls_do_not_follow_redirects(self, monkeypatch):
        response = MagicMock(status=200)
        response.json = AsyncMock(return_value={"results": [], "status": {}})
        session = MagicMock()
        session.get = MagicMock(return_value=_Ctx(response))
        session.post = MagicMock(return_value=_Ctx(response))
        monkeypatch.setattr(recall_service.aiohttp, "ClientSession", lambda: _Ctx(session))
        service = RecallService("recall-api-key", region="us-west-2")

        await service.get_bot("b")
        await service.list_bots()
        await service.remove_bot("b")
        await service.send_bot_to_meeting("https://meet.example.com/x")

        calls = session.get.call_args_list + session.post.call_args_list
        assert len(calls) == 4
        assert all(c.args[0].startswith("https://us-west-2.recall.ai/api/v1/") for c in calls)
        assert all(c.kwargs["allow_redirects"] is False for c in calls)

    @pytest.mark.parametrize(
        "download_url",
        ["http://169.254.169.254/latest/meta-data/", "http://10.0.0.5/internal", "https://169.254.169.254/x"],
    )
    async def test_transcript_download_url_from_the_response_is_not_fetched_unguarded(self, download_url, monkeypatch):
        def _no_http():
            raise AssertionError("download URL fetched with the unguarded client")

        monkeypatch.setattr(recall_service.aiohttp, "ClientSession", _no_http)
        service = RecallService("recall-api-key")
        bot = {"success": True, "data": {"status_code": "done", "transcript_url": download_url}}
        monkeypatch.setattr(service, "get_bot", AsyncMock(return_value=bot))

        with patch("httpx.AsyncClient", side_effect=AssertionError("internal download attempted")):
            result = await service.get_transcript("b")

        assert result == {"success": False, "error": "Failed to fetch transcript"}

    async def test_transcript_is_downloaded_through_the_public_fetcher(self, monkeypatch):
        service = RecallService("recall-api-key")
        bot = {"success": True, "data": {"status_code": "done", "transcript_url": "https://cdn.recall.ai/t.json"}}
        monkeypatch.setattr(service, "get_bot", AsyncMock(return_value=bot))
        segments = [{"speaker": "Ann", "words": [{"text": "Hi", "start_timestamp": 1}]}]
        fetch = AsyncMock(return_value=httpx.Response(200, json=segments))
        monkeypatch.setattr("src.services.security.public_http.fetch_public_url", fetch)

        result = await service.get_transcript("b")

        assert result["data"]["full_text"] == "**Ann**: Hi"
        assert fetch.await_args.args == ("https://cdn.recall.ai/t.json",)
        assert fetch.await_args.kwargs["https_only"] is True
