"""
Social Authentication Controllers.

Handles social login flows (Google, Microsoft, Apple) and account linking.

SECURITY:
- Uses Redis for OAuth state storage (distributed, secure)
- Validates redirect URLs against allowed domains (open redirect prevention)
- Checks 2FA requirement after social login
"""

import base64
import hashlib
import json
import logging
import re
import secrets
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.utils.config_helper import get_app_base_url

from ..core.database import get_async_db
from ..middleware.auth_middleware import get_current_account, require_unpinned_session
from ..models.social_auth_provider import SocialAuthProvider as SocialAuthProviderModel
from ..models.tenant import Account, Tenant, TenantAccountJoin, TenantType
from ..services.agents.security import decrypt_value
from ..services.auth_service import AuthService, select_login_tenant
from ..services.oauth.apple_oauth import AppleOAuth
from ..services.oauth.google_oauth import GoogleOAuth
from ..services.oauth.microsoft_oauth import MicrosoftOAuth
from ..services.session_service import SessionService
from ..services.social_auth import AccountLinkingService
from ..services.social_auth.account_linking_service import UnverifiedProviderEmailError

COOKIE_SECURE = settings.is_production
COOKIE_DOMAIN = settings.cookie_domain if hasattr(settings, "cookie_domain") else None

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/auth", tags=["social-auth"])


# SECURITY: State TTL in seconds (10 minutes)
STATE_TTL_SECONDS = 600


def _get_redis_client():
    """
    Get async Redis client for OAuth state storage.

    SECURITY: Redis is required for OAuth state - no fallback.
    Raises exception if Redis is unavailable.
    """
    try:
        from src.config.redis import get_redis_async

        redis = get_redis_async()
        if redis is None:
            raise RuntimeError("Redis connection returned None")
        return redis
    except Exception as e:
        logger.error(f"SECURITY: Redis unavailable for OAuth state storage: {e}")
        raise RuntimeError("OAuth service temporarily unavailable. Please try again later.")


async def _store_oauth_state(state: str, data: dict[str, Any]) -> None:
    """
    Store OAuth state in Redis.

    SECURITY: Uses Redis with TTL. No fallback - if Redis fails,
    OAuth login will fail safely.

    Raises:
        RuntimeError: If Redis is unavailable
    """
    redis = _get_redis_client()
    await redis.setex(f"oauth_state:{state}", STATE_TTL_SECONDS, json.dumps(data))


async def _get_oauth_state(state: str) -> dict[str, Any] | None:
    """
    Retrieve and delete OAuth state from Redis.

    SECURITY: Atomically retrieves and deletes state to prevent replay attacks.
    No fallback - if Redis fails, returns None (invalid state).

    Returns:
        State data if valid, None otherwise
    """
    try:
        redis = _get_redis_client()
        data = await redis.getdel(f"oauth_state:{state}")
        if data:
            return json.loads(data)
        return None
    except RuntimeError:
        # Redis unavailable - treat as invalid state
        return None


# SECURITY: Exchange code TTL - 60 seconds is enough to complete the redirect
EXCHANGE_CODE_TTL_SECONDS = 60


async def _store_exchange_tokens(
    code: str,
    access_token: str,
    refresh_token: str,
    code_challenge: str | None = None,
    browser_nonce_hash: str | None = None,
) -> None:
    """Store tokens in Redis under a one-time exchange code (with the PKCE challenge and browser binding, if any)."""
    redis = _get_redis_client()
    data = {"access_token": access_token, "refresh_token": refresh_token}
    if code_challenge:
        data["code_challenge"] = code_challenge
    if browser_nonce_hash:
        data["browser_nonce_hash"] = browser_nonce_hash
    await redis.setex(f"oauth_exchange:{code}", EXCHANGE_CODE_TTL_SECONDS, json.dumps(data))


async def _consume_exchange_tokens(code: str) -> dict[str, str] | None:
    """Atomically retrieve and delete the exchange token pair. Returns None if expired/invalid."""
    try:
        redis = _get_redis_client()
        data = await redis.getdel(f"oauth_exchange:{code}")
        if data:
            return json.loads(data)
        return None
    except RuntimeError:
        return None


_MOBILE_CALLBACK_HOST = "auth-callback"

# PKCE (RFC 7636) code_verifier: 43-128 unreserved characters
_PKCE_VALUE_RE = re.compile(r"^[A-Za-z0-9\-._~]{43,128}$")
# An S256 code_challenge is base64url text without padding
_PKCE_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9\-_]{43,128}$")

# SECURITY (login CSRF): the OAuth `state` is bound to the browser that started the flow
# through this HttpOnly cookie; the callback only accepts a state whose nonce it can present.
_LOGIN_NONCE_COOKIE = "social_login_nonce"
_LOGIN_NONCE_PATH = "/api/v1/auth"
# SECURITY (login CSRF): the one-time exchange code of a web sign-in is bound the same way, so a
# link carrying someone else's code cannot sign a different browser in to that person's account.
_EXCHANGE_NONCE_COOKIE = "social_login_exchange"


def _with_query(url: str, **params: str) -> str:
    """Return ``url`` with ``params`` merged into its query string (existing parameters are kept)."""
    parsed = urlparse(url)
    query = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k not in params]
    query.extend((k, str(v)) for k, v in params.items() if v is not None)
    return urlunparse(parsed._replace(query=urlencode(query)))


def _is_mobile_redirect(redirect_url: str) -> bool:
    """True when the validated redirect targets the native app's custom URL scheme."""
    mobile_scheme = (settings.mobile_oauth_redirect_scheme or "").lower()
    return bool(mobile_scheme) and urlparse(redirect_url).scheme.lower() == mobile_scheme


def _validated_code_challenge(code_challenge: str | None, method: str | None) -> str | None:
    """Validate the PKCE challenge supplied at /login (required for the mobile flow). Only S256 is accepted."""
    if not code_challenge:
        return None
    if (method or "S256") != "S256":
        raise HTTPException(status_code=400, detail="Only S256 code_challenge_method is supported")
    if not _PKCE_CHALLENGE_RE.match(code_challenge):
        raise HTTPException(status_code=400, detail="Invalid code_challenge")
    return code_challenge


def _pkce_matches(code_verifier: str | None, code_challenge: str) -> bool:
    if not code_verifier or not _PKCE_VALUE_RE.match(code_verifier):
        return False
    digest = hashlib.sha256(code_verifier.encode()).digest()
    computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return secrets.compare_digest(computed, code_challenge)


async def _start_social_login(
    provider: str, validated_redirect: str, code_challenge: str | None = None
) -> tuple[str, str | None]:
    """Store a new OAuth state. Returns (state, browser nonce) — no nonce for the mobile flow."""
    mobile = _is_mobile_redirect(validated_redirect)
    if mobile and not code_challenge:
        # SECURITY (login CSRF): the app callback link is not tied to a browser, so without PKCE
        # anyone could finish a sign-in as themselves and hand the link to another person's app,
        # and any app registered for the URL scheme could redeem the code. Refuse before the
        # user is sent to the provider.
        raise HTTPException(status_code=400, detail="code_challenge (S256) is required for the mobile sign-in flow")
    state = secrets.token_urlsafe(32)
    data: dict[str, Any] = {
        "provider": provider,
        "redirect_url": validated_redirect,
        "flow_type": "social_login",
    }
    nonce = None
    if not mobile:
        # The native app opens the provider in a system browser whose cookies are not the
        # app's, so only web flows are cookie-bound; the app flow is protected by PKCE.
        nonce = secrets.token_urlsafe(32)
        data["nonce_hash"] = hashlib.sha256(nonce.encode()).hexdigest()
    if code_challenge:
        data["code_challenge"] = code_challenge
    # SECURITY: Store state in Redis (required, no fallback)
    await _store_oauth_state(state, data)
    return state, nonce


def _authorization_redirect(auth_url: str, provider: str, nonce: str | None) -> RedirectResponse:
    """Redirect to the provider, setting the browser-binding cookie for web flows."""
    response = RedirectResponse(url=auth_url)
    if nonce:
        # Apple returns with a cross-site form POST, on which browsers only send SameSite=None cookies
        cross_site_post = provider == "apple"
        response.set_cookie(
            key=f"{_LOGIN_NONCE_COOKIE}_{provider}",
            value=nonce,
            httponly=True,
            secure=True if cross_site_post else COOKIE_SECURE,
            samesite="none" if cross_site_post else "lax",
            max_age=STATE_TTL_SECONDS,
            path=_LOGIN_NONCE_PATH,
            domain=COOKIE_DOMAIN,
        )
    return response


def _browser_binding_error(request: Request, state_data: dict[str, Any], provider: str) -> RedirectResponse | None:
    """Refuse a callback arriving in a browser that did not start this sign-in (login CSRF)."""
    expected = state_data.get("nonce_hash")
    if not expected:
        return None  # mobile flow
    nonce = request.cookies.get(f"{_LOGIN_NONCE_COOKIE}_{provider}") or ""
    if nonce and secrets.compare_digest(hashlib.sha256(nonce.encode()).hexdigest(), expected):
        return None
    logger.warning("%s social login refused: OAuth state is not bound to this browser", provider)
    return RedirectResponse(
        url=_with_query(
            state_data["redirect_url"],
            login="error",
            code="state_mismatch",
            message="This sign-in was not started in this browser. Please try again.",
        ),
        status_code=302,
    )


def _linking_refused(redirect_url: str, error: ValueError) -> RedirectResponse:
    """Back to the sign-in page when the provider identity may not open or create an account."""
    if isinstance(error, UnverifiedProviderEmailError):
        # SECURITY: no account under an address the provider did not verify
        logger.warning("Social sign-up refused: provider email is not verified")
        return RedirectResponse(
            url=_with_query(redirect_url, login="error", code="email_not_verified", message=str(error)),
            status_code=302,
        )
    # SECURITY: Account exists but cannot be auto-linked (e.g., password-based account)
    logger.warning("OAuth linking rejected: %s", error)
    return RedirectResponse(url=_with_query(redirect_url, login="account_exists", message=str(error)), status_code=302)


def _validate_redirect_url(redirect_url: str, allowed_base_url: str) -> str:
    """
    Validate redirect URL to prevent open redirect attacks.

    SECURITY: Only these are allowed, everything else falls back to ``allowed_base_url``:
    - a relative path starting with a single ``/`` (made absolute on the base origin),
    - an absolute http(s) URL whose scheme and host exactly match the base URL,
    - the native mobile app callback ``<mobile scheme>://auth-callback``.
    Backslashes, control characters, ``//host`` and scheme-relative tricks
    (``/\\evil.com``, ``http:evil.com``) are rejected.

    Args:
        redirect_url: The URL to validate
        allowed_base_url: The application's base URL

    Returns:
        The validated redirect URL or the default base URL
    """
    if not redirect_url:
        return allowed_base_url

    try:
        if "\\" in redirect_url or any(ord(ch) < 0x21 or ord(ch) == 0x7F for ch in redirect_url):
            raise ValueError("unsafe characters")

        parsed_base = urlparse(allowed_base_url)
        base_scheme = parsed_base.scheme.lower()
        base_netloc = parsed_base.netloc.lower()

        # Relative path on our own origin — never "//host" (protocol-relative)
        if redirect_url.startswith("/") and not redirect_url.startswith("//"):
            return f"{base_scheme}://{parsed_base.netloc}{redirect_url}"

        parsed = urlparse(redirect_url)
        scheme = parsed.scheme.lower()

        # The native mobile app registers this custom URL scheme to receive the OAuth
        # callback directly — allow only its exact callback target.
        mobile_scheme = (settings.mobile_oauth_redirect_scheme or "").lower()
        if (
            mobile_scheme
            and scheme == mobile_scheme
            and parsed.netloc.lower() == _MOBILE_CALLBACK_HOST
            and parsed.path in ("", "/")
            and not (parsed.params or parsed.query or parsed.fragment)
        ):
            return redirect_url

        if (
            scheme in ("http", "https")
            and scheme == base_scheme
            and parsed.netloc.lower() == base_netloc
            and parsed.username is None
            and parsed.password is None
        ):
            return redirect_url

        logger.warning("Open redirect attempt blocked: %r", redirect_url[:200])
        return allowed_base_url

    except Exception as e:
        logger.warning("Rejected redirect URL %r: %s", redirect_url[:200], e)
        return allowed_base_url


async def _complete_social_login(
    db: AsyncSession,
    request: Request,
    account: Account,
    tenant: Tenant | None,
    state_data: dict[str, Any],
    provider: str,
) -> RedirectResponse:
    """Apply login policies and 2FA, create the session and redirect back with a one-time exchange code."""
    from src.utils.ip_utils import get_client_ip

    redirect_url = state_data["redirect_url"]
    client_ip = get_client_ip(
        request.client.host if request.client else "",
        request.headers.get("x-forwarded-for"),
        request.headers.get("x-real-ip"),
    )

    # SECURITY: tenant policies (force_saml, mfa_required, IP allowlist) are evaluated per workspace.
    # The session opens in the first workspace that accepts this sign-in; if the only obstacle is a
    # missing 2FA setup, a session restricted to setting 2FA up is issued instead.
    try:
        tenant_id, mfa_setup_required = await select_login_tenant(
            db, account, client_ip, preferred_tenant_id=tenant.id if tenant else None
        )
    except HTTPException as exc:
        detail = exc.detail
        code = detail.get("code", "policy_denied") if isinstance(detail, dict) else "policy_denied"
        message = detail.get("message", "") if isinstance(detail, dict) else str(detail)
        logger.warning("%s social login refused by tenant policy for account %s: %s", provider, account.id, code)
        return RedirectResponse(
            url=_with_query(redirect_url, login="error", code=code, message=message), status_code=302
        )

    # SECURITY: Check if 2FA is required for this account
    if _check_2fa_required(account):
        logger.info(f"2FA required for account {account.id} after {provider} social login")
        # Generate a temporary token for 2FA verification
        temp_token = await AuthService.generate_2fa_temp_token(account.id, via=f"social:{provider}")
        return RedirectResponse(
            url=_with_query(redirect_url, login="2fa_required", provider=provider, temp_token=temp_token),
            status_code=302,
        )

    if tenant_id is None and not mfa_setup_required:
        logger.error(f"No tenant membership found for account {account.id}")
        raise HTTPException(status_code=500, detail="User account has no tenant association")

    # SECURITY: a sign-in that is not bound to a browser cookie (the app flow) must be bound to
    # the app's PKCE challenge; otherwise its exchange code would be redeemable by anyone.
    if not state_data.get("nonce_hash") and not state_data.get("code_challenge"):
        logger.warning("%s social login refused: sign-in is bound to neither a browser nor a PKCE challenge", provider)
        return RedirectResponse(
            url=_with_query(
                redirect_url, login="error", code="pkce_required", message="Sign-in failed. Please try again."
            ),
            status_code=302,
        )

    # SECURITY: Use SessionService to create a proper session with
    # refresh-token family tracking (rotation, theft detection, max lifetime).
    session_data = await SessionService.create_session(
        db,
        account,
        tenant_id,
        ip_address=client_ip,
        user_agent=request.headers.get("user-agent", ""),
        mfa_setup_required=mfa_setup_required,
    )

    # SECURITY: Use a one-time exchange code instead of tokens in URL params.
    # The code is stored in Redis (60s TTL) and redeemed via /auth/token-exchange;
    # when the flow was started with a PKCE challenge (always, for the app), redeeming needs the verifier.
    exchange_code = secrets.token_urlsafe(32)
    # Web flows (cookie-bound state) also bind the exchange code to this browser. The native
    # app has no cookie jar shared with the system browser, so its code is protected by PKCE only.
    exchange_nonce = secrets.token_urlsafe(32) if state_data.get("nonce_hash") else None
    await _store_exchange_tokens(
        exchange_code,
        session_data["access_token"],
        session_data["refresh_token"],
        code_challenge=state_data.get("code_challenge"),
        browser_nonce_hash=hashlib.sha256(exchange_nonce.encode()).hexdigest() if exchange_nonce else None,
    )

    params = {"login": "success", "provider": provider, "exchange_code": exchange_code}
    if mfa_setup_required:
        params["mfa_setup_required"] = "1"
    # SECURITY: never log the one-time exchange code
    logger.info("%s social login: redirecting account %s to frontend", provider, account.id)
    response = RedirectResponse(url=_with_query(redirect_url, **params), status_code=302)
    if exchange_nonce:
        response.set_cookie(
            key=_EXCHANGE_NONCE_COOKIE,
            value=exchange_nonce,
            httponly=True,
            secure=COOKIE_SECURE,
            samesite="lax",
            max_age=EXCHANGE_CODE_TTL_SECONDS,
            path=_LOGIN_NONCE_PATH,
            domain=COOKIE_DOMAIN,
        )
    return response


def _check_2fa_required(account: Account) -> bool:
    """
    Check if 2FA verification is required for this account.

    SECURITY: Social login should not bypass 2FA if enabled.
    SECURITY: Uses strict boolean comparison to prevent type coercion attacks.
    A string "false" is truthy in Python, so we must use `is True` comparison.

    Returns:
        True if 2FA is enabled and verification is needed
    """
    two_factor_enabled = getattr(account, "two_factor_enabled", False)
    two_factor_secret = getattr(account, "two_factor_secret", None)

    # SECURITY: Strict boolean check - prevents type coercion bypass
    # String "false" or "true" would be truthy, so we check explicitly for True
    if isinstance(two_factor_enabled, str):
        two_factor_enabled = two_factor_enabled.lower() == "true"
    elif not isinstance(two_factor_enabled, bool):
        two_factor_enabled = bool(two_factor_enabled)

    return two_factor_enabled is True and two_factor_secret is not None


# Pydantic models
class LinkProviderRequest(BaseModel):
    provider: str
    provider_user_id: str
    provider_email: str
    provider_name: str | None = None
    provider_data: dict | None = None


class UnlinkProviderRequest(BaseModel):
    provider: str


# Token Exchange Endpoint


class TokenExchangeRequest(BaseModel):
    code: str
    code_verifier: str | None = None


async def _exchange_code_for_tokens(code: str, code_verifier: str | None, request: Request) -> JSONResponse:
    tokens = await _consume_exchange_tokens(code)
    if not tokens:
        raise HTTPException(status_code=400, detail="Invalid or expired exchange code")

    # SECURITY (login CSRF): a web sign-in's code is only redeemable by the browser that completed
    # the provider sign-in. The code is already consumed, so a foreign browser burns it.
    browser_nonce_hash = tokens.get("browser_nonce_hash")
    if browser_nonce_hash:
        nonce = request.cookies.get(_EXCHANGE_NONCE_COOKIE) or ""
        if not nonce or not secrets.compare_digest(hashlib.sha256(nonce.encode()).hexdigest(), browser_nonce_hash):
            logger.warning("Social login exchange refused: the code was not issued to this browser")
            raise HTTPException(status_code=400, detail="This sign-in was not completed in this browser")

    # SECURITY (PKCE): a sign-in started with a code_challenge can only be redeemed by the
    # client holding the verifier. A code that is not bound to a browser (the app flow) is never
    # redeemable without one: a missing challenge is a refusal, not a reason to skip the check.
    # The code is already consumed, so a wrong guess burns it.
    code_challenge = tokens.get("code_challenge")
    if (code_challenge or not browser_nonce_hash) and (
        not code_challenge or not _pkce_matches(code_verifier, code_challenge)
    ):
        raise HTTPException(status_code=400, detail="PKCE verification failed")

    # SECURITY: refresh_token is also returned in the body (not just the HttpOnly cookie)
    # so native mobile clients — which have no cookie jar wired up — can store it themselves,
    # matching how /console/api/auth/signin already behaves for mobile clients.
    response = JSONResponse(content={"access_token": tokens["access_token"], "refresh_token": tokens["refresh_token"]})
    response.headers["Cache-Control"] = "no-store"
    response.set_cookie(
        key="refresh_token",
        value=tokens["refresh_token"],
        httponly=True,
        secure=COOKIE_SECURE,
        samesite="lax",
        max_age=30 * 24 * 3600,
        path="/console/api/auth/refresh",
        domain=COOKIE_DOMAIN,
    )
    if browser_nonce_hash:
        response.delete_cookie(_EXCHANGE_NONCE_COOKIE, path=_LOGIN_NONCE_PATH, domain=COOKIE_DOMAIN)
    return response


@router.get("/token-exchange")
async def token_exchange(
    request: Request,
    code: str = Query(..., description="One-time exchange code from OAuth callback"),
    code_verifier: str | None = Query(None, description="PKCE verifier, when /login was given a code_challenge"),
):
    """
    Exchange a one-time OAuth code for access and refresh tokens.

    SECURITY: Codes are single-use and expire in 60 seconds.
    The refresh token is returned as an HttpOnly cookie (matching the regular login
    endpoint) so JS cannot read or exfiltrate it.  The access token is returned in
    the response body only. Prefer the POST form, which keeps the code out of URLs.
    """
    return await _exchange_code_for_tokens(code, code_verifier, request)


@router.post("/token-exchange")
async def token_exchange_post(request: Request, data: TokenExchangeRequest = Body(...)):
    """Same as GET /token-exchange, with the code (and PKCE ``code_verifier``) in the request body."""
    return await _exchange_code_for_tokens(data.code, data.code_verifier, request)


# Google OAuth Endpoints


async def _get_provider_config(db: AsyncSession, provider_name: str):
    """
    Get provider configuration from database.

    For social login (unauthenticated), we use the platform tenant's configuration.
    Platform tenant (tenant_type == "PLATFORM") is used for global/platform-wide configs.
    """
    try:
        # Get the platform tenant (used for global configs)
        stmt = select(Tenant).where(Tenant.tenant_type == TenantType.PLATFORM).limit(1)
        result = await db.execute(stmt)
        platform_tenant = result.scalar_one_or_none()

        if not platform_tenant:
            raise HTTPException(
                status_code=500, detail="Platform tenant not found. Please configure your system first."
            )

        # Get provider configuration for the platform tenant
        stmt = select(SocialAuthProviderModel).where(
            SocialAuthProviderModel.tenant_id == platform_tenant.id,
            SocialAuthProviderModel.provider_name == provider_name.lower(),
        )
        result = await db.execute(stmt)
        provider_config = result.scalar_one_or_none()

        if not provider_config:
            raise HTTPException(
                status_code=404,
                detail=f"{provider_name.title()} social login is not configured. Please configure it in the admin panel.",
            )

        # Check if provider is enabled (handle both boolean and string types)
        is_enabled = False
        if isinstance(provider_config.enabled, bool):
            is_enabled = provider_config.enabled
        elif isinstance(provider_config.enabled, str):
            is_enabled = provider_config.enabled.lower() == "true"

        if not is_enabled:
            raise HTTPException(
                status_code=403,
                detail=f"{provider_name.title()} social login is currently disabled. Please enable it in Settings > Social Auth Config.",
            )

        # Decrypt client secret
        try:
            client_secret = decrypt_value(provider_config.client_secret)
        except Exception as e:
            logger.error(f"Error decrypting client secret for {provider_name}: {e}")
            raise HTTPException(status_code=500, detail="Error loading provider configuration")

        return {
            "client_id": provider_config.client_id,
            "client_secret": client_secret,
            "redirect_uri": provider_config.redirect_uri,
            "config": provider_config.config or {},
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting provider config for {provider_name}: {e}")
        raise HTTPException(status_code=500, detail=f"Error loading {provider_name} configuration")


@router.get("/google/login")
async def google_login(
    redirect_url: str = Query(None, description="Frontend redirect URL after login"),
    code_challenge: str | None = Query(None, description="PKCE challenge (S256); required for the mobile app"),
    code_challenge_method: str | None = Query(None, description="Must be S256 when code_challenge is given"),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Initiate Google OAuth flow for social login.

    This endpoint redirects the user to Google's authorization page.
    """
    try:
        # Get provider configuration from database
        config = await _get_provider_config(db, "google")

        # Initialize OAuth service with configuration
        oauth = GoogleOAuth(
            client_id=config["client_id"], client_secret=config["client_secret"], redirect_uri=config["redirect_uri"]
        )

        base_url = await get_app_base_url(db)

        # SECURITY: Validate redirect URL to prevent open redirect attacks
        validated_redirect = _validate_redirect_url(redirect_url, f"{base_url}/signin")

        # SECURITY: Store state in Redis, bound to this browser (web) and to the PKCE challenge (if any)
        state, nonce = await _start_social_login(
            "google", validated_redirect, _validated_code_challenge(code_challenge, code_challenge_method)
        )

        # Get authorization URL
        auth_url = oauth.get_authorization_url(state=state)

        logger.info("Initiating Google social login")

        return _authorization_redirect(auth_url, "google", nonce)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Google social login error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/google/callback")
async def google_callback(
    request: Request,
    code: str = Query(..., description="Authorization code from Google"),
    state: str = Query(..., description="State parameter for CSRF protection"),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Handle Google OAuth callback for social login.

    This endpoint receives the authorization code from Google,
    exchanges it for an access token, gets user info, and creates/links account.
    """
    state_data = None
    redirect_url = None
    try:
        # SECURITY: Verify state from Redis
        state_data = await _get_oauth_state(state)
        if not state_data:
            raise HTTPException(status_code=400, detail="Invalid or expired state parameter")

        redirect_url = state_data["redirect_url"]

        binding_error = _browser_binding_error(request, state_data, "google")
        if binding_error is not None:
            return binding_error

        # Get provider configuration from database
        config = await _get_provider_config(db, "google")

        # Initialize OAuth service with configuration
        oauth = GoogleOAuth(
            client_id=config["client_id"], client_secret=config["client_secret"], redirect_uri=config["redirect_uri"]
        )

        # Exchange code for token
        token_data = await oauth.get_access_token(code)

        if not token_data.get("access_token"):
            raise HTTPException(status_code=400, detail="Failed to get access token")

        # Get user info
        user_info = await oauth.get_user_info(token_data["access_token"])

        # Extract user details
        provider_user_id = user_info.get("id")
        provider_email = user_info.get("email")
        provider_name = user_info.get("name")

        if not provider_user_id or not provider_email:
            raise HTTPException(status_code=400, detail="Failed to get user information from Google")

        # Link or create account
        try:
            account, tenant, is_new = await AccountLinkingService.link_or_create_account(
                db=db,
                provider="google",
                provider_user_id=provider_user_id,
                provider_email=provider_email,
                provider_name=provider_name,
                provider_data={
                    "picture": user_info.get("picture"),
                    # Google's userinfo endpoint reports this as `verified_email`
                    "email_verified": (
                        user_info.get("email_verified")
                        if user_info.get("email_verified") is not None
                        else user_info.get("verified_email")
                    ),
                    "locale": user_info.get("locale"),
                },
            )
        except ValueError as e:
            return _linking_refused(redirect_url, e)

        logger.info(f"Google social login successful for user {provider_email} (new_account={is_new})")

        return await _complete_social_login(db, request, account, tenant, state_data, "google")

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Google OAuth callback error: {e}", exc_info=True)
        # Redirect to frontend with error - use state_data if available
        # SECURITY: the message is URL-encoded by _with_query
        error_redirect = state_data.get("redirect_url") if state_data else redirect_url
        return RedirectResponse(
            url=_with_query(error_redirect, login="error", message="Sign-in failed. Please try again.")
        )


# Microsoft OAuth Endpoints


@router.get("/microsoft/login")
async def microsoft_login(
    redirect_url: str = Query(None, description="Frontend redirect URL after login"),
    code_challenge: str | None = Query(None, description="PKCE challenge (S256); required for the mobile app"),
    code_challenge_method: str | None = Query(None, description="Must be S256 when code_challenge is given"),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Initiate Microsoft OAuth flow for social login.

    This endpoint redirects the user to Microsoft's authorization page.
    """
    try:
        # Get provider configuration from database
        config = await _get_provider_config(db, "microsoft")

        # Initialize OAuth service with configuration
        oauth = MicrosoftOAuth(
            client_id=config["client_id"], client_secret=config["client_secret"], redirect_uri=config["redirect_uri"]
        )

        base_url = await get_app_base_url(db)

        # SECURITY: Validate redirect URL to prevent open redirect attacks
        validated_redirect = _validate_redirect_url(redirect_url, f"{base_url}/signin")

        # SECURITY: Store state in Redis, bound to this browser (web) and to the PKCE challenge (if any)
        state, nonce = await _start_social_login(
            "microsoft", validated_redirect, _validated_code_challenge(code_challenge, code_challenge_method)
        )

        # Get authorization URL
        auth_url = oauth.get_authorization_url(state=state)

        logger.info("Initiating Microsoft social login")

        return _authorization_redirect(auth_url, "microsoft", nonce)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Microsoft social login error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/microsoft/callback")
async def microsoft_callback(
    request: Request,
    code: str = Query(..., description="Authorization code from Microsoft"),
    state: str = Query(..., description="State parameter for CSRF protection"),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Handle Microsoft OAuth callback for social login.

    This endpoint receives the authorization code from Microsoft,
    exchanges it for an access token, gets user info, and creates/links account.
    """
    state_data = None
    redirect_url = None
    try:
        # SECURITY: Verify state from Redis
        state_data = await _get_oauth_state(state)
        if not state_data:
            raise HTTPException(status_code=400, detail="Invalid or expired state parameter")

        redirect_url = state_data["redirect_url"]

        binding_error = _browser_binding_error(request, state_data, "microsoft")
        if binding_error is not None:
            return binding_error

        # Get provider configuration from database
        config = await _get_provider_config(db, "microsoft")

        # Initialize OAuth service with configuration
        oauth = MicrosoftOAuth(
            client_id=config["client_id"], client_secret=config["client_secret"], redirect_uri=config["redirect_uri"]
        )

        # Exchange code for token
        token_data = await oauth.get_access_token(code)

        if not token_data.get("access_token"):
            raise HTTPException(status_code=400, detail="Failed to get access token")

        # Get user info
        user_info = await oauth.get_user_info(token_data["access_token"])

        # Extract user details
        provider_user_id = user_info.get("id")
        # MicrosoftOAuth.get_user_info returns normalized keys (id / email / name), not Graph's
        provider_email = user_info.get("email") or user_info.get("mail") or user_info.get("userPrincipalName")
        provider_name = user_info.get("name") or user_info.get("displayName")

        if not provider_user_id or not provider_email:
            raise HTTPException(status_code=400, detail="Failed to get user information from Microsoft")

        # Link or create account
        try:
            account, tenant, is_new = await AccountLinkingService.link_or_create_account(
                db=db,
                provider="microsoft",
                provider_user_id=provider_user_id,
                provider_email=provider_email,
                provider_name=provider_name,
                provider_data={
                    "job_title": user_info.get("jobTitle"),
                    "office_location": user_info.get("officeLocation"),
                    # SECURITY: Graph `mail`/`userPrincipalName` are tenant-admin controlled and
                    # not proven to belong to the user (multi-tenant /common endpoint), so the
                    # address is treated as unverified: no new account under it, no auto-linking
                    # to an existing account and no domain-based workspace auto-join. Returning
                    # users sign in via their stored Microsoft object id (provider_user_id).
                    "email_verified": False,
                },
            )
        except ValueError as e:
            return _linking_refused(redirect_url, e)

        logger.info(f"Microsoft social login successful for user {provider_email} (new_account={is_new})")

        return await _complete_social_login(db, request, account, tenant, state_data, "microsoft")

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Microsoft OAuth callback error: {e}", exc_info=True)
        # Redirect to frontend with error - use state_data if available
        # SECURITY: the message is URL-encoded by _with_query
        error_redirect = state_data.get("redirect_url") if state_data else redirect_url
        return RedirectResponse(
            url=_with_query(error_redirect, login="error", message="Sign-in failed. Please try again.")
        )


# Apple OAuth Endpoints


@router.get("/apple/login")
async def apple_login(
    redirect_url: str = Query(None, description="Frontend redirect URL after login"),
    code_challenge: str | None = Query(None, description="PKCE challenge (S256); required for the mobile app"),
    code_challenge_method: str | None = Query(None, description="Must be S256 when code_challenge is given"),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Initiate Apple OAuth flow for social login.

    This endpoint redirects the user to Apple's authorization page.
    """
    try:
        # Get provider configuration from database
        config = await _get_provider_config(db, "apple")

        # Initialize OAuth service with configuration
        oauth = AppleOAuth(
            client_id=config["client_id"], client_secret=config["client_secret"], redirect_uri=config["redirect_uri"]
        )
        base_url = await get_app_base_url(db)

        # SECURITY: Validate redirect URL to prevent open redirect attacks
        validated_redirect = _validate_redirect_url(redirect_url, f"{base_url}/signin")

        # SECURITY: Store state in Redis, bound to this browser (web) and to the PKCE challenge (if any)
        state, nonce = await _start_social_login(
            "apple", validated_redirect, _validated_code_challenge(code_challenge, code_challenge_method)
        )

        # Get authorization URL
        auth_url = oauth.get_authorization_url(state=state)

        logger.info("Initiating Apple social login")

        return _authorization_redirect(auth_url, "apple", nonce)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Apple social login error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


def _apple_display_name(user_field) -> str:
    """Name from Apple's `user` form field: a JSON string, sent only on the first sign-in."""
    if not isinstance(user_field, str) or not user_field:
        return ""
    try:
        name = json.loads(user_field).get("name") or {}
    except (ValueError, AttributeError):
        return ""
    if not isinstance(name, dict):
        return ""
    return " ".join(str(part) for part in (name.get("firstName"), name.get("lastName")) if part)


@router.post("/apple/callback")
async def apple_callback(request: Request, db: AsyncSession = Depends(get_async_db)):
    """
    Handle Apple OAuth callback for social login.

    Apple sends POST request with form data.
    """
    state_data = None
    redirect_url = None
    try:
        # Get form data
        form_data = await request.form()
        code = form_data.get("code")
        state = form_data.get("state")

        if not code or not state:
            raise HTTPException(status_code=400, detail="Missing code or state parameter")

        # SECURITY: Verify state from Redis
        state_data = await _get_oauth_state(state)
        if not state_data:
            raise HTTPException(status_code=400, detail="Invalid or expired state parameter")

        redirect_url = state_data["redirect_url"]

        binding_error = _browser_binding_error(request, state_data, "apple")
        if binding_error is not None:
            return binding_error

        # Get provider configuration from database
        config = await _get_provider_config(db, "apple")

        # Initialize OAuth service with configuration
        oauth = AppleOAuth(
            client_id=config["client_id"], client_secret=config["client_secret"], redirect_uri=config["redirect_uri"]
        )

        # Exchange code for token
        token_data = await oauth.get_access_token(code)

        if not token_data.get("access_token"):
            raise HTTPException(status_code=400, detail="Failed to get access token")

        # Get user info (Apple provides limited info)
        user_info = await oauth.get_user_info(token_data["access_token"])

        # Extract user details
        provider_user_id = user_info.get("sub")
        provider_email = user_info.get("email")
        provider_name = _apple_display_name(form_data.get("user"))

        if not provider_user_id or not provider_email:
            raise HTTPException(status_code=400, detail="Failed to get user information from Apple")

        # Link or create account
        try:
            account, tenant, is_new = await AccountLinkingService.link_or_create_account(
                db=db,
                provider="apple",
                provider_user_id=provider_user_id,
                provider_email=provider_email,
                provider_name=provider_name.strip() or None,
                provider_data={"email_verified": user_info.get("email_verified", "true")},
            )
        except ValueError as e:
            return _linking_refused(redirect_url, e)

        logger.info(f"Apple social login successful for user {provider_email} (new_account={is_new})")

        return await _complete_social_login(db, request, account, tenant, state_data, "apple")

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Apple OAuth callback error: {e}", exc_info=True)
        # Redirect to frontend with error - use state_data if available
        # SECURITY: the message is URL-encoded by _with_query
        error_redirect = state_data.get("redirect_url") if state_data else (redirect_url or "/signin")
        return RedirectResponse(
            url=_with_query(error_redirect, login="error", message="Sign-in failed. Please try again.")
        )


# Account Management Endpoints


@router.get("/linked-providers")
async def get_linked_providers(
    current_account: Account = Depends(get_current_account), db: AsyncSession = Depends(get_async_db)
):
    """
    Get all social auth providers linked to the current account.
    """
    try:
        providers = await AccountLinkingService.get_linked_providers(db, current_account.id)

        return {
            "providers": [
                {
                    "provider": p.provider,
                    "provider_email": p.provider_email,
                    "linked_at": p.created_at.isoformat(),
                    "last_login": p.last_login_at.isoformat() if p.last_login_at else None,
                }
                for p in providers
            ]
        }

    except Exception as e:
        logger.error(f"Get linked providers error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/link-provider", dependencies=[Depends(require_unpinned_session)])
async def link_provider(
    data: LinkProviderRequest,
    current_account: Account = Depends(get_current_account),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Link a social auth provider to the current account.

    This is used when a user wants to add another login method to their existing account.
    """
    raise HTTPException(
        status_code=410,
        detail="Direct identity linking is disabled. Provider ownership must be verified through OAuth.",
    )


@router.delete("/unlink-provider/{provider}", dependencies=[Depends(require_unpinned_session)])
async def unlink_provider(
    provider: str,
    current_account: Account = Depends(get_current_account),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Unlink a social auth provider from the current account.

    This removes the ability to login with this provider.
    """
    try:
        await AccountLinkingService.unlink_provider(db, current_account.id, provider)

        logger.info(f"Unlinked {provider} provider from account {current_account.id}")

        return {"success": True, "message": f"{provider.title()} account unlinked successfully"}

    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Unlink provider error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/provider-status/{provider}")
async def get_provider_status(
    provider: str,
    current_account: Account = Depends(get_current_account),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Check if a specific provider is linked to the current account.
    """
    try:
        result = await db.execute(
            select(SocialAuthProviderModel).filter(
                SocialAuthProviderModel.account_id == current_account.id,
                SocialAuthProviderModel.provider == provider,
            )
        )
        social_auth = result.scalar_one_or_none()

        if social_auth:
            return {
                "linked": True,
                "provider_email": social_auth.provider_email,
                "linked_at": social_auth.created_at.isoformat(),
                "last_login": social_auth.last_login_at.isoformat() if social_auth.last_login_at else None,
            }
        else:
            return {"linked": False}

    except Exception as e:
        logger.error(f"Get provider status error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")
