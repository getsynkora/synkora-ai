"""SSO-pinned sessions, per-workspace login policies and the 2FA-setup session."""

import time
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.services import auth_service, session_service
from src.services.auth_service import AuthService
from src.services.session_service import SessionService


def _result(value):
    return MagicMock(scalar_one_or_none=MagicMock(return_value=value))


def _blacklist(monkeypatch):
    blacklist = MagicMock()
    blacklist.is_blacklisted.return_value = False
    blacklist.get_account_token_version.return_value = 0
    blacklist.validate_refresh_token_family.return_value = True
    blacklist.store_session_created_at.return_value = True
    blacklist.get_session_created_at.return_value = time.time()
    blacklist._hash_token.side_effect = lambda t: f"h:{t[-8:]}"
    monkeypatch.setattr(session_service, "get_token_blacklist_service", lambda: blacklist)
    return blacklist


def _account(**kw):
    defaults = {"id": uuid.uuid4(), "status": "ACTIVE", "auth_version": 0, "two_factor_enabled": False}
    return SimpleNamespace(**{**defaults, "two_factor_secret": None, **kw})


# ---------------------------------------------------------------------------
# 1. Sessions created by a tenant's IdP are pinned to that tenant
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sso_session_tokens_carry_the_pin_and_stay_in_the_idp_tenant(monkeypatch):
    _blacklist(monkeypatch)
    account, idp_tenant, other = _account(), uuid.uuid4(), uuid.uuid4()
    db = MagicMock(execute=AsyncMock(return_value=_result(None)))

    # Even if a caller passes another tenant, the pin decides the token's tenant
    data = await SessionService.create_session(db, account, other, sso_tenant_id=idp_tenant)

    access = AuthService.decode_token(data["access_token"])
    refresh = AuthService.decode_token(data["refresh_token"])
    assert access["sso_tid"] == refresh["sso_tid"] == str(idp_tenant)
    assert access["tenant_id"] == str(idp_tenant) == data["tenant_id"]


@pytest.mark.asyncio
async def test_password_session_is_not_pinned(monkeypatch):
    _blacklist(monkeypatch)
    db = MagicMock(execute=AsyncMock(return_value=_result(None)))
    data = await SessionService.create_session(db, _account(), uuid.uuid4())
    assert "sso_tid" not in AuthService.decode_token(data["access_token"])
    assert "sso_tid" not in AuthService.decode_token(data["refresh_token"])


@pytest.mark.asyncio
async def test_refresh_preserves_the_pin_and_ignores_another_requested_tenant(monkeypatch):
    _blacklist(monkeypatch)
    account, idp_tenant, victim_tenant = _account(), uuid.uuid4(), uuid.uuid4()
    refresh = AuthService.generate_refresh_token(
        account.id, family_id="fam", session_claims={"sso_tid": str(idp_tenant)}
    )
    monkeypatch.setattr(AuthService, "validate_account_auth_version", lambda *a: None)
    policies = AsyncMock()
    monkeypatch.setattr(session_service, "enforce_login_policies", policies)
    create = AsyncMock(return_value={"access_token": "x", "refresh_token": "y"})
    monkeypatch.setattr(SessionService, "create_session", create)
    db = MagicMock(execute=AsyncMock(side_effect=[_result(account), _result(uuid.uuid4())]))

    await SessionService.refresh_session(db, refresh, victim_tenant, client_ip="1.1.1.1")

    assert create.await_args.args[2] == idp_tenant
    assert create.await_args.kwargs["sso_tenant_id"] == str(idp_tenant)
    assert policies.await_args.kwargs == {"tenant_id": idp_tenant, "sso_tenant_id": idp_tenant}


@pytest.mark.asyncio
async def test_pinned_session_cannot_switch_to_another_tenant():
    idp_tenant, victim_tenant = uuid.uuid4(), uuid.uuid4()
    db = MagicMock(execute=AsyncMock())
    with pytest.raises(ValueError, match="other workspaces"):
        await SessionService.switch_tenant(db, uuid.uuid4(), victim_tenant, session_claims={"sso_tid": str(idp_tenant)})
    db.execute.assert_not_awaited()  # refused before membership is even looked at


@pytest.mark.asyncio
async def test_switch_tenant_reevaluates_target_policies_and_keeps_pin(monkeypatch):
    _blacklist(monkeypatch)
    account, tenant = _account(), uuid.uuid4()
    membership = SimpleNamespace(role=auth_service.AccountRole.NORMAL)
    policies = AsyncMock()
    monkeypatch.setattr(session_service, "enforce_login_policies", policies)

    db = MagicMock(execute=AsyncMock(side_effect=[_result(membership), _result(account)]))
    data = await SessionService.switch_tenant(
        db, account.id, tenant, family_id="fam", session_claims={"sso_tid": str(tenant)}, client_ip="9.9.9.9"
    )
    assert policies.await_args.args[2] == "9.9.9.9"
    assert policies.await_args.kwargs == {"tenant_id": tenant, "sso_tenant_id": str(tenant)}
    assert AuthService.decode_token(data["access_token"])["sso_tid"] == str(tenant)

    # The target workspace's policy refusal reaches the caller (403), no token is minted
    policies.side_effect = HTTPException(403, {"code": "saml_required", "message": "Use SSO"})
    db = MagicMock(execute=AsyncMock(side_effect=[_result(membership), _result(account)]))
    with pytest.raises(HTTPException) as exc:
        await SessionService.switch_tenant(db, account.id, tenant, session_claims={})
    assert exc.value.detail["code"] == "saml_required"


def test_require_unpinned_session():
    from src.middleware.auth_middleware import require_unpinned_session

    require_unpinned_session({"sub": "x"})
    with pytest.raises(HTTPException) as exc:
        require_unpinned_session({"sso_tid": str(uuid.uuid4())})
    assert exc.value.status_code == 403 and exc.value.detail["code"] == "sso_session_restricted"
    assert "password" in exc.value.detail["message"]


@pytest.mark.asyncio
async def test_pinned_token_scoped_to_another_tenant_is_refused():
    from src.middleware.auth_middleware import get_current_tenant_id

    payload = {"tenant_id": str(uuid.uuid4()), "sso_tid": str(uuid.uuid4())}
    with pytest.raises(HTTPException) as exc:
        await get_current_tenant_id(payload=payload, _current_account=SimpleNamespace(id=uuid.uuid4()), db=MagicMock())
    assert exc.value.status_code == 403


def _profile_client(payload):
    from src.controllers.profiles import router
    from src.core.database import get_async_db
    from src.middleware.auth_middleware import _decode_token, get_current_account

    app = FastAPI()
    app.include_router(router)
    account = MagicMock(id=uuid.uuid4(), email="me@corp.com", password_hash="hash")

    async def db():
        yield MagicMock(execute=AsyncMock(), commit=AsyncMock())

    app.dependency_overrides[get_async_db] = db
    app.dependency_overrides[get_current_account] = lambda: account
    app.dependency_overrides[_decode_token] = lambda: payload
    return TestClient(app)


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("post", "/profile/me/password", {"current_password": "x", "new_password": "Str0ng!Passw0rd#2026"}),
        ("post", "/profile/me/2fa/enable", {"password": "password1"}),
        ("post", "/profile/me/2fa/verify", {"token": "123456"}),
        ("post", "/profile/me/2fa/disable", None),
        ("post", "/profile/me/2fa/backup-codes", None),
        ("get", "/profile/me/sessions", None),
        ("delete", "/profile/me/sessions", None),
        ("delete", "/profile/me/sessions/some-family", None),
        ("put", "/profile/me", {"email": "attacker@evil.io", "current_password": "x"}),
    ],
)
def test_pinned_session_is_refused_account_level_actions(method, path, body):
    client = _profile_client({"sso_tid": str(uuid.uuid4()), "fid": "fam"})
    response = client.request(method.upper(), path, json=body)
    assert response.status_code == 403, response.text
    assert response.json()["detail"]["code"] == "sso_session_restricted"


def test_pinned_session_may_still_edit_plain_profile_fields(monkeypatch):
    from src.controllers import profiles

    service = MagicMock()
    service.update_profile = AsyncMock(return_value=None)
    monkeypatch.setattr(profiles, "ProfileService", lambda _db: service)
    client = _profile_client({"sso_tid": str(uuid.uuid4())})
    # Reaches the service (404 because the mocked profile is missing), i.e. it is not pin-refused
    assert client.put("/profile/me", json={"name": "New Name"}).status_code == 404
    service.update_profile.assert_awaited_once()


def test_pinned_logout_ends_only_its_own_session(monkeypatch):
    from src.controllers.console import auth as console_auth
    from src.core.database import get_async_db
    from src.middleware.auth_middleware import _decode_token, get_current_account

    app = FastAPI()
    app.include_router(console_auth.router)
    account = MagicMock(id=uuid.uuid4())

    async def db():
        yield MagicMock()

    app.dependency_overrides[get_async_db] = db
    app.dependency_overrides[get_current_account] = lambda: account
    app.dependency_overrides[_decode_token] = lambda: {"sso_tid": str(uuid.uuid4()), "fid": "fam-1"}
    sessions = MagicMock(revoke_session=AsyncMock(), revoke_session_by_family=AsyncMock())
    monkeypatch.setattr(console_auth, "SessionService", sessions)

    assert TestClient(app).post("/logout", headers={"Authorization": "Bearer tok"}).status_code == 200
    sessions.revoke_session_by_family.assert_awaited_once_with(account.id, "fam-1")
    # never the account-wide revocation (access_token=None)
    assert sessions.revoke_session.await_args.kwargs == {"access_token": "tok"}


# ---------------------------------------------------------------------------
# 3. Login policies are evaluated for the target workspace only
# ---------------------------------------------------------------------------


def _policy_db(*, force_saml=False, mfa_required="false", allowlist=None, via_sso=False):
    tenant = SimpleNamespace(id=uuid.uuid4(), mfa_required=mfa_required, console_ip_allowlist=allowlist)
    results = [] if via_sso else [_result(object() if force_saml else None)]
    return MagicMock(execute=AsyncMock(side_effect=[*results, _result(tenant)])), tenant.id


@pytest.mark.asyncio
@pytest.mark.parametrize("allowlist", [None, [], "null"])
async def test_null_or_empty_ip_allowlist_means_no_allowlist(allowlist):
    db, tenant_id = _policy_db(allowlist=allowlist)
    await auth_service.enforce_login_policies(db, _account(), "203.0.113.5", tenant_id=tenant_id)


@pytest.mark.asyncio
async def test_ip_allowlist_applies_to_its_own_tenant():
    db, tenant_id = _policy_db(allowlist=["10.0.0.0/8"])
    with pytest.raises(HTTPException) as exc:
        await auth_service.enforce_login_policies(db, _account(), "203.0.113.5", tenant_id=tenant_id)
    assert exc.value.status_code == 403 and exc.value.detail["code"] == "ip_not_allowed"

    db, tenant_id = _policy_db(allowlist=["10.0.0.0/8"])
    await auth_service.enforce_login_policies(db, _account(), "10.1.2.3", tenant_id=tenant_id)


@pytest.mark.asyncio
async def test_force_saml_needs_a_session_pinned_to_that_tenant():
    db, tenant_id = _policy_db(force_saml=True)
    with pytest.raises(HTTPException) as exc:
        await auth_service.enforce_login_policies(db, _account(), None, tenant_id=tenant_id)
    assert exc.value.detail["code"] == "saml_required"

    # A session pinned to ANOTHER tenant's IdP does not satisfy it
    db, tenant_id = _policy_db(force_saml=True)
    with pytest.raises(HTTPException):
        await auth_service.enforce_login_policies(db, _account(), None, tenant_id=tenant_id, sso_tenant_id=uuid.uuid4())

    db, tenant_id = _policy_db(force_saml=True, mfa_required="true", via_sso=True)
    await auth_service.enforce_login_policies(db, _account(), None, tenant_id=tenant_id, sso_tenant_id=tenant_id)


@pytest.mark.asyncio
async def test_mfa_required_needs_totp():
    db, tenant_id = _policy_db(mfa_required="true")
    with pytest.raises(HTTPException) as exc:
        await auth_service.enforce_login_policies(db, _account(), None, tenant_id=tenant_id)
    assert exc.value.detail["code"] == "mfa_setup_required"

    db, tenant_id = _policy_db(mfa_required="true")
    with_totp = _account(two_factor_enabled="true", two_factor_secret="enc")
    await auth_service.enforce_login_policies(db, with_totp, None, tenant_id=tenant_id)


def _selector(monkeypatch, tenants, refusals):
    monkeypatch.setattr(
        AuthService, "get_account_tenants", AsyncMock(return_value=[{"tenant_id": str(t)} for t in tenants])
    )

    async def policies(_db, _account, _ip, *, tenant_id, sso_tenant_id=None):
        code = refusals.get(uuid.UUID(str(tenant_id)))
        if code:
            raise HTTPException(403, {"code": code, "message": code})

    monkeypatch.setattr(auth_service, "enforce_login_policies", policies)


@pytest.mark.asyncio
async def test_one_tenants_policy_does_not_lock_the_account_out_of_the_others(monkeypatch):
    saml_only, personal = uuid.uuid4(), uuid.uuid4()
    _selector(monkeypatch, [saml_only, personal], {saml_only: "saml_required"})
    assert await auth_service.select_login_tenant(MagicMock(), _account(), "1.1.1.1") == (personal, False)

    # ...and the preferred workspace wins when it accepts the sign-in
    _selector(monkeypatch, [saml_only, personal], {})
    assert await auth_service.select_login_tenant(MagicMock(), _account(), None, preferred_tenant_id=personal) == (
        personal,
        False,
    )


@pytest.mark.asyncio
async def test_only_mfa_tenant_without_totp_gets_a_setup_session(monkeypatch):
    only = uuid.uuid4()
    _selector(monkeypatch, [only], {only: "mfa_setup_required"})
    assert await auth_service.select_login_tenant(MagicMock(), _account(), None) == (None, True)


@pytest.mark.asyncio
async def test_all_tenants_refusing_refuses_the_login(monkeypatch):
    a, b = uuid.uuid4(), uuid.uuid4()
    _selector(monkeypatch, [a, b], {a: "saml_required", b: "ip_not_allowed"})
    with pytest.raises(HTTPException) as exc:
        await auth_service.select_login_tenant(MagicMock(), _account(), None)
    assert exc.value.detail["code"] == "saml_required"


@pytest.mark.asyncio
async def test_login_selection_fails_closed_when_workspaces_cannot_be_read(monkeypatch):
    monkeypatch.setattr(AuthService, "get_account_tenants", AsyncMock(side_effect=RuntimeError("db down")))
    with pytest.raises(HTTPException) as exc:
        await auth_service.select_login_tenant(MagicMock(), _account(), None)
    assert exc.value.status_code == 503


# ---------------------------------------------------------------------------
# 4. The 2FA-setup session
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_setup_session_has_no_tenant_and_carries_the_claim(monkeypatch):
    _blacklist(monkeypatch)
    db = MagicMock(execute=AsyncMock(return_value=_result(None)))
    data = await SessionService.create_session(db, _account(), uuid.uuid4(), mfa_setup_required=True)
    access = AuthService.decode_token(data["access_token"])
    assert access["mfa_setup"] is True and "tenant_id" not in access
    assert data["mfa_setup_required"] is True and data["tenant_id"] is None


def _request(method, path):
    return SimpleNamespace(method=method, url=SimpleNamespace(path=path))


@pytest.mark.parametrize(
    "method,path,allowed",
    [
        ("GET", "/api/v1/profile/me", True),
        ("POST", "/api/v1/profile/me/2fa/enable", True),
        ("POST", "/api/v1/profile/me/2fa/verify", True),
        ("GET", "/console/api/auth/me", True),
        ("POST", "/console/api/auth/logout", True),
        ("PUT", "/api/v1/profile/me", False),
        ("POST", "/api/v1/profile/me/password", False),
        ("POST", "/api/v1/profile/me/2fa/disable", False),
        ("GET", "/api/v1/agents", False),
        ("GET", "/console/api/auth/extension/authorize", False),
    ],
)
def test_setup_session_only_reaches_2fa_setup_routes(monkeypatch, method, path, allowed):
    from src.middleware import auth_middleware

    monkeypatch.setattr(
        auth_middleware.AuthService, "decode_token", lambda _t: {"type": "access", "ver": 0, "mfa_setup": True}
    )
    if allowed:
        assert auth_middleware._decode_token("tok", _request(method, path))["mfa_setup"] is True
    else:
        with pytest.raises(HTTPException) as exc:
            auth_middleware._decode_token("tok", _request(method, path))
        assert exc.value.status_code == 403 and exc.value.detail["code"] == "mfa_setup_required"


def test_setup_session_without_request_context_is_refused(monkeypatch):
    from src.middleware import auth_middleware

    monkeypatch.setattr(
        auth_middleware.AuthService, "decode_token", lambda _t: {"type": "access", "ver": 0, "mfa_setup": True}
    )
    with pytest.raises(HTTPException):
        auth_middleware._decode_token("tok")
    # Ordinary tokens are unaffected by the gate
    monkeypatch.setattr(auth_middleware.AuthService, "decode_token", lambda _t: {"type": "access", "ver": 0})
    assert auth_middleware._decode_token("tok") == {"type": "access", "ver": 0}


@pytest.mark.asyncio
async def test_refresh_drops_the_setup_restriction_once_policies_pass(monkeypatch):
    _blacklist(monkeypatch)
    account, tenant = _account(), uuid.uuid4()
    refresh = AuthService.generate_refresh_token(account.id, family_id="fam", session_claims={"mfa_setup": True})
    monkeypatch.setattr(AuthService, "validate_account_auth_version", lambda *a: None)
    monkeypatch.setattr(session_service, "select_login_tenant", AsyncMock(return_value=(tenant, False)))
    create = AsyncMock(return_value={"access_token": "x", "refresh_token": "y"})
    monkeypatch.setattr(SessionService, "create_session", create)

    await SessionService.refresh_session(MagicMock(execute=AsyncMock(return_value=_result(account))), refresh)

    assert create.await_args.args[2] == tenant
    assert create.await_args.kwargs["mfa_setup_required"] is False
    assert create.await_args.kwargs["sso_tenant_id"] is None


def test_setup_gate_sees_the_real_request_through_fastapi_injection(monkeypatch):
    from src.middleware import auth_middleware

    monkeypatch.setattr(
        auth_middleware.AuthService, "decode_token", lambda _t: {"type": "access", "ver": 0, "mfa_setup": True}
    )
    app = FastAPI()

    @app.get("/api/v1/profile/me")
    @app.get("/api/v1/agents")
    def route(payload: dict = Depends(auth_middleware.get_token_payload)):
        return payload

    client = TestClient(app)
    headers = {"Authorization": "Bearer tok"}
    assert client.get("/api/v1/profile/me", headers=headers).status_code == 200
    blocked = client.get("/api/v1/agents", headers=headers)
    assert blocked.status_code == 403 and blocked.json()["detail"]["code"] == "mfa_setup_required"
