"""Unit tests for SessionService failure and revocation paths (DB, Redis and JWT decoding are mocked)."""

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import jwt
import pytest

from src.models.tenant import AccountRole
from src.services import session_service as module
from src.services.auth_service import SSO_TENANT_CLAIM, AuthService
from src.services.session_service import SessionService

ACCOUNT_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")
TENANT_ID = uuid.UUID("33333333-3333-3333-3333-333333333333")


def _account(status="ACTIVE", auth_version=0):
    account = MagicMock(id=ACCOUNT_ID, status=status, auth_version=auth_version, email="a@example.invalid")
    account.name = "A"
    return account


def _db(*scalars):
    """Async session whose successive execute() calls yield the given scalar_one_or_none values."""
    db = AsyncMock()
    db.execute.side_effect = [MagicMock(scalar_one_or_none=MagicMock(return_value=value)) for value in scalars]
    return db


@pytest.fixture
def blacklist():
    service = MagicMock()
    service.is_blacklisted.return_value = False
    service.get_account_token_version.return_value = 0
    service._hash_token.return_value = "hashed"
    service.validate_refresh_token_family.return_value = True
    service.store_session_created_at.return_value = True
    service.get_session_created_at.return_value = datetime.now(UTC).timestamp()
    with patch.object(module, "get_token_blacklist_service", return_value=service):
        yield service


def _payload(**overrides):
    payload = {"type": "refresh", "sub": str(ACCOUNT_ID), "ver": 0, "av": 0, "fid": "fam"}
    payload.update(overrides)
    return payload


class TestCreateSession:
    async def test_membership_role_is_embedded_in_access_token(self, blacklist):
        membership = MagicMock(role=AccountRole.ADMIN)
        db = _db(membership)
        with (
            patch.object(AuthService, "generate_access_token", return_value="access") as access,
            patch.object(AuthService, "generate_refresh_token", return_value="refresh"),
        ):
            session = await SessionService.create_session(db, _account(), TENANT_ID, family_id="fam")
        assert access.call_args.args == (ACCOUNT_ID, TENANT_ID, AccountRole.ADMIN)
        assert access.call_args.kwargs["family_id"] == "fam"
        assert session["access_token"] == "access"
        assert session["refresh_token"] == "refresh"
        assert session["tenant_id"] == str(TENANT_ID)
        blacklist.store_refresh_token_family.assert_called_once_with(ACCOUNT_ID, "fam", "hashed")

    async def test_fails_when_session_state_cannot_be_stored(self, blacklist):
        blacklist.store_session_created_at.return_value = False
        with (
            patch.object(AuthService, "generate_access_token", return_value="access"),
            patch.object(AuthService, "generate_refresh_token", return_value="refresh"),
            pytest.raises(ValueError, match="Session state could not be stored"),
        ):
            await SessionService.create_session(_db(), _account())
        blacklist.store_session_metadata.assert_not_called()


class TestRefreshSession:
    async def test_blacklisted_token(self, blacklist):
        blacklist.is_blacklisted.return_value = True
        with pytest.raises(ValueError, match="Token has been revoked"):
            await SessionService.refresh_session(_db(), "tok")

    async def test_wrong_token_type(self, blacklist):
        with (
            patch.object(AuthService, "decode_token", return_value=_payload(type="access")),
            pytest.raises(ValueError, match="Invalid token type"),
        ):
            await SessionService.refresh_session(_db(), "tok")

    @pytest.mark.parametrize("account", [None, _account(status="SUSPENDED")])
    async def test_missing_or_inactive_account(self, blacklist, account):
        with (
            patch.object(AuthService, "decode_token", return_value=_payload()),
            pytest.raises(ValueError, match="Invalid or inactive account"),
        ):
            await SessionService.refresh_session(_db(account), "tok")

    async def test_stale_token_version(self, blacklist):
        blacklist.get_account_token_version.return_value = 2
        with (
            patch.object(AuthService, "decode_token", return_value=_payload(ver=1)),
            pytest.raises(ValueError, match="Token has been revoked"),
        ):
            await SessionService.refresh_session(_db(_account()), "tok")

    async def test_missing_family(self, blacklist):
        with (
            patch.object(AuthService, "decode_token", return_value=_payload(fid=None)),
            pytest.raises(ValueError, match="Refresh token family is missing"),
        ):
            await SessionService.refresh_session(_db(_account()), "tok")

    async def test_reuse_invalidates_family(self, blacklist):
        blacklist.validate_refresh_token_family.return_value = False
        with (
            patch.object(AuthService, "decode_token", return_value=_payload()),
            pytest.raises(ValueError, match="Refresh token reuse detected"),
        ):
            await SessionService.refresh_session(_db(_account()), "tok")
        blacklist.validate_refresh_token_family.assert_called_once_with(ACCOUNT_ID, "fam", "hashed")
        blacklist.invalidate_refresh_token_family.assert_called_once_with(ACCOUNT_ID, "fam")
        blacklist.blacklist_token.assert_not_called()

    async def test_sso_session_requires_current_membership(self, blacklist):
        payload = _payload(**{SSO_TENANT_CLAIM: str(TENANT_ID)})
        with (
            patch.object(AuthService, "decode_token", return_value=payload),
            patch.object(module, "enforce_login_policies", new=AsyncMock()) as policies,
            pytest.raises(ValueError, match="no longer a member of this workspace"),
        ):
            await SessionService.refresh_session(_db(_account(), None), "tok")
        policies.assert_not_awaited()
        blacklist.blacklist_token.assert_not_called()

    async def test_expired_token(self, blacklist):
        with (
            patch.object(AuthService, "decode_token", side_effect=jwt.ExpiredSignatureError("expired")),
            pytest.raises(ValueError, match="Session expired. Please log in again."),
        ):
            await SessionService.refresh_session(_db(), "tok")

    async def test_invalid_token(self, blacklist):
        with (
            patch.object(AuthService, "decode_token", side_effect=jwt.InvalidTokenError("bad")),
            pytest.raises(ValueError, match="Invalid session token. Please log in again."),
        ):
            await SessionService.refresh_session(_db(), "tok")

    async def test_unexpected_error_is_wrapped(self, blacklist):
        db = AsyncMock()
        db.execute.side_effect = RuntimeError("db down")
        with (
            patch.object(AuthService, "decode_token", return_value=_payload()),
            pytest.raises(ValueError, match="Failed to refresh session: db down") as raised,
        ):
            await SessionService.refresh_session(db, "tok")
        assert isinstance(raised.value.__cause__, RuntimeError)


class TestRevokeSession:
    async def test_unknown_account(self, blacklist):
        assert await SessionService.revoke_session(_db(None), ACCOUNT_ID) is False
        blacklist.blacklist_all_account_tokens.assert_not_called()

    async def test_single_token(self, blacklist):
        assert await SessionService.revoke_session(_db(_account()), ACCOUNT_ID, "access-token") is True
        blacklist.blacklist_token.assert_called_once_with("access-token")
        blacklist.blacklist_all_account_tokens.assert_not_called()

    async def test_all_tokens(self, blacklist):
        assert await SessionService.revoke_session(_db(_account()), ACCOUNT_ID) is True
        blacklist.blacklist_all_account_tokens.assert_called_once_with(ACCOUNT_ID)
        blacklist.blacklist_token.assert_not_called()

    async def test_database_error(self, blacklist):
        db = AsyncMock()
        db.execute.side_effect = RuntimeError("db down")
        assert await SessionService.revoke_session(db, ACCOUNT_ID) is False


class TestValidateSession:
    def _access(self, **overrides):
        payload = {
            "type": "access",
            "sub": str(ACCOUNT_ID),
            "ver": 0,
            "av": 0,
            "tenant_id": str(TENANT_ID),
            "role": "ADMIN",
            "exp": 1_900_000_000,
        }
        payload.update(overrides)
        return payload

    async def test_blacklisted(self, blacklist):
        blacklist.is_blacklisted.return_value = True
        with patch.object(AuthService, "decode_token") as decode:
            assert await SessionService.validate_session(_db(), "tok") is None
        decode.assert_not_called()

    async def test_wrong_type(self, blacklist):
        with patch.object(AuthService, "decode_token", return_value=self._access(type="refresh")):
            assert await SessionService.validate_session(_db(), "tok") is None

    @pytest.mark.parametrize("account", [None, _account(status="SUSPENDED")])
    async def test_missing_or_inactive_account(self, blacklist, account):
        with patch.object(AuthService, "decode_token", return_value=self._access()):
            assert await SessionService.validate_session(_db(account), "tok") is None

    async def test_stale_version(self, blacklist):
        blacklist.get_account_token_version.return_value = 5
        with patch.object(AuthService, "decode_token", return_value=self._access(ver=4)):
            assert await SessionService.validate_session(_db(_account()), "tok") is None

    async def test_auth_version_mismatch(self, blacklist):
        with patch.object(AuthService, "decode_token", return_value=self._access(av=0)):
            assert await SessionService.validate_session(_db(_account(auth_version=3)), "tok") is None

    async def test_undecodable_token(self, blacklist):
        with patch.object(AuthService, "decode_token", side_effect=jwt.InvalidTokenError("bad")):
            assert await SessionService.validate_session(_db(), "tok") is None

    async def test_valid_session(self, blacklist):
        with patch.object(AuthService, "decode_token", return_value=self._access()):
            info = await SessionService.validate_session(_db(_account()), "tok")
        assert info == {
            "account_id": str(ACCOUNT_ID),
            "account_email": "a@example.invalid",
            "account_name": "A",
            "tenant_id": str(TENANT_ID),
            "role": "ADMIN",
            "expires_at": datetime.fromtimestamp(1_900_000_000),
        }


class TestSwitchTenant:
    async def test_requires_membership(self, blacklist):
        with pytest.raises(ValueError, match="Account does not have access to this tenant"):
            await SessionService.switch_tenant(_db(None), ACCOUNT_ID, TENANT_ID)

    @pytest.mark.parametrize("account", [None, _account(status="SUSPENDED")])
    async def test_requires_active_account(self, blacklist, account):
        with (
            patch.object(module, "enforce_login_policies", new=AsyncMock()) as policies,
            pytest.raises(ValueError, match="Invalid or inactive account"),
        ):
            await SessionService.switch_tenant(_db(MagicMock(role=AccountRole.ADMIN), account), ACCOUNT_ID, TENANT_ID)
        policies.assert_not_awaited()


class TestSessionHelpers:
    def test_is_fresh_session_false_when_state_unavailable(self, blacklist):
        blacklist.get_session_created_at.side_effect = RuntimeError("redis down")
        assert SessionService.is_fresh_session(ACCOUNT_ID, "fam") is False

    def test_is_fresh_session_true_for_recent_login(self, blacklist):
        assert SessionService.is_fresh_session(ACCOUNT_ID, "fam") is True
        assert SessionService.is_fresh_session(ACCOUNT_ID, None) is False

    async def test_active_sessions_count(self, blacklist):
        blacklist.redis.scan.side_effect = [
            (7, [f"refresh:family:{ACCOUNT_ID}:one".encode()]),
            (0, [f"refresh:family:{ACCOUNT_ID}:two", "malformed"]),
        ]
        blacklist.get_session_metadata.return_value = {}
        assert await SessionService.get_active_sessions_count(AsyncMock(), ACCOUNT_ID) == 2
        assert blacklist.redis.scan.call_count == 2
