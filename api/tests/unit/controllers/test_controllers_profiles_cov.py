"""Coverage tests for the profiles controller (paths not covered by test_profiles.py)."""

import time
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers import profiles
from src.core.database import get_async_db
from src.middleware.auth_middleware import _decode_token, get_current_account
from src.services.auth_service import AuthService
from src.services.session_service import SessionService

NOW = datetime(2025, 6, 1, tzinfo=UTC)
JPEG = b"\xff\xd8\xff\xe0" + b"0" * 16
STRONG_PASSWORD = "Xk9#mQ2$vLp7!wRz"


@pytest.fixture(autouse=True)
def _credential_attempt_counter():
    """The per-account attempt counter lives in Redis; these tests are not about it."""
    with (
        patch("src.services.auth_service.AuthService.register_credential_attempt", AsyncMock()),
        patch("src.services.auth_service.AuthService.clear_credential_attempts", AsyncMock()),
    ):
        yield


def _profile(account_id=None, **overrides):
    data = {
        "id": account_id or uuid.uuid4(),
        "name": "Test User",
        "email": "test@example.com",
        "phone": None,
        "bio": None,
        "company": None,
        "job_title": None,
        "location": None,
        "website": None,
        "avatar_url": None,
        "two_factor_enabled": False,
        "is_platform_admin": False,
        "notification_preferences": {},
        "interface_language": "en",
        "last_login_at": None,
        "created_at": NOW,
        "updated_at": "2025-06-01T00:00:00",
        "pending_email": None,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


@pytest.fixture(autouse=True)
def _fresh_2fa_attempts(monkeypatch):
    monkeypatch.setattr(profiles, "_2fa_attempts", {})


@pytest.fixture
def service():
    with patch.object(profiles, "ProfileService") as cls:
        cls.return_value = AsyncMock()
        yield cls.return_value


@pytest.fixture
def db():
    session = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    session.execute = AsyncMock(return_value=result)
    return session


@pytest.fixture
def account():
    return SimpleNamespace(
        id=uuid.uuid4(),
        email="test@example.com",
        password_hash="hashed",
        two_factor_secret=None,
        two_factor_enabled=False,
    )


@pytest.fixture
def client(service, db, account):
    app = FastAPI()
    app.include_router(profiles.router)

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_account] = lambda: account
    app.dependency_overrides[_decode_token] = lambda: {"fid": "fam-current"}
    return TestClient(app, raise_server_exceptions=False)


class TestHelpers:
    def test_fmt_dt_variants(self):
        assert profiles._fmt_dt(None) is None
        assert profiles._fmt_dt(NOW) == NOW.isoformat()
        assert profiles._fmt_dt(12345) == "12345"

    def test_magic_bytes_webp(self):
        assert profiles._validate_image_magic_bytes(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "image/webp"

    def test_magic_bytes_riff_but_not_webp(self):
        assert profiles._validate_image_magic_bytes(b"RIFF\x00\x00\x00\x00WAVEfmt ") is None

    def test_pending_email(self):
        assert profiles._pending_email(SimpleNamespace(pending_email="new@example.com")) == "new@example.com"
        assert profiles._pending_email(SimpleNamespace(pending_email="")) is None
        assert profiles._pending_email(SimpleNamespace()) is None

    async def test_forget_cached_me_without_redis(self):
        with patch("src.config.redis.get_redis_async", return_value=None) as get_redis:
            assert await profiles._forget_cached_me("acc") is None
        get_redis.assert_called_once()

    async def test_forget_cached_me_deletes_key(self):
        redis = MagicMock()
        redis.delete = AsyncMock()
        with patch("src.config.redis.get_redis_async", return_value=redis):
            await profiles._forget_cached_me("acc-1")
        redis.delete.assert_awaited_once_with("me:acc-1")

    async def test_forget_cached_me_swallows_redis_errors(self):
        redis = MagicMock()
        redis.delete = AsyncMock(side_effect=ConnectionError("down"))
        with patch("src.config.redis.get_redis_async", return_value=redis):
            await profiles._forget_cached_me("acc-1")
        redis.delete.assert_awaited_once_with("me:acc-1")

    def test_is_fresh_session_delegates(self):
        with patch.object(SessionService, "is_fresh_session", return_value=True) as fresh:
            assert profiles._is_fresh_session("acc", {"fid": "fam"}) is True
        fresh.assert_called_once_with("acc", "fam")

    def test_profile_update_language_validation(self):
        assert profiles.ProfileUpdate(interface_language=None).interface_language is None
        assert profiles.ProfileUpdate(interface_language="en-US").interface_language == "en"
        with pytest.raises(ValueError, match="Unsupported language"):
            profiles.ProfileUpdate(interface_language="zz-ZZ")

    def test_rate_limit_evicts_stale_accounts_when_large(self):
        now = time.time()
        attempts = {f"stale-{i}": [now - 1000] for i in range(10001)}
        attempts["live"] = [now - 10, now - 1000]
        profiles._2fa_attempts = attempts

        assert profiles._check_2fa_rate_limit("me") is True

        assert set(profiles._2fa_attempts) == {"live", "me"}
        assert profiles._2fa_attempts["live"] == [now - 10]
        assert len(profiles._2fa_attempts["me"]) == 1

    def test_rate_limit_blocks_after_max_attempts(self):
        results = [profiles._check_2fa_rate_limit("acc") for _ in range(profiles._2FA_MAX_ATTEMPTS + 1)]
        assert results == [True] * profiles._2FA_MAX_ATTEMPTS + [False]


class TestGetAndUpdateProfile:
    def test_get_profile_serializes_string_timestamp(self, client, service, account):
        service.get_profile.return_value = _profile(account.id, pending_email="new@example.com")
        resp = client.get("/profile/me")
        assert resp.status_code == 200
        data = resp.json()
        assert data["updated_at"] == "2025-06-01T00:00:00"
        assert data["created_at"] == NOW.isoformat()
        assert data["pending_email"] == "new@example.com"
        assert data["interface_language"] == "en"

    def test_get_profile_error(self, client, service):
        service.get_profile.side_effect = RuntimeError("db")
        resp = client.get("/profile/me")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to get profile"

    def test_update_notification_preferences(self, client, service, account):
        service.update_profile.return_value = _profile(account.id)
        service.update_notification_preferences.return_value = _profile(
            account.id, notification_preferences={"email": False}
        )

        resp = client.put("/profile/me", json={"name": "New", "notification_preferences": {"email": False}})

        assert resp.status_code == 200
        assert resp.json()["notification_preferences"] == {"email": False}
        service.update_profile.assert_awaited_once_with(account.id, name="New")
        service.update_notification_preferences.assert_awaited_once_with(account.id, {"email": False})

    def test_update_language_clears_cached_me(self, client, service, account):
        service.update_profile.return_value = _profile(account.id, interface_language="de")
        with patch.object(profiles, "_forget_cached_me", new=AsyncMock()) as forget:
            resp = client.put("/profile/me", json={"interface_language": "de-AT"})
        assert resp.status_code == 200
        assert resp.json()["interface_language"] == "de"
        service.update_profile.assert_awaited_once_with(account.id, interface_language="de")
        forget.assert_awaited_once_with(account.id)

    def test_update_email_passes_session_freshness(self, client, service, account):
        service.update_profile.return_value = _profile(account.id, pending_email="new@example.com")
        with patch.object(SessionService, "is_fresh_session", return_value=True) as fresh:
            resp = client.put("/profile/me", json={"email": "new@example.com"})
        assert resp.status_code == 200
        assert resp.json()["email"] == "test@example.com"
        assert resp.json()["pending_email"] == "new@example.com"
        fresh.assert_called_once_with(account.id, "fam-current")
        service.update_profile.assert_awaited_once_with(account.id, email="new@example.com", session_is_fresh=True)

    def test_update_profile_not_found(self, client, service):
        service.update_profile.return_value = None
        resp = client.put("/profile/me", json={"name": "New"})
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Profile not found"
        service.update_notification_preferences.assert_not_called()

    def test_update_error(self, client, service):
        service.update_profile.side_effect = RuntimeError("db")
        resp = client.put("/profile/me", json={"name": "New"})
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to update profile"


class TestAvatar:
    def test_rejects_content_that_is_not_an_image(self, client, service):
        resp = client.post("/profile/me/avatar", files={"file": ("a.png", b"<script>alert(1)</script>", "image/png")})
        assert resp.status_code == 400
        assert "does not match a supported image format" in resp.json()["detail"]
        service.upload_avatar.assert_not_called()

    def test_accepts_mismatched_content_type_with_valid_image(self, client, service, account):
        service.upload_avatar.return_value = _profile(account.id, avatar_url="https://cdn/a.jpg")
        resp = client.post("/profile/me/avatar", files={"file": ("a.png", JPEG, "image/png")})
        assert resp.status_code == 200
        assert resp.json()["avatar_url"] == "https://cdn/a.jpg"
        service.upload_avatar.assert_awaited_once_with(account.id, JPEG, "a.png")

    def test_upload_error(self, client, service):
        service.upload_avatar.side_effect = RuntimeError("s3")
        resp = client.post("/profile/me/avatar", files={"file": ("a.jpg", JPEG, "image/jpeg")})
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to upload avatar"

    def test_delete_error(self, client, service):
        service.delete_avatar.side_effect = RuntimeError("s3")
        resp = client.delete("/profile/me/avatar")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to delete avatar"


class TestChangePassword:
    def _body(self, new_password=STRONG_PASSWORD):
        return {"current_password": "old-password", "new_password": new_password}

    def test_success(self, client, service, account):
        service.change_password.return_value = (True, None)
        resp = client.post("/profile/me/password", json=self._body())
        assert resp.status_code == 204
        service.change_password.assert_awaited_once_with(account.id, "old-password", STRONG_PASSWORD)

    def test_service_reports_failure(self, client, service):
        service.change_password.return_value = (False, "Current password is incorrect")
        resp = client.post("/profile/me/password", json=self._body())
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Current password is incorrect"

    def test_service_reports_failure_without_reason(self, client, service):
        service.change_password.return_value = (False, None)
        resp = client.post("/profile/me/password", json=self._body())
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Failed to change password"

    def test_unexpected_error(self, client, service):
        service.change_password.side_effect = RuntimeError("db")
        resp = client.post("/profile/me/password", json=self._body())
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to change password"

    def test_weak_password_rejected(self, client, service):
        resp = client.post("/profile/me/password", json=self._body("alllowercase12"))
        assert resp.status_code == 422
        service.change_password.assert_not_called()


class TestEnableTwoFactor:
    def test_passwordless_account_needs_fresh_session(self, client, service, account):
        account.password_hash = None
        with patch.object(SessionService, "is_fresh_session", return_value=False):
            resp = client.post("/profile/me/2fa/enable", json={"password": "whatever1"})
        assert resp.status_code == 400
        assert "sign in again" in resp.json()["detail"]
        service.enable_two_factor.assert_not_called()

    def test_passwordless_account_with_fresh_session(self, client, service, account):
        account.password_hash = None
        with patch.object(SessionService, "is_fresh_session", return_value=True):
            resp = client.post("/profile/me/2fa/enable", json={"password": "whatever1"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["qr_code_url"].startswith("otpauth://totp/")
        assert f"secret={data['secret']}" in data["qr_code_url"]
        service.enable_two_factor.assert_awaited_once_with(account.id, data["secret"])

    def test_service_value_error(self, client, service):
        service.enable_two_factor.side_effect = ValueError("2FA already enabled")
        with patch.object(AuthService, "verify_password", return_value=True):
            resp = client.post("/profile/me/2fa/enable", json={"password": "whatever1"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "2FA already enabled"

    def test_service_unexpected_error(self, client, service):
        service.enable_two_factor.side_effect = RuntimeError("db")
        with patch.object(AuthService, "verify_password", return_value=True):
            resp = client.post("/profile/me/2fa/enable", json={"password": "whatever1"})
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to enable two-factor authentication"


class TestVerifyTwoFactor:
    def test_invalid_code(self, client, service, db):
        service.verify_two_factor.return_value = False
        resp = client.post("/profile/me/2fa/verify", json={"token": "123456"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid or expired TOTP code"
        db.execute.assert_not_called()

    def test_account_missing(self, client, service):
        service.verify_two_factor.return_value = True
        resp = client.post("/profile/me/2fa/verify", json={"token": "123456"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Account not found"

    def test_success_enables_two_factor(self, client, service, db, account):
        service.verify_two_factor.return_value = True
        stored = _profile(account.id, two_factor_enabled=None)
        db.execute.return_value.scalar_one_or_none.return_value = stored
        with patch.object(AuthService, "generate_backup_codes", new=AsyncMock(return_value=["c1", "c2"])) as gen:
            resp = client.post("/profile/me/2fa/verify", json={"token": "123456"})
        assert resp.status_code == 200
        assert stored.two_factor_enabled == "true"
        assert resp.json()["two_factor_enabled"] is True
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(stored)
        gen.assert_awaited_once_with(account.id, db)
        service.verify_two_factor.assert_awaited_once_with(account.id, "123456")

    def test_already_enabled_does_not_recommit(self, client, service, db, account):
        service.verify_two_factor.return_value = True
        db.execute.return_value.scalar_one_or_none.return_value = _profile(account.id, two_factor_enabled="true")
        with patch.object(AuthService, "generate_backup_codes", new=AsyncMock(return_value=[])):
            resp = client.post("/profile/me/2fa/verify", json={"token": "123456"})
        assert resp.status_code == 200
        db.commit.assert_not_called()

    def test_unexpected_error(self, client, service):
        service.verify_two_factor.side_effect = RuntimeError("db")
        resp = client.post("/profile/me/2fa/verify", json={"token": "123456"})
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to verify two-factor authentication"


class TestSessions:
    @staticmethod
    def _sessions():
        return [{"family_id": "fam-current", "ip": "1.1.1.1"}, {"family_id": "fam-other", "ip": "2.2.2.2"}]

    def test_list_marks_current_session(self, client, account):
        with (
            patch.object(AuthService, "decode_token", return_value={"fid": "fam-current"}) as decode,
            patch.object(SessionService, "get_active_sessions", new=AsyncMock(return_value=self._sessions())) as get,
        ):
            resp = client.get("/profile/me/sessions", headers={"Authorization": "Bearer tok123"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 2
        assert [s["is_current"] for s in data["sessions"]] == [True, False]
        decode.assert_called_once_with("tok123")
        get.assert_awaited_once_with(account.id)

    def test_list_without_decodable_token(self, client):
        with (
            patch.object(AuthService, "decode_token", side_effect=ValueError("bad token")),
            patch.object(SessionService, "get_active_sessions", new=AsyncMock(return_value=self._sessions())),
        ):
            resp = client.get("/profile/me/sessions", headers={"Authorization": "Bearer broken"})
        assert resp.status_code == 200
        assert [s["is_current"] for s in resp.json()["sessions"]] == [False, False]

    def test_list_error(self, client):
        with patch.object(SessionService, "get_active_sessions", new=AsyncMock(side_effect=RuntimeError("redis"))):
            resp = client.get("/profile/me/sessions")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to list sessions"

    def test_revoke_other_session(self, client, account):
        with (
            patch.object(AuthService, "decode_token", return_value={"fid": "fam-current"}),
            patch.object(SessionService, "revoke_session_by_family", new=AsyncMock(return_value=True)) as revoke,
        ):
            resp = client.delete("/profile/me/sessions/fam-other", headers={"Authorization": "Bearer tok"})
        assert resp.status_code == 204
        revoke.assert_awaited_once_with(account.id, "fam-other")

    def test_revoke_current_session_rejected(self, client):
        with (
            patch.object(AuthService, "decode_token", return_value={"fid": "fam-current"}),
            patch.object(SessionService, "revoke_session_by_family", new=AsyncMock()) as revoke,
        ):
            resp = client.delete("/profile/me/sessions/fam-current", headers={"Authorization": "Bearer tok"})
        assert resp.status_code == 400
        assert "Cannot revoke the current session" in resp.json()["detail"]
        revoke.assert_not_called()

    def test_revoke_with_undecodable_token_still_revokes(self, client, account):
        with (
            patch.object(AuthService, "decode_token", side_effect=ValueError("bad")),
            patch.object(SessionService, "revoke_session_by_family", new=AsyncMock(return_value=True)) as revoke,
        ):
            resp = client.delete("/profile/me/sessions/fam-x", headers={"Authorization": "Bearer broken"})
        assert resp.status_code == 204
        revoke.assert_awaited_once_with(account.id, "fam-x")

    def test_revoke_error(self, client):
        with patch.object(SessionService, "revoke_session_by_family", new=AsyncMock(side_effect=RuntimeError("x"))):
            resp = client.delete("/profile/me/sessions/fam-x")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to revoke session"

    def test_revoke_all_others_keeps_current(self, client, account):
        with (
            patch.object(AuthService, "decode_token", return_value={"fid": "fam-current"}),
            patch.object(SessionService, "get_active_sessions", new=AsyncMock(return_value=self._sessions())),
            patch.object(SessionService, "revoke_session_by_family", new=AsyncMock(return_value=True)) as revoke,
        ):
            resp = client.delete("/profile/me/sessions", headers={"Authorization": "Bearer tok"})
        assert resp.status_code == 200
        assert resp.json() == {"revoked": 1}
        revoke.assert_awaited_once_with(account.id, "fam-other")

    def test_revoke_all_others_with_undecodable_token(self, client):
        with (
            patch.object(AuthService, "decode_token", side_effect=ValueError("bad")),
            patch.object(SessionService, "get_active_sessions", new=AsyncMock(return_value=[])),
            patch.object(SessionService, "revoke_session_by_family", new=AsyncMock()) as revoke,
        ):
            resp = client.delete("/profile/me/sessions", headers={"Authorization": "Bearer broken"})
        assert resp.status_code == 200
        assert resp.json() == {"revoked": 0}
        revoke.assert_not_called()

    def test_revoke_all_others_error(self, client):
        with patch.object(SessionService, "get_active_sessions", new=AsyncMock(side_effect=RuntimeError("redis"))):
            resp = client.delete("/profile/me/sessions")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to revoke sessions"


class TestDisableTwoFactor:
    def test_unverified_request_rejected_when_enabled(self, client, service, account):
        account.two_factor_enabled = "true"
        resp = client.post("/profile/me/2fa/disable")
        assert resp.status_code == 400
        assert "current password or a valid two-factor code" in resp.json()["detail"]
        service.disable_two_factor.assert_not_called()

    def test_backup_code_accepted(self, client, service, db, account):
        account.two_factor_enabled = "true"
        account.two_factor_secret = "JBSWY3DPEHPK3PXP"
        service.disable_two_factor.return_value = _profile(account.id)
        with (
            patch.object(AuthService, "verify_totp", return_value=False) as totp,
            patch.object(AuthService, "consume_backup_code", new=AsyncMock(return_value=True)) as consume,
        ):
            resp = client.post("/profile/me/2fa/disable", json={"code": " backup-1 "})
        assert resp.status_code == 200
        assert resp.json()["two_factor_enabled"] is False
        totp.assert_called_once_with(account, "backup-1")
        consume.assert_awaited_once_with(account.id, "backup-1", db)
        service.disable_two_factor.assert_awaited_once_with(account.id)

    def test_rate_limited(self, client, service, account):
        profiles._2fa_attempts[str(account.id)] = [time.time()] * profiles._2FA_MAX_ATTEMPTS
        resp = client.post("/profile/me/2fa/disable", json={"password": "pw"})
        assert resp.status_code == 429
        service.disable_two_factor.assert_not_called()

    def test_unexpected_error(self, client, service):
        service.disable_two_factor.side_effect = RuntimeError("db")
        with patch.object(AuthService, "verify_password", return_value=True):
            resp = client.post("/profile/me/2fa/disable", json={"password": "pw"})
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to disable two-factor authentication"


class TestBackupCodes:
    @pytest.mark.parametrize("enabled", [False, None, "false"])
    def test_regenerate_requires_two_factor(self, client, account, enabled):
        account.two_factor_enabled = enabled
        with patch.object(AuthService, "generate_backup_codes", new=AsyncMock()) as gen:
            resp = client.post("/profile/me/2fa/backup-codes")
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Two-factor authentication is not enabled"
        gen.assert_not_called()

    def test_regenerate_success(self, client, db, account):
        account.two_factor_enabled = "true"
        with (
            patch.object(AuthService, "generate_backup_codes", new=AsyncMock(return_value=["a", "b"])) as gen,
            patch.object(AuthService, "verify_password", return_value=True),
        ):
            resp = client.post("/profile/me/2fa/backup-codes", json={"password": "pw"})
        assert resp.status_code == 200
        assert resp.json()["backup_codes"] == ["a", "b"]
        assert "will not be shown again" in resp.json()["message"]
        gen.assert_awaited_once_with(account.id, db)

    def test_regenerate_error(self, client, account):
        account.two_factor_enabled = "true"
        with (
            patch.object(AuthService, "generate_backup_codes", new=AsyncMock(side_effect=RuntimeError("db"))),
            patch.object(AuthService, "verify_password", return_value=True),
        ):
            resp = client.post("/profile/me/2fa/backup-codes", json={"password": "pw"})
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to regenerate backup codes"

    @pytest.mark.parametrize(
        ("stored", "expected"),
        [
            (SimpleNamespace(two_factor_backup_codes=["h1", "h2", "h3"], two_factor_enabled="true"), (3, True)),
            (SimpleNamespace(two_factor_backup_codes=None, two_factor_enabled="false"), (0, False)),
            (None, (0, False)),
        ],
        ids=["enabled", "disabled", "missing-account"],
    )
    def test_status(self, client, db, stored, expected):
        db.execute.return_value.scalar_one_or_none.return_value = stored
        resp = client.get("/profile/me/2fa/backup-codes")
        assert resp.status_code == 200
        assert resp.json() == {"remaining_codes": expected[0], "two_factor_enabled": expected[1]}

    def test_status_error(self, client, db):
        db.execute.side_effect = RuntimeError("db")
        resp = client.get("/profile/me/2fa/backup-codes")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to get backup codes status"
