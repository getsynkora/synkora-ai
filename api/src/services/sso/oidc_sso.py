"""Generic OIDC SSO service — supports any OIDC-compliant IdP."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from src.services.security.public_http import request_checked_url

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)


class OIDCSSOService:
    """
    Generic OpenID Connect SSO handler.

    Supports:
    - Auto-discovery via /.well-known/openid-configuration
    - Manual endpoint configuration (fallback when discovery_url is absent)
    - JIT account provisioning
    - State parameter for CSRF protection
    """

    def __init__(self, config) -> None:
        """config: OIDCConfig model instance."""
        self.config = config
        self._discovered: dict | None = None

    # ------------------------------------------------------------------
    # Discovery
    # ------------------------------------------------------------------

    async def _discover(self) -> dict:
        """Fetch OIDC discovery document (cached per instance)."""
        if self._discovered is not None:
            return self._discovered

        if not self.config.discovery_url:
            # Build from manual config fields
            self._discovered = {
                "authorization_endpoint": self.config.authorization_endpoint,
                "token_endpoint": self.config.token_endpoint,
                "userinfo_endpoint": self.config.userinfo_endpoint,
                "jwks_uri": self.config.jwks_uri,
            }
            return self._discovered

        response = await request_checked_url(
            "GET",
            self.config.discovery_url,
            timeout=10.0,
            max_bytes=512 * 1024,
        )
        response.raise_for_status()
        self._discovered = response.json()
        return self._discovered

    # ------------------------------------------------------------------
    # Authorization URL
    # ------------------------------------------------------------------

    async def get_authorization_url(self, redirect_uri: str, state: str) -> str:
        """Build the IdP authorization URL for the browser redirect."""
        from urllib.parse import urlencode

        discovery = await self._discover()
        auth_endpoint = discovery["authorization_endpoint"]
        if not auth_endpoint:
            raise ValueError("No authorization_endpoint configured for this OIDC provider")

        scopes = self.config.scopes or "openid email profile"
        params = {
            "response_type": "code",
            "client_id": self.config.client_id,
            "redirect_uri": redirect_uri,
            "scope": scopes,
            "state": state,
        }
        return f"{auth_endpoint}?{urlencode(params)}"

    # ------------------------------------------------------------------
    # Token exchange
    # ------------------------------------------------------------------

    async def exchange_code(self, code: str, redirect_uri: str) -> dict:
        """Exchange authorization code for tokens."""
        from src.services.agents.security import decrypt_value

        discovery = await self._discover()
        token_endpoint = discovery["token_endpoint"]
        if not token_endpoint:
            raise ValueError("No token_endpoint configured for this OIDC provider")

        client_secret = decrypt_value(self.config.client_secret)
        response = await request_checked_url(
            "POST",
            token_endpoint,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": self.config.client_id,
                "client_secret": client_secret,
            },
            timeout=15.0,
        )
        response.raise_for_status()
        return response.json()

    # ------------------------------------------------------------------
    # UserInfo
    # ------------------------------------------------------------------

    async def get_user_info(self, access_token: str) -> dict:
        """Fetch user info from the IdP userinfo endpoint."""
        discovery = await self._discover()
        userinfo_endpoint = discovery["userinfo_endpoint"]
        if not userinfo_endpoint:
            raise ValueError("No userinfo_endpoint configured for this OIDC provider")

        response = await request_checked_url(
            "GET",
            userinfo_endpoint,
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=10.0,
        )
        response.raise_for_status()
        return response.json()

    # ------------------------------------------------------------------
    # Claim extraction
    # ------------------------------------------------------------------

    def extract_user_attributes(self, userinfo: dict) -> dict:
        """
        Extract email and display name from userinfo claims.

        Falls back gracefully through common alternative claim names when the
        configured claim is absent.
        """
        # SECURITY: never trust an address the IdP itself reports as unverified
        verified = userinfo.get("email_verified")
        if verified is False or (isinstance(verified, str) and verified.strip().lower() == "false"):
            raise ValueError("The identity provider reports this email address as unverified")
        email = userinfo.get(self.config.email_claim) or userinfo.get("email")
        name = userinfo.get(self.config.name_claim) or userinfo.get("name") or userinfo.get("given_name", "")
        if not email:
            raise ValueError(f"No email found in OIDC userinfo (tried claim '{self.config.email_claim}' then 'email')")
        return {"email": email.lower().strip(), "name": name}

    # ------------------------------------------------------------------
    # JIT provisioning
    # ------------------------------------------------------------------

    async def provision_or_get_account(
        self,
        db: AsyncSession,
        tenant_id,
        email: str,
        name: str,
    ):
        """
        Return the Account allowed to sign in to this tenant, creating one via JIT if enabled.

        SECURITY: existing accounts must already be members of the tenant; JIT never
        attaches an existing account to the IdP's tenant (see sso.provisioning).

        Raises:
            ValueError: If sign-in must be refused.
        """
        from .provisioning import resolve_sso_account

        return await resolve_sso_account(
            db, tenant_id, email, name, jit=bool(self.config.auto_provision), provider="OIDC"
        )
