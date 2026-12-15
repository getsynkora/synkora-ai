"""
Zendesk OAuth Controller.

Handles Zendesk OAuth 2.0 authorization and callback.
Requires 'subdomain' in the OAuthApp.config field.
"""

import logging
import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.utils.config_helper import get_app_base_url

from ...core.database import get_async_db
from ...middleware.auth_middleware import get_current_account, get_current_tenant_id
from ...models.tenant import Account
from ...models.user_oauth_token import UserOAuthToken
from ...services.agents.security import decrypt_value, encrypt_value
from ...services.oauth.endpoint_guard import provider_config
from ...services.oauth.zendesk_oauth import ZendeskOAuth
from ...services.security.oauth_state_service import create_oauth_state, get_oauth_state
from .base import (
    _authorize_oauth_connection,
    _get_callback_oauth_app,
    _get_oauth_app_secure,
    _get_or_create_tenant_clone,
    _safe_error_redirect,
    _safe_success_redirect,
    bound_redirect,
    oauth_browser_binding,
    require_oauth_browser_binding,
)

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/zendesk/authorize")
async def zendesk_authorize(
    request: Request,
    oauth_app_id: int = Query(...),
    redirect_url: str = Query(None),
    user_level: bool = Query(False),
    current_account: Account = Depends(get_current_account),
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    db: AsyncSession = Depends(get_async_db),
):
    """Initiate Zendesk OAuth authorization."""
    try:
        if user_level and not current_account:
            raise HTTPException(status_code=401, detail="Authentication required for user-level OAuth")

        await _authorize_oauth_connection(db, current_account, tenant_id, user_level)
        oauth_app = await _get_oauth_app_secure(db, oauth_app_id, tenant_id=tenant_id, require_tenant=True)
        if not oauth_app:
            raise HTTPException(status_code=404, detail="OAuth app not found")

        base_url = await get_app_base_url(db, oauth_app.tenant_id)
        redirect_url = redirect_url or f"{base_url}/oauth-apps"

        if oauth_app.auth_method == "api_token":
            return _safe_success_redirect(redirect_url, "/oauth-apps", base_url, "zendesk", method="api_token")

        subdomain = str((await provider_config(db, oauth_app)).get("subdomain") or "").strip()
        if not subdomain:
            raise HTTPException(status_code=400, detail="Zendesk subdomain not configured for this OAuth app")

        client_id = oauth_app.client_id
        try:
            client_secret = decrypt_value(oauth_app.client_secret)
        except Exception as e:
            logger.error("Failed to decrypt Zendesk client secret: %s", e)
            raise HTTPException(status_code=500, detail="Failed to decrypt OAuth credentials")

        binding_nonce, binding = oauth_browser_binding(request)
        state = create_oauth_state(
            {
                "oauth_app_id": oauth_app_id,
                "redirect_url": redirect_url,
                "user_level": user_level,
                "account_id": str(current_account.id),
                "auth_version": current_account.auth_version or 0,
                "tenant_id": str(tenant_id) if tenant_id else None,
                "browser_binding": binding,
            }
        )
        if not state:
            raise HTTPException(status_code=500, detail="Failed to create OAuth state")

        oauth = ZendeskOAuth(
            client_id=client_id,
            client_secret=client_secret,
            redirect_uri=oauth_app.redirect_uri,
            subdomain=subdomain,
        )
        scopes = oauth_app.scopes or ["read", "write"]
        auth_url = oauth.get_authorization_url(state=state, scopes=scopes)

        logger.info("Initiating Zendesk OAuth for app %s (user_level=%s)", oauth_app_id, user_level)
        return bound_redirect(auth_url, binding_nonce)

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Zendesk OAuth authorization error: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/zendesk/callback", dependencies=[Depends(require_oauth_browser_binding)])
async def zendesk_callback(
    code: str = Query(...),
    state: str = Query(...),
    db: AsyncSession = Depends(get_async_db),
):
    """Handle Zendesk OAuth callback and store token."""
    try:
        state_data = get_oauth_state(state)
        if state_data is None:
            raise HTTPException(status_code=400, detail="Invalid or expired state parameter")

        oauth_app_id = state_data["oauth_app_id"]
        redirect_url = state_data["redirect_url"]
        user_level = state_data.get("user_level", False)
        account_id = state_data.get("account_id")

        oauth_app = await _get_callback_oauth_app(db, state_data)
        if not oauth_app:
            raise HTTPException(status_code=404, detail="OAuth app not found")

        subdomain = str((await provider_config(db, oauth_app)).get("subdomain") or "").strip()
        if not subdomain:
            raise HTTPException(status_code=400, detail="Zendesk subdomain not configured")

        client_id = oauth_app.client_id
        client_secret = decrypt_value(oauth_app.client_secret)

        oauth = ZendeskOAuth(
            client_id=client_id,
            client_secret=client_secret,
            redirect_uri=oauth_app.redirect_uri,
            subdomain=subdomain,
        )

        token_data = await oauth.get_access_token(code)
        if not token_data or not token_data.get("access_token"):
            raise HTTPException(status_code=400, detail="Failed to get access token")

        access_token = token_data["access_token"]
        user_info = await oauth.get_user_info(access_token)
        user_email = user_info.get("email", "")

        # Zendesk tokens don't expire
        if user_level and account_id:
            result = await db.execute(
                select(UserOAuthToken).filter(
                    UserOAuthToken.account_id == uuid.UUID(account_id),
                    UserOAuthToken.oauth_app_id == oauth_app_id,
                )
            )
            existing = result.scalar_one_or_none()
            if existing:
                # UserOAuthToken.access_token is an auto-encrypting property —
                # assigning an already-encrypted value here would double-encrypt
                # it, producing a token that never decrypts back to something
                # usable.
                existing.access_token = access_token
                existing.token_expires_at = None
                existing.provider_user_id = user_info.get("id")
                existing.provider_email = user_email
                existing.provider_display_name = user_info.get("name")
            else:
                db.add(
                    UserOAuthToken(
                        account_id=uuid.UUID(account_id),
                        oauth_app_id=oauth_app_id,
                        # See comment above — this property encrypts on assignment.
                        access_token=access_token,
                        token_expires_at=None,
                        provider_user_id=user_info.get("id"),
                        provider_email=user_email,
                        provider_display_name=user_info.get("name"),
                    )
                )
            logger.info("Zendesk OAuth successful (user-level) for app %s, user %s", oauth_app_id, user_email)
        else:
            # Store on a tenant-owned clone for platform apps to prevent cross-tenant leakage
            if oauth_app.is_platform_app:
                _tenant_id_str = state_data.get("tenant_id")
                if _tenant_id_str:
                    import uuid as _uuid

                    oauth_app = await _get_or_create_tenant_clone(db, oauth_app, _uuid.UUID(_tenant_id_str))
            oauth_app.access_token = encrypt_value(access_token)
            oauth_app.token_expires_at = None
            logger.info("Zendesk OAuth successful (app-level) for app %s, user %s", oauth_app_id, user_email)

        await db.commit()

        base_url = await get_app_base_url(db, oauth_app.tenant_id)
        return _safe_success_redirect(
            redirect_url=redirect_url,
            default_path="/oauth-apps",
            base_url=base_url,
            provider="zendesk",
            email=user_email,
            user_level=str(user_level),
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Zendesk OAuth callback error: %s", e, exc_info=True)
        error_state_data = get_oauth_state(state, delete=False) if state else None
        redirect_url = error_state_data.get("redirect_url") if error_state_data else None
        oauth_app_id = error_state_data.get("oauth_app_id") if error_state_data else None
        base_url = "/"
        if oauth_app_id:
            oauth_app = await _get_oauth_app_secure(db, oauth_app_id)
            if oauth_app:
                base_url = await get_app_base_url(db, oauth_app.tenant_id)
        return _safe_error_redirect(redirect_url, "/oauth-apps", base_url, "zendesk", e)
