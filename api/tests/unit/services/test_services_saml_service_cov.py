"""Unit tests for the SAML SSO service (python3-saml, DB and Redis mocked)."""

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException

from src.services import saml_service as mod
from src.services.saml_service import (
    SAMLService,
    _first_value,
    _get_sp_base_url,
    _reject_replayed_assertion,
    _require_saml,
)

SETTINGS = "src.config.settings.settings"
REDIS = "src.config.redis.get_redis_async"


def _config(**overrides):
    values = {
        "tenant_id": uuid4(),
        "sp_entity_id": "https://sp.example.com/metadata",
        "acs_url": "https://sp.example.com/saml/acs",
        "idp_metadata_xml": None,
        "idp_metadata_url": "https://idp.example.com/metadata",
        "email_attribute": None,
        "name_attribute": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _db(config):
    result = MagicMock()
    result.scalar_one_or_none.return_value = config
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    return db


def _auth(**overrides):
    auth = MagicMock()
    auth.get_errors.return_value = []
    auth.is_authenticated.return_value = True
    auth.get_attributes.return_value = {}
    auth.get_nameid.return_value = "User@Example.com "
    for name, value in overrides.items():
        getattr(auth, name).return_value = value
    return auth


@pytest.fixture
def saml(monkeypatch):
    """Make the service believe python3-saml is installed and stub its classes."""
    auth_cls = MagicMock(name="OneLogin_Saml2_Auth")
    settings_cls = MagicMock(name="OneLogin_Saml2_Settings")
    monkeypatch.setattr(mod, "_SAML_AVAILABLE", True)
    monkeypatch.setattr(mod, "OneLogin_Saml2_Auth", auth_cls, raising=False)
    monkeypatch.setattr(mod, "OneLogin_Saml2_Settings", settings_cls, raising=False)
    monkeypatch.setattr(mod, "_get_sp_base_url", lambda: "https://sp.example.com")
    # IdP metadata download/parsing and the pending sign-in store are covered with the real
    # library in tests/unit/test_sec3_pass3_saml.py; here they are stand-ins.
    parse = MagicMock(name="_parse_idp_metadata", return_value={"entityId": "idp"})
    fetch = AsyncMock(name="_fetch_idp_metadata", return_value="<fetched/>")
    remember = AsyncMock(name="_remember_login_request", return_value="NONCE")
    consume = AsyncMock(name="_consume_login_request", return_value="REQ1")
    bound = MagicMock(name="_require_answer_to_request")
    monkeypatch.setattr(mod, "_parse_idp_metadata", parse)
    monkeypatch.setattr(mod, "_fetch_idp_metadata", fetch)
    monkeypatch.setattr(mod, "_remember_login_request", remember)
    monkeypatch.setattr(mod, "_consume_login_request", consume)
    monkeypatch.setattr(mod, "_require_answer_to_request", bound)
    return SimpleNamespace(
        auth_cls=auth_cls,
        settings_cls=settings_cls,
        parse=parse,
        fetch=fetch,
        remember=remember,
        consume=consume,
        bound=bound,
    )


class TestHelpers:
    def test_require_saml_raises_503_when_library_missing(self, monkeypatch):
        monkeypatch.setattr(mod, "_SAML_AVAILABLE", False)

        with pytest.raises(HTTPException) as exc:
            _require_saml()
        assert exc.value.status_code == 503

    def test_require_saml_passes_when_available(self, monkeypatch):
        monkeypatch.setattr(mod, "_SAML_AVAILABLE", True)

        assert _require_saml() is None

    def test_base_url_from_settings_strips_trailing_slash(self):
        with patch(SETTINGS, SimpleNamespace(app_base_url="https://app.example.com/")):
            assert _get_sp_base_url() == "https://app.example.com"

    def test_base_url_falls_back_to_env(self, monkeypatch):
        monkeypatch.setenv("APP_BASE_URL", "https://env.example.com/")
        with patch(SETTINGS, SimpleNamespace(app_base_url="")):
            assert _get_sp_base_url() == "https://env.example.com"

    def test_base_url_default_when_settings_broken(self, monkeypatch):
        monkeypatch.delenv("APP_BASE_URL", raising=False)
        with patch(SETTINGS, SimpleNamespace()):
            assert _get_sp_base_url() == "http://localhost:5001"

    @pytest.mark.parametrize(
        ("value", "expected"),
        [(None, None), ([], None), (["a", "b"], "a"), ("plain", "plain"), (42, "42")],
    )
    def test_first_value(self, value, expected):
        assert _first_value(value) == expected


class TestConfigLookup:
    async def test_get_saml_config_filters_active_tenant_config(self):
        config = _config()
        db = _db(config)

        assert await SAMLService.get_saml_config(db, config.tenant_id) is config
        where = str(db.execute.await_args.args[0]).split("WHERE")[1]
        assert "tenant_id" in where and "is_active IS true" in where

    async def test_get_saml_config_by_tenant_name_joins_tenant(self):
        db = _db(None)

        assert await SAMLService.get_saml_config_by_tenant_name(db, "acme") is None
        sql = str(db.execute.await_args.args[0])
        assert "JOIN tenants" in sql
        assert "tenants.name" in sql.split("WHERE")[1]


class TestGetSettings:
    async def test_remote_metadata_url(self, saml):
        config = _config()

        # The document is downloaded by load_settings; get_settings itself never fetches
        with pytest.raises(HTTPException) as exc:
            SAMLService.get_settings(config)
        assert exc.value.status_code == 500

        settings = await SAMLService.load_settings(config)

        saml.fetch.assert_awaited_once_with(config, refresh=False)
        saml.parse.assert_called_once_with("<fetched/>")
        assert settings["strict"] is True
        assert settings["sp"]["entityId"] == config.sp_entity_id
        assert settings["sp"]["assertionConsumerService"]["url"] == config.acs_url
        assert settings["sp"]["singleLogoutService"]["url"] == (
            f"https://sp.example.com/console/api/auth/saml/{config.tenant_id}/slo"
        )
        assert settings["security"]["wantAssertionsSigned"] is True
        # python3-saml is never asked to download anything itself
        assert "remote" not in settings
        assert settings["idp"] == {"entityId": "idp"}

    async def test_inline_metadata_xml_preferred(self, saml):
        config = _config(idp_metadata_xml="<xml/>")

        settings = await SAMLService.load_settings(config)

        assert settings["idp"] == {"entityId": "idp"}
        assert "remote" not in settings
        saml.parse.assert_called_once_with("<xml/>")
        saml.fetch.assert_not_awaited()
        assert SAMLService.get_settings(config)["idp"] == {"entityId": "idp"}

    def test_unusable_metadata_is_server_error(self, saml):
        saml.parse.side_effect = ValueError("the metadata has no signing certificate")

        with pytest.raises(HTTPException) as exc:
            SAMLService.get_settings(_config(idp_metadata_xml="<xml/>"))
        assert exc.value.status_code == 500
        assert "no signing certificate" in exc.value.detail

    def test_missing_idp_metadata_is_server_error(self, saml):
        with pytest.raises(HTTPException) as exc:
            SAMLService.get_settings(_config(idp_metadata_url=None))
        assert exc.value.status_code == 500

    def test_unavailable_library(self, monkeypatch):
        monkeypatch.setattr(mod, "_SAML_AVAILABLE", False)

        with pytest.raises(HTTPException) as exc:
            SAMLService.get_settings(_config())
        assert exc.value.status_code == 503


class TestInitiateSso:
    async def test_unconfigured_tenant_is_404(self, saml):
        with pytest.raises(HTTPException) as exc:
            await SAMLService.initiate_sso(_db(None), uuid4())
        assert exc.value.status_code == 404
        saml.auth_cls.assert_not_called()

    async def test_returns_login_redirect(self, saml):
        saml.auth_cls.return_value.login.return_value = "https://idp.example.com/sso?SAMLRequest=x"
        config = _config()

        saml.auth_cls.return_value.get_last_request_id.return_value = "REQ1"

        url, nonce = await SAMLService.initiate_sso(_db(config), config.tenant_id, relay_state="/dash")

        assert url == "https://idp.example.com/sso?SAMLRequest=x"
        # the request is remembered for the browser that receives the nonce
        assert nonce == "NONCE"
        saml.remember.assert_awaited_once_with(config.tenant_id, "REQ1")
        request_data = saml.auth_cls.call_args.args[0]
        assert request_data["http_host"] == "sp.example.com"
        assert request_data["https"] == "on"
        assert saml.auth_cls.call_args.kwargs["old_settings"]["sp"]["entityId"] == config.sp_entity_id
        saml.auth_cls.return_value.login.assert_called_once_with(return_to="/dash")


class TestProcessResponse:
    async def test_unconfigured_tenant_is_404(self, saml):
        with pytest.raises(HTTPException) as exc:
            await SAMLService.process_response(_db(None), uuid4(), "b64")
        assert exc.value.status_code == 404

    async def test_assertion_errors_are_401(self, saml):
        saml.auth_cls.return_value = _auth(get_errors=["invalid_response", "bad_sig"])
        config = _config()

        with pytest.raises(HTTPException) as exc:
            await SAMLService.process_response(_db(config), config.tenant_id, "b64")
        assert exc.value.status_code == 401
        assert exc.value.detail == "SAML assertion invalid: invalid_response, bad_sig"

    async def test_unauthenticated_is_401(self, saml):
        saml.auth_cls.return_value = _auth(is_authenticated=False)
        config = _config()

        with pytest.raises(HTTPException) as exc:
            await SAMLService.process_response(_db(config), config.tenant_id, "b64")
        assert exc.value.status_code == 401
        assert exc.value.detail == "SAML authentication failed"

    async def test_falls_back_to_name_id_and_local_part(self, saml):
        auth = _auth()
        saml.auth_cls.return_value = auth
        config = _config()

        with patch.object(mod, "_reject_replayed_assertion", AsyncMock()) as replay:
            result = await SAMLService.process_response(_db(config), config.tenant_id, "b64", login_nonce="NONCE")

        assert result == {"email": "user@example.com", "name": "User", "attributes": {}}
        replay.assert_awaited_once_with(config.tenant_id, auth)
        # validated as the answer to the request this browser's cookie selects
        saml.consume.assert_awaited_once_with(config.tenant_id, "NONCE")
        auth.process_response.assert_called_once_with(request_id="REQ1")
        saml.bound.assert_called_once_with(auth, "REQ1", config)
        request_data = saml.auth_cls.call_args.args[0]
        assert request_data["post_data"] == {"SAMLResponse": "b64"}
        # the URL the library compares the response's Destination with is the configured ACS
        assert (request_data["https"], request_data["http_host"], request_data["script_name"]) == (
            "on",
            "sp.example.com",
            "/saml/acs",
        )

    async def test_no_pending_sign_in_is_refused_before_parsing(self, saml):
        saml.consume.side_effect = HTTPException(status_code=400, detail="not started in this browser")
        config = _config()

        with pytest.raises(HTTPException) as exc:
            await SAMLService.process_response(_db(config), config.tenant_id, "b64")
        assert exc.value.status_code == 400
        saml.consume.assert_awaited_once_with(config.tenant_id, None)
        saml.auth_cls.assert_not_called()

    async def test_uses_configured_attributes(self, saml):
        attributes = {"mail": ["Ann@Example.com"], "cn": ["Ann Lee"]}
        saml.auth_cls.return_value = _auth(get_attributes=attributes, get_nameid=None)
        config = _config(email_attribute="mail", name_attribute="cn")

        with patch.object(mod, "_reject_replayed_assertion", AsyncMock()):
            result = await SAMLService.process_response(_db(config), config.tenant_id, "b64")

        assert result == {"email": "ann@example.com", "name": "Ann Lee", "attributes": attributes}

    async def test_missing_email_is_401(self, saml):
        saml.auth_cls.return_value = _auth(get_nameid=None)
        config = _config()

        with patch.object(mod, "_reject_replayed_assertion", AsyncMock()), pytest.raises(HTTPException) as exc:
            await SAMLService.process_response(_db(config), config.tenant_id, "b64")
        assert exc.value.status_code == 401
        assert "missing email attribute 'email'" in exc.value.detail


class TestGetOrCreateAccount:
    async def test_delegates_to_sso_provisioning(self):
        account = SimpleNamespace()
        db, tenant_id = MagicMock(), uuid4()
        with patch("src.services.sso.provisioning.resolve_sso_account", AsyncMock(return_value=account)) as resolve:
            result = await SAMLService.get_or_create_account(db, tenant_id, "a@b.c", "Ann", jit=True)

        assert result is account
        resolve.assert_awaited_once_with(db, tenant_id, "a@b.c", "Ann", jit=True, provider="SAML")

    async def test_refusal_becomes_403(self):
        with (
            patch(
                "src.services.sso.provisioning.resolve_sso_account",
                AsyncMock(side_effect=ValueError("not a member")),
            ),
            pytest.raises(HTTPException) as exc,
        ):
            await SAMLService.get_or_create_account(MagicMock(), uuid4(), "a@b.c", "Ann", jit=False)
        assert exc.value.status_code == 403
        assert exc.value.detail == "not a member"


class TestSpMetadata:
    async def test_unconfigured_tenant_is_404(self, saml):
        with pytest.raises(HTTPException) as exc:
            await SAMLService.get_sp_metadata(_db(None), uuid4())
        assert exc.value.status_code == 404

    async def test_returns_valid_metadata(self, saml):
        settings_obj = saml.settings_cls.return_value
        settings_obj.get_sp_metadata.return_value = "<md/>"
        settings_obj.validate_metadata.return_value = []
        config = _config()

        assert await SAMLService.get_sp_metadata(_db(config), config.tenant_id) == "<md/>"
        assert saml.settings_cls.call_args.kwargs["sp_validation_only"] is True
        settings_obj.validate_metadata.assert_called_once_with("<md/>")

    async def test_invalid_metadata_is_500(self, saml):
        settings_obj = saml.settings_cls.return_value
        settings_obj.validate_metadata.return_value = ["bad_xml"]
        config = _config()

        with pytest.raises(HTTPException) as exc:
            await SAMLService.get_sp_metadata(_db(config), config.tenant_id)
        assert exc.value.status_code == 500
        assert "bad_xml" in exc.value.detail


def _replay_auth(assertion_id="A1", message_id=None, not_on_or_after=None):
    auth = MagicMock()
    auth.get_last_assertion_id.return_value = assertion_id
    auth.get_last_message_id.return_value = message_id
    auth.get_last_assertion_not_on_or_after.return_value = not_on_or_after
    return auth


class TestReplayProtection:
    async def test_assertion_without_id_rejected(self):
        with pytest.raises(HTTPException) as exc:
            await _reject_replayed_assertion(uuid4(), _replay_auth(assertion_id=None))
        assert exc.value.status_code == 401
        assert exc.value.detail == "SAML assertion has no ID"

    async def test_first_use_is_remembered_with_default_ttl(self):
        redis = MagicMock()
        redis.set = AsyncMock(return_value=True)
        tenant_id = uuid4()

        with patch(REDIS, return_value=redis):
            assert await _reject_replayed_assertion(tenant_id, _replay_auth(None, message_id="M1")) is None

        redis.set.assert_awaited_once_with(f"saml_assertion_seen:{tenant_id}:M1", "1", nx=True, ex=3600)

    @pytest.mark.parametrize(("offset", "expected_ttl"), [(-500, 60), (10 * 24 * 3600, 24 * 3600)])
    async def test_ttl_is_clamped(self, offset, expected_ttl):
        redis = MagicMock()
        redis.set = AsyncMock(return_value=True)

        with patch(REDIS, return_value=redis):
            await _reject_replayed_assertion(uuid4(), _replay_auth(not_on_or_after=time.time() + offset))

        assert redis.set.await_args.kwargs["ex"] == expected_ttl

    async def test_replay_rejected(self):
        redis = MagicMock()
        redis.set = AsyncMock(return_value=None)

        with patch(REDIS, return_value=redis), pytest.raises(HTTPException) as exc:
            await _reject_replayed_assertion(uuid4(), _replay_auth())
        assert exc.value.status_code == 401
        assert exc.value.detail == "SAML assertion has already been used"

    async def test_fails_closed_when_redis_missing(self):
        with patch(REDIS, return_value=None), pytest.raises(HTTPException) as exc:
            await _reject_replayed_assertion(uuid4(), _replay_auth())
        assert exc.value.status_code == 503

    async def test_fails_closed_when_redis_errors(self):
        redis = MagicMock()
        redis.set = AsyncMock(side_effect=ConnectionError("down"))

        with patch(REDIS, return_value=redis), pytest.raises(HTTPException) as exc:
            await _reject_replayed_assertion(uuid4(), _replay_auth())
        assert exc.value.status_code == 503
