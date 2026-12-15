"""SSO account takeover, OIDC email verification and SAML replay protection."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from src.services.sso.provisioning import NOT_A_MEMBER_MESSAGE, resolve_sso_account


def _db(*results):
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[MagicMock(scalar_one_or_none=MagicMock(return_value=r)) for r in results])
    db.flush = AsyncMock()
    return db


@pytest.mark.asyncio
@pytest.mark.parametrize("platform_admin", ["false", "true"])
async def test_existing_non_member_is_never_attached_even_with_jit(platform_admin):
    victim = SimpleNamespace(id=uuid.uuid4(), is_platform_admin=platform_admin)
    db = _db(victim, None)

    with pytest.raises(ValueError) as exc:
        await resolve_sso_account(db, uuid.uuid4(), "victim@corp.com", "V", jit=True, provider="SAML")

    assert str(exc.value) == NOT_A_MEMBER_MESSAGE
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_existing_member_signs_in():
    member = SimpleNamespace(id=uuid.uuid4(), is_platform_admin="true")
    db = _db(member, SimpleNamespace(id=uuid.uuid4()))

    assert await resolve_sso_account(db, uuid.uuid4(), "Member@Corp.com", "M", jit=True, provider="OIDC") is member
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_jit_creates_new_account_and_membership():
    from unittest.mock import patch

    tenant_id = uuid.uuid4()
    db = _db(None)

    # The workspace has proven the address's domain and has a free seat
    with (
        patch("src.services.sso.provisioning.tenant_vouches_for_email", new=AsyncMock(return_value=True)),
        patch("src.services.sso.provisioning.enforce_seat_limit", new=AsyncMock()),
        patch("src.services.team.team_service.system_role_id_for", new=AsyncMock(return_value=None)),
    ):
        account = await resolve_sso_account(db, tenant_id, "New@Corp.com", "New", jit=True, provider="SAML")

    added = [c.args[0] for c in db.add.call_args_list]
    assert account is added[0] and account.email == "new@corp.com" and account.password_hash == ""
    assert added[1].tenant_id == tenant_id


@pytest.mark.asyncio
async def test_new_account_without_jit_is_refused():
    with pytest.raises(ValueError, match="auto-provisioning is disabled"):
        await resolve_sso_account(_db(None), uuid.uuid4(), "x@corp.com", "X", jit=False, provider="SAML")


@pytest.mark.asyncio
async def test_saml_non_member_gets_403():
    from src.services.saml_service import SAMLService

    db = _db(SimpleNamespace(id=uuid.uuid4()), None)
    with pytest.raises(HTTPException) as exc:
        await SAMLService.get_or_create_account(db, uuid.uuid4(), "victim@corp.com", "V", jit=True)
    assert exc.value.status_code == 403 and "invite" in exc.value.detail


@pytest.mark.asyncio
async def test_oidc_non_member_refused():
    from src.services.sso.oidc_sso import OIDCSSOService

    svc = OIDCSSOService(SimpleNamespace(auto_provision=True))
    with pytest.raises(ValueError, match="invite"):
        await svc.provision_or_get_account(_db(SimpleNamespace(id=uuid.uuid4()), None), uuid.uuid4(), "v@c.com", "V")


@pytest.mark.parametrize("verified", [False, "false", "FALSE"])
def test_oidc_rejects_email_reported_unverified(verified):
    from src.services.sso.oidc_sso import OIDCSSOService

    svc = OIDCSSOService(SimpleNamespace(email_claim="email", name_claim="name"))
    with pytest.raises(ValueError, match="unverified"):
        svc.extract_user_attributes({"email": "a@b.com", "email_verified": verified})


@pytest.mark.parametrize("claims", [{}, {"email_verified": True}, {"email_verified": "true"}])
def test_oidc_accepts_verified_or_absent_claim(claims):
    from src.services.sso.oidc_sso import OIDCSSOService

    svc = OIDCSSOService(SimpleNamespace(email_claim="email", name_claim="name"))
    assert svc.extract_user_attributes({"email": "A@b.com", **claims})["email"] == "a@b.com"


def _saml_auth(assertion_id="_abc", not_on_or_after=None):
    auth = MagicMock()
    auth.get_last_assertion_id.return_value = assertion_id
    auth.get_last_message_id.return_value = None
    auth.get_last_assertion_not_on_or_after.return_value = not_on_or_after
    return auth


@pytest.mark.asyncio
async def test_saml_assertion_replay_rejected(monkeypatch):
    from src.services import saml_service

    seen = set()

    async def fake_set(key, value, nx, ex):
        assert nx is True and 60 <= ex <= 24 * 3600
        if key in seen:
            return None
        seen.add(key)
        return True

    monkeypatch.setattr("src.config.redis.get_redis_async", lambda: SimpleNamespace(set=fake_set))
    tenant = uuid.uuid4()

    await saml_service._reject_replayed_assertion(tenant, _saml_auth())
    with pytest.raises(HTTPException) as exc:
        await saml_service._reject_replayed_assertion(tenant, _saml_auth())
    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_saml_replay_check_fails_closed_without_redis(monkeypatch):
    from src.services import saml_service

    monkeypatch.setattr("src.config.redis.get_redis_async", lambda: None)
    with pytest.raises(HTTPException) as exc:
        await saml_service._reject_replayed_assertion(uuid.uuid4(), _saml_auth())
    assert exc.value.status_code == 503
