"""Unit tests for src/services/profile/profile_service.py."""

import sys
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import bcrypt
import pyotp
import pytest

from src.services.auth_service import AuthService
from src.services.profile import profile_service as mod
from src.services.profile.profile_service import ProfileService

ACCOUNT_ID = uuid4()
_REAL_GENSALT = bcrypt.gensalt


@pytest.fixture(autouse=True)
def _credential_attempt_counter():
    """The per-account attempt counter lives in Redis; these tests are not about it."""
    with (
        patch("src.services.auth_service.AuthService.register_credential_attempt", AsyncMock()),
        patch("src.services.auth_service.AuthService.clear_credential_attempts", AsyncMock()),
    ):
        yield


def _hash(password):
    return bcrypt.hashpw(password.encode(), _REAL_GENSALT(rounds=4)).decode()


def _account(**overrides):
    values = {
        "id": ACCOUNT_ID,
        "name": "Ada",
        "email": "ada@example.com",
        "pending_email": None,
        "avatar_url": None,
        "phone": None,
        "bio": None,
        "company": None,
        "job_title": None,
        "location": None,
        "website": None,
        "interface_language": "en",
        "password_hash": None,
        "password_history": None,
        "notification_preferences": None,
        "two_factor_enabled": None,
        "two_factor_secret": None,
        "is_platform_admin": None,
        "last_login_at": None,
        "last_login_ip": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.fixture
def db():
    session = AsyncMock()
    session.add = MagicMock()
    return session


@pytest.fixture
def service(db):
    return ProfileService(db)


def _found(db, account):
    result = MagicMock()
    result.scalar_one_or_none.return_value = account
    db.execute.return_value = result
    return account


@pytest.fixture
def fast_bcrypt(monkeypatch):
    monkeypatch.setattr(bcrypt, "gensalt", lambda rounds=12: _REAL_GENSALT(rounds=4))


# --------------------------------------------------------------------------- basic lookups


async def test_get_profile(service, db):
    account = _found(db, _account())
    assert await service.get_profile(ACCOUNT_ID) is account


@pytest.mark.parametrize(
    ("method", "args", "missing"),
    [
        ("update_profile", (), None),
        ("update_notification_preferences", ({"a": 1},), None),
        ("get_notification_preferences", (), None),
        ("enable_two_factor", ("secret",), None),
        ("get_two_factor_secret", (), None),
        ("disable_two_factor", (), None),
        ("update_login_info", ("1.2.3.4",), None),
        ("set_platform_admin", (True,), None),
        ("is_platform_admin", (), False),
        ("delete_profile", (), False),
        ("get_profile_completion", (), None),
    ],
)
async def test_methods_handle_unknown_account(service, db, method, args, missing):
    _found(db, None)
    assert await getattr(service, method)(ACCOUNT_ID, *args) is missing
    db.commit.assert_not_awaited()


# --------------------------------------------------------------------------- update_profile


async def test_update_profile_sets_fields_and_clears_empty_strings(service, db):
    account = _found(db, _account(phone="123", bio="old"))

    result = await service.update_profile(
        ACCOUNT_ID,
        name="Grace",
        email=" ADA@example.com ",  # same address: no email change flow
        avatar_url="https://img/a.png",
        phone="",
        bio="",
        company="ACME",
        job_title="Engineer",
        location="Berlin",
        website="https://example.com",
        interface_language="de-AT",
    )

    assert result is account
    assert account.name == "Grace"
    assert account.email == "ada@example.com"
    assert account.avatar_url == "https://img/a.png"
    assert account.phone is None
    assert account.bio is None
    assert (account.company, account.job_title, account.location) == ("ACME", "Engineer", "Berlin")
    assert account.website == "https://example.com"
    assert account.interface_language == "de"
    db.commit.assert_awaited_once()
    db.refresh.assert_awaited_once_with(account)


async def test_update_profile_rejects_unsupported_language(service, db):
    _found(db, _account())
    with pytest.raises(ValueError, match="Unsupported interface language"):
        await service.update_profile(ACCOUNT_ID, interface_language="klingon")
    db.commit.assert_not_awaited()


async def test_update_profile_email_change_requests_confirmation(service, db):
    account = _found(db, _account(password_hash="hash"))
    with (
        patch.object(AuthService, "verify_password", return_value=True) as verify,
        patch.object(AuthService, "request_email_change", AsyncMock(return_value="tok")) as request_change,
        patch.object(service, "_notify_email_change", AsyncMock()) as notify,
    ):
        result = await service.update_profile(ACCOUNT_ID, email=" new@example.com ", current_password="pw")

    assert result is account
    assert account.email == "ada@example.com"  # unchanged until the link is confirmed
    verify.assert_called_once_with("pw", "hash")
    request_change.assert_awaited_once_with(db, account, "new@example.com")
    notify.assert_awaited_once_with(account, "tok")


async def test_update_profile_email_change_requires_reauthentication(service, db):
    _found(db, _account(password_hash="hash"))
    with (
        patch.object(AuthService, "request_email_change", AsyncMock()) as request_change,
        pytest.raises(ValueError, match="current password is required"),
    ):
        await service.update_profile(ACCOUNT_ID, email="new@example.com")
    request_change.assert_not_awaited()
    db.commit.assert_not_awaited()


def test_authorize_email_change_rules():
    with_password = _account(password_hash="hash")
    with patch.object(AuthService, "verify_password", return_value=False):
        with pytest.raises(ValueError, match="current password is required"):
            ProfileService._authorize_email_change(with_password, "wrong", False)
    with patch.object(AuthService, "verify_password", return_value=True):
        assert ProfileService._authorize_email_change(with_password, "right", False) is None

    passwordless = _account(password_hash=None)
    with pytest.raises(ValueError, match="sign in again"):
        ProfileService._authorize_email_change(passwordless, None, False)
    assert ProfileService._authorize_email_change(passwordless, None, True) is None


# --------------------------------------------------------------------------- _notify_email_change


@pytest.fixture
def notify_env():
    email_service = MagicMock()
    email_service.send_verification_email = AsyncMock(return_value={"success": True})
    task = MagicMock()
    with (
        patch("src.utils.config_helper.get_app_base_url", AsyncMock(return_value="https://app.example.com")),
        patch("src.services.integrations.email_service.EmailService", return_value=email_service),
        patch("src.tasks.email_tasks.send_email_task", task),
    ):
        yield SimpleNamespace(email_service=email_service, task=task)


def _membership_result(membership):
    result = MagicMock()
    result.scalars.return_value.first.return_value = membership
    return result


async def test_notify_email_change_sends_confirmation_and_notice(service, db, notify_env):
    tenant_id = uuid4()
    db.execute.return_value = _membership_result(SimpleNamespace(tenant_id=tenant_id))
    account = _account(pending_email="<new>@example.com")

    await service._notify_email_change(account, "tok")

    notify_env.email_service.send_verification_email.assert_awaited_once_with(
        to_email="<new>@example.com",
        verification_token="tok",
        tenant_id=tenant_id,
        base_url="https://app.example.com",
    )
    kwargs = notify_env.task.delay.call_args.kwargs
    assert kwargs["to_email"] == "ada@example.com"
    assert "&lt;new&gt;@example.com" in kwargs["html_body"]
    assert "<new>" not in kwargs["html_body"]


async def test_notify_email_change_without_membership_and_failed_send(service, db, notify_env):
    db.execute.return_value = _membership_result(None)
    notify_env.email_service.send_verification_email.return_value = None

    await service._notify_email_change(_account(pending_email="new@example.com"), "tok")

    assert notify_env.email_service.send_verification_email.await_args.kwargs["tenant_id"] is None
    # the notice to the current address is still queued
    notify_env.task.delay.assert_called_once()


async def test_notify_email_change_is_best_effort(service, db, notify_env):
    db.execute.side_effect = RuntimeError("db down")
    notify_env.task.delay.side_effect = RuntimeError("broker down")

    await service._notify_email_change(_account(pending_email=None), "tok")

    notify_env.email_service.send_verification_email.assert_not_awaited()
    notify_env.task.delay.assert_called_once()


# --------------------------------------------------------------------------- preferences


async def test_notification_preferences_roundtrip(service, db):
    account = _found(db, _account())
    assert await service.get_notification_preferences(ACCOUNT_ID) == {}
    prefs = {"weekly_digest": True}
    assert await service.update_notification_preferences(ACCOUNT_ID, prefs) is account
    assert account.notification_preferences == prefs
    assert await service.get_notification_preferences(ACCOUNT_ID) == prefs
    db.commit.assert_awaited_once()
    db.refresh.assert_awaited_once_with(account)


# --------------------------------------------------------------------------- two factor


async def test_enable_two_factor_encrypts_secret(service, db, monkeypatch):
    monkeypatch.setattr(mod, "encrypt_value", lambda value: f"enc:{value}")
    account = _found(db, _account())
    assert await service.enable_two_factor(ACCOUNT_ID, "SECRET") is account
    assert account.two_factor_enabled == "true"
    assert account.two_factor_secret == "enc:SECRET"
    db.commit.assert_awaited_once()


async def test_enable_two_factor_encryption_failure(service, db, monkeypatch):
    monkeypatch.setattr(mod, "encrypt_value", MagicMock(side_effect=RuntimeError("no key")))
    _found(db, _account())
    with pytest.raises(ValueError, match="Failed to encrypt 2FA secret"):
        await service.enable_two_factor(ACCOUNT_ID, "SECRET")
    db.commit.assert_not_awaited()


async def test_get_two_factor_secret(service, db, monkeypatch):
    monkeypatch.setattr(mod, "decrypt_value", lambda value: value.removeprefix("enc:"))
    _found(db, _account(two_factor_enabled="true", two_factor_secret="enc:SECRET"))
    assert await service.get_two_factor_secret(ACCOUNT_ID) == "SECRET"

    _found(db, _account(two_factor_enabled="true", two_factor_secret=None))
    assert await service.get_two_factor_secret(ACCOUNT_ID) is None
    _found(db, _account(two_factor_enabled=None, two_factor_secret="enc:SECRET"))
    assert await service.get_two_factor_secret(ACCOUNT_ID) is None


async def test_get_two_factor_secret_never_returns_undecryptable_value(service, db, monkeypatch):
    monkeypatch.setattr(mod, "decrypt_value", MagicMock(side_effect=ValueError("bad token")))
    _found(db, _account(two_factor_enabled="true", two_factor_secret="legacy-plaintext"))
    assert await service.get_two_factor_secret(ACCOUNT_ID) is None


async def test_verify_two_factor(service, monkeypatch):
    secret = pyotp.random_base32()
    monkeypatch.setattr(service, "get_two_factor_secret", AsyncMock(return_value=secret))
    code = pyotp.TOTP(secret).now()
    wrong = f"{(int(code) + 1) % 1000000:06d}"

    with patch.object(pyotp.TOTP, "verify", autospec=True, side_effect=lambda _s, c, valid_window=0: c == code) as v:
        assert await service.verify_two_factor(ACCOUNT_ID, code) is True
        assert await service.verify_two_factor(ACCOUNT_ID, wrong) is False
    assert v.call_args.kwargs == {"valid_window": 1}

    for malformed in ("", "12345", "1234567", "12a456"):
        assert await service.verify_two_factor(ACCOUNT_ID, malformed) is False


async def test_verify_two_factor_real_totp_code(service, monkeypatch):
    secret = pyotp.random_base32()
    monkeypatch.setattr(service, "get_two_factor_secret", AsyncMock(return_value=secret))
    assert await service.verify_two_factor(ACCOUNT_ID, pyotp.TOTP(secret).now()) is True


async def test_verify_two_factor_failure_paths(service, monkeypatch):
    monkeypatch.setattr(service, "get_two_factor_secret", AsyncMock(return_value=None))
    assert await service.verify_two_factor(ACCOUNT_ID, "123456") is False

    monkeypatch.setattr(service, "get_two_factor_secret", AsyncMock(return_value="SECRET"))
    with patch.object(pyotp, "TOTP", side_effect=RuntimeError("bad secret")):
        assert await service.verify_two_factor(ACCOUNT_ID, "123456") is False

    monkeypatch.setitem(sys.modules, "pyotp", None)  # import pyotp -> ImportError
    assert await service.verify_two_factor(ACCOUNT_ID, "123456") is False


async def test_disable_two_factor(service, db):
    account = _found(db, _account(two_factor_enabled="true", two_factor_secret="enc"))
    assert await service.disable_two_factor(ACCOUNT_ID) is account
    assert account.two_factor_enabled == "false"
    assert account.two_factor_secret is None
    db.commit.assert_awaited_once()


# --------------------------------------------------------------------------- change_password


BLACKLIST = "src.services.security.token_blacklist.TokenBlacklistService"


async def test_change_password_success_updates_hash_and_history(service, db, fast_bcrypt):
    old_hash = _hash("old-password")
    history = [old_hash] + [f"corrupt-{i}" for i in range(12)]
    account = _found(db, _account(password_hash=old_hash, password_history=history, auth_version=4))

    with patch(BLACKLIST) as blacklist:
        blacklist.return_value.blacklist_all_account_tokens.return_value = True
        assert await service.change_password(ACCOUNT_ID, "old-password", "new-password-1") == (True, None)

    assert bcrypt.checkpw(b"new-password-1", account.password_hash.encode())
    assert account.password_history[0] == account.password_hash
    assert account.password_history[1] == old_hash
    assert len(account.password_history) == 12
    db.commit.assert_awaited_once()
    # Every session opened before the change is revoked (token version + auth_version)
    assert account.auth_version == 5
    blacklist.return_value.blacklist_all_account_tokens.assert_called_once_with(ACCOUNT_ID)


async def test_change_password_validation_errors(service, db, fast_bcrypt):
    _found(db, None)
    assert await service.change_password(ACCOUNT_ID, "a", "b") == (False, "Account not found")

    _found(db, _account(password_hash=None))
    assert await service.change_password(ACCOUNT_ID, "a", "b") == (
        False,
        "Password authentication not enabled for this account",
    )

    old_hash = _hash("old-password")
    _found(db, _account(password_hash=old_hash))
    assert await service.change_password(ACCOUNT_ID, "wrong", "new-password-1") == (
        False,
        "Current password is incorrect",
    )
    assert await service.change_password(ACCOUNT_ID, "old-password", "short") == (
        False,
        "New password must be at least 8 characters",
    )

    _found(db, _account(password_hash="not-a-bcrypt-hash"))
    assert await service.change_password(ACCOUNT_ID, "x", "new-password-1") == (False, "Password verification failed")
    db.commit.assert_not_awaited()


async def test_change_password_rejects_reused_password(service, db, fast_bcrypt):
    old_hash = _hash("old-password")
    account = _found(db, _account(password_hash=old_hash, password_history=[_hash("reused-password")]))
    assert await service.change_password(ACCOUNT_ID, "old-password", "reused-password") == (
        False,
        "You cannot reuse any of your last 12 passwords",
    )
    assert account.password_hash == old_hash


async def test_change_password_rolls_back_on_commit_failure(service, db, fast_bcrypt):
    _found(db, _account(password_hash=_hash("old-password"), auth_version=0))
    db.commit.side_effect = RuntimeError("db down")

    with patch(BLACKLIST) as blacklist:
        blacklist.return_value.blacklist_all_account_tokens.return_value = True
        assert await service.change_password(ACCOUNT_ID, "old-password", "new-password-1") == (
            False,
            "Failed to update password",
        )
    db.rollback.assert_awaited_once()


@pytest.mark.parametrize("failure", [False, ConnectionError("redis down")])
async def test_change_password_is_not_reported_when_sessions_cannot_be_revoked(service, db, fast_bcrypt, failure):
    _found(db, _account(password_hash=_hash("old-password"), auth_version=0))

    with patch(BLACKLIST) as blacklist:
        revoke = blacklist.return_value.blacklist_all_account_tokens
        if isinstance(failure, Exception):
            revoke.side_effect = failure
        else:
            revoke.return_value = failure
        ok, reason = await service.change_password(ACCOUNT_ID, "old-password", "new-password-1")

    assert ok is False and "temporarily unavailable" in reason
    db.commit.assert_not_awaited()
    db.rollback.assert_awaited_once()


# --------------------------------------------------------------------------- misc


async def test_update_login_info(service, db):
    account = _found(db, _account())
    assert await service.update_login_info(ACCOUNT_ID, "10.0.0.1") is account
    assert account.last_login_ip == "10.0.0.1"
    assert datetime.fromisoformat(account.last_login_at).tzinfo is not None
    db.commit.assert_awaited_once()


async def test_platform_admin_flag(service, db):
    account = _found(db, _account())
    assert await service.is_platform_admin(ACCOUNT_ID) is False
    assert await service.set_platform_admin(ACCOUNT_ID, True) is account
    assert account.is_platform_admin is True
    assert await service.is_platform_admin(ACCOUNT_ID) is True


async def test_delete_profile_clears_sensitive_data(service, db):
    account = _found(
        db, _account(two_factor_enabled="true", two_factor_secret="enc", notification_preferences={"a": 1})
    )
    assert await service.delete_profile(ACCOUNT_ID) is True
    assert account.two_factor_enabled == "false"
    assert account.two_factor_secret is None
    assert account.notification_preferences == {}
    db.commit.assert_awaited_once()


async def test_get_profile_completion(service, db):
    _found(db, _account())  # name + email of 9 fields
    assert await service.get_profile_completion(ACCOUNT_ID) == 22
    _found(
        db,
        _account(avatar_url="a", phone="p", bio="b", company="c", job_title="j", location="l", website="w"),
    )
    assert await service.get_profile_completion(ACCOUNT_ID) == 100
