"""Additional coverage tests for the console auth controller."""

import base64
import hashlib
import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.controllers.console import auth as auth_module
from src.controllers.console.auth import router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_token_payload
from src.services.auth_service import SSO_TENANT_CLAIM

MOD = "src.controllers.console.auth"
PASSWORD = "SecureTestPass123!"
EXT_ID = "abcdefghijklmnopabcdefghijklmnop"
REDIRECT = f"chrome-extension://{EXT_ID}/"
SESSION = {"access_token": "acc", "refresh_token": "ref", "expires_in": 3600}


def _result(scalar):
    res = MagicMock()
    res.scalar_one_or_none.return_value = scalar
    return res


def _account(**overrides):
    data = {
        "id": uuid.uuid4(),
        "email": "user@example.com",
        "name": "User",
        "status": "ACTIVE",
        "two_factor_enabled": False,
        "two_factor_secret": None,
        "last_login_ip": None,
        "last_login_at": None,
        "interface_language": "en",
        "created_at": datetime(2025, 1, 1, tzinfo=UTC),
    }
    data.update(overrides)
    return SimpleNamespace(**data)


@pytest.fixture
def ctx():
    app = FastAPI()
    app.include_router(router)
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result(None))
    account = _account()
    token_payload: dict = {}

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_account] = lambda: account
    app.dependency_overrides[get_token_payload] = lambda: token_payload

    redis = AsyncMock()
    redis.get.return_value = None
    with (
        patch(f"{MOD}.AuthService") as auth_service,
        patch(f"{MOD}.SessionService") as session_service,
        patch(f"{MOD}.select_login_tenant", new=AsyncMock(return_value=(None, False))) as select_tenant,
        patch(f"{MOD}.enforce_login_policies", new=AsyncMock()) as enforce,
        patch(f"{MOD}.check_hibp", new=AsyncMock(return_value=False)) as hibp,
        patch(f"{MOD}.get_app_base_url", new=AsyncMock(return_value="https://app.test")),
        patch("src.utils.config_helper.get_app_base_url", new=AsyncMock(return_value="https://app.test")),
        patch("src.config.redis.get_redis_async", return_value=redis) as get_redis,
        patch("src.services.activity.activity_log_service.ActivityLogService.queue_activity") as queue_activity,
    ):
        auth_service.authenticate = AsyncMock(return_value=account)
        auth_service.get_account_tenants = AsyncMock(return_value=[])
        auth_service.generate_2fa_temp_token = AsyncMock(return_value="temp-123")
        auth_service.consume_backup_code = AsyncMock(return_value=False)
        auth_service.register_credential_attempt = AsyncMock()
        auth_service.clear_credential_attempts = AsyncMock()
        auth_service.verify_totp = MagicMock(return_value=False)
        auth_service.register = AsyncMock()
        auth_service.request_password_reset = AsyncMock(return_value=None)
        auth_service.reset_password = AsyncMock()
        auth_service.verify_email = AsyncMock()
        auth_service.confirm_email_change = AsyncMock()
        session_service.create_session = AsyncMock(return_value=dict(SESSION))
        session_service.refresh_session = AsyncMock(return_value=dict(SESSION))
        session_service.revoke_session = AsyncMock()
        session_service.revoke_session_by_family = AsyncMock()
        session_service.switch_tenant = AsyncMock(return_value={"access_token": "new"})
        yield SimpleNamespace(
            client=TestClient(app),
            db=db,
            account=account,
            token_payload=token_payload,
            redis=redis,
            get_redis=get_redis,
            auth=auth_service,
            session=session_service,
            select_tenant=select_tenant,
            enforce=enforce,
            hibp=hibp,
            queue_activity=queue_activity,
        )


def _login(ctx, **extra):
    return ctx.client.post("/login", json={"email": "user@example.com", "password": PASSWORD, **extra})


# ---------------------------------------------------------------------------
# Login
# ---------------------------------------------------------------------------


class TestLoginFailures:
    def test_locked_account_is_429(self, ctx):
        ctx.auth.authenticate.side_effect = ValueError("Account locked. Try again in 15 minutes.")
        resp = _login(ctx)
        assert resp.status_code == 429
        assert "locked" in resp.json()["detail"]

    def test_failed_login_is_audited_for_known_account(self, ctx):
        known = SimpleNamespace(id=uuid.uuid4())
        ctx.auth.authenticate.return_value = None
        ctx.db.execute.return_value = _result(known)
        resp = ctx.client.post(
            "/login",
            json={"email": "user@example.com", "password": PASSWORD},
            headers={"user-agent": "pytest-agent"},
        )
        assert resp.status_code == 401
        assert resp.json()["detail"] == "Invalid email or password"
        kwargs = ctx.queue_activity.call_args.kwargs
        assert kwargs["action"] == "login_failed"
        assert kwargs["account_id"] == known.id
        assert kwargs["user_agent"] == "pytest-agent"

    def test_failed_login_audit_error_does_not_change_response(self, ctx):
        ctx.auth.authenticate.return_value = None
        ctx.db.execute.side_effect = RuntimeError("db down")
        resp = _login(ctx)
        assert resp.status_code == 401
        ctx.queue_activity.assert_not_called()

    def test_tenant_listing_failure_is_503(self, ctx):
        ctx.auth.get_account_tenants.side_effect = RuntimeError("db down")
        resp = _login(ctx)
        assert resp.status_code == 503
        ctx.session.create_session.assert_not_called()

    def test_admin_without_2fa_blocked_when_required(self, ctx, monkeypatch):
        monkeypatch.setattr(auth_module.settings, "require_2fa_for_admin", True)
        ctx.auth.get_account_tenants.return_value = [{"role": "OWNER"}]
        resp = _login(ctx)
        assert resp.status_code == 403
        assert resp.json()["detail"]["code"] == "2fa_required_for_role"
        ctx.session.create_session.assert_not_called()

    def test_member_not_blocked_when_admin_2fa_required(self, ctx, monkeypatch):
        monkeypatch.setattr(auth_module.settings, "require_2fa_for_admin", True)
        ctx.auth.get_account_tenants.return_value = [{"role": "NORMAL"}]
        resp = _login(ctx)
        assert resp.status_code == 200


class TestLoginSuccessDetails:
    def test_session_opens_in_selected_tenant_and_sets_cookie(self, ctx):
        tenant_id = uuid.uuid4()
        ctx.select_tenant.return_value = (tenant_id, True)
        resp = _login(ctx)
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == "no-store"
        cookie = resp.headers["set-cookie"]
        assert "refresh_token=ref" in cookie
        assert "HttpOnly" in cookie
        assert "Path=/console/api/auth/refresh" in cookie
        args, kwargs = ctx.session.create_session.await_args
        assert args[1] is ctx.account
        assert args[2] == tenant_id
        assert kwargs["mfa_setup_required"] is True
        success = ctx.queue_activity.call_args.kwargs
        assert success["action"] == "login_success"
        assert success["tenant_id"] == tenant_id
        assert ctx.account.last_login_ip == "testclient"

    def test_new_ip_triggers_notification(self, ctx):
        ctx.account.last_login_ip = "9.9.9.9"
        ctx.account.last_login_at = (datetime.now(UTC) - timedelta(days=2)).isoformat()
        with patch("src.tasks.email_tasks.send_new_login_notification") as task:
            resp = _login(ctx)
        assert resp.status_code == 200
        args = task.delay.call_args.args
        assert args[0] == str(ctx.account.id)
        assert args[1] == "testclient"

    def test_new_ip_within_an_hour_is_not_notified(self, ctx):
        ctx.account.last_login_ip = "9.9.9.9"
        # naive timestamp: treated as UTC
        ctx.account.last_login_at = (datetime.now(UTC) - timedelta(minutes=5)).replace(tzinfo=None).isoformat()
        with patch("src.tasks.email_tasks.send_new_login_notification") as task:
            resp = _login(ctx)
        assert resp.status_code == 200
        task.delay.assert_not_called()

    def test_unparseable_previous_login_still_notifies(self, ctx):
        ctx.account.last_login_ip = "9.9.9.9"
        ctx.account.last_login_at = "not-a-date"
        with patch("src.tasks.email_tasks.send_new_login_notification") as task:
            resp = _login(ctx)
        assert resp.status_code == 200
        task.delay.assert_called_once()

    def test_notification_and_audit_failures_do_not_break_login(self, ctx):
        ctx.account.last_login_ip = "9.9.9.9"
        ctx.queue_activity.side_effect = RuntimeError("queue down")
        with patch("src.tasks.email_tasks.send_new_login_notification") as task:
            task.delay.side_effect = RuntimeError("broker down")
            resp = _login(ctx)
        assert resp.status_code == 200
        assert resp.json()["data"]["access_token"] == "acc"

    def test_commit_failure_does_not_break_login(self, ctx):
        ctx.db.commit.side_effect = RuntimeError("db down")
        resp = _login(ctx)
        assert resp.status_code == 200
        assert resp.json()["success"] is True


class TestLoginTwoFactor:
    @pytest.fixture(autouse=True)
    def _enable_2fa(self, ctx):
        ctx.account.two_factor_enabled = True
        ctx.account.two_factor_secret = "JBSWY3DPEHPK3PXP"
        ctx.redis.getdel.return_value = json.dumps({"account_id": str(ctx.account.id)})
        ctx.redis.incr.return_value = 1

    def test_challenge_issued_without_code(self, ctx):
        resp = _login(ctx)
        assert resp.status_code == 200
        assert resp.json() == {
            "success": False,
            "requires_2fa": True,
            "temp_token": "temp-123",
            "message": "Two-factor authentication required",
        }
        ctx.auth.generate_2fa_temp_token.assert_awaited_once_with(ctx.account.id)
        ctx.session.create_session.assert_not_called()

    def test_redis_unavailable(self, ctx):
        ctx.get_redis.return_value = None
        resp = _login(ctx, two_factor_token="123456", temp_token="t")
        assert resp.status_code == 503

    def test_temp_token_required(self, ctx):
        resp = _login(ctx, two_factor_token="123456")
        assert resp.status_code == 400
        assert "temp_token is required" in resp.json()["detail"]

    def test_expired_pending_session(self, ctx):
        ctx.redis.getdel.return_value = None
        resp = _login(ctx, two_factor_token="123456", temp_token="t")
        assert resp.status_code == 401
        assert "expired" in resp.json()["detail"]
        ctx.redis.getdel.assert_awaited_once_with("2fa_pending:t")

    def test_pending_session_for_other_account(self, ctx):
        ctx.redis.getdel.return_value = json.dumps({"account_id": str(uuid.uuid4())})
        resp = _login(ctx, two_factor_token="123456", temp_token="t")
        assert resp.status_code == 401
        assert resp.json()["detail"] == "Invalid two-factor session."

    def test_too_many_attempts(self, ctx):
        # The limit is counted per account (not per single-use challenge token)
        ctx.auth.register_credential_attempt.side_effect = HTTPException(status_code=429, detail="Too many attempts")
        resp = _login(ctx, two_factor_token="123456", temp_token="t")
        assert resp.status_code == 429
        ctx.auth.register_credential_attempt.assert_awaited_once_with(ctx.account.id, "2fa")
        ctx.auth.verify_totp.assert_not_called()
        ctx.session.create_session.assert_not_called()

    def test_valid_totp(self, ctx):
        ctx.auth.verify_totp.return_value = True
        resp = _login(ctx, two_factor_token="123456", temp_token="t")
        assert resp.status_code == 200
        assert resp.json()["success"] is True
        # The account (whose stored secret is encrypted) is handed to the verifier, not the raw column
        ctx.auth.verify_totp.assert_called_once_with(ctx.account, "123456")
        ctx.auth.register_credential_attempt.assert_awaited_once_with(ctx.account.id, "2fa")
        ctx.auth.clear_credential_attempts.assert_awaited_once_with(ctx.account.id, "2fa")
        ctx.auth.consume_backup_code.assert_not_called()

    def test_backup_code_fallback(self, ctx):
        ctx.auth.consume_backup_code.return_value = True
        resp = _login(ctx, two_factor_token="AB12CD34EF", temp_token="t")
        assert resp.status_code == 200
        ctx.auth.consume_backup_code.assert_awaited_once_with(ctx.account.id, "AB12CD34EF", ctx.db)

    def test_invalid_code_is_audited(self, ctx):
        membership = SimpleNamespace(tenant_id=uuid.uuid4())
        ctx.db.execute.return_value = _result(membership)
        resp = _login(ctx, two_factor_token="123456", temp_token="t")
        assert resp.status_code == 401
        assert resp.json()["detail"] == "Invalid two-factor authentication code"
        kwargs = ctx.queue_activity.call_args.kwargs
        assert kwargs["action"] == "mfa_failed"
        assert kwargs["tenant_id"] == membership.tenant_id
        # A failed guess stays counted against the account
        ctx.auth.clear_credential_attempts.assert_not_called()
        ctx.session.create_session.assert_not_called()

    def test_invalid_code_audit_failure_still_rejects(self, ctx):
        ctx.db.execute.side_effect = RuntimeError("db down")
        resp = _login(ctx, two_factor_token="123456", temp_token="t")
        assert resp.status_code == 401
        ctx.queue_activity.assert_not_called()


# ---------------------------------------------------------------------------
# Register / refresh / logout / me / switch-tenant
# ---------------------------------------------------------------------------

REGISTER_BODY = {"email": "new@example.com", "password": "Str0ng!Passw0rd#x", "name": "New User"}


class TestRegister:
    def test_breached_password_rejected(self, ctx):
        ctx.hibp.return_value = True
        resp = ctx.client.post("/register", json=REGISTER_BODY)
        assert resp.status_code == 422
        assert "data breach" in resp.json()["detail"]
        ctx.auth.register.assert_not_called()

    def test_weak_password_rejected_by_validator(self, ctx):
        resp = ctx.client.post("/register", json={**REGISTER_BODY, "password": "aaaaaaaaaaaa"})
        assert resp.status_code == 422
        ctx.auth.register.assert_not_called()

    def test_email_queue_failure_does_not_fail_registration(self, ctx):
        account = _account(status="PENDING")
        tenant = SimpleNamespace(id=uuid.uuid4(), name="T", plan="free", status="active")
        ctx.auth.register.return_value = (account, tenant)
        with patch("src.tasks.email_tasks.send_verification_email_task") as task:
            task.delay.side_effect = RuntimeError("broker down")
            resp = ctx.client.post("/register", json=REGISTER_BODY)
        assert resp.status_code == 201
        body = resp.json()
        assert body["data"]["account"]["id"] == str(account.id)
        assert body["data"]["tenant"]["id"] == str(tenant.id)
        assert "access_token" not in body["data"]


class TestRefresh:
    def test_cookie_from_untrusted_origin_rejected(self, ctx):
        with patch(f"{MOD}.allowed_dashboard_origin", return_value=False):
            ctx.client.cookies.set("refresh_token", "cookie-token")
            resp = ctx.client.post("/refresh", json={}, headers={"origin": "https://evil.test"})
        assert resp.status_code == 403
        ctx.session.refresh_session.assert_not_called()

    def test_cookie_takes_priority_over_body(self, ctx):
        with patch(f"{MOD}.allowed_dashboard_origin", return_value=True):
            ctx.client.cookies.set("refresh_token", "cookie-token")
            resp = ctx.client.post("/refresh", json={"refresh_token": "body-token"})
        assert resp.status_code == 200
        assert ctx.session.refresh_session.await_args.args[1] == "cookie-token"
        assert "refresh_token=ref" in resp.headers["set-cookie"]
        assert resp.headers["cache-control"] == "no-store"

    def test_missing_token(self, ctx):
        resp = ctx.client.post("/refresh", json={})
        assert resp.status_code == 401
        assert resp.json()["detail"] == "Refresh token is required"

    def test_invalid_tenant_id_is_401(self, ctx):
        resp = ctx.client.post("/refresh", json={"refresh_token": "t", "tenant_id": "nope"})
        assert resp.status_code == 401
        ctx.session.refresh_session.assert_not_called()


class TestLogout:
    def test_plain_session_revokes_everything(self, ctx):
        resp = ctx.client.post("/logout")
        assert resp.status_code == 200
        ctx.session.revoke_session.assert_awaited_once_with(ctx.db, ctx.account.id)
        ctx.session.revoke_session_by_family.assert_not_called()
        assert ctx.queue_activity.call_args.kwargs["action"] == "logout"
        assert "refresh_token=" in resp.headers["set-cookie"]

    def test_sso_pinned_session_only_ends_itself(self, ctx):
        ctx.token_payload.update({SSO_TENANT_CLAIM: str(uuid.uuid4()), "fid": "family-1"})
        resp = ctx.client.post("/logout", headers={"Authorization": "Bearer tok-abc"})
        assert resp.status_code == 200
        ctx.session.revoke_session.assert_awaited_once_with(ctx.db, ctx.account.id, access_token="tok-abc")
        ctx.session.revoke_session_by_family.assert_awaited_once_with(ctx.account.id, "family-1")

    def test_sso_pinned_session_without_bearer_header(self, ctx):
        ctx.token_payload.update({SSO_TENANT_CLAIM: str(uuid.uuid4()), "fid": "family-1"})
        ctx.queue_activity.side_effect = RuntimeError("queue down")
        resp = ctx.client.post("/logout")
        assert resp.status_code == 200
        assert resp.json()["success"] is True
        ctx.session.revoke_session.assert_not_called()
        ctx.session.revoke_session_by_family.assert_awaited_once_with(ctx.account.id, "family-1")


class TestMe:
    def test_cache_hit(self, ctx):
        ctx.redis.get.return_value = json.dumps({"success": True, "data": {"cached": True}})
        resp = ctx.client.get("/me")
        assert resp.json() == {"success": True, "data": {"cached": True}}
        ctx.auth.get_account_tenants.assert_not_called()
        ctx.redis.get.assert_awaited_once_with(f"me:{ctx.account.id}")

    def test_cache_miss_populates_cache(self, ctx):
        ctx.account.interface_language = None
        ctx.auth.get_account_tenants.return_value = [{"id": "t1"}]
        resp = ctx.client.get("/me")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["tenants"] == [{"id": "t1"}]
        assert data["account"]["interface_language"] == auth_module.DEFAULT_LANGUAGE
        key, ttl, payload = ctx.redis.setex.await_args.args
        assert key == f"me:{ctx.account.id}"
        assert ttl == 60
        assert json.loads(payload)["data"]["account"]["email"] == ctx.account.email

    def test_redis_errors_are_ignored(self, ctx):
        ctx.redis.get.side_effect = RuntimeError("down")
        ctx.redis.setex.side_effect = RuntimeError("down")
        resp = ctx.client.get("/me")
        assert resp.status_code == 200
        assert resp.json()["data"]["account"]["id"] == str(ctx.account.id)

    def test_without_redis(self, ctx):
        ctx.get_redis.return_value = None
        resp = ctx.client.get("/me")
        assert resp.status_code == 200
        ctx.auth.get_account_tenants.assert_awaited_once_with(ctx.db, ctx.account.id)


class TestSwitchTenant:
    def test_invalid_uuid(self, ctx):
        resp = ctx.client.post("/switch-tenant", json={"tenant_id": "nope"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid tenant ID format"

    def test_success_keeps_session_family(self, ctx):
        tenant_id = uuid.uuid4()
        ctx.token_payload["fid"] = "family-9"
        resp = ctx.client.post("/switch-tenant", json={"tenant_id": str(tenant_id)})
        assert resp.status_code == 200
        assert resp.json()["data"] == {"access_token": "new"}
        assert resp.headers["cache-control"] == "no-store"
        args, kwargs = ctx.session.switch_tenant.await_args
        assert args[1:] == (ctx.account.id, tenant_id)
        assert kwargs["family_id"] == "family-9"
        assert kwargs["session_claims"] == ctx.token_payload
        assert kwargs["client_ip"] == "testclient"

    def test_policy_rejection_is_403(self, ctx):
        ctx.session.switch_tenant.side_effect = ValueError("Not a member of this workspace")
        resp = ctx.client.post("/switch-tenant", json={"tenant_id": str(uuid.uuid4())})
        assert resp.status_code == 403
        assert resp.json()["detail"] == "Not a member of this workspace"


# ---------------------------------------------------------------------------
# Password reset / email verification
# ---------------------------------------------------------------------------


class TestPasswordAndEmail:
    def test_forgot_password_queue_failure_still_succeeds(self, ctx):
        ctx.auth.request_password_reset.return_value = (SimpleNamespace(email="user@example.com"), "reset-tok")
        with patch("src.tasks.email_tasks.send_password_reset_email_task") as task:
            task.delay.side_effect = RuntimeError("broker down")
            resp = ctx.client.post("/forgot-password", json={"email": "user@example.com"})
        assert resp.status_code == 200
        assert resp.json()["success"] is True
        task.delay.assert_called_once_with(
            email="user@example.com", reset_token="reset-tok", base_url="https://app.test"
        )

    def test_reset_password_breached(self, ctx):
        ctx.hibp.return_value = True
        resp = ctx.client.post("/reset-password", json={"token": "t", "new_password": "Str0ng!Passw0rd#x"})
        assert resp.status_code == 422
        ctx.auth.reset_password.assert_not_called()

    def test_reset_password_unavailable(self, ctx):
        ctx.auth.reset_password.side_effect = RuntimeError("redis down")
        resp = ctx.client.post("/reset-password", json={"token": "t", "new_password": "Str0ng!Passw0rd#x"})
        assert resp.status_code == 503

    def test_reset_password_weak_password(self, ctx):
        resp = ctx.client.post("/reset-password", json={"token": "t", "new_password": "short"})
        assert resp.status_code == 422
        ctx.auth.reset_password.assert_not_called()

    def test_verify_email_expired_link(self, ctx):
        ctx.auth.verify_email.return_value = {"error": "verification_link_expired", "message": "Link expired"}
        resp = ctx.client.post("/verify-email", json={"token": "t"})
        assert resp.status_code == 410
        assert resp.json()["detail"] == "Link expired"

    def test_confirm_email_change_success(self, ctx):
        account = _account(email="new@example.com")
        ctx.auth.confirm_email_change.return_value = account
        resp = ctx.client.post("/confirm-email-change", json={"token": "tok"})
        assert resp.status_code == 200
        assert resp.json()["data"]["account"] == {"id": str(account.id), "email": "new@example.com", "name": "User"}
        ctx.auth.confirm_email_change.assert_awaited_once_with(ctx.db, "tok")

    def test_confirm_email_change_expired(self, ctx):
        ctx.auth.confirm_email_change.return_value = {"error": "verification_link_expired", "message": "Expired"}
        resp = ctx.client.post("/confirm-email-change", json={"token": "tok"})
        assert resp.status_code == 410

    def test_confirm_email_change_invalid(self, ctx):
        ctx.auth.confirm_email_change.return_value = None
        resp = ctx.client.post("/confirm-email-change", json={"token": "tok"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid confirmation token"

    def test_resend_verification_queue_failure_still_succeeds(self, ctx):
        account = _account()
        ctx.db.execute.return_value = _result(account)
        with patch("src.tasks.email_tasks.send_verification_email_task") as task:
            task.delay.side_effect = RuntimeError("broker down")
            resp = ctx.client.post("/resend-verification", json={"email": "user@example.com"})
        assert resp.status_code == 200
        task.delay.assert_called_once_with(account_id=str(account.id), base_url="https://app.test")


# ---------------------------------------------------------------------------
# Chrome extension PKCE
# ---------------------------------------------------------------------------


class TestExtensionHelpers:
    def test_allowed_ids_from_list_setting(self, monkeypatch):
        monkeypatch.setattr(auth_module, "settings", SimpleNamespace(allowed_extension_ids=[" ABC ", "", "def"]))
        assert auth_module._allowed_extension_ids() == {"abc", "def"}

    def test_allowed_ids_from_env(self, monkeypatch):
        monkeypatch.setattr(auth_module, "settings", SimpleNamespace())
        monkeypatch.setenv("ALLOWED_EXTENSION_IDS", "AAA, bbb ,,")
        assert auth_module._allowed_extension_ids() == {"aaa", "bbb"}

    @pytest.mark.parametrize(
        "uri",
        [
            "https://example.com/callback",
            "chrome-extension://tooshort/",
            f"chrome-extension://{EXT_ID}:8080/",
            f"https://user:pw@{EXT_ID}.chromiumapp.org/",
            f"http://{EXT_ID}.chromiumapp.org/",
        ],
    )
    def test_invalid_redirect_uris(self, uri):
        with pytest.raises(HTTPException) as exc:
            auth_module._validate_redirect_uri(uri)
        assert exc.value.status_code == 400

    def test_unconfigured_allowlist_accepts_wellformed_id(self):
        with patch(f"{MOD}._allowed_extension_ids", return_value=set()):
            assert auth_module._validate_redirect_uri(REDIRECT) is None

    def test_allowlist_enforced(self):
        with patch(f"{MOD}._allowed_extension_ids", return_value={"p" * 32}):
            with pytest.raises(HTTPException) as exc:
                auth_module._validate_redirect_uri(REDIRECT)
            assert exc.value.detail == "This browser extension is not allowed to sign in"
            assert auth_module._validate_redirect_uri(f"https://{'p' * 32}.chromiumapp.org/") is None


@pytest.fixture
def ext(ctx):
    # The authorising dashboard session (family "parent-fid") started a minute ago
    ctx.token_payload["fid"] = "parent-fid"
    ctx.parent_started_at = time.time() - 60
    with (
        patch(f"{MOD}._allowed_extension_ids", return_value={EXT_ID}),
        patch(f"{MOD}._session_started_at", side_effect=lambda _a, fid: ctx.parent_started_at if fid else None),
        patch("src.services.security.token_blacklist.get_token_blacklist_service") as blacklist,
    ):
        ctx.blacklist = blacklist.return_value
        yield ctx


class TestExtensionAuthorize:
    PARAMS = {"code_challenge": "c" * 43, "state": "s" * 16, "redirect_uri": REDIRECT}

    def test_unsupported_method(self, ext):
        resp = ext.client.get("/extension/authorize", params={**self.PARAMS, "code_challenge_method": "plain"})
        assert resp.status_code == 400
        assert "S256" in resp.json()["detail"]

    def test_challenge_length(self, ext):
        resp = ext.client.get("/extension/authorize", params={**self.PARAMS, "code_challenge": "short"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid code_challenge length"

    def test_redis_unavailable(self, ext):
        ext.get_redis.return_value = None
        resp = ext.client.get("/extension/authorize", params=self.PARAMS)
        assert resp.status_code == 503

    def test_bad_redirect(self, ext):
        resp = ext.client.get("/extension/authorize", params={**self.PARAMS, "redirect_uri": "https://evil.test/"})
        assert resp.status_code == 400
        ext.redis.setex.assert_not_called()

    def test_code_issued_and_stored(self, ext):
        sso_tenant = str(uuid.uuid4())
        ext.token_payload[SSO_TENANT_CLAIM] = sso_tenant
        resp = ext.client.get("/extension/authorize", params=self.PARAMS)
        assert resp.status_code == 200
        body = resp.json()
        assert body["state"] == "s" * 16
        key, ttl, payload = ext.redis.setex.await_args.args
        assert key == f"ext_auth_code:{body['code']}"
        assert ttl == 600
        assert json.loads(payload) == {
            "account_id": str(ext.account.id),
            "code_challenge": "c" * 43,
            "redirect_uri": REDIRECT,
            "sso_tid": sso_tenant,
            "parent_fid": "parent-fid",
        }


class TestExtensionToken:
    VERIFIER = "v" * 43

    def _challenge(self):
        digest = hashlib.sha256(self.VERIFIER.encode()).digest()
        return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()

    def _stored(self, ext, **overrides):
        data = {
            "account_id": str(ext.account.id),
            "code_challenge": self._challenge(),
            "redirect_uri": REDIRECT,
            "sso_tid": None,
            "parent_fid": "parent-fid",
        }
        data.update(overrides)
        ext.redis.getdel.return_value = json.dumps(data)

    def _post(self, ext, **overrides):
        body = {"code": "the-code", "code_verifier": self.VERIFIER, "redirect_uri": REDIRECT, **overrides}
        return ext.client.post("/extension/token", json=body)

    def test_redis_unavailable(self, ext):
        ext.get_redis.return_value = None
        assert self._post(ext).status_code == 503

    def test_unknown_code(self, ext):
        ext.redis.getdel.return_value = None
        resp = self._post(ext)
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid or expired authorization code"
        ext.redis.getdel.assert_awaited_once_with("ext_auth_code:the-code")

    def test_redirect_mismatch(self, ext):
        self._stored(ext, redirect_uri=f"https://{EXT_ID}.chromiumapp.org/")
        resp = self._post(ext)
        assert resp.status_code == 400
        assert resp.json()["detail"] == "redirect_uri mismatch"

    def test_pkce_failure(self, ext):
        self._stored(ext, code_challenge="x" * 43)
        resp = self._post(ext)
        assert resp.status_code == 400
        assert resp.json()["detail"] == "PKCE verification failed"
        ext.session.create_session.assert_not_called()

    def test_account_missing(self, ext):
        self._stored(ext)
        ext.db.execute.return_value = _result(None)
        assert self._post(ext).status_code == 401

    def test_inactive_account(self, ext):
        self._stored(ext)
        ext.db.execute.return_value = _result(_account(status="SUSPENDED"))
        resp = self._post(ext)
        assert resp.status_code == 401
        ext.session.create_session.assert_not_called()

    def test_tokens_issued_for_selected_tenant(self, ext):
        self._stored(ext)
        tenant_id = uuid.uuid4()
        ext.select_tenant.return_value = (tenant_id, True)
        ext.db.execute.return_value = _result(ext.account)
        resp = self._post(ext)
        assert resp.status_code == 200
        assert resp.json() == {
            "access_token": "acc",
            "refresh_token": "ref",
            "token_type": "Bearer",
            "expires_in": 3600,
        }
        args, kwargs = ext.session.create_session.await_args
        assert args[1:] == (ext.account, tenant_id)
        family_id = kwargs.pop("family_id")
        assert kwargs == {"sso_tenant_id": None, "mfa_setup_required": True}
        # the extension session starts when the authorising session started, not now
        ext.blacklist.store_session_created_at.assert_called_once_with(ext.account.id, family_id, ext.parent_started_at)
        ext.enforce.assert_not_called()

    def test_sso_pinned_code_yields_pinned_session(self, ext):
        sso_tenant = uuid.uuid4()
        self._stored(ext, sso_tid=str(sso_tenant))
        ext.db.execute.return_value = _result(ext.account)
        resp = self._post(ext)
        assert resp.status_code == 200
        ext.enforce.assert_awaited_once_with(
            ext.db, ext.account, "testclient", tenant_id=sso_tenant, sso_tenant_id=sso_tenant
        )
        ext.select_tenant.assert_not_called()
        args, kwargs = ext.session.create_session.await_args
        assert args[2] == sso_tenant
        kwargs.pop("family_id")
        assert kwargs == {"sso_tenant_id": str(sso_tenant), "mfa_setup_required": False}
