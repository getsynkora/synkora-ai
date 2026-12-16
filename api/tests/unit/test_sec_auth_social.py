"""Social login: redirect validation, Microsoft unverified email, tenant policies."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import HTTPException

from src.config import settings
from src.controllers import social_auth
from src.controllers.social_auth import _validate_redirect_url

BASE = "https://app.example.com/signin"


@pytest.mark.parametrize(
    "url",
    [
        "/\\evil.com",
        "\\\\evil.com",
        "/path\\..\\x",
        "http:evil.com",
        "https:evil.com",
        "//evil.com",
        "///evil.com",
        "https://evil.com/signin",
        "https://app.example.com@evil.com/",
        "https://user:pw@app.example.com/",
        "http://app.example.com/dashboard",  # scheme downgrade
        "javascript:alert(1)",
        "/ok\r\nSet-Cookie:x",
        "evilapp://auth-callback",
        f"{settings.mobile_oauth_redirect_scheme}://evil.com",
        f"{settings.mobile_oauth_redirect_scheme}://auth-callback/../x",
        f"{settings.mobile_oauth_redirect_scheme}://auth-callback?next=https://evil.com",
    ],
)
def test_open_redirects_fall_back_to_base(url):
    assert _validate_redirect_url(url, BASE) == BASE


@pytest.mark.parametrize(
    "url,expected",
    [
        ("/dashboard?x=1", "https://app.example.com/dashboard?x=1"),
        ("https://app.example.com/agents", "https://app.example.com/agents"),
        ("HTTPS://APP.example.com/agents", "HTTPS://APP.example.com/agents"),
        (f"{settings.mobile_oauth_redirect_scheme}://auth-callback", None),
        ("", BASE),
    ],
)
def test_allowed_redirects(url, expected):
    assert _validate_redirect_url(url, BASE) == (expected or url)


@pytest.mark.asyncio
async def test_microsoft_email_is_never_treated_as_verified(monkeypatch):
    monkeypatch.setattr(social_auth, "_get_oauth_state", AsyncMock(return_value={"redirect_url": BASE}))
    monkeypatch.setattr(
        social_auth,
        "_get_provider_config",
        AsyncMock(return_value={"client_id": "c", "client_secret": "s", "redirect_uri": "r"}),
    )
    oauth = MagicMock()
    oauth.get_access_token = AsyncMock(return_value={"access_token": "t"})
    oauth.get_user_info = AsyncMock(return_value={"id": "oid-1", "mail": "victim@corp.com", "displayName": "V"})
    monkeypatch.setattr(social_auth, "MicrosoftOAuth", lambda **_: oauth)
    link = AsyncMock(side_effect=ValueError("exists"))
    monkeypatch.setattr(social_auth.AccountLinkingService, "link_or_create_account", link)

    request = SimpleNamespace(client=None, headers={})
    response = await social_auth.microsoft_callback(request, "code", "state", MagicMock())

    assert link.await_args.kwargs["provider_data"]["email_verified"] is False
    assert "login=account_exists" in response.headers["location"]


@pytest.mark.asyncio
async def test_unverified_email_does_not_link_existing_oauth_account(monkeypatch):
    from src.services.social_auth.account_linking_service import AccountLinkingService

    existing = SimpleNamespace(id=uuid.uuid4(), password_hash=None)
    monkeypatch.setattr(AccountLinkingService, "find_account_by_provider", AsyncMock(return_value=None))
    monkeypatch.setattr(AccountLinkingService, "find_account_by_email", AsyncMock(return_value=existing))
    link = AsyncMock()
    monkeypatch.setattr(AccountLinkingService, "link_provider_to_account", link)
    db = MagicMock()
    db.execute = AsyncMock(return_value=MagicMock(scalars=lambda: MagicMock(all=lambda: [object()])))

    with pytest.raises(ValueError):
        await AccountLinkingService.link_or_create_account(
            db, "microsoft", "oid", "victim@corp.com", "V", {"email_verified": False}
        )
    link.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("verified,joins", [(True, True), ("true", True)])
async def test_new_social_account_joins_domain_tenant_only_if_verified(monkeypatch, verified, joins):
    from src.services.auth_service import AuthService
    from src.services.social_auth import account_linking_service as mod

    db = MagicMock()
    db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=lambda: None))
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    assign = AsyncMock()
    monkeypatch.setattr(AuthService, "auto_assign_domain_tenant", assign)
    monkeypatch.setattr(mod, "SubscriptionService", MagicMock(side_effect=RuntimeError("skip")))

    await mod.AccountLinkingService.create_account_from_provider(
        db, "microsoft", "oid", "new@corp.com", "New", {"email_verified": verified}
    )
    assert assign.await_count == (1 if joins else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("verified", [False, "false", None])
async def test_no_account_is_created_for_an_unverified_provider_email(monkeypatch, verified):
    from src.services.auth_service import AuthService
    from src.services.social_auth import account_linking_service as mod

    db = MagicMock()
    db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=lambda: None))
    assign = AsyncMock()
    monkeypatch.setattr(AuthService, "auto_assign_domain_tenant", assign)

    with pytest.raises(mod.UnverifiedProviderEmailError):
        await mod.AccountLinkingService.create_account_from_provider(
            db, "microsoft", "oid", "new@corp.com", "New", {"email_verified": verified}
        )
    db.add.assert_not_called()
    assign.assert_not_awaited()


@pytest.mark.asyncio
async def test_social_login_refused_by_tenant_policy_redirects_with_error(monkeypatch):
    async def deny(*_args, **_kwargs):
        raise HTTPException(403, {"code": "saml_required", "message": "Use SSO"})

    monkeypatch.setattr(social_auth, "select_login_tenant", deny)
    request = SimpleNamespace(client=SimpleNamespace(host="203.0.113.9"), headers={})
    response = await social_auth._complete_social_login(
        MagicMock(), request, SimpleNamespace(id=uuid.uuid4()), None, {"redirect_url": BASE}, "google"
    )
    query = parse_qs(urlparse(response.headers["location"]).query)
    assert query["login"] == ["error"] and query["code"] == ["saml_required"]


@pytest.mark.asyncio
async def test_social_login_allowed_when_no_policy(monkeypatch):
    tenant_id = uuid.uuid4()
    monkeypatch.setattr(social_auth, "select_login_tenant", AsyncMock(return_value=(tenant_id, False)))
    create = AsyncMock(return_value={"access_token": "a", "refresh_token": "r"})
    monkeypatch.setattr(social_auth.SessionService, "create_session", create)
    monkeypatch.setattr(social_auth, "_store_exchange_tokens", AsyncMock())
    request = SimpleNamespace(client=None, headers={})
    account = SimpleNamespace(id=1, two_factor_enabled=False, two_factor_secret=None)
    response = await social_auth._complete_social_login(
        MagicMock(), request, account, None, {"redirect_url": BASE, "nonce_hash": "h" * 64}, "apple"
    )
    query = parse_qs(urlparse(response.headers["location"]).query)
    assert query["login"] == ["success"] and query["exchange_code"]
    assert create.await_args.args[2] == tenant_id


def test_exchange_code_not_logged_at_info():
    import inspect

    source = inspect.getsource(social_auth.google_callback)
    assert 'logger.info(f"Redirecting to: {final_redirect_url}")' not in source


@pytest.mark.asyncio
async def test_policy_helper_blocks_force_saml_and_ip(monkeypatch):
    from src.services import auth_service

    tenant_id = uuid.uuid4()
    account = SimpleNamespace(id=uuid.uuid4(), two_factor_enabled=False, two_factor_secret=None)
    saml_hit = MagicMock(scalar_one_or_none=lambda: object())
    db = MagicMock(execute=AsyncMock(return_value=saml_hit))
    with pytest.raises(HTTPException) as exc:
        await auth_service.enforce_login_policies(db, account, "1.2.3.4", tenant_id=tenant_id)
    assert exc.value.status_code == 403 and exc.value.detail["code"] == "saml_required"

    ip_tenant = SimpleNamespace(id=tenant_id, mfa_required="false", console_ip_allowlist=["10.0.0.0/8"])
    db = MagicMock(execute=AsyncMock(return_value=MagicMock(scalar_one_or_none=lambda: ip_tenant)))
    with pytest.raises(HTTPException) as exc:
        await auth_service.enforce_login_policies(db, account, "1.2.3.4", tenant_id=tenant_id, sso_tenant_id=tenant_id)
    assert exc.value.status_code == 403

    open_tenant = SimpleNamespace(id=tenant_id, mfa_required="false", console_ip_allowlist=None)
    nothing = MagicMock(
        execute=AsyncMock(
            side_effect=[MagicMock(scalar_one_or_none=lambda: None), MagicMock(scalar_one_or_none=lambda: open_tenant)]
        )
    )
    await auth_service.enforce_login_policies(nothing, account, "1.2.3.4", tenant_id=tenant_id)
