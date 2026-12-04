"""Admin reset links, domain claims, email change, refresh tenant, sessions, lockout, websocket, extension."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException


def _result(value):
    return MagicMock(scalar_one_or_none=MagicMock(return_value=value))


# ---------------------------------------------------------------------------
# Finding 4: admin password reset link is emailed, never returned
# ---------------------------------------------------------------------------


def _reset_setup(monkeypatch, *, platform_admin="false"):
    from src.controllers import teams

    tenant_id = uuid.uuid4()
    target = SimpleNamespace(
        id=uuid.uuid4(), email="member@corp.com", is_platform_admin=platform_admin, reset_token=None
    )
    membership = SimpleNamespace(role=SimpleNamespace(value="NORMAL"))
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[_result(membership), _result(target)])
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    service = MagicMock()
    service.get_team_member = AsyncMock(return_value={"role": "admin"})
    monkeypatch.setattr(teams, "TeamService", lambda _db: service)
    monkeypatch.setattr("src.utils.config_helper.get_app_base_url", AsyncMock(return_value="https://app.example.com"))
    task = MagicMock()
    monkeypatch.setattr("src.tasks.email_tasks.send_password_reset_email_task", task)
    return teams, db, tenant_id, target, task


@pytest.mark.asyncio
async def test_member_reset_link_is_emailed_not_returned(monkeypatch):
    teams, db, tenant_id, target, task = _reset_setup(monkeypatch)

    result = await teams.generate_member_reset_link(str(target.id), db, SimpleNamespace(id=uuid.uuid4()), tenant_id)

    assert result.reset_link is None
    kwargs = task.delay.call_args.kwargs
    assert kwargs["email"] == "member@corp.com" and kwargs["reset_token"]
    assert kwargs["reset_token"] not in result.model_dump_json()
    assert target.reset_token and target.reset_token != kwargs["reset_token"]  # stored hashed


@pytest.mark.asyncio
async def test_member_reset_refused_for_platform_admin(monkeypatch):
    teams, db, tenant_id, target, task = _reset_setup(monkeypatch, platform_admin="true")

    with pytest.raises(HTTPException) as exc:
        await teams.generate_member_reset_link(str(target.id), db, SimpleNamespace(id=uuid.uuid4()), tenant_id)
    assert exc.value.status_code == 403
    task.delay.assert_not_called()


# ---------------------------------------------------------------------------
# Finding 5: domain claim / auto-join
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_domain_auto_assign_requires_owner_email_on_domain(monkeypatch):
    from src.controllers import teams

    service = MagicMock()
    service.get_team_member = AsyncMock(return_value={"role": "owner"})
    monkeypatch.setattr(teams, "TeamService", lambda _db: service)
    tenant = SimpleNamespace(id=uuid.uuid4(), domain=None, auto_assign_domain_users="false")
    db = MagicMock(execute=AsyncMock(return_value=_result(tenant)), commit=AsyncMock(), refresh=AsyncMock())
    data = teams.TenantDomainUpdate(domain="corp.com", auto_assign_domain_users=True)

    with pytest.raises(HTTPException) as exc:
        await teams.update_domain_settings(data, db, SimpleNamespace(id=uuid.uuid4(), email="a@gmail.com"), tenant.id)
    assert exc.value.status_code == 400
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_domain_auto_join_skipped_without_owner_on_domain():
    from src.services.auth_service import AuthService

    company = SimpleNamespace(id=uuid.uuid4())
    owner = SimpleNamespace(email="attacker@other.io", email_verified_at="2026-01-01T00:00:00+00:00", status="ACTIVE")
    owners = MagicMock(scalars=lambda: MagicMock(all=lambda: [owner]))
    db = MagicMock(execute=AsyncMock(side_effect=[_result(company), owners]), commit=AsyncMock())
    joiner = SimpleNamespace(
        id=uuid.uuid4(), email="v@corp.com", email_verified_at="2026-01-01T00:00:00+00:00", status="ACTIVE"
    )

    assert await AuthService.auto_assign_domain_tenant(db, joiner) is None
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_domain_auto_join_with_verified_owner_domain():
    from src.services.auth_service import AuthService

    company = SimpleNamespace(id=uuid.uuid4())
    owner = SimpleNamespace(email="Boss@Corp.com", email_verified_at="2026-01-01T00:00:00+00:00", status="ACTIVE")
    owners = MagicMock(scalars=lambda: MagicMock(all=lambda: [owner]))
    db = MagicMock(
        execute=AsyncMock(side_effect=[_result(company), owners, _result(None), _result(None), _result(None)]),
        commit=AsyncMock(),
    )
    account = SimpleNamespace(
        id=uuid.uuid4(), email="new@corp.com", email_verified_at="2026-01-01T00:00:00+00:00", status="ACTIVE"
    )

    assert await AuthService.auto_assign_domain_tenant(db, account) is company
    assert db.add.call_args.args[0].tenant_id == company.id


@pytest.mark.asyncio
async def test_register_no_longer_auto_joins_before_verification(monkeypatch):
    from src.services.auth_service import AuthService

    called = AsyncMock()
    monkeypatch.setattr(AuthService, "auto_assign_domain_tenant", called)
    db = MagicMock(execute=AsyncMock(return_value=_result(None)), flush=AsyncMock(), commit=AsyncMock())
    db.refresh = AsyncMock()
    monkeypatch.setattr("src.services.auth_service.SubscriptionService", MagicMock(side_effect=RuntimeError("skip")))
    await AuthService.register(db, "new@corp.com", "Str0ng!Passw0rd#", "New")
    called.assert_not_awaited()


# ---------------------------------------------------------------------------
# Finding 6: email change
# ---------------------------------------------------------------------------


def _profile(monkeypatch, password_hash):
    from src.services.auth_service import AuthService
    from src.services.profile.profile_service import ProfileService

    account = SimpleNamespace(id=uuid.uuid4(), email="old@corp.com", password_hash=password_hash, name="N")
    db = MagicMock(execute=AsyncMock(side_effect=[_result(account), _result(None)]), commit=AsyncMock())
    db.refresh = AsyncMock()
    monkeypatch.setattr(AuthService, "verify_password", lambda plain, hashed: plain == "right")
    service = ProfileService(db)
    notify = AsyncMock()
    monkeypatch.setattr(service, "_notify_email_change", notify)
    return service, account, notify


@pytest.mark.asyncio
@pytest.mark.parametrize("password", [None, "wrong"])
async def test_email_change_requires_current_password(monkeypatch, password):
    service, account, notify = _profile(monkeypatch, "hash")
    with pytest.raises(ValueError, match="current password"):
        await service.update_profile(account.id, email="evil@x.com", current_password=password)
    assert account.email == "old@corp.com"
    notify.assert_not_awaited()


@pytest.mark.asyncio
async def test_email_change_with_password_notifies(monkeypatch):
    service, account, notify = _profile(monkeypatch, "hash")
    await service.update_profile(account.id, email="new@corp.com", current_password="right")
    # Two-step: the address only changes once the link sent to the new address is confirmed
    assert account.email == "old@corp.com" and account.pending_email == "new@corp.com"
    assert account.pending_email_token and account.pending_email_expires_at
    notify.assert_awaited_once()
    assert notify.await_args.args[0] is account


@pytest.mark.asyncio
async def test_unchanged_email_needs_no_password(monkeypatch):
    service, account, notify = _profile(monkeypatch, "hash")
    await service.update_profile(account.id, email="OLD@corp.com", name="Renamed")
    assert account.name == "Renamed" and account.email == "old@corp.com"
    notify.assert_not_awaited()


# ---------------------------------------------------------------------------
# Finding 10: refresh tenant membership, session id on access token, lockout, websocket
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("is_member", [True, False])
async def test_refresh_only_mints_for_member_tenant(monkeypatch, is_member):
    from src.services import session_service

    account = SimpleNamespace(id=uuid.uuid4(), status="ACTIVE", auth_version=0)
    own_tenant, requested = uuid.uuid4(), uuid.uuid4()
    blacklist = MagicMock()
    blacklist.is_blacklisted.return_value = False
    blacklist.get_account_token_version.return_value = 0
    blacklist.validate_refresh_token_family.return_value = True
    blacklist.get_session_created_at.return_value = __import__("time").time()
    monkeypatch.setattr(session_service, "get_token_blacklist_service", lambda: blacklist)
    monkeypatch.setattr(
        session_service.AuthService,
        "decode_token",
        lambda _: {"sub": str(account.id), "type": "refresh", "fid": "fam", "ver": 0},
    )
    monkeypatch.setattr(session_service.AuthService, "validate_account_auth_version", lambda *a: None)
    create = AsyncMock(return_value={"access_token": "x"})
    monkeypatch.setattr(session_service.SessionService, "create_session", create)
    db = MagicMock(execute=AsyncMock(side_effect=[_result(account)]))

    async def select(_db, _account, _ip, *, preferred_tenant_id=None):
        # select_login_tenant only ever returns a workspace the account belongs to
        return (requested if is_member else own_tenant), False

    monkeypatch.setattr(session_service, "select_login_tenant", select)

    await session_service.SessionService.refresh_session(db, "rt", requested)

    assert create.await_args.args[2] == (requested if is_member else own_tenant)


def test_access_token_carries_session_family():
    from src.services.auth_service import AuthService

    token = AuthService.generate_access_token(uuid.uuid4(), family_id="fam-1")
    assert AuthService.decode_token(token)["fid"] == "fam-1"


def test_lockout_is_per_email_and_ip_with_global_ceiling():
    from src.services.auth_service import AuthService

    keys = AuthService._lockout_keys("V@Corp.com", "203.0.113.5")
    assert keys == [
        ("auth:lockout:v@corp.com:ip:203.0.113.5", AuthService._LOCKOUT_THRESHOLD),
        ("auth:lockout:v@corp.com", AuthService._GLOBAL_LOCKOUT_THRESHOLD),
    ]
    assert AuthService._GLOBAL_LOCKOUT_THRESHOLD > AuthService._LOCKOUT_THRESHOLD


@pytest.mark.asyncio
async def test_attacker_ip_failures_do_not_lock_victim_ip(monkeypatch):
    import time

    from src.services.auth_service import AuthService

    counts = {"auth:lockout:v@corp.com:ip:6.6.6.6": 5, "auth:lockout:v@corp.com": 5}
    redis = MagicMock()
    redis.zcard.side_effect = lambda key: counts.get(key, 0)
    redis.zrange.return_value = [("t", time.time())]
    monkeypatch.setattr(AuthService, "_get_redis_client", staticmethod(lambda: redis))

    assert (await AuthService._check_account_lockout("v@corp.com", "6.6.6.6"))[0] is True
    assert (await AuthService._check_account_lockout("v@corp.com", "1.1.1.1"))[0] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "owner_matches,same_tenant,expected", [(False, False, False), (True, False, True), (False, True, True)]
)
async def test_websocket_public_agent_conversation_requires_ownership(
    monkeypatch, owner_matches, same_tenant, expected
):
    from src.services import websocket_auth_service as ws

    user, tenant = uuid.uuid4(), uuid.uuid4()
    conversation = SimpleNamespace(account_id=user if owner_matches else uuid.uuid4(), agent_id=uuid.uuid4())
    agent = SimpleNamespace(tenant_id=tenant if same_tenant else uuid.uuid4(), is_public=True)
    db = MagicMock(execute=AsyncMock(side_effect=[_result(conversation), _result(agent)]))

    class _Ctx:
        async def __aenter__(self):
            return db

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(ws, "get_async_session_factory", lambda: lambda: _Ctx())
    assert await ws._authorize_conversation_access(str(uuid.uuid4()), user, tenant) is expected


# ---------------------------------------------------------------------------
# Finding 9: extension redirect allowlist
# ---------------------------------------------------------------------------

EXT = "abcdefghijklmnopabcdefghijklmnop"


@pytest.mark.parametrize(
    "uri",
    [f"chrome-extension://{EXT}/cb", f"https://{EXT}.chromiumapp.org/", f"https://{EXT.upper()}.chromiumapp.org/"],
)
def test_extension_redirect_allowed_for_listed_id(monkeypatch, uri):
    from src.controllers.console import auth

    monkeypatch.setenv("ALLOWED_EXTENSION_IDS", EXT)
    auth._validate_redirect_uri(uri)


@pytest.mark.parametrize(
    "uri",
    [
        "chrome-extension://ponmlkjihgfedcbaponmlkjihgfedcba/cb",
        "https://ponmlkjihgfedcbaponmlkjihgfedcba.chromiumapp.org/",
        f"https://x.{EXT}.chromiumapp.org/",
        f"http://{EXT}.chromiumapp.org/",
        f"https://{EXT}.chromiumapp.org.evil.com/",
        "https://evil.com/",
    ],
)
def test_extension_redirect_rejected(monkeypatch, uri):
    from src.controllers.console import auth

    monkeypatch.setenv("ALLOWED_EXTENSION_IDS", EXT)
    with pytest.raises(HTTPException):
        auth._validate_redirect_uri(uri)


def test_extension_redirect_without_allowlist_still_works(monkeypatch):
    from src.controllers.console import auth

    monkeypatch.delenv("ALLOWED_EXTENSION_IDS", raising=False)
    auth._validate_redirect_uri(f"https://{EXT}.chromiumapp.org/")
    with pytest.raises(HTTPException):
        auth._validate_redirect_uri("chrome-extension://not-an-id/")
