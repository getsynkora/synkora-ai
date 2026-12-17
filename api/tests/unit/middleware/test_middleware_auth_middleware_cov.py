"""Additional unit tests for src/middleware/auth_middleware.py edge cases."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from src.middleware import auth_middleware as mod
from src.models import AccountRole, AccountStatus

TENANT_ID = uuid.uuid4()
ACCOUNT_ID = uuid.uuid4()


def _db(scalar=None):
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = scalar
    db.execute.return_value = result
    return db


def _redis_with_pipeline(results=None, error=None):
    redis = MagicMock()
    pipe = MagicMock()
    pipe.execute = AsyncMock(return_value=results, side_effect=error)
    redis.pipeline.return_value = pipe
    return redis, pipe


class TestGetCurrentAccount:
    @pytest.mark.parametrize("payload", [{}, {"sub": "not-a-uuid"}])
    async def test_malformed_subject_is_401(self, payload):
        with pytest.raises(HTTPException) as exc:
            await mod.get_current_account(token="tok", payload=payload, db=_db())
        assert exc.value.status_code == 401
        assert exc.value.detail == "Invalid authentication token"
        assert exc.value.headers == {"WWW-Authenticate": "Bearer"}

    @pytest.mark.parametrize("claims, pinned", [({}, False), ({mod.SSO_TENANT_CLAIM: str(TENANT_ID)}, True)])
    async def test_the_account_records_whether_its_session_came_from_workspace_sso(self, claims, pinned):
        account = SimpleNamespace(id=ACCOUNT_ID, status=AccountStatus.ACTIVE)
        with (
            patch.object(mod, "_check_token_revocation", AsyncMock()),
            patch.object(mod.AuthService, "validate_account_auth_version"),
        ):
            got = await mod.get_current_account(
                token="tok", payload={"sub": str(ACCOUNT_ID), **claims}, db=_db(account)
            )
        assert got.sso_pinned_session is pinned


class TestGetCurrentTenantId:
    async def _call(self, payload, db=None, account_id=ACCOUNT_ID):
        return await mod.get_current_tenant_id(
            payload=payload, _current_account=SimpleNamespace(id=account_id), db=db or _db()
        )

    async def test_malformed_tenant_id_is_401(self):
        with pytest.raises(HTTPException) as exc:
            await self._call({"tenant_id": "nope"})
        assert exc.value.status_code == 401

    async def test_missing_tenant_is_400(self):
        with pytest.raises(HTTPException) as exc:
            await self._call({})
        assert exc.value.status_code == 400

    async def test_sso_session_pinned_to_other_tenant_is_403(self):
        payload = {"tenant_id": str(TENANT_ID), mod.SSO_TENANT_CLAIM: str(uuid.uuid4())}
        with pytest.raises(HTTPException) as exc:
            await self._call(payload)
        assert exc.value.status_code == 403

    async def test_cached_membership_skips_db(self):
        redis = AsyncMock()
        redis.get.return_value = "1"
        db = _db()
        with patch.object(mod, "get_redis_async", return_value=redis):
            assert await self._call({"tenant_id": str(TENANT_ID)}, db) == TENANT_ID
        redis.get.assert_awaited_once_with(f"membership:{ACCOUNT_ID}:{TENANT_ID}")
        db.execute.assert_not_awaited()

    async def test_redis_down_falls_back_to_db(self):
        db = _db(scalar=object())
        with patch.object(mod, "get_redis_async", side_effect=ConnectionError("down")):
            assert await self._call({"tenant_id": str(TENANT_ID)}, db) == TENANT_ID
        db.execute.assert_awaited_once()

    async def test_membership_is_cached_after_db_check(self):
        redis = AsyncMock()
        redis.get.return_value = None
        with patch.object(mod, "get_redis_async", return_value=redis):
            assert await self._call({"tenant_id": str(TENANT_ID)}, _db(scalar=object())) == TENANT_ID
        redis.setex.assert_awaited_once_with(f"membership:{ACCOUNT_ID}:{TENANT_ID}", 60, "1")

    async def test_non_member_is_403(self):
        redis = AsyncMock()
        redis.get.return_value = None
        with patch.object(mod, "get_redis_async", return_value=redis):
            with pytest.raises(HTTPException) as exc:
                await self._call({"tenant_id": str(TENANT_ID)}, _db(scalar=None))
        assert exc.value.status_code == 403
        redis.setex.assert_not_awaited()


class TestGetCurrentTenantIdOptional:
    async def _call(self, payload=None, error=None, authorization="Bearer tok"):
        with patch.object(mod.AuthService, "decode_token", return_value=payload, side_effect=error):
            return await mod.get_current_tenant_id_optional(authorization=authorization, db=_db())

    async def test_no_token(self):
        assert await self._call(authorization=None) is None

    async def test_valid_access_token(self):
        # A presented token gets the full checks of a required route (revocation, account, membership)
        payload = {"type": "access", "ver": 2, "sub": str(ACCOUNT_ID), "tenant_id": str(TENANT_ID)}
        account = SimpleNamespace(id=ACCOUNT_ID, status=AccountStatus.ACTIVE)
        with (
            patch.object(mod.AuthService, "decode_token", return_value=payload),
            patch.object(mod, "get_current_account", AsyncMock(return_value=account)) as current_account,
            patch.object(mod, "get_current_tenant_id", AsyncMock(return_value=TENANT_ID)) as membership,
        ):
            assert await mod.get_current_tenant_id_optional(authorization="Bearer tok", db=_db()) == TENANT_ID
        current_account.assert_awaited_once()
        membership.assert_awaited_once()

    @pytest.mark.parametrize(
        "payload",
        [
            {"type": "refresh", "tenant_id": str(TENANT_ID)},
            {"type": "access", "ver": "x", "tenant_id": str(TENANT_ID)},
            {"type": "access", mod.MFA_SETUP_CLAIM: True, "tenant_id": str(TENANT_ID)},
            {"type": "access"},
            {"type": "access", "tenant_id": "garbage"},
        ],
    )
    async def test_unusable_tokens_return_none(self, payload):
        assert await self._call(payload) is None

    async def test_decode_error_returns_none(self):
        assert await self._call(error=mod.jwt.InvalidTokenError("bad")) is None


class TestGetCurrentRole:
    def test_missing_role_is_400(self):
        with pytest.raises(HTTPException) as exc:
            mod.get_current_role(payload={})
        assert exc.value.status_code == 400

    def test_unknown_role_is_401(self):
        with pytest.raises(HTTPException) as exc:
            mod.get_current_role(payload={"role": "emperor"})
        assert exc.value.status_code == 401

    def test_valid_role(self):
        assert mod.get_current_role(payload={"role": AccountRole.ADMIN.value}) == AccountRole.ADMIN


class TestGetOptionalAccount:
    def _request(self, cookie=None):
        return SimpleNamespace(cookies={"access_token": cookie} if cookie else {})

    async def test_no_token_anywhere(self):
        assert await mod.get_optional_account(request=self._request(), authorization=None, db=_db()) is None

    async def test_cookie_token_is_used(self):
        account = SimpleNamespace(id=ACCOUNT_ID, status=AccountStatus.ACTIVE)
        redis, pipe = _redis_with_pipeline([0, None])
        payload = {"sub": str(ACCOUNT_ID), "ver": 0, "type": "access"}
        with (
            patch.object(mod.AuthService, "decode_token", return_value=payload) as decode,
            patch.object(mod.AuthService, "validate_account_auth_version") as validate,
            patch.object(mod, "get_redis_async", return_value=redis),
        ):
            result = await mod.get_optional_account(
                request=self._request("cookie-tok"), authorization=None, db=_db(scalar=account)
            )
        assert result is account
        decode.assert_called_once_with("cookie-tok")
        validate.assert_called_once_with(payload, account)
        pipe.exists.assert_called_once()
        pipe.get.assert_called_once_with(f"{mod.ACCOUNT_TOKENS_PREFIX}{ACCOUNT_ID}:version")

    async def test_mfa_setup_session_is_anonymous(self):
        payload = {"sub": str(ACCOUNT_ID), mod.MFA_SETUP_CLAIM: True}
        with patch.object(mod.AuthService, "decode_token", return_value=payload):
            result = await mod.get_optional_account(request=self._request(), authorization="Bearer tok", db=_db())
        assert result is None

    async def test_redis_failure_fails_closed(self):
        redis, _ = _redis_with_pipeline(error=ConnectionError("down"))
        db = _db()
        with (
            patch.object(mod.AuthService, "decode_token", return_value={"sub": str(ACCOUNT_ID)}),
            patch.object(mod, "get_redis_async", return_value=redis),
        ):
            assert await mod.get_optional_account(request=self._request(), authorization="Bearer t", db=db) is None
        db.execute.assert_not_awaited()

    @pytest.mark.parametrize("results", [[1, None], [0, "5"]])
    async def test_blacklisted_or_outdated_token(self, results):
        redis, _ = _redis_with_pipeline(results)
        db = _db()
        with (
            patch.object(mod.AuthService, "decode_token", return_value={"sub": str(ACCOUNT_ID), "ver": 2}),
            patch.object(mod, "get_redis_async", return_value=redis),
        ):
            assert await mod.get_optional_account(request=self._request(), authorization="Bearer t", db=db) is None
        db.execute.assert_not_awaited()

    async def test_inactive_or_missing_account(self):
        redis, _ = _redis_with_pipeline([0, None])
        inactive = SimpleNamespace(id=ACCOUNT_ID, status="SUSPENDED")
        with (
            patch.object(mod.AuthService, "decode_token", return_value={"sub": str(ACCOUNT_ID)}),
            patch.object(mod, "get_redis_async", return_value=redis),
        ):
            for row in (inactive, None):
                result = await mod.get_optional_account(
                    request=self._request(), authorization="Bearer t", db=_db(scalar=row)
                )
                assert result is None

    async def test_invalid_token_is_anonymous(self):
        with patch.object(mod.AuthService, "decode_token", side_effect=mod.jwt.InvalidTokenError("bad")):
            result = await mod.get_optional_account(request=self._request(), authorization="Bearer t", db=_db())
        assert result is None


class TestGetOptionalTenantId:
    async def test_no_token(self):
        assert await mod.get_optional_tenant_id(authorization=None, db=_db()) is None

    async def test_valid_token(self):
        db = _db()
        auth = AsyncMock(return_value=(object(), TENANT_ID))
        with patch.object(mod, "authenticate_tenant_token", auth):
            assert await mod.get_optional_tenant_id(authorization="Bearer tok", db=db) == TENANT_ID
        auth.assert_awaited_once_with("tok", db)

    async def test_rejected_token(self):
        auth = AsyncMock(side_effect=HTTPException(status_code=401, detail="nope"))
        with patch.object(mod, "authenticate_tenant_token", auth):
            assert await mod.get_optional_tenant_id(authorization="Bearer tok", db=_db()) is None


class TestPlatformAdminNeedsAnOrdinarySession:
    """A session opened through a workspace's own identity provider never carries platform-wide power."""

    async def test_platform_admin_on_an_ordinary_session_is_allowed(self):
        from src.middleware.auth_middleware import require_platform_admin

        account = SimpleNamespace(is_platform_admin="true", sso_pinned_session=False)
        assert await require_platform_admin(account) is None

    async def test_platform_admin_on_a_workspace_sso_session_is_refused(self):
        from fastapi import HTTPException

        from src.middleware.auth_middleware import require_platform_admin

        account = SimpleNamespace(is_platform_admin="true", sso_pinned_session=True)
        with pytest.raises(HTTPException) as refused:
            await require_platform_admin(account)
        assert refused.value.status_code == 403
