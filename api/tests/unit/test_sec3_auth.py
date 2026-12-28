"""Authentication and identity hardening: who may create or keep a login identity, who may end
or keep a session, and what a role change, a provisioning token or an optional token may do."""

import base64
import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pyotp
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.models.tenant import Account, AccountRole, AccountStatus, TenantAccountJoin
from src.services.auth_service import AuthService

pytestmark = pytest.mark.unit


def _result(one=None, many=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = one
    result.scalars.return_value.all.return_value = many or []
    result.scalars.return_value.first.return_value = (many or [None])[0]
    result.first.return_value = one
    return result


def _db(*results):
    """A session whose execute() returns the given results in order (then empty results)."""
    db = MagicMock()
    queue = list(results)
    db.execute = AsyncMock(side_effect=lambda *_a, **_k: queue.pop(0) if queue else _result())
    db.commit = AsyncMock()
    db.flush = AsyncMock()
    db.refresh = AsyncMock()
    db.rollback = AsyncMock()
    db.delete = AsyncMock()
    return db


class FakeRedis:
    """Just enough of the async Redis client for counters and single-use tokens."""

    def __init__(self):
        self.data: dict[str, object] = {}
        self.ttl: dict[str, int] = {}

    async def incr(self, key):
        self.data[key] = int(self.data.get(key, 0)) + 1
        return self.data[key]

    async def expire(self, key, seconds):
        self.ttl[key] = seconds

    async def delete(self, *keys):
        for key in keys:
            self.data.pop(key, None)

    async def setex(self, key, seconds, value):
        self.data[key] = value
        self.ttl[key] = seconds

    async def getdel(self, key):
        return self.data.pop(key, None)

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True


def _encrypted_totp_account(**overrides):
    """An account whose authenticator secret is stored the way enable_two_factor stores it: encrypted."""
    from src.services.agents.security import encrypt_value

    secret = pyotp.random_base32()
    values = {
        "id": uuid.uuid4(),
        "email": "user@example.com",
        "name": "User",
        "status": AccountStatus.ACTIVE,
        "password_hash": AuthService.hash_password("correct horse battery"),
        "two_factor_enabled": "true",
        "two_factor_secret": encrypt_value(secret),
        "totp_secret": secret,
        "last_login_ip": None,
        "last_login_at": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


# ---------------------------------------------------------------------------
# Social sign-in: no account under an address the provider did not verify
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("verified", [False, None, "false"])
async def test_social_signup_refused_for_unverified_provider_email(verified):
    from src.services.social_auth.account_linking_service import AccountLinkingService, UnverifiedProviderEmailError

    db = _db()  # no linked provider, no account with this email
    with pytest.raises(UnverifiedProviderEmailError):
        await AccountLinkingService.link_or_create_account(
            db, "microsoft", "attacker-oid", "victim@victimcorp.com", "Victim", {"email_verified": verified}
        )
    db.add.assert_not_called()


async def test_social_signup_still_works_for_a_verified_provider_email():
    from src.services.social_auth import account_linking_service as mod

    db = _db()
    with (
        patch.object(mod, "SubscriptionService", MagicMock(side_effect=RuntimeError("skip billing"))),
        patch.object(AuthService, "auto_assign_domain_tenant", AsyncMock()),
    ):
        account, _tenant, is_new = await mod.AccountLinkingService.link_or_create_account(
            db, "google", "g-1", "jane@example.com", "Jane", {"email_verified": True}
        )
    assert is_new and account.email == "jane@example.com" and account.email_verified_at
    assert account.status == AccountStatus.ACTIVE


def _social_callback_patches(social_auth, user_info, link):
    oauth = MagicMock()
    oauth.get_access_token = AsyncMock(return_value={"access_token": "provider-access"})
    oauth.get_user_info = AsyncMock(return_value=user_info)
    state = {"redirect_url": "https://app.example.com/signin"}
    return (
        patch.object(social_auth, "_get_oauth_state", AsyncMock(return_value=state)),
        patch.object(social_auth, "_browser_binding_error", return_value=None),
        patch.object(
            social_auth,
            "_get_provider_config",
            AsyncMock(return_value={"client_id": "c", "client_secret": "s", "redirect_uri": "r"}),
        ),
        patch.object(social_auth, "GoogleOAuth", return_value=oauth),
        patch.object(social_auth, "MicrosoftOAuth", return_value=oauth),
        patch.object(social_auth.AccountLinkingService, "link_or_create_account", link),
        patch.object(social_auth, "_complete_social_login", AsyncMock(return_value="done")),
    )


@pytest.mark.parametrize(("google_says", "expected"), [(True, True), (False, False)])
async def test_google_callback_passes_googles_own_verification_flag(google_says, expected):
    from src.controllers import social_auth

    link = AsyncMock(return_value=(SimpleNamespace(id=uuid.uuid4()), None, True))
    user_info = {"id": "g-1", "email": "jane@example.com", "name": "Jane", "verified_email": google_says}
    patches = _social_callback_patches(social_auth, user_info, link)
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6]:
        await social_auth.google_callback(request=MagicMock(), code="c", state="s", db=AsyncMock())
    assert link.await_args.kwargs["provider_data"]["email_verified"] is expected


async def test_microsoft_callback_reports_unverified_email_instead_of_signing_in():
    from src.controllers import social_auth
    from src.services.social_auth.account_linking_service import UnverifiedProviderEmailError

    link = AsyncMock(side_effect=UnverifiedProviderEmailError("Microsoft did not confirm that you own x"))
    user_info = {"id": "m-1", "mail": "victim@victimcorp.com", "displayName": "V"}
    patches = _social_callback_patches(social_auth, user_info, link)
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6] as complete:
        response = await social_auth.microsoft_callback(request=MagicMock(), code="c", state="s", db=AsyncMock())
    assert response.status_code == 302
    assert "login=error" in response.headers["location"] and "code=email_not_verified" in response.headers["location"]
    assert link.await_args.kwargs["provider_data"]["email_verified"] is False
    complete.assert_not_awaited()


async def test_password_reset_removes_social_links_the_provider_never_verified():
    account = SimpleNamespace(
        id=uuid.uuid4(),
        status="ACTIVE",
        email="Victim@VictimCorp.com",
        auth_provider="local",
        reset_token="hash",
        reset_token_expires_at=(datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
        password_history=[],
        password_hash=None,
        auth_version=0,
        email_verified_at=None,
    )
    attacker = SimpleNamespace(
        provider="microsoft", provider_email="victim@victimcorp.com", provider_metadata={"email_verified": False}
    )
    legacy = SimpleNamespace(
        provider="google", provider_email="victim@victimcorp.com", provider_metadata={"picture": "p"}
    )
    other_address = SimpleNamespace(
        provider="apple", provider_email="someone@else.com", provider_metadata={"email_verified": True}
    )
    owner = SimpleNamespace(
        provider="google", provider_email="victim@victimcorp.com", provider_metadata={"email_verified": True}
    )
    db = _db(_result(one=account), _result(many=[attacker, legacy, other_address, owner]))

    with patch("src.services.security.token_blacklist.TokenBlacklistService") as blacklist:
        blacklist.return_value.blacklist_all_account_tokens.return_value = True
        assert await AuthService.reset_password(db, "tok", "N3w!Passw0rd#xyz") is account

    deleted = [call.args[0] for call in db.delete.await_args_list]
    assert deleted == [attacker, legacy, other_address]  # the link whose provider verified this address stays
    blacklist.return_value.blacklist_all_account_tokens.assert_called_once_with(account.id)
    assert account.auth_version == 1


async def test_returning_social_login_records_the_verified_address_on_its_link():
    from src.services.social_auth.account_linking_service import AccountLinkingService

    link = SimpleNamespace(last_used_at=None, provider_email="old@x.com", provider_metadata={"picture": "p"})
    db = _db(_result(one=link))
    await AccountLinkingService.update_last_login(db, "google", "g-1", verified_email="jane@example.com")
    assert link.provider_email == "jane@example.com"
    assert link.provider_metadata == {"picture": "p", "email_verified": True}


async def test_social_sign_in_is_not_attached_to_a_scim_provisioned_account():
    from src.services.social_auth.account_linking_service import AccountLinkingService

    scim_account = SimpleNamespace(id=uuid.uuid4(), email="emp@corp.com", password_hash=None, auth_provider="scim")
    db = _db(_result(one=None), _result(one=scim_account), _result(many=[]))
    with (
        patch.object(AccountLinkingService, "link_provider_to_account", AsyncMock()) as link,
        pytest.raises(ValueError, match="already exists"),
    ):
        await AccountLinkingService.link_or_create_account(
            db, "google", "g-9", "emp@corp.com", "Emp", {"email_verified": True}
        )
    link.assert_not_awaited()


# ---------------------------------------------------------------------------
# SAML single logout: only a LogoutRequest signed by the tenant's IdP ends sessions
# ---------------------------------------------------------------------------

_SIGNATURE = (
    '<ds:Signature xmlns:ds="http://www.w3.org/2000/09/xmldsig#"><ds:SignedInfo>'
    '<ds:CanonicalizationMethod Algorithm="http://www.w3.org/2001/10/xml-exc-c14n#"/>'
    '<ds:SignatureMethod Algorithm="http://www.w3.org/2001/04/xmldsig-more#rsa-sha256"/>'
    '<ds:Reference URI="#{ref}"><ds:Transforms>'
    '<ds:Transform Algorithm="http://www.w3.org/2000/09/xmldsig#enveloped-signature"/></ds:Transforms>'
    '<ds:DigestMethod Algorithm="http://www.w3.org/2001/04/xmlenc#sha256"/><ds:DigestValue>AAAA</ds:DigestValue>'
    "</ds:Reference></ds:SignedInfo><ds:SignatureValue>AAAA</ds:SignatureValue></ds:Signature>"
)
_IDP_ENTITY = "https://idp.example/metadata"


def _logout_request(name_id="owner@victim.com", issuer=_IDP_ENTITY, signature_ref=None) -> str:
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    signature = _SIGNATURE.replace("{ref}", signature_ref) if signature_ref else ""
    xml = (
        '<samlp:LogoutRequest xmlns:samlp="urn:oasis:names:tc:SAML:2.0:protocol" '
        f'xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion" ID="_req1" Version="2.0" IssueInstant="{now}">'
        f"<saml:Issuer>{issuer}</saml:Issuer>{signature}<saml:NameID>{name_id}</saml:NameID></samlp:LogoutRequest>"
    )
    return base64.b64encode(xml.encode()).decode()


def _saml_settings(tenant_id) -> dict:
    return {
        "strict": True,
        "debug": False,
        "sp": {
            "entityId": "https://sp.example/metadata",
            "assertionConsumerService": {
                "url": "https://sp.example/acs",
                "binding": "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST",
            },
            "singleLogoutService": {
                "url": f"http://localhost:5001/console/api/auth/saml/{tenant_id}/slo",
                "binding": "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect",
            },
            "NameIDFormat": "urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress",
            "x509cert": "",
            "privateKey": "",
        },
        "idp": {
            "entityId": _IDP_ENTITY,
            "singleSignOnService": {
                "url": "https://idp.example/sso",
                "binding": "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect",
            },
            "x509cert": "MIIBfake",
        },
        "security": {"wantMessagesSigned": False, "wantAssertionsSigned": True},
    }


@pytest.fixture(autouse=True)
def real_saml_library():
    """Other test packages replace python3-saml with mocks for the whole run; the logout
    checks below must run against the real parser, so load it for the duration of a test."""
    import importlib
    import sys

    from src.services import saml_service as mod

    stubbed = {name: module for name, module in sys.modules.items() if name.split(".")[0] == "onelogin"}
    if not any(isinstance(module, MagicMock) for module in stubbed.values()):
        yield
        return
    for name in stubbed:
        del sys.modules[name]
    try:
        settings_cls = importlib.import_module("onelogin.saml2.settings").OneLogin_Saml2_Settings
        with patch.object(mod, "OneLogin_Saml2_Settings", settings_cls), patch.object(mod, "_SAML_AVAILABLE", True):
            yield
    finally:
        for name in [n for n in sys.modules if n.split(".")[0] == "onelogin"]:
            del sys.modules[name]
        sys.modules.update(stubbed)


async def _verify_logout(saml_request, *, signature_valid, configured=True, redis=None):
    """Run the real validation; only the cryptographic check itself (xmlsec) is stubbed."""
    from src.services import saml_service as mod

    tenant_id = uuid.uuid4()
    config = SimpleNamespace(tenant_id=tenant_id) if configured else None
    with (
        patch.object(mod.SAMLService, "get_saml_config", AsyncMock(return_value=config)),
        patch.object(mod.SAMLService, "get_settings", return_value=_saml_settings(tenant_id)),
        patch("onelogin.saml2.utils.OneLogin_Saml2_Utils.validate_sign", return_value=signature_valid) as validate,
        patch("src.config.redis.get_redis_async", return_value=redis or FakeRedis()),
    ):
        try:
            return await mod.SAMLService.verify_logout_request(AsyncMock(), tenant_id, saml_request), validate
        except HTTPException as exc:
            return exc, validate


async def test_slo_accepts_a_logout_request_signed_by_the_tenants_idp():
    name_id, validate = await _verify_logout(_logout_request(signature_ref="_req1"), signature_valid=True)
    assert name_id == "owner@victim.com"
    # The IdP certificate from the tenant's config is what the signature is checked against
    assert "MIIBfake" in validate.call_args.kwargs["cert"]
    assert validate.call_args.kwargs["xpath"] == "/samlp:LogoutRequest/ds:Signature"


@pytest.mark.parametrize(
    ("request_kwargs", "signature_valid"),
    [
        ({}, True),  # no signature at all: the attack (a bare NameID)
        ({"signature_ref": "_req1"}, False),  # signed with a key that is not the IdP's
        ({"signature_ref": "_other"}, True),  # a signature that covers some other element
        ({"signature_ref": "_req1", "issuer": "https://evil.example/metadata"}, True),  # wrong IdP
    ],
    ids=["unsigned", "bad-signature", "signature-wrapping", "foreign-issuer"],
)
async def test_slo_refuses_logout_requests_not_signed_by_the_idp(request_kwargs, signature_valid):
    outcome, _ = await _verify_logout(_logout_request(**request_kwargs), signature_valid=signature_valid)
    assert isinstance(outcome, HTTPException) and outcome.status_code == 401


async def test_slo_refuses_garbage_and_replays():
    garbage = base64.b64encode(b"<NameID>owner@victim.com</NameID>").decode()
    outcome, _ = await _verify_logout(garbage, signature_valid=True)
    assert isinstance(outcome, HTTPException) and outcome.status_code == 401

    redis = FakeRedis()
    signed = _logout_request(signature_ref="_req1")
    first, _ = await _verify_logout(signed, signature_valid=True, redis=redis)
    assert first == "owner@victim.com"
    # Same tenant id is needed for the replay key, so replay through one patched context
    from src.services import saml_service as mod

    tenant_id = uuid.uuid4()
    with patch("src.config.redis.get_redis_async", return_value=redis):
        await mod._reject_replayed_logout_request(tenant_id, "_req1")
        with pytest.raises(HTTPException) as exc:
            await mod._reject_replayed_logout_request(tenant_id, "_req1")
    assert exc.value.status_code == 401


async def test_slo_without_saml_config_is_refused_before_any_side_effect():
    from src.controllers.console import saml_sso

    with (
        patch.object(saml_sso.SAMLService, "get_saml_config", AsyncMock(return_value=None)),
        patch.object(saml_sso.SessionService, "revoke_session", AsyncMock()) as revoke,
        pytest.raises(HTTPException) as exc,
    ):
        await saml_sso.saml_slo(
            tenant_id=str(uuid.uuid4()), SAMLResponse=None, SAMLRequest=_logout_request(), db=AsyncMock()
        )
    assert exc.value.status_code == 404
    revoke.assert_not_awaited()


async def test_slo_endpoint_revokes_only_after_the_signature_check():
    from src.controllers.console import saml_sso

    member = SimpleNamespace(id=uuid.uuid4())
    db = _db(_result(one=member))
    refused = HTTPException(status_code=401, detail="not signed")
    with (
        patch.object(saml_sso.SAMLService, "get_saml_config", AsyncMock(return_value=SimpleNamespace())),
        patch.object(saml_sso.SAMLService, "verify_logout_request", AsyncMock(side_effect=refused)),
        patch.object(saml_sso.SessionService, "revoke_session", AsyncMock()) as revoke,
    ):
        with pytest.raises(HTTPException) as exc:
            await saml_sso.saml_slo(tenant_id=str(uuid.uuid4()), SAMLResponse=None, SAMLRequest="x", db=db)
        assert exc.value.status_code == 401
        revoke.assert_not_awaited()

    with (
        patch.object(saml_sso.SAMLService, "get_saml_config", AsyncMock(return_value=SimpleNamespace())),
        patch.object(saml_sso.SAMLService, "verify_logout_request", AsyncMock(return_value="owner@victim.com")),
        patch.object(saml_sso.SessionService, "revoke_session", AsyncMock()) as revoke,
    ):
        response = await saml_sso.saml_slo(tenant_id=str(uuid.uuid4()), SAMLResponse=None, SAMLRequest="x", db=db)
    assert response.status_code == 302
    revoke.assert_awaited_once_with(db, account_id=member.id)


# ---------------------------------------------------------------------------
# Password change: every earlier session stops working; this browser gets a new one
# ---------------------------------------------------------------------------


async def test_password_change_revokes_all_sessions():
    import bcrypt

    from src.services.profile.profile_service import ProfileService

    old_hash = bcrypt.hashpw(b"old-password", bcrypt.gensalt(rounds=4)).decode()
    account = SimpleNamespace(id=uuid.uuid4(), password_hash=old_hash, password_history=[], auth_version=7)
    db = _db(_result(one=account))

    with (
        patch("src.config.redis.get_redis_async", return_value=FakeRedis()),
        patch("src.services.security.token_blacklist.TokenBlacklistService") as blacklist,
    ):
        blacklist.return_value.blacklist_all_account_tokens.return_value = True
        assert await ProfileService(db).change_password(account.id, "old-password", "N3w!Passw0rd#xyz") == (True, None)

    assert account.auth_version == 8  # tokens carrying the old version are refused
    blacklist.return_value.blacklist_all_account_tokens.assert_called_once_with(account.id)
    db.commit.assert_awaited_once()


async def test_password_change_fails_when_sessions_cannot_be_revoked():
    import bcrypt

    from src.services.profile.profile_service import ProfileService

    old_hash = bcrypt.hashpw(b"old-password", bcrypt.gensalt(rounds=4)).decode()
    account = SimpleNamespace(id=uuid.uuid4(), password_hash=old_hash, password_history=[], auth_version=0)
    db = _db(_result(one=account))

    with (
        patch("src.config.redis.get_redis_async", return_value=FakeRedis()),
        patch("src.services.security.token_blacklist.TokenBlacklistService") as blacklist,
    ):
        blacklist.return_value.blacklist_all_account_tokens.return_value = False
        ok, _reason = await ProfileService(db).change_password(account.id, "old-password", "N3w!Passw0rd#xyz")

    assert ok is False
    db.commit.assert_not_awaited()
    db.rollback.assert_awaited_once()


def _profile_client(account, db, token_payload=None):
    from src.controllers import profiles
    from src.core.database import get_async_db
    from src.middleware.auth_middleware import get_current_account, get_token_payload, require_unpinned_session

    app = FastAPI()
    app.include_router(profiles.router)

    async def _get_db():
        yield db

    app.dependency_overrides[get_async_db] = _get_db
    app.dependency_overrides[get_current_account] = lambda: account
    app.dependency_overrides[require_unpinned_session] = lambda: None
    app.dependency_overrides[get_token_payload] = lambda: token_payload or {"fid": "family-1"}
    profiles._2fa_attempts.clear()
    return TestClient(app)


def test_password_change_keeps_this_browser_signed_in_with_a_new_session():
    from src.controllers import profiles
    from src.services.session_service import SessionService

    tenant_id = uuid.uuid4()
    account = SimpleNamespace(id=uuid.uuid4())
    db = _db(_result(one=account))
    service = MagicMock()
    service.change_password = AsyncMock(return_value=(True, None))
    session = {"access_token": "new-access", "refresh_token": "new-refresh"}
    with (
        patch.object(profiles, "ProfileService", return_value=service),
        patch.object(SessionService, "create_session", AsyncMock(return_value=session)) as create_session,
    ):
        client = _profile_client(account, db, {"fid": "old-family", "tenant_id": str(tenant_id)})
        resp = client.post(
            "/profile/me/password", json={"current_password": "old-password", "new_password": "N3w!Passw0rd#xyz"}
        )

    assert resp.status_code == 204
    cookie = resp.headers["set-cookie"]
    assert "refresh_token=new-refresh" in cookie and "HttpOnly" in cookie
    assert "Path=/console/api/auth/refresh" in cookie
    assert create_session.await_args.args[1] is account and create_session.await_args.args[2] == tenant_id


def test_failed_password_change_opens_no_session():
    from src.controllers import profiles
    from src.services.session_service import SessionService

    service = MagicMock()
    service.change_password = AsyncMock(return_value=(False, "Current password is incorrect"))
    with (
        patch.object(profiles, "ProfileService", return_value=service),
        patch.object(SessionService, "create_session", AsyncMock()) as create_session,
    ):
        resp = _profile_client(SimpleNamespace(id=uuid.uuid4()), _db()).post(
            "/profile/me/password", json={"current_password": "wrong", "new_password": "N3w!Passw0rd#xyz"}
        )
    assert resp.status_code == 400
    assert "set-cookie" not in resp.headers
    create_session.assert_not_awaited()


# ---------------------------------------------------------------------------
# SCIM: an admin's provisioning token cannot remove or suspend an owner
# ---------------------------------------------------------------------------


def _scim_row(role):
    account = SimpleNamespace(
        id=uuid.uuid4(), email="m@corp.com", name="M", status=AccountStatus.ACTIVE, created_at=None, updated_at=None
    )
    profile = SimpleNamespace(display_name="M", role=role.value, membership_attributes=None)
    membership = SimpleNamespace(role=role, role_id=None, custom_permissions=None, invited_by=None, joined_at=None)
    return account, profile, membership


@pytest.mark.parametrize("operation", ["delete", "patch", "put"])
async def test_scim_cannot_deprovision_an_owner(operation):
    from src.services import scim_service

    row = _scim_row(AccountRole.OWNER)
    db = _db()
    with (
        patch.object(scim_service, "_locked_resource", AsyncMock(return_value=row)),
        pytest.raises(ValueError, match="owners cannot be deactivated or removed"),
    ):
        if operation == "delete":
            await scim_service.delete_user(db, uuid.uuid4(), str(row[0].id))
        elif operation == "patch":
            await scim_service.patch_user(
                db, uuid.uuid4(), str(row[0].id), [{"op": "replace", "value": {"active": False}}]
            )
        else:
            await scim_service.update_user(
                db, uuid.uuid4(), str(row[0].id), {"userName": "m@corp.com", "active": False}
            )
    db.delete.assert_not_awaited()
    db.commit.assert_not_awaited()


@pytest.mark.parametrize("role", [AccountRole.NORMAL, AccountRole.EDITOR, AccountRole.ADMIN])
async def test_scim_still_deprovisions_other_members(role):
    from src.services import scim_service

    row = _scim_row(role)
    db = _db()
    with patch.object(scim_service, "_locked_resource", AsyncMock(return_value=row)):
        assert await scim_service.delete_user(db, uuid.uuid4(), str(row[0].id)) is True
    assert row[2] in [call.args[0] for call in db.delete.await_args_list]

    row = _scim_row(role)
    db = _db()
    with patch.object(scim_service, "_locked_resource", AsyncMock(return_value=row)):
        resource = await scim_service.patch_user(
            db, uuid.uuid4(), str(row[0].id), [{"op": "replace", "value": {"active": False}}]
        )
    assert resource["active"] is False
    db.delete.assert_awaited_once_with(row[2])


def test_scim_delete_route_answers_400_for_an_owner():
    from src.controllers import scim
    from src.core.database import get_async_db

    app = FastAPI()
    app.include_router(scim.scim_router)
    app.dependency_overrides[scim.get_scim_tenant] = lambda: uuid.uuid4()

    async def _get_db():
        yield AsyncMock()

    app.dependency_overrides[get_async_db] = _get_db
    refusal = ValueError("Workspace owners cannot be deactivated or removed through SCIM")
    with patch.object(scim.scim_service, "delete_user", AsyncMock(side_effect=refusal)):
        resp = TestClient(app).delete(f"/scim/v2/Users/{uuid.uuid4()}")
    assert resp.status_code == 400 and "owners" in resp.json()["detail"]


# ---------------------------------------------------------------------------
# Role changes keep role_id (what permission checks read) in step with role
# ---------------------------------------------------------------------------


async def test_system_role_lookup_maps_membership_roles():
    from src.services.team.team_service import system_role_id_for

    role_id = uuid.uuid4()
    for role in (AccountRole.ADMIN, "admin", "ADMIN", "member", AccountRole.NORMAL, "owner", "EDITOR"):
        db = _db(_result(one=role_id))
        assert await system_role_id_for(db, role) == role_id
        db.execute.assert_awaited_once()
    db = _db()
    assert await system_role_id_for(db, "emperor") is None
    db.execute.assert_not_awaited()


async def test_demotion_replaces_the_old_roles_permissions():
    from src.services.team import team_service as mod

    owner_role_id, admin_role_id = uuid.uuid4(), uuid.uuid4()
    member = SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        account_id=uuid.uuid4(),
        role=AccountRole.OWNER,
        role_id=owner_role_id,  # set when the workspace was created
        custom_permissions=None,
        invited_by=None,
        joined_at=None,
        created_at=None,
        account=SimpleNamespace(name="Old Owner", email="old@corp.com", avatar_url=None),
    )
    db = _db(_result(one=member))
    service = mod.TeamService(db)
    lookups = {"ADMIN": admin_role_id, "NORMAL": None}
    with (
        patch.object(service, "_authorize_member_change", AsyncMock()),
        patch.object(mod, "system_role_id_for", AsyncMock(side_effect=lambda _db, role: lookups[role])),
    ):
        await service.update_team_member(member.tenant_id, str(member.account_id), role="ADMIN", actor_id=uuid.uuid4())
        assert (member.role, member.role_id) == ("ADMIN", admin_role_id)

        db.execute = AsyncMock(return_value=_result(one=member))
        await service.update_team_member(member.tenant_id, str(member.account_id), role="NORMAL", actor_id=uuid.uuid4())
    # A plain member holds no role-based permissions: the owner role is gone
    assert (member.role, member.role_id) == ("NORMAL", None)


async def test_accepted_invitation_gets_the_role_id_of_its_role():
    from src.services.team import team_service as mod

    admin_role_id = uuid.uuid4()
    account = SimpleNamespace(id=uuid.uuid4(), email="new@corp.com", name="New", avatar_url=None)
    invitation = SimpleNamespace(
        tenant_id=uuid.uuid4(), email="new@corp.com", role=AccountRole.ADMIN, invited_by=uuid.uuid4(), status=None
    )
    db = _db(_result(one=invitation), _result(one=account), _result(one=None))
    with patch.object(mod, "system_role_id_for", AsyncMock(return_value=admin_role_id)) as lookup:
        await mod.TeamService(db).accept_invitation("token", str(account.id))

    membership = db.add.call_args.args[0]
    assert isinstance(membership, TenantAccountJoin)
    assert (membership.role, membership.role_id) == (AccountRole.ADMIN, admin_role_id)
    lookup.assert_awaited_once_with(db, AccountRole.ADMIN)


async def test_social_signup_owner_gets_the_owner_role_id():
    from src.services.social_auth import account_linking_service as mod

    owner_role_id = uuid.uuid4()
    db = _db()
    with (
        patch("src.services.team.team_service.system_role_id_for", AsyncMock(return_value=owner_role_id)),
        patch.object(mod, "SubscriptionService", MagicMock(side_effect=RuntimeError("skip billing"))),
        patch.object(AuthService, "auto_assign_domain_tenant", AsyncMock()),
    ):
        await mod.AccountLinkingService.create_account_from_provider(
            db, "google", "g-1", "jane@example.com", "Jane", {"email_verified": True}
        )
    membership = next(c.args[0] for c in db.add.call_args_list if isinstance(c.args[0], TenantAccountJoin))
    assert (membership.role, membership.role_id) == (AccountRole.OWNER, owner_role_id)


# ---------------------------------------------------------------------------
# Tenant SSO: the state is bound to the browser that started the sign-in
# ---------------------------------------------------------------------------


async def test_oidc_login_binds_the_state_to_a_browser_cookie():
    from src.controllers import oidc_sso

    tenant_id = uuid.uuid4()
    store = AsyncMock()
    service = MagicMock()
    service.get_authorization_url = AsyncMock(return_value="https://idp.example/authorize?state=x")
    with (
        patch.object(oidc_sso, "_get_oidc_config", AsyncMock(return_value=SimpleNamespace(is_enabled=True))),
        patch.object(oidc_sso, "_store_oidc_state", store),
        patch.object(oidc_sso, "OIDCSSOService", return_value=service),
        patch("src.utils.config_helper.get_app_base_url", AsyncMock(return_value="https://api.example.com")),
    ):
        response = await oidc_sso.oidc_login(tenant_id=str(tenant_id), redirect_url=None, db=AsyncMock())

    cookie = response.headers["set-cookie"]
    nonce = cookie.split("sso_login_nonce_oidc=")[1].split(";")[0]
    assert "HttpOnly" in cookie and "Path=/api/v1/sso" in cookie
    assert store.await_args.args[1]["nonce_hash"] == hashlib.sha256(nonce.encode()).hexdigest()


@pytest.mark.parametrize("cookies", [{}, {"sso_login_nonce_oidc": "someone-elses-nonce"}])
async def test_oidc_callback_from_another_browser_is_refused_before_the_code_exchange(cookies):
    from src.controllers import oidc_sso

    state = {
        "tenant_id": str(uuid.uuid4()),
        "redirect_url": "https://app.example.com/dashboard",
        "nonce_hash": hashlib.sha256(b"the-real-nonce").hexdigest(),
    }
    with (
        patch.object(oidc_sso, "_consume_oidc_state", AsyncMock(return_value=state)),
        patch.object(oidc_sso, "_get_oidc_config", AsyncMock()) as get_config,
        patch.object(oidc_sso, "OIDCSSOService") as service,
        patch.object(oidc_sso.SessionService, "create_session", AsyncMock()) as create_session,
        pytest.raises(HTTPException) as exc,
    ):
        await oidc_sso.oidc_callback(request=SimpleNamespace(cookies=cookies), code="c", state="s", db=AsyncMock())

    assert exc.value.status_code == 400
    get_config.assert_not_awaited()
    service.assert_not_called()
    create_session.assert_not_awaited()


def test_sso_state_binding_accepts_only_the_browser_that_started():
    from src.controllers.oidc_sso import login_started_in_this_browser, new_login_nonce

    nonce, nonce_hash = new_login_nonce()
    state = {"nonce_hash": nonce_hash}
    assert login_started_in_this_browser(SimpleNamespace(cookies={"sso_login_nonce_oidc": nonce}), state, "oidc")
    assert not login_started_in_this_browser(SimpleNamespace(cookies={"sso_login_nonce_okta": nonce}), state, "oidc")
    assert not login_started_in_this_browser(SimpleNamespace(cookies={}), state, "oidc")
    # A state stored without a nonce (older or forged) never passes
    assert not login_started_in_this_browser(SimpleNamespace(cookies={"sso_login_nonce_oidc": nonce}), {}, "oidc")


async def test_okta_redirect_is_checked_against_the_platform_url_not_the_tenants_own():
    from src.controllers import okta_sso

    tenant_id = uuid.uuid4()
    okta_tenant = SimpleNamespace(
        domain="acme.okta.com",
        issuer_url="https://acme.okta.com",
        client_id="cid",
        client_secret="enc",
        authorization_server_id=None,
    )

    async def base_url(_db, tenant=None):
        # A tenant can store its own "app base URL"; only the platform's (no tenant) is trusted
        return "https://evil.example" if tenant else "https://app.example.com"

    store = AsyncMock()
    sso = MagicMock()
    sso.get_oidc_authorization_url.return_value = "https://acme.okta.com/authorize"
    with (
        patch.object(okta_sso, "get_app_base_url", base_url),
        patch.object(okta_sso, "decrypt_value", return_value="secret"),
        patch.object(okta_sso, "OktaSSOService", return_value=sso),
        patch.object(okta_sso, "_store_okta_state", store),
    ):
        await okta_sso.okta_login(
            tenant_id=str(tenant_id), redirect_url="https://evil.example/phish", db=_db(_result(one=okta_tenant))
        )
        assert store.await_args.args[1]["redirect_url"] == "https://app.example.com/dashboard"

        await okta_sso.okta_login(
            tenant_id=str(tenant_id), redirect_url="https://app.example.com/agents", db=_db(_result(one=okta_tenant))
        )
        assert store.await_args.args[1]["redirect_url"] == "https://app.example.com/agents"


# ---------------------------------------------------------------------------
# Provisioning (SCIM / SSO just-in-time): no global account for an arbitrary address
# ---------------------------------------------------------------------------


def _member(email, verified=True, status=AccountStatus.ACTIVE):
    return SimpleNamespace(
        email=email, email_verified_at="2025-01-01T00:00:00+00:00" if verified else None, status=status
    )


@pytest.mark.parametrize(
    ("email", "privileged_members", "expected"),
    [
        ("new.hire@corp.com", [_member("owner@corp.com")], True),
        ("ceo@victimcorp.com", [_member("attacker@corp.com")], False),  # someone else's domain
        ("ceo@victimcorp.com", [_member("squatter@victimcorp.com", verified=False)], False),  # unproven address
        ("someone@gmail.com", [_member("attacker@gmail.com")], False),  # public mailbox provider
        ("new.hire@corp.com", [], False),
    ],
    ids=["own-domain", "foreign-domain", "unverified-owner", "public-domain", "no-privileged-member"],
)
async def test_workspace_only_vouches_for_a_domain_its_owner_or_admin_proved(email, privileged_members, expected):
    from src.services.sso.provisioning import tenant_vouches_for_email

    db = _db(_result(many=privileged_members))
    assert await tenant_vouches_for_email(db, uuid.uuid4(), email) is expected


async def test_scim_cannot_create_an_account_for_an_unproven_address():
    from src.services import scim_service
    from src.services.sso.provisioning import UNPROVEN_DOMAIN_MESSAGE

    db = _db(_result(one=None))  # no account with this email yet
    with (
        patch.object(scim_service, "tenant_vouches_for_email", AsyncMock(return_value=False)),
        pytest.raises(ValueError) as exc,
    ):
        await scim_service.create_user(db, uuid.uuid4(), {"userName": "ceo@victimcorp.com"})
    assert str(exc.value) == UNPROVEN_DOMAIN_MESSAGE
    db.add.assert_not_called()


async def test_scim_creates_accounts_on_the_workspaces_own_domain():
    from src.services import scim_service

    tenant_id = uuid.uuid4()
    db = _db(_result(one=None))
    with (
        patch.object(scim_service, "tenant_vouches_for_email", AsyncMock(return_value=True)) as vouches,
        patch.object(scim_service, "enforce_seat_limit", AsyncMock()),
        patch.object(scim_service, "system_role_id_for", AsyncMock(return_value=None)),
    ):
        resource = await scim_service.create_user(db, tenant_id, {"userName": "New.Hire@corp.com"})
    assert resource["userName"] == "new.hire@corp.com" and resource["active"] is True
    vouches.assert_awaited_once_with(db, tenant_id, "new.hire@corp.com")


async def test_sso_jit_cannot_create_an_account_for_an_unproven_address():
    from src.services.sso import provisioning

    db = _db(_result(one=None))
    with (
        patch.object(provisioning, "tenant_vouches_for_email", AsyncMock(return_value=False)),
        pytest.raises(ValueError) as exc,
    ):
        await provisioning.resolve_sso_account(db, uuid.uuid4(), "ceo@victimcorp.com", "CEO", jit=True, provider="OIDC")
    assert str(exc.value) == provisioning.UNPROVEN_DOMAIN_MESSAGE
    db.add.assert_not_called()


@pytest.mark.parametrize("memberships_left", [True, False])
async def test_scim_account_can_be_reclaimed_by_reset_once_no_workspace_provisions_it(memberships_left):
    account = SimpleNamespace(id=uuid.uuid4(), auth_provider="scim", reset_token=None, reset_token_expires_at=None)
    db = _db(_result(one=account), _result(one=uuid.uuid4() if memberships_left else None), _result(one=None))
    if memberships_left:
        # refused like an unknown address, so the answer does not reveal the account
        assert await AuthService.request_password_reset(db, "emp@corp.com") is None
        assert account.reset_token is None
    else:
        returned, token = await AuthService.request_password_reset(db, "emp@corp.com")
        assert returned is account and account.reset_token == AuthService.hash_token(token)


# ---------------------------------------------------------------------------
# Provisioning respects the plan's seat limit
# ---------------------------------------------------------------------------


async def test_scim_and_jit_provisioning_stop_at_the_seat_limit():
    from src.services import scim_service
    from src.services.sso import provisioning

    full = ValueError("Team member limit reached. Your plan allows 3 team members.")
    db = _db(_result(one=None))
    with (
        patch.object(scim_service, "tenant_vouches_for_email", AsyncMock(return_value=True)),
        patch.object(scim_service, "enforce_seat_limit", AsyncMock(side_effect=full)),
        pytest.raises(ValueError, match="limit reached"),
    ):
        await scim_service.create_user(db, uuid.uuid4(), {"userName": "fourth@corp.com"})
    db.add.assert_not_called()

    db = _db(_result(one=None))
    with (
        patch.object(provisioning, "tenant_vouches_for_email", AsyncMock(return_value=True)),
        patch.object(provisioning, "enforce_seat_limit", AsyncMock(side_effect=full)),
        pytest.raises(ValueError, match="limit reached"),
    ):
        await provisioning.resolve_sso_account(db, uuid.uuid4(), "fourth@corp.com", "F", jit=True, provider="SAML")
    db.add.assert_not_called()

    # Re-activating a suspended member takes a seat as well
    account, profile, _ = _scim_row(AccountRole.NORMAL)
    db = _db()
    with (
        patch.object(scim_service, "enforce_seat_limit", AsyncMock(side_effect=full)),
        pytest.raises(ValueError, match="limit reached"),
    ):
        await scim_service._apply_local(db, uuid.uuid4(), (account, profile, None), True, None)
    db.add.assert_not_called()


async def test_seat_limit_helper_translates_the_plan_error():
    from src.services.billing import PlanRestrictionError
    from src.services.sso import provisioning

    with patch("src.services.billing.PlanRestrictionService") as service:
        service.return_value.enforce_team_member_limit = AsyncMock(side_effect=PlanRestrictionError("limit reached"))
        with pytest.raises(ValueError, match="limit reached"):
            await provisioning.enforce_seat_limit(AsyncMock(), uuid.uuid4())
        service.return_value.enforce_team_member_limit = AsyncMock()
        await provisioning.enforce_seat_limit(AsyncMock(), uuid.uuid4())


# ---------------------------------------------------------------------------
# Re-authentication before erasing the account or minting backup codes
# ---------------------------------------------------------------------------


async def test_reauthentication_rules():
    account = _encrypted_totp_account()
    db = AsyncMock()
    reauth = AuthService.verify_reauthentication
    with patch.object(AuthService, "consume_backup_code", AsyncMock(return_value=False)):
        assert await reauth(db, account) is False  # a valid access token alone is not enough
        assert await reauth(db, account, password="wrong password") is False
        assert await reauth(db, account, password="correct horse battery") is True
        assert await reauth(db, account, code=pyotp.TOTP(account.totp_secret).now()) is True
        assert await reauth(db, account, session_is_fresh=True) is False  # has a password: must use it

    # Social sign-in without 2FA has nothing to enter: only a just-opened session counts
    passwordless = SimpleNamespace(
        id=uuid.uuid4(), password_hash=None, two_factor_enabled="false", two_factor_secret=None
    )
    assert await reauth(db, passwordless, session_is_fresh=False) is False
    assert await reauth(db, passwordless, session_is_fresh=True) is True


@pytest.mark.parametrize("confirmation", [None, {"password": "wrong password"}, {"code": "000000"}])
async def test_erasure_is_refused_without_reauthentication(confirmation):
    from src.controllers.console import gdpr

    account = _encrypted_totp_account()
    if confirmation == {"code": "000000"} and pyotp.TOTP(account.totp_secret).verify("000000", valid_window=1):
        pytest.skip("random secret happens to produce 000000")
    db = _db()
    body = gdpr.ErasureConfirmation(**confirmation) if confirmation else None
    with (
        patch("src.config.redis.get_redis_async", return_value=FakeRedis()),
        patch.object(AuthService, "consume_backup_code", AsyncMock(return_value=False)),
        patch("src.services.session_service.SessionService.is_fresh_session", return_value=True),
        patch("src.tasks.gdpr_tasks.erase_account_data") as task,
        pytest.raises(HTTPException) as exc,
    ):
        await gdpr.request_erasure(
            confirmation=body, current_account=account, tenant_id=uuid.uuid4(), db=db, token_payload={"fid": "f"}
        )
    assert exc.value.status_code == 403 and exc.value.detail["code"] == "reauthentication_required"
    task.delay.assert_not_called()
    db.add.assert_not_called()


async def test_erasure_proceeds_with_the_current_password_and_guesses_are_limited():
    from src.controllers.console import gdpr

    account = _encrypted_totp_account()
    tenant_id = uuid.uuid4()
    redis = FakeRedis()

    async def refresh(obj):
        obj.id, obj.created_at = uuid.uuid4(), datetime.now(UTC)

    with (
        patch("src.config.redis.get_redis_async", return_value=redis),
        patch("src.services.session_service.SessionService.is_fresh_session", return_value=False),
        patch("src.tasks.gdpr_tasks.erase_account_data") as task,
    ):
        db = _db()
        db.refresh = AsyncMock(side_effect=refresh)
        result = await gdpr.request_erasure(
            confirmation=gdpr.ErasureConfirmation(password="correct horse battery"),
            current_account=account,
            tenant_id=tenant_id,
            db=db,
            token_payload={"fid": "f"},
        )
        assert result.status == "processing"
        task.delay.assert_called_once_with(str(account.id), str(tenant_id), str(account.id))

        statuses = []
        for _ in range(AuthService.CREDENTIAL_MAX_ATTEMPTS + 1):
            with pytest.raises(HTTPException) as exc:
                await gdpr.request_erasure(
                    confirmation=gdpr.ErasureConfirmation(password="a guess"),
                    current_account=account,
                    tenant_id=tenant_id,
                    db=_db(),
                    token_payload={"fid": "f"},
                )
            statuses.append(exc.value.status_code)
    assert statuses == [403] * AuthService.CREDENTIAL_MAX_ATTEMPTS + [429]


def test_backup_codes_are_not_regenerated_without_reauthentication():
    account = _encrypted_totp_account()
    generate = AsyncMock(return_value=["CODE1", "CODE2"])
    with (
        patch.object(AuthService, "generate_backup_codes", generate),
        patch.object(AuthService, "consume_backup_code", AsyncMock(return_value=False)),
    ):
        client = _profile_client(account, _db())
        assert client.post("/profile/me/2fa/backup-codes").status_code == 400
        assert client.post("/profile/me/2fa/backup-codes", json={"password": "wrong password"}).status_code == 400
        generate.assert_not_awaited()

        ok = client.post("/profile/me/2fa/backup-codes", json={"password": "correct horse battery"})
        assert ok.status_code == 200 and ok.json()["backup_codes"] == ["CODE1", "CODE2"]

        with_code = client.post("/profile/me/2fa/backup-codes", json={"code": pyotp.TOTP(account.totp_secret).now()})
        assert with_code.status_code == 200
    assert generate.await_count == 2


# ---------------------------------------------------------------------------
# Optional authentication is as strict as required authentication when a token is sent
# ---------------------------------------------------------------------------


async def test_optional_account_ignores_refresh_tokens():
    from src.middleware import auth_middleware as mod

    account_id = uuid.uuid4()
    account = SimpleNamespace(id=account_id, status=AccountStatus.ACTIVE)
    pipe = MagicMock()
    pipe.execute = AsyncMock(return_value=[0, None])
    redis = MagicMock()
    redis.pipeline.return_value = pipe
    request = SimpleNamespace(cookies={})

    async def call(payload):
        with (
            patch.object(mod.AuthService, "decode_token", return_value=payload),
            patch.object(mod.AuthService, "validate_account_auth_version"),
            patch.object(mod, "get_redis_async", return_value=redis),
        ):
            return await mod.get_optional_account(
                request=request, authorization="Bearer tok", db=_db(_result(one=account))
            )

    assert await call({"sub": str(account_id), "ver": 0, "type": "refresh"}) is None
    assert await call({"sub": str(account_id), "ver": 0}) is None
    assert await call({"sub": str(account_id), "ver": 0, "type": "access"}) is account


@pytest.mark.parametrize(
    "failure",
    ["revoked", "not-a-member"],
)
async def test_optional_tenant_is_none_for_a_revoked_token_or_a_removed_member(failure):
    from src.middleware import auth_middleware as mod

    tenant_id, account_id = uuid.uuid4(), uuid.uuid4()
    payload = {"type": "access", "ver": 0, "sub": str(account_id), "tenant_id": str(tenant_id)}
    account = SimpleNamespace(id=account_id, status=AccountStatus.ACTIVE)
    current_account = AsyncMock(return_value=account)
    membership = AsyncMock(return_value=tenant_id)
    if failure == "revoked":
        current_account.side_effect = HTTPException(status_code=401, detail="Token has been revoked")
    else:
        membership.side_effect = HTTPException(status_code=403, detail="Tenant access is no longer available")

    with (
        patch.object(mod.AuthService, "decode_token", return_value=payload),
        patch.object(mod, "get_current_account", current_account),
        patch.object(mod, "get_current_tenant_id", membership),
    ):
        assert await mod.get_current_tenant_id_optional(authorization="Bearer tok", db=AsyncMock()) is None

    # The same token, live and a member: the tenant is returned
    with (
        patch.object(mod.AuthService, "decode_token", return_value=payload),
        patch.object(mod, "get_current_account", AsyncMock(return_value=account)),
        patch.object(mod, "get_current_tenant_id", AsyncMock(return_value=tenant_id)),
    ):
        assert await mod.get_current_tenant_id_optional(authorization="Bearer tok", db=AsyncMock()) == tenant_id


# ---------------------------------------------------------------------------
# TOTP at sign-in: the encrypted secret verifies, and guesses are limited per account
# ---------------------------------------------------------------------------


def test_totp_is_verified_against_the_decrypted_secret():
    account = _encrypted_totp_account()
    assert account.two_factor_secret != account.totp_secret  # stored as ciphertext
    assert AuthService.verify_totp(account, pyotp.TOTP(account.totp_secret).now()) is True
    wrong = "000000" if pyotp.TOTP(account.totp_secret).now() != "000000" else "111111"
    if not pyotp.TOTP(account.totp_secret).verify(wrong, valid_window=1):
        assert AuthService.verify_totp(account, wrong) is False
    assert AuthService.verify_totp(account, "AB12CD34EF") is False  # a backup code is not a TOTP code
    assert AuthService.verify_totp(account, None) is False
    # A secret that cannot be decrypted never verifies, and never raises
    broken = SimpleNamespace(id=uuid.uuid4(), two_factor_secret="not-a-ciphertext")
    assert AuthService.verify_totp(broken, "123456") is False


async def test_credential_attempts_are_counted_per_account_and_lock_out():
    redis = FakeRedis()
    account_id, other = uuid.uuid4(), uuid.uuid4()
    with patch("src.config.redis.get_redis_async", return_value=redis):
        for _ in range(AuthService.CREDENTIAL_MAX_ATTEMPTS):
            await AuthService.register_credential_attempt(account_id, "2fa")
        with pytest.raises(HTTPException) as exc:
            await AuthService.register_credential_attempt(account_id, "2fa")
        assert exc.value.status_code == 429
        await AuthService.register_credential_attempt(other, "2fa")  # another account is unaffected

        await AuthService.clear_credential_attempts(account_id, "2fa")
        await AuthService.register_credential_attempt(account_id, "2fa")
    key = f"credential_attempts:2fa:{account_id}"
    assert redis.ttl[key] == AuthService.CREDENTIAL_ATTEMPT_WINDOW

    with patch("src.config.redis.get_redis_async", return_value=None), pytest.raises(HTTPException) as exc:
        await AuthService.register_credential_attempt(account_id, "2fa")
    assert exc.value.status_code == 503  # no counter, no guessing


@pytest.fixture
def login_client():
    """The real /login route with a real AuthService; only the password check and session storage are stubbed."""
    from src.controllers.console import auth as console_auth
    from src.core.database import get_async_db

    account = _encrypted_totp_account()
    app = FastAPI()
    app.include_router(console_auth.router)
    db = _db()

    async def _get_db():
        yield db

    app.dependency_overrides[get_async_db] = _get_db
    redis = FakeRedis()
    session = {"access_token": "access", "refresh_token": "refresh", "token_type": "Bearer", "expires_in": 900}
    with (
        patch.object(AuthService, "authenticate", AsyncMock(return_value=account)),
        patch.object(AuthService, "get_account_tenants", AsyncMock(return_value=[])),
        patch.object(console_auth, "select_login_tenant", AsyncMock(return_value=(None, False))),
        patch.object(console_auth.SessionService, "create_session", AsyncMock(return_value=session)) as create_session,
        patch("src.config.redis.get_redis_async", return_value=redis),
        patch("src.services.activity.activity_log_service.ActivityLogService.queue_activity"),
    ):
        yield SimpleNamespace(client=TestClient(app), account=account, redis=redis, create_session=create_session)


def _login_with_code(ctx, code):
    """One full sign-in: password step (issues a single-use challenge), then the second factor."""
    body = {"email": "user@example.com", "password": "correct horse battery"}
    challenge = ctx.client.post("/login", json=body).json()
    assert challenge["requires_2fa"] is True
    return ctx.client.post("/login", json={**body, "two_factor_token": code, "temp_token": challenge["temp_token"]})


def test_login_with_totp_succeeds(login_client):
    resp = _login_with_code(login_client, pyotp.TOTP(login_client.account.totp_secret).now())
    assert resp.status_code == 200 and resp.json()["success"] is True
    login_client.create_session.assert_awaited_once()
    assert f"credential_attempts:2fa:{login_client.account.id}" not in login_client.redis.data


def test_login_accepts_a_backup_code(login_client):
    with patch.object(AuthService, "consume_backup_code", AsyncMock(return_value=True)) as consume:
        resp = _login_with_code(login_client, "AB12CD34EF")
    assert resp.status_code == 200
    assert consume.await_args.args[:2] == (login_client.account.id, "AB12CD34EF")


def test_second_factor_guessing_locks_out_across_new_challenges(login_client):
    secret = login_client.account.totp_secret
    wrong = next(c for c in ("000000", "111111", "222222") if not pyotp.TOTP(secret).verify(c, valid_window=1))
    with patch.object(AuthService, "consume_backup_code", AsyncMock(return_value=False)):
        statuses = [
            _login_with_code(login_client, wrong).status_code for _ in range(AuthService.CREDENTIAL_MAX_ATTEMPTS)
        ]
        assert statuses == [401] * AuthService.CREDENTIAL_MAX_ATTEMPTS
        # Each guess used a fresh challenge token; the account is locked all the same —
        # even the right code is refused until the window ends
        locked = _login_with_code(login_client, pyotp.TOTP(secret).now())
    assert locked.status_code == 429
    login_client.create_session.assert_not_awaited()


def test_login_request_accepts_backup_code_length():
    from src.controllers.console.auth import LoginRequest

    data = LoginRequest(email="a@b.co", password="secret1", two_factor_token="AB12CD34EF", temp_token="t")
    assert data.two_factor_token == "AB12CD34EF"
    assert json.loads(data.model_dump_json())["temp_token"] == "t"
    assert isinstance(Account, type)
