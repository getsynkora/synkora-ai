"""Additional unit tests for AuthService: lockout tracking, registration, password reset, email flows, backup codes."""

import hashlib
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from src.models import Account, AccountRole, AccountStatus, Tenant, TenantAccountJoin
from src.services import auth_service as mod
from src.services.auth_service import AuthService, enforce_login_policies, select_login_tenant


def _result(value=None, rows=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    result.scalars.return_value.all.return_value = rows or []
    result.scalars.return_value.first.return_value = value
    return result


@pytest.fixture
def db():
    session = MagicMock()
    session.execute = AsyncMock(return_value=_result(None))
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    session.flush = AsyncMock()
    session.rollback = AsyncMock()
    return session


@pytest.fixture
def inline_threads():
    """Run asyncio.to_thread callables inline so the Redis mocks are hit deterministically."""

    async def _inline(func, *args, **kwargs):
        return func(*args, **kwargs)

    with patch("asyncio.to_thread", _inline):
        yield


@pytest.fixture
def redis():
    client = MagicMock()
    with patch.object(AuthService, "_get_redis_client", return_value=client):
        yield client


class TestJwtHelpers:
    def test_issuer_and_audience_come_from_settings(self):
        assert AuthService._jwt_issuer() == mod.settings.jwt_issuer
        assert AuthService._jwt_audience() == mod.settings.jwt_audience

    def test_decode_without_audience_check(self):
        with (
            patch.object(mod.jwt, "decode", return_value={"sub": "a"}) as decode,
            patch("src.services.security.jwt_keys.get_verification_key", return_value="key"),
        ):
            assert AuthService.decode_token("tok", verify_audience=False) == {"sub": "a"}

        assert decode.call_args.args == ("tok", "key")
        assert decode.call_args.kwargs["options"] == {"verify_aud": False}
        assert "audience" not in decode.call_args.kwargs

    def test_redis_client_lookup(self):
        sentinel = object()
        with patch("src.config.redis.get_redis", return_value=sentinel):
            assert AuthService._get_redis_client() is sentinel
        with patch("src.config.redis.get_redis", side_effect=RuntimeError("down")):
            assert AuthService._get_redis_client() is None


@pytest.mark.usefixtures("inline_threads")
class TestAccountLockoutTracking:
    async def test_check_skipped_without_redis(self):
        with patch.object(AuthService, "_get_redis_client", return_value=None):
            assert await AuthService._check_account_lockout("a@b.co") == (False, None)

    async def test_locked_at_threshold_notifies_once(self, redis):
        redis.zcard.return_value = AuthService._LOCKOUT_THRESHOLD
        redis.zrange.return_value = [("x", time.time() - 60)]

        with patch.object(AuthService, "_notify_lockout") as notify:
            locked, message = await AuthService._check_account_lockout("A@b.co", "1.2.3.4")

        assert locked is True
        assert "Try again in 2" in message
        notify.assert_called_once_with(account_id=None, ip="1.2.3.4")
        assert redis.zcard.call_args.args == ("auth:lockout:a@b.co:ip:1.2.3.4",)

    async def test_locked_above_threshold_does_not_renotify(self, redis):
        redis.zcard.return_value = AuthService._LOCKOUT_THRESHOLD + 3
        redis.zrange.return_value = [("x", time.time() - 60)]
        with patch.object(AuthService, "_notify_lockout") as notify:
            locked, _ = await AuthService._check_account_lockout("a@b.co")
        assert locked is True
        notify.assert_not_called()

    async def test_expired_lockout_clears_attempts(self, redis):
        redis.zcard.return_value = AuthService._LOCKOUT_THRESHOLD
        redis.zrange.return_value = [("x", time.time() - AuthService._LOCKOUT_DURATION - 5)]

        assert await AuthService._check_account_lockout("a@b.co") == (False, None)
        redis.delete.assert_called_once_with("auth:lockout:a@b.co")

    async def test_check_fails_open_on_redis_error(self, redis):
        redis.zremrangebyscore.side_effect = RuntimeError("down")
        assert await AuthService._check_account_lockout("a@b.co") == (False, None)

    async def test_record_skipped_without_redis(self):
        with patch.object(AuthService, "_get_redis_client", return_value=None):
            assert await AuthService._record_failed_attempt("a@b.co") is None

    async def test_record_adds_attempt_and_alerts_at_threshold(self, redis):
        redis.zcard.return_value = AuthService._LOCKOUT_THRESHOLD
        with patch.object(AuthService, "_notify_lockout") as notify:
            await AuthService._record_failed_attempt("A@b.co")

        key, members = redis.zadd.call_args.args
        assert key == "auth:lockout:a@b.co"
        assert len(members) == 1
        redis.expire.assert_called_once_with(key, AuthService._LOCKOUT_WINDOW + 60)
        notify.assert_called_once_with(account_id="a@b.co", ip=None)

    async def test_record_swallows_redis_errors(self, redis):
        redis.zadd.side_effect = RuntimeError("down")
        assert await AuthService._record_failed_attempt("a@b.co") is None
        redis.expire.assert_not_called()

    async def test_clear_deletes_all_keys(self, redis):
        await AuthService._clear_failed_attempts("a@b.co", "1.2.3.4")
        redis.delete.assert_called_once_with("auth:lockout:a@b.co:ip:1.2.3.4", "auth:lockout:a@b.co")

    async def test_clear_without_redis(self):
        with patch.object(AuthService, "_get_redis_client", return_value=None):
            assert await AuthService._clear_failed_attempts("a@b.co") is None

    async def test_clear_swallows_errors(self, redis):
        redis.delete.side_effect = RuntimeError("down")
        assert await AuthService._clear_failed_attempts("a@b.co") is None
        redis.delete.assert_called_once()


OWNER_ROLE = SimpleNamespace(id=uuid.uuid4(), name="Owner")


@pytest.fixture
def subscriptions():
    with patch.object(mod, "SubscriptionService") as cls, patch.object(AuthService, "hash_password", return_value="h"):
        cls.return_value.get_plan_by_tier = AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4()))
        cls.return_value.create_subscription = AsyncMock()
        yield cls.return_value


def _added(db, cls):
    return [call.args[0] for call in db.add.call_args_list if isinstance(call.args[0], cls)]


@pytest.mark.parametrize("tenant_name", ["Acme", None])
class TestRegister:
    @pytest.mark.parametrize(
        ("role_lookups", "expected_role_id"),
        [
            ([_result(OWNER_ROLE)], OWNER_ROLE.id),
            ([_result(None), _result(OWNER_ROLE)], OWNER_ROLE.id),
            ([_result(None), _result(None), _result(rows=[SimpleNamespace(name="Viewer", id=1)])], None),
        ],
        ids=["Owner", "owner-lowercase", "no-owner-role"],
    )
    async def test_creates_inactive_account_and_owner_membership(
        self, db, subscriptions, tenant_name, role_lookups, expected_role_id
    ):
        db.execute.side_effect = [_result(None), *role_lookups]

        account, tenant = await AuthService.register(db, "ann@acme.io", "pw", "Ann", tenant_name=tenant_name)

        assert isinstance(account, Account)
        assert account.status == AccountStatus.INACTIVE
        assert account.password_hash == "h"
        assert isinstance(tenant, Tenant)
        assert tenant.name == (tenant_name or "Ann's Workspace")
        (membership,) = _added(db, TenantAccountJoin)
        assert membership.role == AccountRole.OWNER
        assert membership.role_id == expected_role_id
        db.commit.assert_awaited_once()
        subscriptions.create_subscription.assert_awaited_once()

    async def test_duplicate_email_rejected(self, db, subscriptions, tenant_name):
        db.execute.return_value = _result(SimpleNamespace(id=uuid.uuid4()))
        with pytest.raises(ValueError, match="Email already registered"):
            await AuthService.register(db, "ann@acme.io", "pw", "Ann", tenant_name=tenant_name)
        db.add.assert_not_called()

    async def test_subscription_failure_does_not_fail_registration(self, db, subscriptions, tenant_name):
        db.execute.side_effect = [_result(None), _result(OWNER_ROLE)]
        subscriptions.get_plan_by_tier.side_effect = RuntimeError("billing down")

        account, tenant = await AuthService.register(db, "ann@acme.io", "pw", "Ann", tenant_name=tenant_name)

        assert account.email == "ann@acme.io"
        assert tenant is not None
        subscriptions.create_subscription.assert_not_awaited()


def _verified_account(email="ann@acme.io"):
    return SimpleNamespace(
        id=uuid.uuid4(), email=email, email_verified_at="2025-01-01T00:00:00+00:00", status=AccountStatus.ACTIVE
    )


class TestAutoAssignDomainTenant:
    async def test_no_workspace_claims_the_domain(self, db):
        assert await AuthService.auto_assign_domain_tenant(db, _verified_account()) is None
        db.add.assert_not_called()

    async def test_existing_member_is_not_added_again(self, db):
        tenant = SimpleNamespace(id=uuid.uuid4())
        owner = _verified_account("boss@acme.io")
        db.execute.side_effect = [_result(tenant), _result(rows=[owner]), _result(SimpleNamespace(id=1))]

        assert await AuthService.auto_assign_domain_tenant(db, _verified_account()) is None
        db.add.assert_not_called()
        db.commit.assert_not_awaited()

    async def test_new_member_joins_with_normal_role(self, db):
        tenant = SimpleNamespace(id=uuid.uuid4())
        owner = _verified_account("boss@acme.io")
        member_role = SimpleNamespace(id=uuid.uuid4())
        account = _verified_account()
        db.execute.side_effect = [
            _result(tenant),
            _result(rows=[owner]),
            _result(None),
            _result(None),
            _result(member_role),
        ]

        assert await AuthService.auto_assign_domain_tenant(db, account) is tenant

        (membership,) = _added(db, TenantAccountJoin)
        assert membership.role == AccountRole.NORMAL
        assert membership.role_id == member_role.id
        assert (membership.tenant_id, membership.account_id) == (tenant.id, account.id)
        db.commit.assert_awaited_once()

    async def test_errors_never_propagate(self, db):
        db.execute.side_effect = RuntimeError("db down")
        assert await AuthService.auto_assign_domain_tenant(db, _verified_account()) is None


class TestCheckPermission:
    async def test_platform_admin_bypasses_membership_lookup(self, db):
        db.execute.return_value = _result(SimpleNamespace(is_platform_admin="true"))
        assert await AuthService.check_permission(db, uuid.uuid4(), uuid.uuid4(), AccountRole.OWNER) is True
        assert db.execute.await_count == 1


class TestPasswordReset:
    async def test_request_stores_hashed_token_with_expiry(self, db):
        account = SimpleNamespace(auth_provider="local", reset_token=None, reset_token_expires_at=None)
        db.execute.return_value = _result(account)

        returned, token = await AuthService.request_password_reset(db, "ann@acme.io")

        assert returned is account
        assert account.reset_token == AuthService.hash_token(token)
        assert account.reset_token != token
        expires = datetime.fromisoformat(account.reset_token_expires_at)
        assert timedelta(minutes=59) < expires - datetime.now(UTC) <= timedelta(hours=1)
        db.commit.assert_awaited_once()

    async def test_request_for_unknown_email(self, db):
        assert await AuthService.request_password_reset(db, "nobody@acme.io") is None

    async def test_request_rejects_scim_accounts(self, db):
        db.execute.return_value = _result(SimpleNamespace(id=uuid.uuid4(), auth_provider="scim"))
        # refused the same way as an unknown address
        assert await AuthService.request_password_reset(db, "ann@acme.io") is None
        db.commit.assert_not_awaited()

    async def test_reset_rejects_scim_accounts(self, db):
        db.execute.return_value = _result(SimpleNamespace(id=uuid.uuid4(), auth_provider="scim"))
        with pytest.raises(ValueError, match="managed via SSO/SCIM"):
            await AuthService.reset_password(db, "tok", "NewPassw0rd!")

    def _account(self, history):
        return SimpleNamespace(
            id=uuid.uuid4(),
            status="ACTIVE",
            auth_provider="local",
            reset_token="hash",
            reset_token_expires_at=(datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
            password_history=history,
            password_hash="old",
            auth_version=2,
            email_verified_at=None,
            email="ann@acme.io",
        )

    async def test_reset_rejects_reused_password(self, db):
        account = self._account(["old-hash"])
        db.execute.return_value = _result(account)
        with (
            patch.object(mod.bcrypt, "checkpw", return_value=True),
            pytest.raises(ValueError, match="cannot reuse any of your last 12 passwords"),
        ):
            await AuthService.reset_password(db, "tok", "NewPassw0rd!")
        assert account.password_hash == "old"
        db.commit.assert_not_awaited()

    async def test_reset_skips_corrupt_history_and_rotates_credentials(self, db):
        account = self._account([f"h{i}" for i in range(12)])
        db.execute.return_value = _result(account)
        with (
            patch.object(mod.bcrypt, "checkpw", side_effect=RuntimeError("corrupt hash")),
            patch.object(AuthService, "hash_password", return_value="new-hash"),
            patch("src.services.security.token_blacklist.TokenBlacklistService") as blacklist,
        ):
            blacklist.return_value.blacklist_all_account_tokens.return_value = True
            assert await AuthService.reset_password(db, "tok", "NewPassw0rd!") is account

        assert account.password_hash == "new-hash"
        assert account.auth_version == 3
        assert account.reset_token is None
        assert account.password_history[0] == "new-hash"
        assert len(account.password_history) == 12
        blacklist.return_value.blacklist_all_account_tokens.assert_called_once_with(account.id)
        db.commit.assert_awaited_once()


class TestSendVerificationEmail:
    async def test_unknown_account(self, db):
        assert await AuthService.send_verification_email(db, uuid.uuid4()) == {
            "success": False,
            "message": "Account not found.",
        }

    @pytest.mark.parametrize(
        ("send_result", "expected"),
        [
            ({"success": True}, {"success": True, "message": "Verification email sent successfully."}),
            (
                {"success": False, "message": "smtp down"},
                {"success": False, "message": "Failed to send verification email. Please try again later."},
            ),
        ],
    )
    async def test_sends_unhashed_token_scoped_to_first_tenant(self, db, send_result, expected):
        account = SimpleNamespace(
            id=uuid.uuid4(), email="ann@acme.io", email_verification_token=None, status=AccountStatus.ACTIVE
        )
        membership = SimpleNamespace(tenant_id=uuid.uuid4())
        db.execute.side_effect = [_result(account), _result(membership)]

        with patch.object(mod, "EmailService") as email_cls:
            email_cls.return_value.send_verification_email = AsyncMock(return_value=send_result)
            assert await AuthService.send_verification_email(db, account.id, base_url="https://app") == expected

        kwargs = email_cls.return_value.send_verification_email.await_args.kwargs
        assert kwargs["to_email"] == "ann@acme.io"
        assert kwargs["tenant_id"] == membership.tenant_id
        assert kwargs["base_url"] == "https://app"
        assert account.email_verification_token == AuthService.hash_token(kwargs["verification_token"])
        assert account.email_verification_sent_at is not None

    async def test_account_without_membership_sends_with_no_tenant(self, db):
        account = SimpleNamespace(id=uuid.uuid4(), email="ann@acme.io", status=AccountStatus.ACTIVE)
        db.execute.side_effect = [_result(account), _result(None)]
        with patch.object(mod, "EmailService") as email_cls:
            email_cls.return_value.send_verification_email = AsyncMock(return_value={"success": True})
            await AuthService.send_verification_email(db, account.id)
        assert email_cls.return_value.send_verification_email.await_args.kwargs["tenant_id"] is None


class TestVerifyEmail:
    async def test_link_older_than_72h_is_expired(self, db):
        sent = (datetime.now(UTC) - timedelta(hours=80)).replace(tzinfo=None).isoformat()
        account = SimpleNamespace(
            email_verification_sent_at=sent, email_verification_token="h", status=AccountStatus.INACTIVE
        )
        db.execute.return_value = _result(account)

        result = await AuthService.verify_email(db, "tok")

        assert result["error"] == "verification_link_expired"
        assert account.status == AccountStatus.INACTIVE
        db.commit.assert_not_awaited()

    async def test_welcome_email_failure_does_not_block_verification(self, db):
        account = SimpleNamespace(
            id=uuid.uuid4(),
            email_verification_sent_at=datetime.now(UTC) - timedelta(hours=1),
            email_verification_token="h",
            email_verified_at=None,
            last_login_at=None,
            status=AccountStatus.INACTIVE,
        )
        db.execute.return_value = _result(account)

        with (
            patch.object(AuthService, "auto_assign_domain_tenant", AsyncMock()) as auto_assign,
            patch("src.utils.config_helper.get_app_base_url", AsyncMock(side_effect=RuntimeError("no config"))),
        ):
            assert await AuthService.verify_email(db, "tok") is account

        assert account.status == AccountStatus.ACTIVE
        assert account.email_verification_token is None
        assert account.email_verified_at is not None
        auto_assign.assert_awaited_once_with(db, account)

    async def test_expired_email_change_with_naive_timestamp(self, db):
        account = SimpleNamespace(
            id=uuid.uuid4(),
            email="old@acme.io",
            pending_email="new@acme.io",
            pending_email_token="h",
            pending_email_expires_at=(datetime.now(UTC) - timedelta(hours=1)).replace(tzinfo=None).isoformat(),
            status=AccountStatus.ACTIVE,
        )
        db.execute.return_value = _result(account)

        result = await AuthService.confirm_email_change(db, "tok")

        assert result["error"] == "verification_link_expired"
        assert account.email == "old@acme.io"
        assert account.pending_email is None
        assert account.pending_email_token is None


class TestBackupCodes:
    async def test_generate_requires_account(self, db):
        with pytest.raises(ValueError, match="Account not found"):
            await AuthService.generate_backup_codes(uuid.uuid4(), db)

    async def test_generate_stores_only_hashes(self, db):
        account = SimpleNamespace(two_factor_backup_codes=None)
        db.execute.return_value = _result(account)

        codes = await AuthService.generate_backup_codes(uuid.uuid4(), db)

        assert len(codes) == 8
        assert len(set(codes)) == 8
        assert all(len(code) == 10 and code == code.upper() for code in codes)
        assert account.two_factor_backup_codes == [hashlib.sha256(c.encode()).hexdigest() for c in codes]
        db.commit.assert_awaited_once()

    @pytest.mark.parametrize("account", [None, SimpleNamespace(two_factor_backup_codes=[])])
    async def test_consume_without_codes(self, db, account):
        db.execute.return_value = _result(account)
        assert await AuthService.consume_backup_code(uuid.uuid4(), "ABC", db) is False

    async def test_consume_wrong_code(self, db):
        account = SimpleNamespace(two_factor_backup_codes=[hashlib.sha256(b"GOOD").hexdigest()])
        db.execute.return_value = _result(account)
        assert await AuthService.consume_backup_code(uuid.uuid4(), "bad", db) is False
        assert len(account.two_factor_backup_codes) == 1
        db.commit.assert_not_awaited()

    async def test_consume_is_case_insensitive_single_use_and_audited(self, db):
        other = hashlib.sha256(b"OTHER").hexdigest()
        account = SimpleNamespace(two_factor_backup_codes=[other, hashlib.sha256(b"GOOD1").hexdigest()])
        membership = SimpleNamespace(tenant_id=uuid.uuid4())
        db.execute.side_effect = [_result(account), _result(membership)]
        account_id = uuid.uuid4()

        with patch("src.services.activity.activity_log_service.ActivityLogService.queue_activity") as queue:
            assert await AuthService.consume_backup_code(account_id, "good1", db) is True

        assert account.two_factor_backup_codes == [other]
        db.commit.assert_awaited_once()
        queue.assert_called_once_with(
            tenant_id=membership.tenant_id,
            account_id=account_id,
            action="mfa_backup_code_used",
            resource_type="account",
            resource_id=account_id,
        )

    async def test_consume_succeeds_even_if_audit_log_fails(self, db):
        account = SimpleNamespace(two_factor_backup_codes=[hashlib.sha256(b"GOOD1").hexdigest()])
        db.execute.side_effect = [_result(account), RuntimeError("db down")]
        assert await AuthService.consume_backup_code(uuid.uuid4(), "GOOD1", db) is True
        assert account.two_factor_backup_codes == []


class TestLoginPolicies:
    async def test_missing_workspace_is_refused(self, db):
        account = SimpleNamespace(id=uuid.uuid4())
        with pytest.raises(HTTPException) as exc:
            await enforce_login_policies(db, account, "1.2.3.4", tenant_id=uuid.uuid4())
        assert exc.value.status_code == 403
        assert exc.value.detail == "Workspace is not available"

    async def test_fails_closed_when_policies_cannot_be_read(self, db):
        db.execute.side_effect = RuntimeError("db down")
        with pytest.raises(HTTPException) as exc:
            await enforce_login_policies(db, SimpleNamespace(id=uuid.uuid4()), None, tenant_id=uuid.uuid4())
        assert exc.value.status_code == 503

    async def test_select_login_tenant_propagates_non_policy_errors(self, db):
        tenant_id = uuid.uuid4()
        unavailable = HTTPException(status_code=503, detail="unavailable")
        with (
            patch.object(AuthService, "get_account_tenants", AsyncMock(return_value=[{"tenant_id": tenant_id}])),
            patch.object(mod, "enforce_login_policies", AsyncMock(side_effect=unavailable)),
            pytest.raises(HTTPException) as exc,
        ):
            await select_login_tenant(db, SimpleNamespace(id=uuid.uuid4()), None)
        assert exc.value is unavailable


class TestWelcomeEmailQueued:
    async def test_verified_account_gets_welcome_email(self, db):
        account = SimpleNamespace(
            id=uuid.uuid4(),
            email_verification_sent_at=None,
            email_verification_token="h",
            email_verified_at=None,
            last_login_at=None,
            status=AccountStatus.INACTIVE,
        )
        db.execute.return_value = _result(account)

        with (
            patch.object(AuthService, "auto_assign_domain_tenant", AsyncMock()),
            patch("src.utils.config_helper.get_app_base_url", AsyncMock(return_value="https://app")),
            patch("src.tasks.email_tasks.send_welcome_email_task") as task,
        ):
            assert await AuthService.verify_email(db, "tok") is account

        task.delay.assert_called_once_with(account_id=str(account.id), base_url="https://app")


@pytest.mark.usefixtures("inline_threads")
class TestLockoutWithoutMetrics:
    """The lockout helpers must stay fail-open even when the metrics module cannot be imported."""

    @pytest.fixture(autouse=True)
    def no_metrics(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "src.services.performance.metrics", None)

    async def test_check_fails_open(self, redis):
        redis.zremrangebyscore.side_effect = RuntimeError("down")
        assert await AuthService._check_account_lockout("a@b.co") == (False, None)

    async def test_record_fails_silently(self, redis):
        redis.zadd.side_effect = RuntimeError("down")
        assert await AuthService._record_failed_attempt("a@b.co") is None
        redis.zadd.assert_called_once()
