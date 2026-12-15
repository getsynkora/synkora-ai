"""
OAuth Base Module.

Contains shared helpers, models, and the generic OAuth initiation endpoint.

SECURITY: Uses Redis-backed state storage for CSRF protection.
SECURITY: Validates redirect URLs and URL-encodes error messages.
"""

import hashlib
import hmac
import logging
import secrets
import uuid
from typing import cast

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.utils.config_helper import get_app_base_url

from ...core.database import get_async_db
from ...middleware.auth_middleware import (
    get_current_account,
    get_current_tenant_id,
)
from ...models.oauth_app import OAuthApp
from ...models.tenant import Account
from ...services.agents.security import decrypt_value
from ...services.oauth import GitHubOAuth
from ...services.oauth.clickup_oauth import ClickUpOAuth
from ...services.oauth.endpoint_guard import provider_config
from ...services.oauth.gmail_oauth import GmailOAuth
from ...services.oauth.jira_oauth import JiraOAuth
from ...services.oauth.slack_oauth import SlackOAuth
from ...services.security.oauth_security import (
    build_oauth_redirect_url,
    sanitize_redirect_url,
)
from ...services.security.oauth_state_service import create_oauth_state, get_oauth_state

logger = logging.getLogger(__name__)

router = APIRouter()


# =============================================================================
# Shared Helper Functions
# =============================================================================


async def _get_oauth_app_secure(
    db: AsyncSession,
    oauth_app_id: int,
    tenant_id: uuid.UUID | None = None,
    require_tenant: bool = False,
    allow_platform_apps: bool = True,
) -> OAuthApp | None:
    """
    Securely retrieve an OAuthApp with tenant verification.

    SECURITY: Prevents IDOR attacks by verifying tenant ownership when tenant_id is provided.
    Platform apps (is_platform_app=True) are accessible to all tenants.

    Args:
        db: Async database session
        oauth_app_id: OAuth app ID to retrieve
        tenant_id: Optional tenant ID for authorization check
        require_tenant: If True, raises error when tenant_id is not provided
        allow_platform_apps: If True, allows access to platform apps (default True)

    Returns:
        OAuthApp if found and authorized, None otherwise

    Raises:
        HTTPException: If require_tenant=True and tenant_id is not provided,
                      or if app exists but belongs to different tenant
    """
    if require_tenant and not tenant_id:
        raise HTTPException(
            status_code=401,
            detail="Authentication required to access OAuth apps",
        )

    # Get the app first
    result = await db.execute(select(OAuthApp).filter(OAuthApp.id == oauth_app_id))
    oauth_app = result.scalar_one_or_none()

    if not oauth_app:
        return None

    # Platform apps are accessible to all tenants (if allowed)
    if oauth_app.is_platform_app:
        if allow_platform_apps:
            # Check if platform app is enabled for this tenant
            if tenant_id:
                from ...models.tenant import Tenant

                result = await db.execute(select(Tenant).filter(Tenant.id == tenant_id))
                tenant = result.scalar_one_or_none()
                if tenant:
                    disabled = tenant.disabled_platform_oauth_providers or []
                    if oauth_app.provider.lower() in [p.lower() for p in disabled]:
                        return None
            return oauth_app
        return None

    # For tenant-owned apps, verify tenant ownership
    if tenant_id:
        if oauth_app.tenant_id != tenant_id:
            logger.warning(
                f"IDOR attempt: OAuth app {oauth_app_id} accessed by tenant {tenant_id}, "
                f"but belongs to tenant {oauth_app.tenant_id}"
            )
            return None

    return oauth_app


async def _authorize_oauth_connection(
    db: AsyncSession, account: Account, tenant_id: uuid.UUID, user_level: bool
) -> None:
    """Personal connections require membership; shared credentials require update permission."""
    from src.models import AccountStatus, TenantAccountJoin
    from src.services.permissions.permission_service import PermissionService

    if account is None or tenant_id is None or account.status != AccountStatus.ACTIVE:
        raise HTTPException(401, "Authentication required")
    result = await db.execute(
        select(TenantAccountJoin).where(
            TenantAccountJoin.account_id == account.id,
            TenantAccountJoin.tenant_id == tenant_id,
        )
    )
    if result.scalar_one_or_none() is None:
        raise HTTPException(403, "Tenant access is no longer available")
    if not user_level and not await PermissionService(db).check_permission(
        account.id, tenant_id, "oauth_apps", "update"
    ):
        raise HTTPException(403, "Permission required to manage shared OAuth connections")


# SECURITY: OAuth state is bound to the browser that started the flow. A nonce lives in an
# HttpOnly cookie and only its hash is stored in the (server-side) state, so a victim who
# opens an attacker's authorization link cannot complete it in the attacker's context.
OAUTH_BINDING_COOKIE = "oauth_binding"
OAUTH_BINDING_COOKIE_PATH = "/api/v1/oauth"
_OAUTH_BINDING_MAX_AGE = 3600


def _binding_hash(nonce: str) -> str:
    return hashlib.sha256(nonce.encode()).hexdigest()


def oauth_browser_binding(request: Request | None) -> tuple[str, str]:
    """Return (cookie nonce, hash for the OAuth state). Reuses the browser's nonce so parallel flows work."""
    nonce = (request.cookies.get(OAUTH_BINDING_COOKIE) if request is not None else None) or ""
    if not (32 <= len(nonce) <= 128):
        nonce = secrets.token_urlsafe(32)
    return nonce, _binding_hash(nonce)


def set_oauth_binding_cookie(response: Response, nonce: str) -> None:
    """Set the HttpOnly, SameSite=Lax nonce cookie sent back on the provider's top-level redirect."""
    response.set_cookie(
        key=OAUTH_BINDING_COOKIE,
        value=nonce,
        httponly=True,
        secure=settings.is_production,
        samesite="lax",
        max_age=_OAUTH_BINDING_MAX_AGE,
        path=OAUTH_BINDING_COOKIE_PATH,
        domain=getattr(settings, "cookie_domain", None),
    )


def bound_redirect(url: str, nonce: str) -> RedirectResponse:
    """RedirectResponse to the provider that also sets the browser-binding cookie."""
    response = RedirectResponse(url=url)
    set_oauth_binding_cookie(response, nonce)
    return response


def _verify_oauth_browser_binding(request: Request, state_data: dict) -> None:
    expected = state_data.get("browser_binding")
    nonce = request.cookies.get(OAUTH_BINDING_COOKIE)
    if not isinstance(expected, str) or not nonce or not hmac.compare_digest(expected, _binding_hash(nonce)):
        logger.warning("OAuth callback rejected: state not bound to this browser")
        raise HTTPException(400, "OAuth authorization was started in a different browser; please try again")


async def require_oauth_browser_binding(request: Request, state: str | None = None) -> None:
    """Callback route dependency: the state must have been issued to this browser.

    Unknown/expired state is left to the endpoint, which rejects it itself.
    """
    if not state:
        return
    state_data = get_oauth_state(state, delete=False)
    if state_data is None:
        return
    _verify_oauth_browser_binding(request, state_data)


async def _get_callback_oauth_app(db: AsyncSession, state_data: dict) -> OAuthApp:
    """Revalidate the initiating account before exchanging or storing provider credentials."""
    from src.services.auth_service import AuthService

    try:
        account_id = uuid.UUID(state_data["account_id"])
        tenant_id = uuid.UUID(state_data["tenant_id"])
        auth_version = state_data["auth_version"]
        user_level = state_data["user_level"]
        if type(auth_version) is not int or type(user_level) is not bool:
            raise ValueError("Invalid OAuth state")
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise HTTPException(401, "Restart OAuth authorization while signed in") from exc
    result = await db.execute(select(Account).where(Account.id == account_id))
    account = result.scalar_one_or_none()
    await _authorize_oauth_connection(db, account, tenant_id, user_level)
    try:
        AuthService.validate_account_auth_version({"av": auth_version}, account)
    except ValueError as exc:
        raise HTTPException(401, "Restart OAuth authorization while signed in") from exc
    app = await _get_oauth_app_secure(db, state_data["oauth_app_id"], tenant_id=tenant_id, require_tenant=True)
    if app is None:
        raise HTTPException(404, "OAuth app not found")
    return app


def _safe_error_redirect(
    redirect_url: str | None,
    default_path: str,
    base_url: str,
    provider: str,
    error: Exception | str,
) -> RedirectResponse:
    """
    Create a safe error redirect response.

    SECURITY: Validates redirect URL and URL-encodes error message.

    Args:
        redirect_url: The redirect URL from state (may be untrusted)
        default_path: Default path if redirect is invalid
        base_url: Base URL for validation
        provider: OAuth provider name
        error: Error exception or message

    Returns:
        Safe RedirectResponse
    """
    # Sanitize redirect URL
    safe_redirect = sanitize_redirect_url(redirect_url, f"{base_url}{default_path}", base_url)

    # Build safe redirect URL with encoded error
    error_msg = str(error) if error else "Unknown error"
    final_url = build_oauth_redirect_url(
        safe_redirect,
        success=False,
        provider=provider,
        error_message=error_msg,
    )
    return RedirectResponse(url=final_url)


def _safe_success_redirect(
    redirect_url: str | None,
    default_path: str,
    base_url: str,
    provider: str,
    **kwargs,
) -> RedirectResponse:
    """
    Create a safe success redirect response.

    SECURITY: Validates redirect URL and URL-encodes all parameters.

    Args:
        redirect_url: The redirect URL from state (may be untrusted)
        default_path: Default path if redirect is invalid
        base_url: Base URL for validation
        provider: OAuth provider name
        **kwargs: Additional parameters to include (will be URL-encoded)

    Returns:
        Safe RedirectResponse
    """
    # Sanitize redirect URL
    safe_redirect = sanitize_redirect_url(redirect_url, f"{base_url}{default_path}", base_url)

    # Build safe redirect URL with encoded parameters
    final_url = build_oauth_redirect_url(
        safe_redirect,
        success=True,
        provider=provider,
        **kwargs,
    )
    return RedirectResponse(url=final_url)


async def _get_or_create_tenant_clone(
    db: AsyncSession,
    platform_app: OAuthApp,
    tenant_id: uuid.UUID,
) -> OAuthApp:
    """
    Get or create a tenant-owned clone of a platform OAuth app.

    When an admin connects a platform app company-wide (user_level=False), we create a
    tenant-specific OAuthApp row instead of writing to the shared platform app row.
    This prevents cross-tenant token leakage.

    The clone is identified by config->platform_app_id pointing back to the source.
    Credentials (client_id, client_secret, redirect_uri, scopes) are copied so the
    OAuth flow works identically. The resulting access_token is stored on the clone.
    """
    result = await db.execute(
        select(OAuthApp).filter(
            OAuthApp.tenant_id == tenant_id,
            OAuthApp.provider == platform_app.provider,
            OAuthApp.is_platform_app.is_(False),
            OAuthApp.config["platform_app_id"].as_string() == str(platform_app.id),
        )
    )
    clone = result.scalar_one_or_none()

    if not clone:
        clone = OAuthApp(
            tenant_id=tenant_id,
            provider=platform_app.provider,
            app_name=platform_app.app_name,
            auth_method=platform_app.auth_method,
            client_id=platform_app.client_id,
            client_secret=platform_app.client_secret,  # already encrypted
            redirect_uri=platform_app.redirect_uri,
            scopes=platform_app.scopes,
            config={**(platform_app.config or {}), "platform_app_id": str(platform_app.id)},
            is_active=True,
            is_default=True,
            description=platform_app.description,
        )
        db.add(clone)
        await db.flush()

        # Remap any AgentTool rows in this tenant that were assigned the platform app id
        # (happens when PE assigns tools before admin connects the integration).
        from sqlalchemy import update as sa_update

        from ...models.agent import Agent
        from ...models.agent_tool import AgentTool

        await db.execute(
            sa_update(AgentTool)
            .where(
                AgentTool.oauth_app_id == platform_app.id,
                AgentTool.agent_id.in_(select(Agent.id).where(Agent.tenant_id == tenant_id)),
            )
            .values(oauth_app_id=clone.id)
        )
        logger.info(
            "Remapped AgentTool rows from platform app %s → clone %s (provider=%s, tenant=%s)",
            platform_app.id,
            clone.id,
            platform_app.provider,
            tenant_id,
        )

    return clone


async def get_oauth_app_from_db(
    db: AsyncSession,
    provider: str,
    tenant_id: uuid.UUID = None,
    app_id: int = None,
    auth_method: str = None,
    include_platform_apps: bool = True,
) -> OAuthApp:
    """
    Get OAuth app credentials from database with platform app fallback.

    Args:
        db: Async database session
        provider: OAuth provider name (e.g., 'github')
        tenant_id: Tenant ID for security filtering (REQUIRED for authenticated requests)
        app_id: Specific app ID (optional, will use default if not provided)
        auth_method: Filter by auth method ('oauth' or 'api_token'). If None, returns any.
        include_platform_apps: If True, fallback to platform apps when no tenant app found

    Returns:
        OAuthApp instance

    Raises:
        HTTPException: If no OAuth app is configured
    """
    provider = provider.lower()
    oauth_app = None

    # If specific app_id provided, get that app
    if app_id:
        oauth_app = await _get_oauth_app_secure(
            db, app_id, tenant_id=tenant_id, allow_platform_apps=include_platform_apps
        )
        if oauth_app:
            return oauth_app
        raise HTTPException(
            status_code=404,
            detail=f"{provider.title()} OAuth app not found.",
        )

    # Try tenant's own apps first
    if tenant_id:
        base_query = select(OAuthApp).filter(
            OAuthApp.provider == provider,
            OAuthApp.is_active.is_(True),
            OAuthApp.tenant_id == tenant_id,
        )

        # Get default app for this provider (prefer OAuth method if not specified)
        if not auth_method:
            # First try to get default OAuth app
            result = await db.execute(base_query.filter(OAuthApp.is_default.is_(True), OAuthApp.auth_method == "oauth"))
            oauth_app = result.scalar_one_or_none()

            # If no OAuth default, try API token default
            if not oauth_app:
                result = await db.execute(base_query.filter(OAuthApp.is_default.is_(True)))
                oauth_app = result.scalar_one_or_none()
        else:
            result = await db.execute(
                base_query.filter(OAuthApp.auth_method == auth_method, OAuthApp.is_default.is_(True))
            )
            oauth_app = result.scalar_one_or_none()

        # If no default, get any active app (prefer OAuth if not specified)
        if not oauth_app:
            if not auth_method:
                result = await db.execute(base_query.filter(OAuthApp.auth_method == "oauth"))
                oauth_app = result.scalar_one_or_none()
            if not oauth_app:
                if auth_method:
                    result = await db.execute(base_query.filter(OAuthApp.auth_method == auth_method))
                else:
                    result = await db.execute(base_query)
                oauth_app = result.scalar_one_or_none()

    # Fallback to platform app if no tenant app found and platform apps are enabled
    if not oauth_app and include_platform_apps:
        # Check if platform app is enabled for this tenant
        platform_enabled = True
        if tenant_id:
            from ...models.tenant import Tenant

            result = await db.execute(select(Tenant).filter(Tenant.id == tenant_id))
            tenant = result.scalar_one_or_none()
            if tenant:
                disabled = tenant.disabled_platform_oauth_providers or []
                platform_enabled = provider not in [p.lower() for p in disabled]

        if platform_enabled:
            platform_query = select(OAuthApp).filter(
                OAuthApp.provider == provider,
                OAuthApp.is_active.is_(True),
                OAuthApp.is_platform_app.is_(True),
                OAuthApp.tenant_id.is_(None),
            )
            if auth_method:
                platform_query = platform_query.filter(OAuthApp.auth_method == auth_method)
            result = await db.execute(platform_query)
            oauth_app = result.scalar_one_or_none()

    if not oauth_app:
        raise HTTPException(
            status_code=404,
            detail=f"{provider.title()} OAuth not configured. Please create an OAuth app for {provider.title()} in the OAuth Apps settings page first.",
        )

    return oauth_app


# =============================================================================
# Pydantic Models
# =============================================================================


class InitiateOAuthRequest(BaseModel):
    """Request model for initiating OAuth via AJAX."""

    oauth_app_id: int
    redirect_url: str | None = None
    user_level: bool = False


class OAuthAppCreate(BaseModel):
    provider: str
    app_name: str
    auth_method: str = "oauth"  # 'oauth' or 'api_token'

    # OAuth fields (required when auth_method = 'oauth')
    client_id: str | None = None
    client_secret: str | None = None
    redirect_uri: str | None = None
    scopes: list[str] | None = None

    # API Token fields (required when auth_method = 'api_token')
    api_token: str | None = None

    # Provider-specific config (e.g., region for Recall.ai, base_url for GitLab)
    config: dict | None = None

    # Common fields
    is_default: bool = False
    description: str | None = None
    tags: list[str] | None = None
    is_internal_tool: bool = False


class OAuthAppUpdate(BaseModel):
    app_name: str | None = None
    auth_method: str | None = None

    # OAuth fields
    client_id: str | None = None
    client_secret: str | None = None
    redirect_uri: str | None = None
    scopes: list[str] | None = None

    # API Token fields
    api_token: str | None = None

    # Provider-specific config
    config: dict | None = None

    # Common fields
    is_active: bool | None = None
    is_default: bool | None = None
    description: str | None = None
    tags: list[str] | None = None
    is_internal_tool: bool | None = None


class GitHubDisconnectRequest(BaseModel):
    agent_id: str  # UUID as string
    tool_name: str


class SaveUserApiTokenRequest(BaseModel):
    """Request model for saving user's personal API token."""

    oauth_app_id: int
    api_token: str


# =============================================================================
# Generic OAuth Initiation Endpoint
# =============================================================================


@router.post("/initiate")
async def initiate_oauth(
    data: InitiateOAuthRequest,
    current_account: Account = Depends(get_current_account),
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    db: AsyncSession = Depends(get_async_db),
    request: Request = None,
    response: Response = None,
):
    """
    Securely initiate OAuth flow for user-level token storage.

    This is the industry-standard approach for cross-origin OAuth:
    1. Frontend calls this endpoint via AJAX with Authorization header
    2. Backend creates OAuth state with user context
    3. Returns the auth_url for frontend to redirect to
    4. Callback uses state to look up user context (no token in URL)

    Args:
        data: OAuth initiation request
        current_account: Authenticated user (from Authorization header)
        db: Database session

    Returns:
        auth_url: The OAuth provider's authorization URL to redirect to
    """
    try:
        await _authorize_oauth_connection(db, current_account, tenant_id, data.user_level)
        oauth_app = await _get_oauth_app_secure(db, data.oauth_app_id, tenant_id=tenant_id, require_tenant=True)
        if not oauth_app:
            raise HTTPException(status_code=404, detail="OAuth app not found")

        provider = oauth_app.provider.lower()
        # Keep provider-specific configuration and PKCE behavior in their handlers.
        if provider in {"hubspot", "salesforce", "intercom"} and oauth_app.auth_method == "oauth":
            from importlib import import_module

            handler = getattr(import_module(f"src.controllers.oauth.{provider}"), f"{provider}_authorize")
            handler_response = await handler(
                request=request,
                oauth_app_id=data.oauth_app_id,
                redirect_url=data.redirect_url,
                user_level=data.user_level,
                current_account=current_account,
                tenant_id=tenant_id,
                db=db,
            )
            # Carry the browser-binding cookie set by the handler onto this JSON response
            if response is not None:
                for cookie in handler_response.headers.getlist("set-cookie"):
                    response.headers.append("set-cookie", cookie)
            return {"auth_url": handler_response.headers["location"], "provider": provider}
        base_url = await get_app_base_url(db, oauth_app.tenant_id or tenant_id)
        redirect_url = data.redirect_url or f"{base_url}/oauth-apps"

        # API token / basic_auth / github_app don't need an OAuth browser flow
        if oauth_app.auth_method in ("api_token", "basic_auth", "github_app"):
            # For platform GitHub App, create the tenant clone immediately — no callback will do it
            if oauth_app.is_platform_app and oauth_app.auth_method == "github_app":
                # The clone is a shared, tenant-wide connection (it becomes the default app and agent
                # tools are remapped to it), so a personal-connection request is not enough to create it.
                await _authorize_oauth_connection(db, current_account, tenant_id, False)
                await _get_or_create_tenant_clone(db, oauth_app, tenant_id)
                await db.commit()
            return {
                "auth_url": f"{redirect_url}?oauth=success&provider={provider}&method={oauth_app.auth_method}",
                "method": oauth_app.auth_method,
            }

        # Decrypt credentials
        client_id = oauth_app.client_id
        try:
            client_secret = decrypt_value(oauth_app.client_secret)
        except Exception as e:
            logger.error(f"Failed to decrypt client secret: {e}")
            raise HTTPException(status_code=500, detail="Failed to decrypt OAuth credentials")

        redirect_uri = oauth_app.redirect_uri
        # Host settings of a platform clone come from the platform app, not the tenant's row.
        app_config = await provider_config(db, oauth_app)

        # SECURITY: Generate state for CSRF protection with user context (Redis-backed),
        # bound to this browser via an HttpOnly cookie nonce.
        binding_nonce, binding = oauth_browser_binding(request)
        state = create_oauth_state(
            {
                "oauth_app_id": data.oauth_app_id,
                "redirect_url": redirect_url,
                "user_level": data.user_level,
                "account_id": str(current_account.id),
                "auth_version": current_account.auth_version or 0,
                "tenant_id": str(tenant_id),
                "browser_binding": binding,
            }
        )
        if not state:
            raise HTTPException(status_code=500, detail="Failed to create OAuth state")
        if response is not None:
            set_oauth_binding_cookie(response, binding_nonce)

        # Get authorization URL based on provider
        auth_url = None
        if provider == "github":
            oauth = GitHubOAuth(client_id=client_id, client_secret=client_secret, redirect_uri=redirect_uri)
            scopes = oauth_app.scopes or ["repo", "user", "read:org"]
            auth_url = oauth.get_authorization_url(state=state, scopes=scopes)
        elif provider == "slack":
            oauth = SlackOAuth(client_id=client_id, client_secret=client_secret, redirect_uri=redirect_uri)
            scopes = oauth_app.scopes or ["chat:write", "users:read", "channels:read"]
            auth_url = oauth.get_authorization_url(state=state, scopes=scopes)
        elif provider == "zoom":
            from ...services.oauth.zoom_oauth import ZoomOAuth

            oauth = ZoomOAuth(client_id=client_id, client_secret=client_secret, redirect_uri=redirect_uri)
            auth_url = oauth.get_authorization_url(state=state)
        elif provider == "google_calendar":
            from ...services.oauth.google_calendar_oauth import GoogleCalendarOAuth

            oauth = GoogleCalendarOAuth(client_id=client_id, client_secret=client_secret, redirect_uri=redirect_uri)
            auth_url = oauth.get_authorization_url(state=state)
        elif provider == "google_drive":
            from ...services.oauth.google_drive_oauth import GoogleDriveOAuth

            oauth = GoogleDriveOAuth(client_id=client_id, client_secret=client_secret, redirect_uri=redirect_uri)
            auth_url = oauth.get_authorization_url(state=state)
        elif provider == "gmail":
            oauth = GmailOAuth(client_id=client_id, client_secret=client_secret, redirect_uri=redirect_uri)
            auth_url = oauth.get_authorization_url(state=state)
        elif provider == "gitlab":
            gitlab_base_url = app_config.get("base_url") or "https://gitlab.com"
            from ...services.oauth.gitlab_oauth import GitLabOAuth

            oauth = GitLabOAuth(
                client_id=client_id, client_secret=client_secret, redirect_uri=redirect_uri, base_url=gitlab_base_url
            )
            scopes = oauth_app.scopes or ["api", "read_user", "read_repository", "write_repository"]
            auth_url = oauth.get_authorization_url(state=state, scopes=scopes)
        elif provider == "jira":
            oauth = JiraOAuth(client_id=client_id, client_secret=client_secret, redirect_uri=redirect_uri)
            scopes = oauth_app.scopes or [
                "read:me",
                "read:jira-work",
                "read:jira-user",
                "write:jira-work",
                "read:board-scope:jira-software",
                "read:sprint:jira-software",
                "write:sprint:jira-software",
                "offline_access",
            ]
            auth_url = oauth.get_authorization_url(state=state, scopes=scopes)
        elif provider == "clickup":
            oauth = ClickUpOAuth(client_id=client_id, client_secret=client_secret, redirect_uri=redirect_uri)
            auth_url = oauth.get_authorization_url(state=state)
        elif provider == "twitter":
            from ...services.oauth.twitter_oauth import TwitterOAuth

            oauth = TwitterOAuth(client_id=client_id, client_secret=client_secret, redirect_uri=redirect_uri)
            scopes = oauth_app.scopes or ["tweet.read", "tweet.write", "users.read", "offline.access"]
            code_verifier: str
            auth_url, code_verifier = cast(tuple[str, str], oauth.get_authorization_url(state=state, scopes=scopes))
            # Store code_verifier in state for PKCE verification
            from ...services.security.oauth_state_service import update_oauth_state

            update_oauth_state(state, {"code_verifier": code_verifier})
        elif provider == "linkedin":
            from ...services.oauth.linkedin_oauth import LinkedInOAuth

            oauth = LinkedInOAuth(client_id=client_id, client_secret=client_secret, redirect_uri=redirect_uri)
            scopes = oauth_app.scopes or ["openid", "profile", "email", "w_member_social"]
            auth_url = oauth.get_authorization_url(state=state, scopes=scopes)
        elif provider == "zendesk":
            from ...services.oauth.zendesk_oauth import ZendeskOAuth

            subdomain = str(app_config.get("subdomain") or "").strip()
            if not subdomain:
                raise HTTPException(status_code=400, detail="Zendesk subdomain not configured for this OAuth app")
            oauth = ZendeskOAuth(
                client_id=client_id, client_secret=client_secret, redirect_uri=redirect_uri, subdomain=subdomain
            )
            scopes = oauth_app.scopes or ["read", "write"]
            auth_url = oauth.get_authorization_url(state=state, scopes=scopes)
        elif provider == "zoho_crm":
            from ...services.oauth.zoho_crm_oauth import ZohoCRMOAuth

            dc = app_config.get("data_center", "com")
            oauth = ZohoCRMOAuth(
                client_id=client_id, client_secret=client_secret, redirect_uri=redirect_uri, data_center=dc
            )
            scopes = oauth_app.scopes or [
                "ZohoCRM.modules.ALL",
                "ZohoCRM.settings.ALL",
                "ZohoCRM.users.READ",
                "ZohoCRM.org.READ",
                "offline_access",
            ]
            auth_url = oauth.get_authorization_url(state=state, scopes=scopes)
        else:
            raise HTTPException(status_code=400, detail=f"Unsupported provider: {provider}")

        logger.info(
            f"Initiated OAuth for {provider} app {data.oauth_app_id} (user_level={data.user_level}, account={current_account.id})"
        )

        return {"auth_url": auth_url, "state": state, "provider": provider}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"OAuth initiation error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")
