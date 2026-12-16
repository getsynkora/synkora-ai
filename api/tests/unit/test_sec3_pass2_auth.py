"""Sign-in and session hardening: who may choose a workspace's identity provider, what an e-mail
verification link, an extension authorisation or a social-login code may open, and how often a
password may be guessed."""

import base64
import hashlib
import json
import time
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import bcrypt
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_token_payload, require_unpinned_session
from src.models.tenant import AccountRole, AccountStatus
from src.services.auth_service import AuthService

pytestmark = pytest.mark.unit

AUTH = "src.controllers.console.auth"


def _result(one=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = one
    result.scalars.return_value.first.return_value = one
    return result


def _db(*results):
    """A session whose execute() returns the given results in order (then empty results)."""
    db = MagicMock()
    queue = list(results)
    db.execute = AsyncMock(side_effect=lambda *_a, **_k: queue.pop(0) if queue else _result())
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    db.rollback = AsyncMock()
    return db


class FakeRedis:
    """Just enough of the async Redis client for counters and single-use codes."""

    def __init__(self):
        self.data: dict[str, object] = {}

    async def incr(self, key):
        self.data[key] = int(self.data.get(key, 0)) + 1
        return self.data[key]

    async def expire(self, key, seconds):
        pass

    async def delete(self, *keys):
        for key in keys:
            self.data.pop(key, None)

    async def setex(self, key, seconds, value):
        self.data[key] = value

    async def getdel(self, key):
        return self.data.pop(key, None)

    async def get(self, key):
        return self.data.get(key)


class FakeSessions:
    """The part of the token blacklist service that remembers when a session (family) started."""

    def __init__(self):
        self.started: dict[tuple[str, str], float] = {}
        self.invalidated: list[tuple[str, str]] = []

    def store_session_created_at(self, account_id, family_id, ts):
        self.started.setdefault((str(account_id), family_id), ts)  # NX, like the real one
        return True

    def get_session_created_at(self, account_id, family_id):
        return self.started.get((str(account_id), family_id))

    def invalidate_refresh_token_family(self, account_id, family_id):
        self.started.pop((str(account_id), family_id), None)
        self.invalidated.append((str(account_id), family_id))
        return True


def _app(router, db, account=None, token_payload=None):
    app = FastAPI()
    app.include_router(router)

    async def _get_db():
        yield db

    app.dependency_overrides[get_async_db] = _get_db
    if account is not None:
        app.dependency_overrides[get_current_account] = lambda: account
        app.dependency_overrides[require_unpinned_session] = lambda: None
        app.dependency_overrides[get_token_payload] = lambda: token_payload or {}
    return TestClient(app, raise_server_exceptions=False)


# ---------------------------------------------------------------------------
# Only the owner chooses the workspace's identity provider
# ---------------------------------------------------------------------------


def _required_roles(router, method: str, path: str) -> list[AccountRole]:
    route = next(r for r in router.routes if r.path == path and method in r.methods)
    roles: list[AccountRole] = []
    for dep in route.dependant.dependencies:
        roles += [c.cell_contents for c in dep.call.__closure__ or () if isinstance(c.cell_contents, AccountRole)]
    return roles


def test_only_the_owner_may_set_or_remove_the_identity_provider():
    from src.controllers import oidc_sso, okta_sso
    from src.controllers.console import saml_sso

    writes = [
        (oidc_sso.router, "POST", "/api/v1/sso/oidc/config"),
        (oidc_sso.router, "DELETE", "/api/v1/sso/oidc/config"),
        (saml_sso.saml_router, "POST", "/api/v1/saml/config"),
        (saml_sso.saml_router, "DELETE", "/api/v1/saml/config"),
    ] + [(okta_sso.router, method, f"{okta_sso.router.prefix}/config") for method in ("POST", "PUT", "DELETE")]
    for router, method, path in writes:
        # an admin who could point sign-in at their own IdP could sign in as the owner
        assert _required_roles(router, method, path) == [AccountRole.OWNER], (method, path)


def test_admins_can_still_read_the_identity_provider_config():
    from src.controllers import oidc_sso, okta_sso
    from src.controllers.console import saml_sso

    assert _required_roles(oidc_sso.router, "GET", "/api/v1/sso/oidc/config") == [AccountRole.ADMIN]
    assert _required_roles(saml_sso.saml_router, "GET", "/api/v1/saml/config") == [AccountRole.ADMIN]
    assert _required_roles(okta_sso.router, "GET", f"{okta_sso.router.prefix}/config") == [AccountRole.ADMIN]


# ---------------------------------------------------------------------------
# SAML sign-in ends with the HttpOnly cookie, not with a token in the address bar
# ---------------------------------------------------------------------------


async def test_saml_sign_in_puts_no_token_in_the_redirect_url():
    from src.controllers.console import saml_sso

    tenant_id = uuid.uuid4()
    request = MagicMock()
    request.client.host = "203.0.113.5"
    request.headers = {}
    session = {"access_token": "ACCESS.JWT", "refresh_token": "REFRESH.JWT"}

    with (
        patch.object(
            saml_sso.SAMLService, "process_response", AsyncMock(return_value={"email": "a@corp.com", "name": "A"})
        ),
        patch.object(
            saml_sso.SAMLService, "get_saml_config", AsyncMock(return_value=SimpleNamespace(jit_provisioning=False))
        ),
        patch.object(saml_sso.SAMLService, "get_or_create_account", AsyncMock(return_value=SimpleNamespace())),
        patch("src.services.auth_service.enforce_login_policies", AsyncMock()),
        patch.object(saml_sso.SessionService, "create_session", AsyncMock(return_value=session)),
    ):
        response = await saml_sso.saml_acs(request, str(tenant_id), SAMLResponse="x", RelayState="/agents", db=_db())

    location = response.headers["location"]
    assert location.endswith("/agents")
    assert "ACCESS.JWT" not in location and "#" not in location
    # the browser that completed the sign-in still gets its session
    cookie = response.headers["set-cookie"]
    assert "refresh_token=REFRESH.JWT" in cookie and "HttpOnly" in cookie


# ---------------------------------------------------------------------------
# A social-login exchange code only works in the browser that completed the sign-in
# ---------------------------------------------------------------------------


def _request(cookies: dict | None = None) -> Request:
    cookie_header = "; ".join(f"{k}={v}" for k, v in (cookies or {}).items())
    headers = [(b"cookie", cookie_header.encode())] if cookie_header else []
    return Request({"type": "http", "method": "GET", "path": "/", "headers": headers, "client": ("203.0.113.5", 1)})


async def _finish_social_login(social_auth, redis, state_data):
    """Run the end of a provider callback; returns (exchange code, cookie value or None)."""
    session = {"access_token": "ACCESS", "refresh_token": "REFRESH"}
    account = SimpleNamespace(id=uuid.uuid4(), two_factor_enabled=False, two_factor_secret=None)
    with (
        patch.object(social_auth, "_get_redis_client", return_value=redis),
        patch.object(social_auth, "select_login_tenant", AsyncMock(return_value=(uuid.uuid4(), False))),
        patch.object(social_auth.SessionService, "create_session", AsyncMock(return_value=session)),
    ):
        response = await social_auth._complete_social_login(_db(), _request(), account, None, state_data, "google")
    code = response.headers["location"].split("exchange_code=")[1].split("&")[0]
    cookie = response.headers.get("set-cookie")
    nonce = cookie.split("social_login_exchange=")[1].split(";")[0] if cookie else None
    if cookie:
        assert "HttpOnly" in cookie
    return code, nonce


_WEB_STATE = {"redirect_url": "https://app.example.com/signin", "nonce_hash": "h" * 64}
_MOBILE_VERIFIER = "v" * 64
_MOBILE_STATE = {
    "redirect_url": "synkora://auth-callback",
    "code_challenge": base64.urlsafe_b64encode(hashlib.sha256(_MOBILE_VERIFIER.encode()).digest())
    .rstrip(b"=")
    .decode(),
}


@pytest.mark.parametrize("cookies", [{}, {"social_login_exchange": "another-browsers-nonce"}])
async def test_web_exchange_code_is_refused_in_another_browser(cookies):
    from src.controllers import social_auth

    redis = FakeRedis()
    code, nonce = await _finish_social_login(social_auth, redis, dict(_WEB_STATE))
    assert nonce

    with patch.object(social_auth, "_get_redis_client", return_value=redis), pytest.raises(HTTPException) as refused:
        await social_auth._exchange_code_for_tokens(code, None, _request(cookies))
    assert refused.value.status_code == 400
    assert not redis.data  # the code is spent


async def test_web_exchange_code_works_in_the_browser_that_signed_in():
    from src.controllers import social_auth

    redis = FakeRedis()
    code, nonce = await _finish_social_login(social_auth, redis, dict(_WEB_STATE))

    with patch.object(social_auth, "_get_redis_client", return_value=redis):
        response = await social_auth._exchange_code_for_tokens(code, None, _request({"social_login_exchange": nonce}))
    assert json.loads(response.body)["access_token"] == "ACCESS"


async def test_mobile_exchange_still_needs_no_cookie():
    from src.controllers import social_auth

    redis = FakeRedis()
    code, nonce = await _finish_social_login(social_auth, redis, dict(_MOBILE_STATE))
    assert nonce is None

    with patch.object(social_auth, "_get_redis_client", return_value=redis):
        response = await social_auth._exchange_code_for_tokens(code, _MOBILE_VERIFIER, _request())
    assert json.loads(response.body)["refresh_token"] == "REFRESH"


# ---------------------------------------------------------------------------
# Forgot-password answers the same for every address
# ---------------------------------------------------------------------------


def test_forgot_password_answer_does_not_reveal_a_scim_managed_account():
    from src.controllers.console import auth

    scim_account = SimpleNamespace(id=uuid.uuid4(), auth_provider="scim", reset_token=None)
    # account lookup, then "still a member of a workspace" -> SCIM-managed
    scim = _app(auth.router, _db(_result(scim_account), _result(uuid.uuid4()))).post(
        "/forgot-password", json={"email": "emp@corp.com"}
    )
    unknown = _app(auth.router, _db()).post("/forgot-password", json={"email": "nobody@corp.com"})

    assert (scim.status_code, scim.json()) == (unknown.status_code, unknown.json()) == (200, unknown.json())
    assert scim_account.reset_token is None  # and no reset link was issued


# ---------------------------------------------------------------------------
# The current password cannot be guessed past the per-account limit
# ---------------------------------------------------------------------------


def _password_account():
    return SimpleNamespace(
        id=uuid.uuid4(),
        email="user@example.com",
        password_hash=bcrypt.hashpw(b"right-password", bcrypt.gensalt(rounds=4)).decode(),
        password_history=[],
        auth_version=0,
    )


async def test_password_change_stops_accepting_guesses_after_the_limit():
    from src.services.profile.profile_service import ProfileService

    account = _password_account()
    redis = FakeRedis()
    with patch("src.config.redis.get_redis_async", return_value=redis):
        for _ in range(AuthService.CREDENTIAL_MAX_ATTEMPTS):
            ok, reason = await ProfileService(_db(_result(account))).change_password(account.id, "guess", "N3w!Pass#1")
            assert (ok, reason) == (False, "Current password is incorrect")
        # locked out: even the right password is not tried any more
        with pytest.raises(HTTPException) as locked:
            await ProfileService(_db(_result(account))).change_password(
                account.id, "right-password", "N3w!Passw0rd#xyz"
            )
    assert locked.value.status_code == 429
    assert account.auth_version == 0


async def test_password_change_with_the_right_password_clears_the_counter():
    from src.services.profile.profile_service import ProfileService

    account = _password_account()
    redis = FakeRedis()
    with (
        patch("src.config.redis.get_redis_async", return_value=redis),
        patch("src.services.security.token_blacklist.TokenBlacklistService") as blacklist,
    ):
        blacklist.return_value.blacklist_all_account_tokens.return_value = True
        await ProfileService(_db(_result(account))).change_password(account.id, "guess", "N3w!Passw0rd#xyz")
        assert redis.data == {f"credential_attempts:reauth:{account.id}": 1}
        outcome = await ProfileService(_db(_result(account))).change_password(
            account.id, "right-password", "N3w!Passw0rd#xyz"
        )
    assert outcome == (True, None)
    assert redis.data == {}


def test_password_routes_answer_429_once_the_account_is_locked():
    from src.controllers import profiles

    account = _password_account()
    redis = FakeRedis()
    db = _db()
    db.execute = AsyncMock(return_value=_result(account))
    client = _app(profiles.router, db, account=account)

    with patch("src.config.redis.get_redis_async", return_value=redis):
        for _ in range(AuthService.CREDENTIAL_MAX_ATTEMPTS):
            wrong = client.post("/profile/me/2fa/enable", json={"password": "wrong-guess"})
            assert wrong.status_code == 400
        # the counter is shared: both routes now refuse, even with the right password
        enable = client.post("/profile/me/2fa/enable", json={"password": "right-password"})
        change = client.post(
            "/profile/me/password",
            json={"current_password": "right-password", "new_password": "N3w!Passw0rd#xyz"},
        )
    assert enable.status_code == 429
    assert change.status_code == 429


def test_two_factor_setup_still_starts_with_the_right_password():
    from src.controllers import profiles

    account = _password_account()
    redis = FakeRedis()
    client = _app(profiles.router, _db(), account=account)
    with (
        patch("src.config.redis.get_redis_async", return_value=redis),
        patch.object(profiles.ProfileService, "enable_two_factor", AsyncMock()),
    ):
        assert client.post("/profile/me/2fa/enable", json={"password": "wrong-guess"}).status_code == 400
        response = client.post("/profile/me/2fa/enable", json={"password": "right-password"})
    assert response.status_code == 200 and response.json()["secret"]
    assert redis.data == {}


# ---------------------------------------------------------------------------
# E-mail verification activates a new account; it never undoes a suspension
# ---------------------------------------------------------------------------


def _unverified(status, **overrides):
    data = {
        "id": uuid.uuid4(),
        "email": "user@example.com",
        "status": status,
        "email_verified_at": None,
        "last_login_at": None,
        "email_verification_token": "stored-hash",
        "email_verification_sent_at": None,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


_BLOCKED_ACCOUNTS = [
    {"status": AccountStatus.SUSPENDED},
    {"status": AccountStatus.DELETED},
    # disabled for dormancy: INACTIVE, but it was verified / used before
    {"status": AccountStatus.INACTIVE, "email_verified_at": "2025-01-01T00:00:00+00:00"},
    {"status": AccountStatus.INACTIVE, "last_login_at": "2025-01-01T00:00:00+00:00"},
]


@pytest.mark.parametrize("fields", _BLOCKED_ACCOUNTS)
async def test_verification_link_does_not_reactivate_a_suspended_or_disabled_account(fields):
    account = _unverified(**fields)
    before = account.status
    db = _db(_result(account))

    with patch.object(AuthService, "auto_assign_domain_tenant", AsyncMock()) as auto_assign:
        assert await AuthService.verify_email(db, "token") is None

    assert account.status == before
    assert account.email_verification_token is None  # the link is dead
    auto_assign.assert_not_awaited()


async def test_verification_link_activates_a_new_account():
    account = _unverified(AccountStatus.INACTIVE)
    with (
        patch.object(AuthService, "auto_assign_domain_tenant", AsyncMock()),
        patch("src.utils.config_helper.get_app_base_url", AsyncMock(return_value="https://app")),
        patch("src.tasks.email_tasks.send_welcome_email_task"),
    ):
        assert await AuthService.verify_email(_db(_result(account)), "token") is account
    assert account.status == AccountStatus.ACTIVE and account.email_verified_at


@pytest.mark.parametrize("fields", _BLOCKED_ACCOUNTS)
async def test_no_verification_link_is_issued_for_a_suspended_or_disabled_account(fields):
    account = _unverified(**{**fields, "email_verification_token": None})
    db = _db(_result(account))

    with patch("src.services.auth_service.EmailService") as email:
        email.return_value.send_verification_email = AsyncMock(return_value={"success": True})
        result = await AuthService.send_verification_email(db, account.id)

    assert result["success"] is False
    assert account.email_verification_token is None
    email.return_value.send_verification_email.assert_not_called()


@pytest.mark.parametrize(
    ("account", "mailed"),
    [
        (_unverified(AccountStatus.SUSPENDED), False),
        (_unverified(AccountStatus.INACTIVE, last_login_at="2025-01-01T00:00:00+00:00"), False),
        (_unverified(AccountStatus.INACTIVE), True),
        (None, False),
    ],
)
def test_resend_verification_mails_only_accounts_waiting_for_it_and_answers_the_same(account, mailed):
    from src.controllers.console import auth

    client = _app(auth.router, _db(_result(account)))
    with (
        patch(f"{AUTH}.get_app_base_url", AsyncMock(return_value="https://app")),
        patch("src.tasks.email_tasks.send_verification_email_task") as task,
    ):
        response = client.post("/resend-verification", json={"email": "user@example.com"})

    assert response.status_code == 200
    assert response.json() == {"success": True, "message": "If the email exists, a verification link has been sent."}
    assert task.delay.called is mailed


# ---------------------------------------------------------------------------
# An extension session is worth no more than the dashboard session that authorised it
# ---------------------------------------------------------------------------

EXT_ID = "abcdefghijklmnopabcdefghijklmnop"
REDIRECT = f"https://{EXT_ID}.chromiumapp.org/"
VERIFIER = "v" * 43
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()


@pytest.fixture
def ext():
    from src.controllers.console import auth

    account = SimpleNamespace(id=uuid.uuid4(), status="ACTIVE")
    token_payload = {"fid": "dashboard-family"}
    db = _db()
    db.execute = AsyncMock(return_value=_result(account))
    redis, sessions = FakeRedis(), FakeSessions()
    create_session = AsyncMock(
        return_value={"access_token": "acc", "refresh_token": "ref", "expires_in": 900},
    )
    with (
        patch(f"{AUTH}._allowed_extension_ids", return_value={EXT_ID}),
        patch("src.config.redis.get_redis_async", return_value=redis),
        patch("src.services.security.token_blacklist.get_token_blacklist_service", return_value=sessions),
        patch(f"{AUTH}.select_login_tenant", AsyncMock(return_value=(uuid.uuid4(), False))),
        patch(f"{AUTH}.SessionService.create_session", create_session),
        patch(f"{AUTH}.SessionService.refresh_session", AsyncMock(return_value={"refresh_token": "ref2"})) as refresh,
    ):
        yield SimpleNamespace(
            client=_app(auth.router, db, account=account, token_payload=token_payload),
            account=account,
            token_payload=token_payload,
            redis=redis,
            sessions=sessions,
            create_session=create_session,
            refresh=refresh,
        )


def _authorize(ext):
    return ext.client.get(
        "/extension/authorize",
        params={"code_challenge": CHALLENGE, "state": "s" * 16, "redirect_uri": REDIRECT},
    )


def _token(ext, code):
    return ext.client.post(
        "/extension/token",
        json={"code": code, "code_verifier": VERIFIER, "redirect_uri": REDIRECT},
    )


def _refresh(ext, family_id):
    with patch.object(AuthService, "decode_token", return_value={"sub": str(ext.account.id), "fid": family_id}):
        return ext.client.post("/refresh", json={"refresh_token": "ref"})


def test_extension_session_inherits_the_start_time_of_the_session_that_authorised_it(ext):
    started = time.time() - 3 * 3600  # the dashboard sign-in is three hours old
    ext.sessions.started[(str(ext.account.id), "dashboard-family")] = started

    code = _authorize(ext).json()["code"]
    assert _token(ext, code).status_code == 200

    family_id = ext.create_session.await_args.kwargs["family_id"]
    assert family_id != "dashboard-family"
    # same lifetime cap as the parent, and not a "fresh sign-in" for re-authentication
    assert ext.sessions.get_session_created_at(ext.account.id, family_id) == started
    from src.services.session_service import SessionService

    assert SessionService.is_fresh_session(ext.account.id, family_id) is False


@pytest.mark.parametrize("token_payload", [{}, {"fid": "ended-family"}])
def test_extension_cannot_be_authorised_without_a_live_session(ext, token_payload):
    ext.token_payload.clear()
    ext.token_payload.update(token_payload)
    response = _authorize(ext)
    assert response.status_code == 403
    assert ext.redis.data == {}


@pytest.mark.parametrize("age_hours", [None, 10_000])
def test_extension_code_is_worthless_once_the_authorising_session_is_over(ext, age_hours):
    key = (str(ext.account.id), "dashboard-family")
    ext.sessions.started[key] = time.time()
    code = _authorize(ext).json()["code"]

    if age_hours is None:
        del ext.sessions.started[key]  # signed out / revoked
    else:
        ext.sessions.started[key] = time.time() - age_hours * 3600  # past the lifetime cap

    assert _token(ext, code).status_code == 401
    ext.create_session.assert_not_awaited()


def test_extension_session_ends_with_the_session_that_authorised_it(ext):
    key = (str(ext.account.id), "dashboard-family")
    ext.sessions.started[key] = time.time()
    assert _token(ext, _authorize(ext).json()["code"]).status_code == 200
    family_id = ext.create_session.await_args.kwargs["family_id"]

    assert _refresh(ext, family_id).status_code == 200  # parent alive: the extension keeps working

    del ext.sessions.started[key]  # the user revokes the dashboard session
    assert _refresh(ext, family_id).status_code == 401
    assert (str(ext.account.id), family_id) in ext.sessions.invalidated
    assert ext.refresh.await_count == 1


def test_ordinary_sessions_refresh_as_before(ext):
    assert _refresh(ext, "some-login-family").status_code == 200
    ext.refresh.assert_awaited_once()
