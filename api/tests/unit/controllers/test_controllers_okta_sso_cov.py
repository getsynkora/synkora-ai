"""Unit tests for the Okta SSO controller (login/callback flow and tenant config CRUD)."""

import hashlib
import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from src.controllers import okta_sso
from src.controllers.okta_sso import (
    OktaTenantCreate,
    OktaTenantUpdate,
    _config_fingerprint,
    _consume_okta_state,
    _fmt_dt,
    _get_redis,
    _store_okta_state,
    _validate_idp,
    _validate_redirect_url,
    create_okta_config,
    delete_okta_config,
    get_okta_config,
    okta_callback,
    okta_login,
    update_okta_config,
)

BASE_URL = "https://app.example.com"
DOMAIN = "acme.okta.com"
ISSUER = f"https://{DOMAIN}/oauth2/default"


def _okta_tenant(**overrides):
    tenant = MagicMock()
    tenant.domain = DOMAIN
    tenant.issuer_url = ISSUER
    tenant.client_id = "client-id"
    tenant.client_secret = "encrypted-secret"
    tenant.authorization_server_id = "default"
    tenant.jit_provisioning_enabled = "true"
    tenant.enabled = "true"
    tenant.created_at = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    for key, value in overrides.items():
        setattr(tenant, key, value)
    return tenant


def _db(found=None):
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = found
    db.execute.return_value = result
    db.add = MagicMock()
    return db


@pytest.fixture
def tenant_id():
    return uuid.uuid4()


@pytest.fixture
def sso(monkeypatch):
    """Patch crypto, base URL lookup and the OIDC service used by login/callback."""
    service = MagicMock()
    service.get_oidc_authorization_url.return_value = "https://acme.okta.com/authorize?state=x"
    service.get_oidc_access_token = AsyncMock(return_value={"access_token": "okta-access"})
    service.get_oidc_user_info = AsyncMock(return_value={"email": "user@acme.com"})
    service_cls = MagicMock(return_value=service)
    monkeypatch.setattr(okta_sso, "OktaSSOService", service_cls)
    monkeypatch.setattr(okta_sso, "get_app_base_url", AsyncMock(return_value=BASE_URL))
    monkeypatch.setattr(okta_sso, "decrypt_value", MagicMock(return_value="plain-secret"))
    monkeypatch.setattr(okta_sso, "encrypt_value", MagicMock(side_effect=lambda v: f"enc({v})"))
    service.cls = service_cls
    return service


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


class TestHelpers:
    def test_validate_idp_accepts_issuer_on_domain(self):
        assert _validate_idp(DOMAIN, ISSUER) is None

    @pytest.mark.parametrize(
        "issuer",
        [
            f"http://{DOMAIN}/oauth2/default",
            "https://evil.example.com/oauth2/default",
            f"https://{DOMAIN}:8443/oauth2/default",
            f"https://user:pw@{DOMAIN}/oauth2/default",
            f"https://{DOMAIN}/oauth2/default?x=1",
            f"https://{DOMAIN}/oauth2/default#frag",
        ],
    )
    def test_validate_idp_rejects_foreign_or_unsafe_issuer(self, issuer):
        with pytest.raises(HTTPException) as exc:
            _validate_idp(DOMAIN, issuer)

        assert exc.value.status_code == 400

    def test_validate_idp_rejects_invalid_domain(self):
        with pytest.raises(HTTPException) as exc:
            _validate_idp("not a domain", ISSUER)

        assert exc.value.status_code == 400

    def test_fmt_dt(self):
        assert _fmt_dt(None) is None
        assert _fmt_dt(datetime(2026, 1, 2, tzinfo=UTC)) == "2026-01-02T00:00:00+00:00"
        assert _fmt_dt(42) == "42"

    def test_config_fingerprint_changes_with_secret(self):
        first = _config_fingerprint(_okta_tenant())
        assert first == _config_fingerprint(_okta_tenant())
        assert first != _config_fingerprint(_okta_tenant(client_secret="rotated"))

    def test_validate_redirect_url(self):
        default = f"{BASE_URL}/dashboard"
        assert _validate_redirect_url(None, BASE_URL) == default
        assert _validate_redirect_url("javascript:alert(1)", BASE_URL) == default
        assert _validate_redirect_url("https://evil.example.com/x", BASE_URL) == default
        assert _validate_redirect_url("http://app.example.com/x", BASE_URL) == default
        assert _validate_redirect_url(f"{BASE_URL}/agents", BASE_URL) == f"{BASE_URL}/agents"

    def test_get_redis_returns_client(self, monkeypatch):
        client = MagicMock()
        monkeypatch.setattr("src.config.redis.get_redis_async", lambda: client)

        assert _get_redis() is client

    def test_get_redis_none_is_unavailable(self, monkeypatch):
        monkeypatch.setattr("src.config.redis.get_redis_async", lambda: None)

        with pytest.raises(RuntimeError, match="temporarily unavailable"):
            _get_redis()

    async def test_store_state_uses_ttl_and_json(self, monkeypatch):
        redis = AsyncMock()
        monkeypatch.setattr(okta_sso, "_get_redis", lambda: redis)

        await _store_okta_state("abc", {"tenant_id": "t"})

        redis.setex.assert_awaited_once_with("okta_sso_state:abc", 600, json.dumps({"tenant_id": "t"}))

    async def test_consume_state_is_single_use_getdel(self, monkeypatch):
        redis = AsyncMock()
        redis.getdel.return_value = json.dumps({"tenant_id": "t"})
        monkeypatch.setattr(okta_sso, "_get_redis", lambda: redis)

        assert await _consume_okta_state("abc") == {"tenant_id": "t"}
        redis.getdel.assert_awaited_once_with("okta_sso_state:abc")

    async def test_consume_state_missing_or_redis_down(self, monkeypatch):
        redis = AsyncMock()
        redis.getdel.return_value = None
        monkeypatch.setattr(okta_sso, "_get_redis", lambda: redis)
        assert await _consume_okta_state("abc") is None

        def down():
            raise RuntimeError("SSO service temporarily unavailable")

        monkeypatch.setattr(okta_sso, "_get_redis", down)
        assert await _consume_okta_state("abc") is None


# ---------------------------------------------------------------------------
# login
# ---------------------------------------------------------------------------


class TestLogin:
    async def test_redirects_to_okta_and_stores_state(self, sso, tenant_id, monkeypatch):
        tenant = _okta_tenant()
        store = AsyncMock()
        monkeypatch.setattr(okta_sso, "_store_okta_state", store)

        response = await okta_login(tenant_id=str(tenant_id), redirect_url="https://evil.example.com", db=_db(tenant))

        assert response.headers["location"] == "https://acme.okta.com/authorize?state=x"
        state, data = store.await_args.args
        nonce_hash = data.pop("nonce_hash")
        assert data == {
            "tenant_id": str(tenant_id),
            # Foreign redirect was replaced with the safe default.
            "redirect_url": f"{BASE_URL}/dashboard",
            "flow_type": "okta_sso",
            "config_fingerprint": _config_fingerprint(tenant),
        }
        # The state is bound to this browser by an HttpOnly nonce cookie
        cookie = response.headers["set-cookie"]
        nonce = cookie.split("sso_login_nonce_okta=")[1].split(";")[0]
        assert hashlib.sha256(nonce.encode()).hexdigest() == nonce_hash and "HttpOnly" in cookie
        sso.get_oidc_authorization_url.assert_called_once_with(state=state)
        sso.cls.assert_called_once_with(
            domain=DOMAIN,
            client_id="client-id",
            client_secret="plain-secret",
            redirect_uri=f"{BASE_URL}/api/v1/sso/okta/callback",
        )

    async def test_unconfigured_tenant_is_404(self, sso, tenant_id):
        with pytest.raises(HTTPException) as exc:
            await okta_login(tenant_id=str(tenant_id), redirect_url=None, db=_db(None))

        assert exc.value.status_code == 404

    async def test_undecryptable_secret_is_500(self, sso, tenant_id, monkeypatch):
        monkeypatch.setattr(okta_sso, "decrypt_value", MagicMock(side_effect=ValueError("bad")))

        with pytest.raises(HTTPException) as exc:
            await okta_login(tenant_id=str(tenant_id), redirect_url=None, db=_db(_okta_tenant()))

        assert exc.value.status_code == 500
        assert exc.value.detail == "SSO configuration error"

    async def test_malformed_tenant_id_is_generic_500(self, sso):
        with pytest.raises(HTTPException) as exc:
            await okta_login(tenant_id="not-a-uuid", redirect_url=None, db=_db(None))

        assert exc.value.status_code == 500
        assert exc.value.detail == "SSO login failed. Please try again."


# ---------------------------------------------------------------------------
# callback
# ---------------------------------------------------------------------------


# The browser that started the sign-in: it holds the nonce cookie whose hash is in the state
_NONCE = "nonce-1"
_BROWSER = SimpleNamespace(cookies={"sso_login_nonce_okta": _NONCE})


class TestCallback:
    def _state(self, tenant_id, tenant):
        return {
            "tenant_id": str(tenant_id),
            "redirect_url": f"{BASE_URL}/dashboard",
            "config_fingerprint": _config_fingerprint(tenant),
            "nonce_hash": hashlib.sha256(_NONCE.encode()).hexdigest(),
        }

    async def test_callback_from_another_browser_is_refused(self, sso, tenant_id, monkeypatch):
        tenant = _okta_tenant()
        monkeypatch.setattr(okta_sso, "_consume_okta_state", AsyncMock(return_value=self._state(tenant_id, tenant)))

        with pytest.raises(HTTPException) as exc:
            await okta_callback(request=SimpleNamespace(cookies={}), code="c", state="s", db=_db(tenant))

        assert exc.value.status_code == 400
        sso.get_oidc_access_token.assert_not_awaited()

    async def test_success_redirects_without_leaking_email(self, sso, tenant_id, monkeypatch):
        tenant = _okta_tenant()
        monkeypatch.setattr(okta_sso, "_consume_okta_state", AsyncMock(return_value=self._state(tenant_id, tenant)))

        response = await okta_callback(request=_BROWSER, code="code-1", state="state-1", db=_db(tenant))

        assert response.headers["location"] == f"{BASE_URL}/dashboard?login=success&provider=okta"
        sso.get_oidc_access_token.assert_awaited_once_with("code-1")
        sso.get_oidc_user_info.assert_awaited_once_with("okta-access")

    async def test_invalid_state_is_400(self, sso, monkeypatch):
        monkeypatch.setattr(okta_sso, "_consume_okta_state", AsyncMock(return_value=None))

        with pytest.raises(HTTPException) as exc:
            await okta_callback(request=_BROWSER, code="c", state="s", db=_db(None))

        assert exc.value.status_code == 400

    async def test_unconfigured_tenant_is_404(self, sso, tenant_id, monkeypatch):
        state = self._state(tenant_id, _okta_tenant())
        monkeypatch.setattr(okta_sso, "_consume_okta_state", AsyncMock(return_value=state))

        with pytest.raises(HTTPException) as exc:
            await okta_callback(request=_BROWSER, code="c", state="s", db=_db(None))

        assert exc.value.status_code == 404

    async def test_config_changed_since_login_is_rejected(self, sso, tenant_id, monkeypatch):
        state = self._state(tenant_id, _okta_tenant())
        monkeypatch.setattr(okta_sso, "_consume_okta_state", AsyncMock(return_value=state))

        with pytest.raises(HTTPException) as exc:
            await okta_callback(request=_BROWSER, code="c", state="s", db=_db(_okta_tenant(client_secret="rotated")))

        assert exc.value.status_code == 400
        assert "configuration changed" in exc.value.detail
        sso.get_oidc_access_token.assert_not_awaited()

    async def test_undecryptable_secret_is_500(self, sso, tenant_id, monkeypatch):
        tenant = _okta_tenant()
        monkeypatch.setattr(okta_sso, "_consume_okta_state", AsyncMock(return_value=self._state(tenant_id, tenant)))
        monkeypatch.setattr(okta_sso, "decrypt_value", MagicMock(side_effect=ValueError("bad")))

        with pytest.raises(HTTPException) as exc:
            await okta_callback(request=_BROWSER, code="c", state="s", db=_db(tenant))

        assert exc.value.status_code == 500
        assert exc.value.detail == "SSO configuration error"

    async def test_missing_access_token_is_400(self, sso, tenant_id, monkeypatch):
        tenant = _okta_tenant()
        monkeypatch.setattr(okta_sso, "_consume_okta_state", AsyncMock(return_value=self._state(tenant_id, tenant)))
        sso.get_oidc_access_token.return_value = {}

        with pytest.raises(HTTPException) as exc:
            await okta_callback(request=_BROWSER, code="c", state="s", db=_db(tenant))

        assert exc.value.status_code == 400
        assert exc.value.detail == "Failed to get access token"

    async def test_missing_email_is_400(self, sso, tenant_id, monkeypatch):
        tenant = _okta_tenant()
        monkeypatch.setattr(okta_sso, "_consume_okta_state", AsyncMock(return_value=self._state(tenant_id, tenant)))
        sso.get_oidc_user_info.return_value = {"sub": "123"}

        with pytest.raises(HTTPException) as exc:
            await okta_callback(request=_BROWSER, code="c", state="s", db=_db(tenant))

        assert exc.value.status_code == 400
        assert "user information" in exc.value.detail

    async def test_provider_failure_redirects_with_generic_error(self, sso, tenant_id, monkeypatch):
        tenant = _okta_tenant()
        monkeypatch.setattr(okta_sso, "_consume_okta_state", AsyncMock(return_value=self._state(tenant_id, tenant)))
        sso.get_oidc_access_token.side_effect = RuntimeError("secret internal detail")

        response = await okta_callback(request=_BROWSER, code="c", state="s", db=_db(tenant))

        location = response.headers["location"]
        assert location.startswith(f"{BASE_URL}/dashboard?login=error&message=SSO%20sign-in%20failed")
        assert "secret" not in location


# ---------------------------------------------------------------------------
# config management
# ---------------------------------------------------------------------------


class TestGetConfig:
    async def test_not_configured(self, tenant_id):
        assert await get_okta_config(tenant_id=tenant_id, db=_db(None)) == {"configured": False}

    async def test_configured_never_returns_secret(self, tenant_id):
        result = await get_okta_config(tenant_id=tenant_id, db=_db(_okta_tenant()))

        assert result == {
            "configured": True,
            "domain": DOMAIN,
            "client_id": "client-id",
            "issuer_url": ISSUER,
            "authorization_server_id": "default",
            "jit_provisioning_enabled": "true",
            "enabled": "true",
            "created_at": "2026-01-02T03:04:05+00:00",
        }

    async def test_db_error_is_500(self, tenant_id):
        db = _db()
        db.execute.side_effect = RuntimeError("db down")

        with pytest.raises(HTTPException) as exc:
            await get_okta_config(tenant_id=tenant_id, db=db)

        assert exc.value.status_code == 500


def _create_payload(**overrides):
    data = {"domain": DOMAIN, "client_id": "client-id", "client_secret": "s3cret", "issuer_url": ISSUER}
    data.update(overrides)
    return OktaTenantCreate(**data)


class TestCreateConfig:
    async def test_creates_with_encrypted_secret(self, sso, tenant_id):
        db = _db(None)

        result = await create_okta_config(
            data=_create_payload(enabled=False, jit_provisioning_enabled=False), tenant_id=tenant_id, db=db
        )

        assert result == {
            "success": True,
            "message": "Okta SSO configuration created successfully",
            "domain": DOMAIN,
        }
        created = db.add.call_args.args[0]
        assert created.tenant_id == tenant_id
        assert created.client_secret == "enc(s3cret)"
        assert created.issuer_url == ISSUER
        assert created.enabled == "false"
        assert created.jit_provisioning_enabled == "false"
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(created)

    async def test_duplicate_is_400(self, sso, tenant_id):
        db = _db(_okta_tenant())

        with pytest.raises(HTTPException) as exc:
            await create_okta_config(data=_create_payload(), tenant_id=tenant_id, db=db)

        assert exc.value.status_code == 400
        assert "already exists" in exc.value.detail
        db.add.assert_not_called()

    async def test_issuer_on_other_host_is_400(self, sso, tenant_id):
        with pytest.raises(HTTPException) as exc:
            await create_okta_config(
                data=_create_payload(issuer_url="https://evil.example.com/oauth2"), tenant_id=tenant_id, db=_db(None)
            )

        assert exc.value.status_code == 400

    async def test_blank_secret_is_400(self, sso, tenant_id):
        with pytest.raises(HTTPException) as exc:
            await create_okta_config(data=_create_payload(client_secret="   "), tenant_id=tenant_id, db=_db(None))

        assert exc.value.status_code == 400
        assert exc.value.detail == "A client secret is required"

    async def test_encryption_failure_is_500(self, sso, tenant_id, monkeypatch):
        monkeypatch.setattr(okta_sso, "encrypt_value", MagicMock(side_effect=RuntimeError("no key")))
        db = _db(None)

        with pytest.raises(HTTPException) as exc:
            await create_okta_config(data=_create_payload(), tenant_id=tenant_id, db=db)

        assert exc.value.status_code == 500
        assert exc.value.detail == "Failed to encrypt client secret"
        db.add.assert_not_called()

    async def test_commit_failure_rolls_back(self, sso, tenant_id):
        db = _db(None)
        db.commit.side_effect = RuntimeError("db down")

        with pytest.raises(HTTPException) as exc:
            await create_okta_config(data=_create_payload(), tenant_id=tenant_id, db=db)

        assert exc.value.status_code == 500
        db.rollback.assert_awaited_once()

    def test_payload_rejects_non_okta_domain(self):
        with pytest.raises(ValueError):
            _create_payload(domain="evil.example.com/path")


class TestUpdateConfig:
    async def test_missing_config_is_404(self, sso, tenant_id):
        with pytest.raises(HTTPException) as exc:
            await update_okta_config(data=OktaTenantUpdate(enabled=False), tenant_id=tenant_id, db=_db(None))

        assert exc.value.status_code == 404

    async def test_toggle_flags_without_secret(self, sso, tenant_id):
        tenant = _okta_tenant()
        db = _db(tenant)

        result = await update_okta_config(
            data=OktaTenantUpdate(enabled=False, jit_provisioning_enabled=False), tenant_id=tenant_id, db=db
        )

        assert result == {"success": True, "message": "Okta SSO configuration updated successfully"}
        assert tenant.enabled == "false"
        assert tenant.jit_provisioning_enabled == "false"
        assert tenant.client_secret == "encrypted-secret"
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(tenant)

    async def test_identity_change_requires_new_secret(self, sso, tenant_id):
        tenant = _okta_tenant()
        db = _db(tenant)

        with pytest.raises(HTTPException) as exc:
            await update_okta_config(data=OktaTenantUpdate(client_id="other-client"), tenant_id=tenant_id, db=db)

        assert exc.value.status_code == 400
        assert "requires a new client secret" in exc.value.detail
        assert tenant.client_id == "client-id"
        db.commit.assert_not_awaited()

    async def test_blank_secret_is_400(self, sso, tenant_id):
        with pytest.raises(HTTPException) as exc:
            await update_okta_config(
                data=OktaTenantUpdate(client_secret="  "), tenant_id=tenant_id, db=_db(_okta_tenant())
            )

        assert exc.value.status_code == 400
        assert exc.value.detail == "A client secret is required"

    async def test_full_identity_change_with_secret(self, sso, tenant_id):
        tenant = _okta_tenant()
        new_domain = "other.okta.com"
        new_issuer = f"https://{new_domain}/oauth2/aus1"

        await update_okta_config(
            data=OktaTenantUpdate(
                domain=new_domain,
                issuer_url=new_issuer,
                client_id="new-client",
                client_secret="new-secret",
                authorization_server_id="aus1",
                enabled=True,
                jit_provisioning_enabled=True,
            ),
            tenant_id=tenant_id,
            db=_db(tenant),
        )

        assert tenant.domain == new_domain
        assert tenant.issuer_url == new_issuer
        assert tenant.client_id == "new-client"
        assert tenant.client_secret == "enc(new-secret)"
        assert tenant.authorization_server_id == "aus1"
        assert tenant.enabled == "true"
        assert tenant.jit_provisioning_enabled == "true"

    async def test_new_domain_must_match_existing_issuer(self, sso, tenant_id):
        with pytest.raises(HTTPException) as exc:
            await update_okta_config(
                data=OktaTenantUpdate(domain="other.okta.com", client_secret="s"),
                tenant_id=tenant_id,
                db=_db(_okta_tenant()),
            )

        assert exc.value.status_code == 400

    async def test_encryption_failure_is_500(self, sso, tenant_id, monkeypatch):
        monkeypatch.setattr(okta_sso, "encrypt_value", MagicMock(side_effect=RuntimeError("no key")))
        db = _db(_okta_tenant())

        with pytest.raises(HTTPException) as exc:
            await update_okta_config(data=OktaTenantUpdate(client_secret="new"), tenant_id=tenant_id, db=db)

        assert exc.value.status_code == 500
        assert exc.value.detail == "Failed to encrypt client secret"
        db.commit.assert_not_awaited()

    async def test_commit_failure_rolls_back(self, sso, tenant_id):
        db = _db(_okta_tenant())
        db.commit.side_effect = RuntimeError("db down")

        with pytest.raises(HTTPException) as exc:
            await update_okta_config(data=OktaTenantUpdate(enabled=True), tenant_id=tenant_id, db=db)

        assert exc.value.status_code == 500
        db.rollback.assert_awaited_once()

    def test_payload_domain_validator(self):
        assert OktaTenantUpdate(domain=None).domain is None
        assert OktaTenantUpdate(domain=DOMAIN).domain == DOMAIN


class TestDeleteConfig:
    async def test_deletes_config(self, tenant_id):
        tenant = _okta_tenant()
        db = _db(tenant)

        result = await delete_okta_config(tenant_id=tenant_id, db=db)

        assert result == {"success": True, "message": "Okta SSO configuration deleted successfully"}
        db.delete.assert_awaited_once_with(tenant)
        db.commit.assert_awaited_once()

    async def test_missing_config_is_404(self, tenant_id):
        db = _db(None)

        with pytest.raises(HTTPException) as exc:
            await delete_okta_config(tenant_id=tenant_id, db=db)

        assert exc.value.status_code == 404
        db.delete.assert_not_awaited()

    async def test_delete_failure_rolls_back(self, tenant_id):
        db = _db(_okta_tenant())
        db.delete.side_effect = RuntimeError("db down")

        with pytest.raises(HTTPException) as exc:
            await delete_okta_config(tenant_id=tenant_id, db=db)

        assert exc.value.status_code == 500
        db.rollback.assert_awaited_once()
