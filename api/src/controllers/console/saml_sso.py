"""
SAML 2.0 SSO endpoints.

Public endpoints (no auth required):
  GET  /console/api/auth/saml/{tenant_id}/metadata  — SP metadata XML
  GET  /console/api/auth/saml/{tenant_id}/login     — Initiate SSO redirect to IdP
  POST /console/api/auth/saml/{tenant_id}/acs       — ACS callback (assertion consumer)

Authenticated admin endpoints:
  GET    /api/v1/saml/config                        — Read tenant SAML config
  POST   /api/v1/saml/config                        — Create or update SAML config
  DELETE /api/v1/saml/config                        — Delete SAML config
"""

from __future__ import annotations

import logging
import uuid
from types import SimpleNamespace
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import RedirectResponse, Response
from pydantic import BaseModel as PydanticModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id, require_role
from src.models.tenant import AccountRole
from src.services.saml_service import LOGIN_REQUEST_TTL, SAMLService
from src.services.session_service import SessionService

logger = logging.getLogger(__name__)

saml_router = APIRouter()

# ---------------------------------------------------------------------------
# Cookie / session constants (mirror auth.py)
# ---------------------------------------------------------------------------
try:
    from src.config import settings as _settings

    _COOKIE_SECURE = _settings.is_production
    _COOKIE_DOMAIN = _settings.cookie_domain if hasattr(_settings, "cookie_domain") else None
except Exception:
    _COOKIE_SECURE = False
    _COOKIE_DOMAIN = None


# ---------------------------------------------------------------------------
# Browser binding of a sign-in (login CSRF)
# ---------------------------------------------------------------------------
# SECURITY: the ACS is a public endpoint that opens a session for whoever the posted response
# names. Without tying the response to the browser that asked for it, a member can obtain a
# response for their own account and have a victim's browser submit it, signing the victim in
# to the member's account. The login step therefore sets this cookie, and the ACS only accepts
# the answer to the request that was stored with it.
SAML_LOGIN_COOKIE = "saml_login_nonce"


def _acs_path(tenant_id: uuid.UUID) -> str:
    return f"/console/api/auth/saml/{tenant_id}/acs"


def _login_cookie_settings(tenant_id: uuid.UUID) -> dict:
    return {
        "key": SAML_LOGIN_COOKIE,
        "httponly": True,
        # The IdP returns the user with a cross-site POST, and a Lax or Strict cookie is not
        # sent with one. SameSite=None is only honoured together with Secure. The cookie
        # proves nothing by itself: it selects the one request ID a response must answer.
        "samesite": "none",
        "secure": True,
        # Sent to this tenant's ACS and nowhere else
        "path": _acs_path(tenant_id),
        "domain": _COOKIE_DOMAIN,
    }


# ---------------------------------------------------------------------------
# Pydantic schemas
# ---------------------------------------------------------------------------


class SAMLConfigCreateRequest(PydanticModel):
    """Payload for creating or updating a SAML config."""

    idp_metadata_url: str | None = None
    idp_metadata_xml: str | None = None
    sp_entity_id: str
    acs_url: str
    email_attribute: str = "email"
    name_attribute: str | None = "displayName"
    jit_provisioning: bool = True
    force_saml: bool = False
    is_active: bool = True


class SAMLConfigResponse(PydanticModel):
    """Public representation of a SAML config (no secrets)."""

    id: str
    tenant_id: str
    idp_metadata_url: str | None
    sp_entity_id: str
    acs_url: str
    email_attribute: str
    name_attribute: str | None
    jit_provisioning: bool
    force_saml: bool
    is_active: bool
    created_at: str
    updated_at: str


# ---------------------------------------------------------------------------
# Helper: sanitize RelayState to prevent open-redirect and DoS
# ---------------------------------------------------------------------------

_RELAY_STATE_MAX_LEN = 2048
_RELAY_STATE_DEFAULT = "/dashboard"


def _sanitize_relay_state(value: str | None) -> str:
    if not value:
        return _RELAY_STATE_DEFAULT
    # Cap length to prevent DoS via oversized values
    if len(value) > _RELAY_STATE_MAX_LEN:
        return _RELAY_STATE_DEFAULT
    # Reject protocol-relative URLs (//attacker.com) and absolute URLs (http://)
    if value.startswith("//") or "://" in value:
        return _RELAY_STATE_DEFAULT
    # Must be a relative path starting with /
    if not value.startswith("/"):
        return _RELAY_STATE_DEFAULT
    return value


# ---------------------------------------------------------------------------
# Helper: look up tenant by UUID string in URL path
# ---------------------------------------------------------------------------


async def _resolve_tenant_id(tenant_id: str, db: AsyncSession) -> uuid.UUID:
    """Parse and validate the UUID tenant_id path parameter."""
    try:
        return uuid.UUID(tenant_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid tenant_id: {tenant_id!r}",
        )


# ---------------------------------------------------------------------------
# Public: SP metadata
# ---------------------------------------------------------------------------


@saml_router.get("/console/api/auth/saml/{tenant_id}/metadata")
async def saml_metadata(
    tenant_id: str,
    db: AsyncSession = Depends(get_async_db),
) -> Response:
    """
    Return the SP (Service Provider) metadata XML for the given tenant.

    Identity Providers import this XML to establish trust with this SP.
    Content-Type is always application/xml.
    """
    tid = await _resolve_tenant_id(tenant_id, db)
    metadata_xml = await SAMLService.get_sp_metadata(db, tid)
    return Response(content=metadata_xml, media_type="application/xml")


# ---------------------------------------------------------------------------
# Public: Initiate SSO
# ---------------------------------------------------------------------------


@saml_router.get("/console/api/auth/saml/{tenant_id}/login")
async def saml_login(
    tenant_id: str,
    relay_state: str | None = None,
    db: AsyncSession = Depends(get_async_db),
) -> RedirectResponse:
    """
    Redirect the browser to the IdP SSO endpoint.

    The optional `relay_state` query parameter is passed through the IdP and
    returned in the ACS POST, allowing the frontend to restore navigation state
    after a successful login.
    """
    tid = await _resolve_tenant_id(tenant_id, db)
    safe_relay_state = _sanitize_relay_state(relay_state)
    sso_url, login_nonce = await SAMLService.initiate_sso(db, tid, relay_state=safe_relay_state)
    response = RedirectResponse(url=sso_url, status_code=status.HTTP_302_FOUND)
    response.set_cookie(value=login_nonce, max_age=LOGIN_REQUEST_TTL, **_login_cookie_settings(tid))
    return response


# ---------------------------------------------------------------------------
# Public: ACS callback
# ---------------------------------------------------------------------------


@saml_router.post("/console/api/auth/saml/{tenant_id}/acs")
async def saml_acs(
    request: Request,
    tenant_id: str,
    SAMLResponse: str = Form(...),
    RelayState: str | None = Form(default=None),
    db: AsyncSession = Depends(get_async_db),
) -> Response:
    """
    Assertion Consumer Service endpoint.

    The IdP POSTs the signed SAML assertion here after the user authenticates.
    On success, a session is created (HttpOnly refresh cookie) and the browser is
    redirected to the frontend.

    Only the answer to a sign-in started in this same browser is accepted, so a sign-in
    that starts at the IdP (IdP-initiated) is refused: start from the SP login URL.
    """
    tid = await _resolve_tenant_id(tenant_id, db)

    # 1. Validate the SAML assertion against the request this browser started
    user_info = await SAMLService.process_response(
        db,
        tenant_id=tid,
        saml_response=SAMLResponse,
        relay_state=RelayState,
        login_nonce=request.cookies.get(SAML_LOGIN_COOKIE),
    )

    # 2. Fetch the SAML config to determine JIT behaviour
    saml_config = await SAMLService.get_saml_config(db, tid)
    if not saml_config:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="SAML config not found",
        )

    # 3. JIT provisioning / account lookup
    account = await SAMLService.get_or_create_account(
        db,
        tenant_id=tid,
        email=user_info["email"],
        name=user_info["name"],
        jit=saml_config.jit_provisioning,
    )

    # 4. Commit the JIT changes before creating the session
    await db.commit()

    # SECURITY: apply this tenant's policies (IP allowlist) before issuing a session.
    # force_saml is satisfied by this flow; MFA is the IdP's responsibility for SSO sign-in.
    from src.services.auth_service import enforce_login_policies
    from src.utils.ip_utils import get_client_ip

    client_ip = get_client_ip(
        request.client.host if request.client else "",
        request.headers.get("x-forwarded-for"),
        request.headers.get("x-real-ip"),
    )
    await enforce_login_policies(db, account, client_ip, tenant_id=tid, sso_tenant_id=tid)

    # 5. Create a session PINNED to this tenant: the IdP is controlled by this tenant's admins,
    # so its assertion is no proof of identity for the account's other workspaces.
    session_data = await SessionService.create_session(db, account, tid, sso_tenant_id=tid)
    await db.commit()

    # 6. Determine frontend redirect destination
    try:
        from src.config import settings as app_settings

        frontend_base = app_settings.app_base_url or "http://localhost:3005"
    except Exception:
        frontend_base = "http://localhost:3005"

    # Use RelayState as the post-login redirect path if it is a safe relative URL
    redirect_path = _sanitize_relay_state(RelayState)

    # SECURITY: no token in the URL. The dashboard opens the session from the HttpOnly refresh
    # cookie set below; it does not accept a token from the address bar, because a crafted link
    # could otherwise sign a browser in to someone else's workspace.
    redirect_url = f"{frontend_base.rstrip('/')}{redirect_path}"

    response = RedirectResponse(url=redirect_url, status_code=status.HTTP_302_FOUND)

    # Store refresh token in HttpOnly cookie — same settings as the standard login
    response.set_cookie(
        key="refresh_token",
        value=session_data["refresh_token"],
        httponly=True,
        secure=_COOKIE_SECURE,
        samesite="strict",
        max_age=30 * 24 * 3600,
        path="/console/api/auth/refresh",
        domain=_COOKIE_DOMAIN,
    )
    response.delete_cookie(**_login_cookie_settings(tid))

    return response


# ---------------------------------------------------------------------------
# Public: Single Logout Service (SLO) endpoint
# ---------------------------------------------------------------------------


@saml_router.post("/console/api/auth/saml/{tenant_id}/slo")
async def saml_slo(
    tenant_id: str,
    SAMLResponse: str | None = Form(default=None),
    SAMLRequest: str | None = Form(default=None),
    db: AsyncSession = Depends(get_async_db),
) -> Response:
    """
    Single Logout Service endpoint.

    Handles two cases:
      - IdP-initiated logout response: IdP POSTs a SAMLResponse after completing
        logout on its side.
      - IdP-initiated logout request: IdP POSTs a SAMLRequest asking the SP to
        log out the named user.

    A logout response has no effect here. A logout request ends the named member's
    sessions, and only when it is signed by this tenant's configured IdP.
    """
    tid = await _resolve_tenant_id(tenant_id, db)

    if not SAMLResponse and not SAMLRequest:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="SAMLResponse or SAMLRequest form field is required",
        )

    # SECURITY: this endpoint is unauthenticated. Without a SAML config the tenant has no IdP
    # that could ask for anything, and an unsigned NameID is just a claim: acting on it would
    # let anyone who knows a member's email sign that member out everywhere, over and over.
    if not await SAMLService.get_saml_config(db, tid):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="SAML SSO is not configured for this tenant",
        )

    if SAMLRequest:
        name_id = await SAMLService.verify_logout_request(db, tid, SAMLRequest)

        from sqlalchemy import func as _func
        from sqlalchemy import select as _select

        from src.models.tenant import Account as _Account
        from src.models.tenant import TenantAccountJoin as _TAJ

        result = await db.execute(
            _select(_Account)
            .join(_TAJ, _TAJ.account_id == _Account.id)
            .filter(_func.lower(_Account.email) == name_id.lower(), _TAJ.tenant_id == tid)
            .limit(1)
        )
        account_to_revoke = result.scalar_one_or_none()
        if account_to_revoke is not None:
            try:
                await SessionService.revoke_session(db, account_id=account_to_revoke.id)
                await db.commit()
                logger.info("SAML SLO: revoked sessions for account %s (tenant %s)", account_to_revoke.id, tid)
            except Exception:
                logger.warning(
                    "SAML SLO: failed to revoke sessions for account %s", account_to_revoke.id, exc_info=True
                )
        else:
            logger.info("SAML SLO: signed LogoutRequest for tenant %s names no member; nothing revoked", tid)

    try:
        from src.config import settings as app_settings

        frontend_base = app_settings.app_base_url or "http://localhost:3005"
    except Exception:
        frontend_base = "http://localhost:3005"

    return RedirectResponse(
        url=f"{frontend_base.rstrip('/')}/signin?slo=1",
        status_code=status.HTTP_302_FOUND,
    )


# ---------------------------------------------------------------------------
# Authenticated: read config
# ---------------------------------------------------------------------------


@saml_router.get("/api/v1/saml/config")
async def get_saml_config(
    current_account=Depends(get_current_account),
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    _: None = Depends(require_role(AccountRole.ADMIN)),
    db: AsyncSession = Depends(get_async_db),
) -> dict:
    """
    Return the SAML config for the calling account's tenant.

    Requires ADMIN or OWNER role.
    Returns 404 if no SAML config exists yet.
    """
    saml_config = await SAMLService.get_saml_config(db, tenant_id)
    if not saml_config:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No SAML configuration found for this tenant",
        )
    return _serialize_config(saml_config)


# ---------------------------------------------------------------------------
# Authenticated: create / update config
# ---------------------------------------------------------------------------


@saml_router.post("/api/v1/saml/config", status_code=status.HTTP_200_OK)
async def upsert_saml_config(
    data: SAMLConfigCreateRequest,
    current_account=Depends(get_current_account),
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    # SECURITY: whoever chooses the identity provider can sign in as any member of the
    # workspace, the owner included, so only the owner may set it.
    _: None = Depends(require_role(AccountRole.OWNER)),
    db: AsyncSession = Depends(get_async_db),
) -> dict:
    """
    Create or update the SAML configuration for the calling account's tenant.

    Requires the OWNER role.
    Exactly one of `idp_metadata_url` or `idp_metadata_xml` must be provided.
    """
    from src.models.saml_config import SAMLConfig

    if not data.idp_metadata_url and not data.idp_metadata_xml:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Provide either idp_metadata_url or idp_metadata_xml",
        )

    # The login cookie and the Destination check both assume the IdP posts to this tenant's ACS
    acs = urlparse(data.acs_url)
    if acs.scheme not in ("http", "https") or not acs.netloc or acs.path != _acs_path(tenant_id):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"acs_url must be this workspace's ACS address, ending in {_acs_path(tenant_id)}",
        )

    # Refuse a config that could not sign anyone in (bad metadata, unreachable metadata URL)
    await SAMLService.check_config(
        SimpleNamespace(
            tenant_id=tenant_id,
            idp_metadata_url=data.idp_metadata_url,
            idp_metadata_xml=data.idp_metadata_xml,
            sp_entity_id=data.sp_entity_id,
            acs_url=data.acs_url,
        )
    )

    saml_config = await SAMLService.get_saml_config(db, tenant_id)

    if saml_config is None:
        saml_config = SAMLConfig(tenant_id=tenant_id)
        db.add(saml_config)

    saml_config.idp_metadata_url = data.idp_metadata_url
    saml_config.idp_metadata_xml = data.idp_metadata_xml
    saml_config.sp_entity_id = data.sp_entity_id
    saml_config.acs_url = data.acs_url
    saml_config.email_attribute = data.email_attribute
    saml_config.name_attribute = data.name_attribute
    saml_config.jit_provisioning = data.jit_provisioning
    saml_config.force_saml = data.force_saml
    saml_config.is_active = data.is_active

    await db.commit()
    await db.refresh(saml_config)

    return _serialize_config(saml_config)


# ---------------------------------------------------------------------------
# Authenticated: delete config
# ---------------------------------------------------------------------------


@saml_router.delete("/api/v1/saml/config", status_code=status.HTTP_200_OK)
async def delete_saml_config(
    current_account=Depends(get_current_account),
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    _: None = Depends(require_role(AccountRole.OWNER)),
    db: AsyncSession = Depends(get_async_db),
) -> dict:
    """
    Delete the SAML configuration for the calling account's tenant.

    Requires the OWNER role.
    Returns 404 if no config exists.
    """
    saml_config = await SAMLService.get_saml_config(db, tenant_id)
    if not saml_config:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No SAML configuration found for this tenant",
        )

    await db.delete(saml_config)
    await db.commit()

    return {"success": True, "message": "SAML configuration deleted"}


# ---------------------------------------------------------------------------
# Serializer
# ---------------------------------------------------------------------------


def _serialize_config(saml_config) -> dict:
    """Convert a SAMLConfig model instance to a JSON-safe dict."""
    return {
        "id": str(saml_config.id),
        "tenant_id": str(saml_config.tenant_id),
        "idp_metadata_url": saml_config.idp_metadata_url,
        # Deliberately omit idp_metadata_xml to avoid leaking large blobs;
        # callers that need it can fetch via the admin API directly.
        "has_idp_metadata_xml": bool(saml_config.idp_metadata_xml),
        "sp_entity_id": saml_config.sp_entity_id,
        "acs_url": saml_config.acs_url,
        "email_attribute": saml_config.email_attribute,
        "name_attribute": saml_config.name_attribute,
        "jit_provisioning": saml_config.jit_provisioning,
        "force_saml": saml_config.force_saml,
        "is_active": saml_config.is_active,
        "created_at": saml_config.created_at.isoformat() if saml_config.created_at else None,
        "updated_at": saml_config.updated_at.isoformat() if saml_config.updated_at else None,
    }
