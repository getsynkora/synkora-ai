"""Two-step email change, verified-email domain claims, public-domain blocklist."""

import time
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from src.services import auth_service
from src.services.auth_service import AuthService

VERIFIED = "2026-01-01T00:00:00+00:00"


def _result(value):
    return MagicMock(scalar_one_or_none=MagicMock(return_value=value))


def _account(**kw):
    defaults = {
        "id": uuid.uuid4(),
        "email": "old@corp.com",
        "status": "ACTIVE",
        "password_hash": "hash",
        "name": "N",
        "email_verified_at": VERIFIED,
        "pending_email": None,
        "pending_email_token": None,
        "pending_email_expires_at": None,
    }
    return SimpleNamespace(**{**defaults, **kw})


# ---------------------------------------------------------------------------
# 2a. Email change is two-step
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_request_email_change_keeps_email_and_stores_hashed_token():
    account = _account()
    db = MagicMock(execute=AsyncMock(return_value=_result(None)))

    token = await AuthService.request_email_change(db, account, " New@Corp.com ")

    assert account.email == "old@corp.com"
    assert account.pending_email == "New@Corp.com"
    assert account.pending_email_token == AuthService.hash_token(token) != token
    expires = datetime.fromisoformat(account.pending_email_expires_at)
    assert timedelta(hours=23) < expires - datetime.now(UTC) <= timedelta(hours=24)


@pytest.mark.asyncio
async def test_request_email_change_refuses_an_address_in_use_case_insensitively():
    account = _account()
    db = MagicMock(execute=AsyncMock(return_value=_result(uuid.uuid4())))
    with pytest.raises(ValueError, match="cannot be used"):
        await AuthService.request_email_change(db, account, "VICTIM@corp.com")
    assert account.pending_email is None

    # The uniqueness query lower()s both the email and the pending_email columns
    sql = str(db.execute.await_args.args[0]).lower()
    assert "lower(accounts.email)" in sql and "lower(accounts.pending_email)" in sql


def _pending(account, token="tok", hours=1):
    account.pending_email = "new@corp.com"
    account.pending_email_token = AuthService.hash_token(token)
    account.pending_email_expires_at = (datetime.now(UTC) + timedelta(hours=hours)).isoformat()


@pytest.mark.asyncio
async def test_confirm_email_change_switches_the_address_and_marks_it_verified(monkeypatch):
    account = _account(email_verified_at=None)
    _pending(account)
    monkeypatch.setattr(AuthService, "auto_assign_domain_tenant", AsyncMock())
    db = MagicMock(execute=AsyncMock(side_effect=[_result(account), _result(None)]), commit=AsyncMock())
    db.refresh = AsyncMock()

    assert await AuthService.confirm_email_change(db, "tok") is account
    assert account.email == "new@corp.com" and account.email_verified_at
    assert account.pending_email is None and account.pending_email_token is None


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["expired", "taken"])
async def test_confirm_email_change_refuses_expired_or_taken(case):
    account = _account()
    _pending(account, hours=-1 if case == "expired" else 1)
    results = [_result(account)] + ([_result(uuid.uuid4())] if case == "taken" else [])
    db = MagicMock(execute=AsyncMock(side_effect=results), commit=AsyncMock())

    outcome = await AuthService.confirm_email_change(db, "tok")

    assert outcome["error"] == "verification_link_expired"
    assert account.email == "old@corp.com" and account.pending_email_token is None  # single use


@pytest.mark.asyncio
async def test_unknown_token_confirms_nothing():
    db = MagicMock(execute=AsyncMock(return_value=_result(None)))
    assert await AuthService.confirm_email_change(db, "nope") is None
    assert await AuthService.confirm_email_change(db, "") is None


@pytest.mark.asyncio
async def test_verify_email_link_also_confirms_an_email_change(monkeypatch):
    confirmed = AsyncMock(return_value="account")
    monkeypatch.setattr(AuthService, "confirm_email_change", confirmed)
    db = MagicMock(execute=AsyncMock(return_value=_result(None)))
    assert await AuthService.verify_email(db, "tok") == "account"
    confirmed.assert_awaited_once_with(db, "tok")


def _profile_service(monkeypatch, account):
    from src.services.profile.profile_service import ProfileService

    db = MagicMock(execute=AsyncMock(side_effect=[_result(account), _result(None)]), commit=AsyncMock())
    db.refresh = AsyncMock()
    monkeypatch.setattr(AuthService, "verify_password", lambda plain, hashed: plain == "right")
    service = ProfileService(db)
    notify = AsyncMock()
    monkeypatch.setattr(service, "_notify_email_change", notify)
    return service, notify


@pytest.mark.asyncio
async def test_passwordless_account_needs_a_fresh_session_to_change_email(monkeypatch):
    account = _account(password_hash=None)
    service, notify = _profile_service(monkeypatch, account)
    with pytest.raises(ValueError, match="sign in again"):
        await service.update_profile(account.id, email="new@corp.com")
    assert account.pending_email is None
    notify.assert_not_awaited()

    service, notify = _profile_service(monkeypatch, account)
    await service.update_profile(account.id, email="new@corp.com", session_is_fresh=True)
    assert account.email == "old@corp.com" and account.pending_email == "new@corp.com"
    notify.assert_awaited_once()


@pytest.mark.asyncio
async def test_confirmation_goes_to_the_new_address_and_a_notice_to_the_old(monkeypatch):
    from src.services.profile import profile_service as mod

    account = _account(pending_email="new@corp.com")
    sender = MagicMock()
    sender.send_verification_email = AsyncMock(return_value={"success": True})
    monkeypatch.setattr("src.services.integrations.email_service.EmailService", lambda _db: sender)
    monkeypatch.setattr("src.utils.config_helper.get_app_base_url", AsyncMock(return_value="https://app.example.com"))
    task = MagicMock()
    monkeypatch.setattr("src.tasks.email_tasks.send_email_task", task)
    db = MagicMock(execute=AsyncMock(return_value=MagicMock(scalars=lambda: MagicMock(first=lambda: None))))

    await mod.ProfileService(db)._notify_email_change(account, "plain-token")

    sent = sender.send_verification_email.await_args.kwargs
    assert sent["to_email"] == "new@corp.com" and sent["verification_token"] == "plain-token"
    notice = task.delay.call_args.kwargs
    assert notice["to_email"] == "old@corp.com" and "plain-token" not in notice["html_body"]


def test_is_fresh_session(monkeypatch):
    from src.services import session_service

    blacklist = MagicMock()
    monkeypatch.setattr(session_service, "get_token_blacklist_service", lambda: blacklist)
    account_id = uuid.uuid4()

    blacklist.get_session_created_at.return_value = time.time() - 60
    assert session_service.SessionService.is_fresh_session(account_id, "fam") is True
    blacklist.get_session_created_at.return_value = time.time() - 3600
    assert session_service.SessionService.is_fresh_session(account_id, "fam") is False
    blacklist.get_session_created_at.return_value = None
    assert session_service.SessionService.is_fresh_session(account_id, "fam") is False
    assert session_service.SessionService.is_fresh_session(account_id, None) is False


# ---------------------------------------------------------------------------
# 2b. Domain claims
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "domain",
    [
        "gmail.com", "GoogleMail.com", "outlook.com", "hotmail.com", "live.com", "yahoo.com", "yahoo.co.uk",
        "icloud.com", "me.com", "proton.me", "protonmail.com", "aol.com", "gmx.de", "gmx.net", "mail.com",
        "yandex.ru", "yandex.com", "zoho.com", "qq.com", "163.com", "outlook.fr", "hotmail.co.uk",
    ],
)  # fmt: skip
def test_public_mail_domains_are_blocked(domain):
    assert auth_service.is_public_email_domain(domain) is True


@pytest.mark.parametrize("domain", ["corp.com", "acme.io", "mygmail.com", "notyahoo.org", "livestream.tv", ""])
def test_company_domains_are_not_blocked(domain):
    assert auth_service.is_public_email_domain(domain) is False


def test_verified_email_on_domain():
    check = auth_service.verified_email_on_domain
    assert check(_account(email="Boss@Corp.com"), "corp.com") is True
    assert check(_account(email="boss@corp.com", email_verified_at=None), "corp.com") is False
    assert check(_account(email="boss@corp.com.evil.io"), "corp.com") is False
    assert check(_account(email="boss@corp.com", status="INACTIVE"), "corp.com") is False


async def _claim(monkeypatch, owner, domain):
    from src.controllers import teams

    tenant = SimpleNamespace(id=uuid.uuid4(), domain=None, auto_assign_domain_users="false")
    service = MagicMock()
    service.get_team_member = AsyncMock(return_value={"role": "owner"})
    monkeypatch.setattr(teams, "TeamService", lambda _db: service)
    db = MagicMock(execute=AsyncMock(side_effect=[_result(tenant), _result(None)]), commit=AsyncMock())
    db.refresh = AsyncMock()
    data = teams.TenantDomainUpdate(domain=domain, auto_assign_domain_users=True)
    return await teams.update_domain_settings(data, db, owner, tenant.id), tenant


@pytest.mark.asyncio
async def test_domain_claim_refuses_public_providers(monkeypatch):
    with pytest.raises(HTTPException) as exc:
        await _claim(monkeypatch, _account(email="me@gmail.com"), "gmail.com")
    assert exc.value.status_code == 400 and "Public email providers" in exc.value.detail


@pytest.mark.asyncio
async def test_domain_claim_requires_the_owners_verified_email(monkeypatch):
    # An unverified (or merely pending) address on the domain is not enough
    unverified = _account(email="me@victim.com", email_verified_at=None)
    with pytest.raises(HTTPException) as exc:
        await _claim(monkeypatch, unverified, "victim.com")
    assert exc.value.status_code == 400 and "verified" in exc.value.detail

    pending_only = _account(email="me@attacker.io", pending_email="me@victim.com")
    with pytest.raises(HTTPException):
        await _claim(monkeypatch, pending_only, "victim.com")

    result, tenant = await _claim(monkeypatch, _account(email="me@corp.com"), "Corp.com")
    assert result == {"domain": "corp.com", "auto_assign_domain_users": True}
    assert tenant.auto_assign_domain_users == "true"


def _join_db(owner, extra=()):
    company = SimpleNamespace(id=uuid.uuid4())
    owners = MagicMock(scalars=lambda: MagicMock(all=lambda: [owner]))
    return (
        MagicMock(execute=AsyncMock(side_effect=[_result(company), owners, *extra]), commit=AsyncMock()),
        company,
    )


@pytest.mark.asyncio
async def test_auto_join_rechecks_owner_verification_and_gives_normal_role():
    from src.models import AccountRole

    joiner = _account(email="new@corp.com")
    db, company = _join_db(_account(email="boss@corp.com"), extra=[_result(None), _result(None), _result(None)])
    assert await AuthService.auto_assign_domain_tenant(db, joiner) is company
    membership = db.add.call_args.args[0]
    assert membership.role == AccountRole.NORMAL and membership.tenant_id == company.id

    # The owner's address on the domain is no longer verified -> the claim is not honoured
    db, _ = _join_db(_account(email="boss@corp.com", email_verified_at=None))
    assert await AuthService.auto_assign_domain_tenant(db, joiner) is None
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_auto_join_never_happens_for_public_domains_or_unverified_joiners():
    db = MagicMock(execute=AsyncMock())
    assert await AuthService.auto_assign_domain_tenant(db, _account(email="x@gmail.com")) is None
    assert await AuthService.auto_assign_domain_tenant(db, _account(email="x@corp.com", email_verified_at=None)) is None
    db.execute.assert_not_awaited()
