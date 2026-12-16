"""Security follow-ups: social 2FA challenge token, 2FA disable re-authentication, stored email
bodies bound to their tenant, NAT64 SSRF unwrapping, and token rules where JWTs are decoded directly."""

import asyncio
import ipaddress
import json
import socket
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pyotp
import pytest
from fastapi import HTTPException

from src.services.auth_service import MFA_SETUP_CLAIM, SSO_TENANT_CLAIM, AuthService

# ---------------------------------------------------------------------------
# Social sign-in for an account with TOTP: a real, Redis-backed challenge token
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_generate_2fa_temp_token_stores_account_bound_challenge():
    redis = AsyncMock()
    account_id = uuid.uuid4()
    with patch("src.config.redis.get_redis_async", return_value=redis):
        token = await AuthService.generate_2fa_temp_token(account_id, via="social:google")

    assert isinstance(token, str) and len(token) >= 32
    key, ttl, raw = redis.setex.await_args.args
    assert key == f"2fa_pending:{token}"
    assert ttl == 300
    assert json.loads(raw) == {"account_id": str(account_id), "via": "social:google"}


@pytest.mark.asyncio
async def test_generate_2fa_temp_token_fails_closed_without_redis():
    with patch("src.config.redis.get_redis_async", return_value=None):
        with pytest.raises(HTTPException) as exc:
            await AuthService.generate_2fa_temp_token(uuid.uuid4())
    assert exc.value.status_code == 503


@pytest.mark.asyncio
async def test_social_login_with_totp_redirects_with_challenge_and_no_session():
    from src.controllers import social_auth

    account = SimpleNamespace(id=uuid.uuid4(), two_factor_enabled=True, two_factor_secret="JBSWY3DPEHPK3PXP")
    request = MagicMock()
    request.client.host = "203.0.113.5"
    request.headers = {}
    redis = AsyncMock()
    with (
        patch.object(social_auth, "select_login_tenant", AsyncMock(return_value=(uuid.uuid4(), False))),
        patch.object(social_auth.SessionService, "create_session", AsyncMock()) as create_session,
        patch("src.config.redis.get_redis_async", return_value=redis),
    ):
        response = await social_auth._complete_social_login(
            AsyncMock(), request, account, None, {"redirect_url": "https://app.example.com/signin"}, "google"
        )

    location = response.headers["location"]
    assert "login=2fa_required" in location
    token = redis.setex.await_args.args[0].removeprefix("2fa_pending:")
    assert f"temp_token={token}" in location
    assert "exchange_code" not in location
    create_session.assert_not_awaited()


# ---------------------------------------------------------------------------
# POST /profile/me/2fa/disable needs the password or a TOTP / backup code
# ---------------------------------------------------------------------------


def _profile_row():
    return SimpleNamespace(
        id=uuid.uuid4(),
        name="A",
        email="a@example.com",
        phone=None,
        bio=None,
        company=None,
        job_title=None,
        location=None,
        website=None,
        avatar_url=None,
        two_factor_enabled=False,
        is_platform_admin=False,
        notification_preferences={},
        interface_language="en",
        last_login_at=None,
        created_at=None,
        updated_at=None,
    )


async def _disable(account, body):
    from src.controllers import profiles

    profiles._2fa_attempts.clear()
    service = MagicMock()
    service.disable_two_factor = AsyncMock(return_value=_profile_row())
    with patch.object(profiles, "ProfileService", return_value=service):
        result = await profiles.disable_two_factor(request=body, current_account=account, db=AsyncMock())
    return result, service


def _account_with_2fa(password: str | None = "correct horse battery"):
    from src.services.agents.security import encrypt_value

    secret = pyotp.random_base32()
    return SimpleNamespace(
        id=uuid.uuid4(),
        password_hash=AuthService.hash_password(password) if password else None,
        two_factor_enabled=True,
        two_factor_secret=encrypt_value(secret),  # stored encrypted, as enable_two_factor does
        totp_secret=secret,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [None, {}, {"password": "wrong password!"}, {"code": "000000"}])
async def test_disable_2fa_refused_without_valid_reauthentication(body):
    from src.controllers.profiles import TwoFactorDisable

    account = _account_with_2fa()
    if body == {"code": "000000"} and pyotp.TOTP(account.totp_secret).verify("000000", valid_window=1):
        pytest.skip("random secret happens to produce 000000")
    with patch.object(AuthService, "consume_backup_code", AsyncMock(return_value=False)):
        with pytest.raises(HTTPException) as exc:
            from src.controllers import profiles

            profiles._2fa_attempts.clear()
            service = MagicMock()
            service.disable_two_factor = AsyncMock()
            with patch.object(profiles, "ProfileService", return_value=service):
                await profiles.disable_two_factor(
                    request=TwoFactorDisable(**body) if body is not None else None,
                    current_account=account,
                    db=AsyncMock(),
                )
    assert exc.value.status_code == 400
    service.disable_two_factor.assert_not_awaited()


@pytest.mark.asyncio
async def test_disable_2fa_accepts_password_totp_or_backup_code():
    from src.controllers.profiles import TwoFactorDisable

    account = _account_with_2fa()
    _, service = await _disable(account, TwoFactorDisable(password="correct horse battery"))
    service.disable_two_factor.assert_awaited_once_with(account.id)

    social_only = _account_with_2fa(password=None)
    code = pyotp.TOTP(social_only.totp_secret).now()
    _, service = await _disable(social_only, TwoFactorDisable(code=code))
    service.disable_two_factor.assert_awaited_once_with(social_only.id)

    with patch.object(AuthService, "consume_backup_code", AsyncMock(return_value=True)) as consume:
        _, service = await _disable(social_only, TwoFactorDisable(code="backup-code-1"))
    consume.assert_awaited_once()
    service.disable_two_factor.assert_awaited_once_with(social_only.id)


@pytest.mark.asyncio
async def test_disable_2fa_attempts_are_rate_limited():
    from src.controllers import profiles
    from src.controllers.profiles import TwoFactorDisable

    account = _account_with_2fa()
    profiles._2fa_attempts.clear()
    statuses = []
    for _ in range(profiles._2FA_MAX_ATTEMPTS + 1):
        with pytest.raises(HTTPException) as exc:
            await profiles.disable_two_factor(
                request=TwoFactorDisable(password="wrong password!"), current_account=account, db=AsyncMock()
            )
        statuses.append(exc.value.status_code)
    profiles._2fa_attempts.clear()
    assert statuses[-1] == 429 and set(statuses[:-1]) == {400}


# ---------------------------------------------------------------------------
# internal_send_email: the model-supplied body is not an arbitrary Redis key
# ---------------------------------------------------------------------------


class _Registry:
    def __init__(self):
        self.tools = {}

    def register_tool(self, name, function, **_kwargs):
        self.tools[name] = function


async def _send(body: str, tenant_id, stored: dict[str, str]):
    """Run the registered internal_send_email wrapper; returns (kwargs passed to the sender, redis mock)."""
    from src.services.agents.tool_registrations.email_tools_registry import register_email_tools

    redis = AsyncMock()
    redis.get = AsyncMock(side_effect=lambda key: stored.get(key))
    sender = AsyncMock(return_value={"success": True})
    with patch("src.services.agents.internal_tools.email_tools.internal_send_email", sender):
        registry = _Registry()
        register_email_tools(registry)
    with patch("src.config.redis.get_redis_async", return_value=redis):
        await registry.tools["internal_send_email"](
            config={"_runtime_context": SimpleNamespace(tenant_id=tenant_id, shared_state={})},
            to_email="to@example.com",
            subject="s",
            body=body,
        )
    return sender.await_args.kwargs, redis


@pytest.mark.asyncio
async def test_email_body_key_of_own_tenant_is_resolved_and_consumed():
    tenant = uuid.uuid4()
    for prefix in ("email_body", "newsletter:rendered"):
        key = f"{prefix}:{tenant}:abcd1234"
        sent, redis = await _send(key, tenant, {key: json.dumps({"html": "<p>hi</p>"})})
        assert sent["body"] == "<p>hi</p>" and sent["html"] is True
        redis.delete.assert_awaited_once_with(key)


@pytest.mark.asyncio
async def test_email_body_arbitrary_or_foreign_redis_keys_are_sent_as_literal_text():
    tenant, other = uuid.uuid4(), uuid.uuid4()
    secret = json.dumps({"html": "<p>another tenant's secret</p>"})
    for key in (
        "session:abc",  # arbitrary key holding a JSON "html" payload
        f"email_body:{other}:abcd1234",  # another tenant's stored body
        f"newsletter:rendered:{other}:abcd1234",
        f"email_body:{tenant}:../x",
        "email_body:default:abcd1234",
    ):
        sent, redis = await _send(key, tenant, {key: secret})
        assert sent["body"] == key
        assert sent.get("html") is not True
        redis.get.assert_not_awaited()
        redis.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_email_body_attachments_only_from_own_tenant_newsletter_files():
    tenant = uuid.uuid4()
    key = f"email_body:{tenant}:abcd1234"
    payload = {
        "html": "<p>hi</p>",
        "pdf_s3_key": "newsletters/someone-else/2026/x.pdf",
        "image_s3_key": f"newsletters/{tenant}/2026/x_og.jpg",
    }
    s3 = MagicMock()
    s3.download_file.return_value = b"img"
    with patch("src.services.storage.s3_storage.get_s3_storage", return_value=s3):
        sent, _ = await _send(key, tenant, {key: json.dumps(payload)})
    s3.download_file.assert_called_once_with(f"newsletters/{tenant}/2026/x_og.jpg")
    assert [a["filename"] for a in sent["config"]["attachments"]] == ["newsletter-preview.jpg"]


# ---------------------------------------------------------------------------
# SSRF: NAT64 addresses are judged by their embedded IPv4 destination
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "address, embedded",
    [
        ("64:ff9b::a9fe:a9fe", "169.254.169.254"),
        ("64:ff9b::7f00:1", "127.0.0.1"),
        ("64:ff9b::a00:1", "10.0.0.1"),
        ("64:ff9b::808:808", "8.8.8.8"),
    ],
)
def test_unwrap_ip_nat64(address, embedded):
    from src.services.security.url_validator import _unwrap_ip, is_private_ip

    assert _unwrap_ip(ipaddress.ip_address(address)) == ipaddress.ip_address(embedded)
    assert is_private_ip(address) is is_private_ip(embedded)


def test_unwrap_ip_leaves_ordinary_ipv6_alone():
    from src.services.security.url_validator import _unwrap_ip

    ip = ipaddress.ip_address("2606:4700:4700::1111")
    assert _unwrap_ip(ip) == ip


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "address",
    ["64:ff9b::7f00:1", "64:ff9b::a9fe:a9fe", "64:ff9b::a00:1", "2002:7f00:1::1", "::ffff:10.0.0.1"],
)
async def test_mcp_transport_refuses_ipv6_wrapped_internal_addresses(address, monkeypatch):
    from src.services.mcp.http_transport import MCPHTTPTransport

    monkeypatch.delenv("MCP_ALLOWED_PRIVATE_HOSTS", raising=False)
    inner = AsyncMock(spec=httpx.AsyncBaseTransport)
    transport = MCPHTTPTransport("https://tools.example.com/mcp", transport=inner)
    dns = AsyncMock(return_value=[(socket.AF_INET6, socket.SOCK_STREAM, 6, "", (address, 443, 0, 0))])
    with patch.object(asyncio.get_running_loop(), "getaddrinfo", dns):
        with pytest.raises(ValueError):
            await transport.handle_async_request(httpx.Request("POST", "https://tools.example.com/mcp"))
    inner.handle_async_request.assert_not_called()


# ---------------------------------------------------------------------------
# JWTs decoded outside the auth dependencies follow the same token rules
# ---------------------------------------------------------------------------


def _request_with_bearer():
    request = MagicMock()
    request.headers = {"Authorization": "Bearer token"}
    return request


@pytest.mark.parametrize(
    "extra",
    [
        {MFA_SETUP_CLAIM: True},
        {SSO_TENANT_CLAIM: str(uuid.uuid4())},
        {"type": "refresh"},
    ],
)
def test_plan_middleware_ignores_restricted_tokens(extra):
    from src.middleware import plan_restriction_middleware as module

    payload = {"type": "access", "ver": 0, "tenant_id": str(uuid.uuid4()), **extra}
    with patch.object(module.AuthService, "decode_token", return_value=payload):
        assert module.extract_tenant_id_from_request(_request_with_bearer()) is None


def test_plan_middleware_accepts_access_token_and_own_tenant_sso_session():
    from src.middleware import plan_restriction_middleware as module

    tenant = uuid.uuid4()
    for extra in ({}, {SSO_TENANT_CLAIM: str(tenant)}):
        payload = {"type": "access", "ver": 0, "tenant_id": str(tenant), **extra}
        with patch.object(module.AuthService, "decode_token", return_value=payload):
            assert module.extract_tenant_id_from_request(_request_with_bearer()) == tenant


@pytest.mark.asyncio
@pytest.mark.parametrize("extra, expected", [({MFA_SETUP_CLAIM: True}, 403), ({"type": "refresh"}, 401)])
async def test_authenticate_tenant_token_refuses_restricted_tokens(extra, expected):
    """Used by the widget session-close route for dashboard callers."""
    from src.middleware import auth_middleware

    payload = {"type": "access", "ver": 0, "sub": str(uuid.uuid4()), "tenant_id": str(uuid.uuid4()), **extra}
    with (
        patch.object(auth_middleware.AuthService, "decode_token", return_value=payload),
        patch.object(auth_middleware, "get_current_account", AsyncMock()) as get_account,
    ):
        with pytest.raises(HTTPException) as exc:
            await auth_middleware.authenticate_tenant_token("token", AsyncMock())
    assert exc.value.status_code == expected
    get_account.assert_not_awaited()


@pytest.mark.asyncio
async def test_authenticate_tenant_token_refuses_sso_session_pinned_to_another_tenant():
    from src.middleware import auth_middleware

    payload = {
        "type": "access",
        "ver": 0,
        "sub": str(uuid.uuid4()),
        "tenant_id": str(uuid.uuid4()),
        SSO_TENANT_CLAIM: str(uuid.uuid4()),
    }
    with (
        patch.object(auth_middleware.AuthService, "decode_token", return_value=payload),
        patch.object(auth_middleware, "get_current_account", AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4()))),
    ):
        with pytest.raises(HTTPException) as exc:
            await auth_middleware.authenticate_tenant_token("token", AsyncMock())
    assert exc.value.status_code == 403


def test_widget_session_close_uses_the_shared_token_checks():
    import inspect

    from src.controllers import widgets

    source = inspect.getsource(widgets.close_widget_session)
    assert "authenticate_tenant_token" in source
    assert "decode_token" not in source


def test_account_wide_routes_refuse_sso_pinned_sessions():
    from src.controllers import social_auth
    from src.controllers.console import gdpr
    from src.middleware.auth_middleware import require_unpinned_session

    def guarded(router, method, suffix):
        for route in router.routes:
            if route.path.endswith(suffix) and method in route.methods:
                return any(d.dependency is require_unpinned_session for d in route.dependencies)
        raise AssertionError(f"route {method} {suffix} not found")

    assert guarded(gdpr.router, "POST", "/export-data")
    assert guarded(gdpr.router, "POST", "/erase-data")
    assert guarded(social_auth.router, "POST", "/link-provider")
