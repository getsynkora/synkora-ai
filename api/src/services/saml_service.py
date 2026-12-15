"""
SAML 2.0 SSO service.

Wraps the python3-saml (OneLogin) library to provide:
- SP metadata generation
- SSO redirect initiation
- ACS response validation
- JIT account provisioning
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import uuid
from urllib.parse import urlparse

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Optional dependency guard
# ---------------------------------------------------------------------------
try:
    from onelogin.saml2.auth import OneLogin_Saml2_Auth
    from onelogin.saml2.settings import OneLogin_Saml2_Settings

    _SAML_AVAILABLE = True
except ImportError:
    _SAML_AVAILABLE = False
    logger.warning("python3-saml not installed — SAML SSO endpoints will return 503")


def _require_saml() -> None:
    """Raise HTTP 503 if python3-saml is not installed."""
    if not _SAML_AVAILABLE:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="SAML SSO is not available (python3-saml not installed)",
        )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _get_sp_base_url() -> str:
    """Return the SP base URL from settings or fallback env var."""
    try:
        from src.config.settings import settings as app_settings

        if app_settings.app_base_url:
            return app_settings.app_base_url.rstrip("/")
    except Exception:
        pass
    return os.getenv("APP_BASE_URL", "http://localhost:5001").rstrip("/")


_HTTP_REDIRECT = "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect"
_BEARER = "urn:oasis:names:tc:SAML:2.0:cm:bearer"

_METADATA_CACHE_PREFIX = "saml_idp_metadata:"
_METADATA_CACHE_TTL = 600
_METADATA_MAX_BYTES = 1024 * 1024


def _request_data(url: str, post_data: dict | None = None) -> dict:
    """python3-saml's view of the request, built from the URL the IdP addresses.

    The library compares a response's Destination with this URL, so it has to be the
    configured one and not whatever host a proxy happened to forward.
    """
    parsed = urlparse(url)
    return {
        "https": "on" if parsed.scheme == "https" else "off",
        "http_host": parsed.netloc,
        "script_name": parsed.path or "/",
        "get_data": {},
        "post_data": post_data or {},
    }


def _parse_idp_metadata(metadata_xml: str | bytes) -> dict:
    """Turn IdP metadata XML into the `idp` block of the python3-saml settings.

    Raises:
        ValueError: when the document does not describe an IdP this SP can sign in with.
    """
    from onelogin.saml2.idp_metadata_parser import OneLogin_Saml2_IdPMetadataParser

    try:
        parsed = OneLogin_Saml2_IdPMetadataParser.parse(
            metadata_xml, required_sso_binding=_HTTP_REDIRECT, required_slo_binding=_HTTP_REDIRECT
        )
    except Exception as exc:
        raise ValueError("the document is not valid SAML metadata") from exc

    idp = parsed.get("idp") or {}
    if not idp.get("entityId"):
        raise ValueError("the metadata has no identity provider (IDPSSODescriptor)")
    sso_url = (idp.get("singleSignOnService") or {}).get("url") or ""
    if urlparse(sso_url).scheme not in ("http", "https"):
        raise ValueError("the metadata has no HTTP-Redirect single sign-on address")
    # Without a signing certificate no assertion could ever be verified
    if not idp.get("x509cert") and not (idp.get("x509certMulti") or {}).get("signing"):
        raise ValueError("the metadata has no signing certificate")
    return idp


async def _fetch_idp_metadata(saml_config, *, refresh: bool = False) -> str:
    """Download the IdP metadata document named in the config.

    SECURITY: the address is chosen by a workspace owner, so it is fetched like any other
    untrusted public URL (HTTPS only, no private or loopback destinations, size-bounded)
    and never with the SAML library's own unguarded downloader. The document is cached
    briefly so the public sign-in endpoints cannot be used to make this server fetch it
    on every request.
    """
    url = saml_config.idp_metadata_url
    cache_key = f"{_METADATA_CACHE_PREFIX}{saml_config.tenant_id}:{hashlib.sha256(url.encode()).hexdigest()}"

    redis = None
    try:
        from src.config.redis import get_redis_async

        redis = get_redis_async()
        if redis is not None and not refresh:
            cached = await redis.get(cache_key)
            if cached:
                return cached.decode() if isinstance(cached, bytes) else cached
    except Exception as exc:
        logger.warning("SAML metadata cache unavailable: %s", exc)
        redis = None

    try:
        from src.services.security.public_http import fetch_public_url

        response = await fetch_public_url(url, timeout=10, max_bytes=_METADATA_MAX_BYTES, https_only=True)
        if response.status_code != 200:
            raise ValueError(f"HTTP {response.status_code}")
        metadata_xml = response.text
    except Exception as exc:
        logger.warning("SAML IdP metadata could not be loaded for tenant %s: %s", saml_config.tenant_id, exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="The identity provider metadata URL could not be loaded",
        ) from exc

    # Only a usable document is cached
    try:
        _parse_idp_metadata(metadata_xml)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"The identity provider metadata URL is not usable: {exc}",
        ) from exc

    if redis is not None:
        try:
            await redis.set(cache_key, metadata_xml, ex=_METADATA_CACHE_TTL)
        except Exception as exc:
            logger.warning("SAML metadata cache unavailable: %s", exc)
    return metadata_xml


# ---------------------------------------------------------------------------
# Core service
# ---------------------------------------------------------------------------


class SAMLService:
    """Service layer for SAML 2.0 SSO operations."""

    # ------------------------------------------------------------------
    # DB helpers
    # ------------------------------------------------------------------

    @staticmethod
    async def get_saml_config(db: AsyncSession, tenant_id: uuid.UUID):
        """Return the active SAMLConfig for a tenant, or None."""
        from src.models.saml_config import SAMLConfig

        result = await db.execute(
            select(SAMLConfig).where(
                SAMLConfig.tenant_id == tenant_id,
                SAMLConfig.is_active.is_(True),
            )
        )
        return result.scalar_one_or_none()

    @staticmethod
    async def get_saml_config_by_tenant_name(db: AsyncSession, tenant_name: str):
        """Return the active SAMLConfig looked up via tenant name, or None."""
        from src.models.saml_config import SAMLConfig
        from src.models.tenant import Tenant

        result = await db.execute(
            select(SAMLConfig)
            .join(Tenant, Tenant.id == SAMLConfig.tenant_id)
            .where(
                Tenant.name == tenant_name,
                SAMLConfig.is_active.is_(True),
            )
        )
        return result.scalar_one_or_none()

    # ------------------------------------------------------------------
    # python3-saml settings dict
    # ------------------------------------------------------------------

    @staticmethod
    async def load_settings(saml_config, *, refresh: bool = False) -> dict:
        """
        Build the python3-saml settings for a SAMLConfig, downloading the IdP metadata
        first when the config names a URL instead of carrying the XML.
        """
        _require_saml()

        metadata_xml = None
        if not getattr(saml_config, "idp_metadata_xml", None) and getattr(saml_config, "idp_metadata_url", None):
            metadata_xml = await _fetch_idp_metadata(saml_config, refresh=refresh)
        return SAMLService.get_settings(saml_config, metadata_xml)

    @staticmethod
    async def check_config(saml_config) -> None:
        """
        Refuse a config that could not sign anyone in, before it is saved.

        A workspace can require SAML for every member, so a config that only fails at
        sign-in time would lock the workspace out.

        Raises:
            HTTPException 422 with the reason
        """
        _require_saml()

        try:
            saml_settings = await SAMLService.load_settings(saml_config, refresh=True)
            OneLogin_Saml2_Settings(saml_settings)
        except HTTPException as exc:
            if exc.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
                raise
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=exc.detail) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"SAML configuration is not valid: {exc}",
            ) from exc

    @staticmethod
    def get_settings(saml_config, idp_metadata_xml: str | None = None) -> dict:
        """
        Build the python3-saml settings dict from a SAMLConfig record.

        The IdP block comes from the metadata XML stored in the config, or from
        `idp_metadata_xml` when the config names a metadata URL: the caller downloads
        that document (see `load_settings`), this function never makes a request.
        """
        _require_saml()

        sp_base = _get_sp_base_url()
        tenant_id_str = str(saml_config.tenant_id)

        saml_settings: dict = {
            "strict": True,
            "debug": False,
            "sp": {
                "entityId": saml_config.sp_entity_id,
                "assertionConsumerService": {
                    "url": saml_config.acs_url,
                    "binding": "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST",
                },
                "singleLogoutService": {
                    "url": f"{sp_base}/console/api/auth/saml/{tenant_id_str}/slo",
                    "binding": "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect",
                },
                "NameIDFormat": "urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress",
                "x509cert": "",
                "privateKey": "",
            },
            "security": {
                "nameIdEncrypted": False,
                "authnRequestsSigned": False,
                "logoutRequestSigned": False,
                "logoutResponseSigned": False,
                "signMetadata": False,
                "wantMessagesSigned": False,
                "wantAssertionsSigned": True,
                "wantAttributeStatement": True,
                "wantNameId": True,
                "wantNameIdEncrypted": False,
                "requestedAuthnContext": True,
                "metadataValidUntil": None,
                "metadataCacheDuration": None,
            },
        }

        # IdP block — prefer inline XML so no outbound HTTP is needed at auth time
        metadata_xml = saml_config.idp_metadata_xml or idp_metadata_xml
        if not metadata_xml:
            detail = (
                "SAML IdP metadata has not been loaded from idp_metadata_url"
                if saml_config.idp_metadata_url
                else "SAML config has neither idp_metadata_url nor idp_metadata_xml"
            )
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=detail)
        try:
            saml_settings["idp"] = _parse_idp_metadata(metadata_xml)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"SAML IdP metadata is not usable: {exc}",
            ) from exc

        return saml_settings

    # ------------------------------------------------------------------
    # SSO flow
    # ------------------------------------------------------------------

    @staticmethod
    async def initiate_sso(
        db: AsyncSession,
        tenant_id: uuid.UUID,
        relay_state: str | None = None,
    ) -> tuple[str, str]:
        """
        Build the IdP SSO redirect URL for the given tenant and remember the request.

        Args:
            db: Async DB session
            tenant_id: Tenant to authenticate against
            relay_state: Optional opaque relay state passed through the IdP

        Returns:
            (URL to redirect the browser to, nonce to set as this browser's login cookie).
            The response is only accepted from a browser that presents the nonce.
        """
        _require_saml()

        saml_config = await SAMLService.get_saml_config(db, tenant_id)
        if not saml_config:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="SAML SSO is not configured for this tenant",
            )

        saml_settings = await SAMLService.load_settings(saml_config)
        auth = OneLogin_Saml2_Auth(_request_data(saml_config.acs_url), old_settings=saml_settings)
        sso_url = auth.login(return_to=relay_state)
        login_nonce = await _remember_login_request(tenant_id, auth.get_last_request_id())
        return sso_url, login_nonce

    @staticmethod
    async def process_response(
        db: AsyncSession,
        tenant_id: uuid.UUID,
        saml_response: str,
        relay_state: str | None = None,
        login_nonce: str | None = None,
    ) -> dict:
        """
        Validate a SAML response POSTed to the ACS endpoint.

        SECURITY: a response is accepted only as the answer to a sign-in this browser
        started. Otherwise a member could take a response issued for their own account and
        have someone else's browser submit it, signing that person in to the member's
        account. This also means the IdP cannot start a sign-in on its own.

        Args:
            db: Async DB session
            tenant_id: Tenant being authenticated
            saml_response: Base64-encoded SAMLResponse POST parameter
            relay_state: Relay state from the POST parameter
            login_nonce: Value of the login cookie the sign-in step set in this browser

        Returns:
            Dict with keys: email, name, attributes

        Raises:
            HTTPException 400 if this browser has no pending sign-in for the tenant,
            401 if the assertion is invalid
        """
        _require_saml()

        saml_config = await SAMLService.get_saml_config(db, tenant_id)
        if not saml_config:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="SAML SSO is not configured for this tenant",
            )

        # Single use: taken before anything is parsed, so a refused response cannot be retried
        request_id = await _consume_login_request(tenant_id, login_nonce)

        saml_settings = await SAMLService.load_settings(saml_config)
        request_data = _request_data(saml_config.acs_url, {"SAMLResponse": saml_response})

        auth = OneLogin_Saml2_Auth(request_data, old_settings=saml_settings)
        auth.process_response(request_id=request_id)

        errors = auth.get_errors()
        if errors:
            logger.warning(
                "SAML assertion errors for tenant %s: %s — %s", tenant_id, errors, auth.get_last_error_reason()
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"SAML assertion invalid: {', '.join(errors)}",
            )

        if not auth.is_authenticated():
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="SAML authentication failed",
            )

        _require_answer_to_request(auth, request_id, saml_config)
        await _reject_replayed_assertion(tenant_id, auth)

        attributes: dict = auth.get_attributes()
        name_id: str = auth.get_nameid() or ""

        # Resolve email from configured attribute or fall back to NameID
        email_attr = saml_config.email_attribute or "email"
        email = _first_value(attributes.get(email_attr)) or name_id
        if not email:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"SAML response missing email attribute '{email_attr}'",
            )

        name_attr = saml_config.name_attribute or "displayName"
        name = _first_value(attributes.get(name_attr)) or email.split("@")[0]

        return {
            "email": email.lower().strip(),
            "name": name,
            "attributes": attributes,
        }

    # ------------------------------------------------------------------
    # Single logout
    # ------------------------------------------------------------------

    @staticmethod
    async def verify_logout_request(db: AsyncSession, tenant_id: uuid.UUID, saml_request: str) -> str:
        """
        Validate a LogoutRequest POSTed to the SLO endpoint and return its NameID.

        SECURITY: the endpoint is public and its only effect is ending someone's sessions, so
        the request is honoured only when the tenant has SAML configured and the message is
        signed by that tenant's IdP. The signature must be the one on the LogoutRequest
        element itself and cover that element, so a signed fragment cannot be wrapped into a
        forged request. Anything else is refused before any side effect.

        Raises:
            HTTPException: 404 when the tenant has no active SAML config, 401 when the request
                is not a valid, IdP-signed LogoutRequest, 503 when replay state is unavailable.
        """
        _require_saml()

        saml_config = await SAMLService.get_saml_config(db, tenant_id)
        if not saml_config:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="SAML SSO is not configured for this tenant",
            )

        refused = HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="LogoutRequest is not signed by this workspace's identity provider",
        )
        try:
            import base64

            from onelogin.saml2.logout_request import OneLogin_Saml2_Logout_Request
            from onelogin.saml2.utils import OneLogin_Saml2_Utils
            from onelogin.saml2.xml_utils import OneLogin_Saml2_XML

            settings_obj = OneLogin_Saml2_Settings(await SAMLService.load_settings(saml_config))
            idp = settings_obj.get_idp_data()
            certs = [c for c in [idp.get("x509cert"), *(idp.get("x509certMulti") or {}).get("signing", [])] if c]
            if not certs:
                raise ValueError("no IdP signing certificate configured")

            xml = base64.b64decode(saml_request, validate=True)
            root = OneLogin_Saml2_XML.to_etree(xml)
            request_id = root.get("ID")
            if root.tag != "{urn:oasis:names:tc:SAML:2.0:protocol}LogoutRequest" or not request_id:
                raise ValueError("not a LogoutRequest")

            # Exactly one signature in the whole message: the enveloped one of the root element
            signature_xpath = "/samlp:LogoutRequest/ds:Signature"
            signatures = OneLogin_Saml2_XML.query(root, signature_xpath)
            if len(signatures) != 1 or len(OneLogin_Saml2_XML.query(root, "//ds:Signature")) != 1:
                raise ValueError("LogoutRequest must carry exactly one signature")
            references = OneLogin_Saml2_XML.query(signatures[0], "./ds:SignedInfo/ds:Reference")
            if len(references) != 1 or references[0].get("URI") != f"#{request_id}":
                raise ValueError("signature does not cover the LogoutRequest")
            if "'" in request_id or len(OneLogin_Saml2_XML.query(root, f"//*[@ID='{request_id}']")) != 1:
                raise ValueError("ambiguous request ID")

            if not any(
                OneLogin_Saml2_Utils.validate_sign(xml, cert=cert, xpath=signature_xpath) is True for cert in certs
            ):
                raise ValueError("signature validation failed")

            # Issuer, expiry and destination
            logout_request = OneLogin_Saml2_Logout_Request(settings_obj, request=saml_request)
            request_data = {
                "https": "on",
                "http_host": _get_sp_base_url().split("//")[-1],
                "script_name": f"/console/api/auth/saml/{tenant_id}/slo",
                "get_data": {},
                "post_data": {"SAMLRequest": saml_request},
            }
            if not logout_request.is_valid(request_data):
                raise ValueError(logout_request.get_error() or "invalid LogoutRequest")
            if OneLogin_Saml2_Logout_Request.get_issuer(xml) != idp.get("entityId"):
                raise ValueError("unexpected issuer")

            name_id = (OneLogin_Saml2_Logout_Request.get_nameid(xml) or "").strip()
            if not name_id:
                raise ValueError("LogoutRequest has no NameID")
        except HTTPException:
            raise
        except Exception as exc:
            logger.warning("SAML SLO refused for tenant %s: %s", tenant_id, exc)
            raise refused from None

        await _reject_replayed_logout_request(tenant_id, request_id)
        return name_id

    # ------------------------------------------------------------------
    # JIT provisioning
    # ------------------------------------------------------------------

    @staticmethod
    async def get_or_create_account(
        db: AsyncSession,
        tenant_id: uuid.UUID,
        email: str,
        name: str,
        jit: bool,
    ):
        """
        Return the Account allowed to sign in to this tenant, creating one via JIT if enabled.

        SECURITY: an existing account must already be a member of the tenant; JIT
        never attaches an existing account to the IdP's tenant.

        Args:
            db: Async DB session
            tenant_id: Tenant the account belongs to
            email: Email from SAML assertion
            name: Display name from SAML assertion
            jit: Whether JIT provisioning is enabled

        Returns:
            Account instance

        Raises:
            HTTPException 403 if sign-in must be refused
        """
        from src.services.sso.provisioning import resolve_sso_account

        try:
            return await resolve_sso_account(db, tenant_id, email, name, jit=jit, provider="SAML")
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc

    # ------------------------------------------------------------------
    # SP metadata
    # ------------------------------------------------------------------

    @staticmethod
    async def get_sp_metadata(db: AsyncSession, tenant_id: uuid.UUID) -> str:
        """
        Generate and return the SP metadata XML for the given tenant.

        Returns:
            XML string

        Raises:
            HTTPException 404 if no SAML config exists
        """
        _require_saml()

        saml_config = await SAMLService.get_saml_config(db, tenant_id)
        if not saml_config:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="SAML SSO is not configured for this tenant",
            )

        saml_settings_dict = await SAMLService.load_settings(saml_config)
        settings_obj = OneLogin_Saml2_Settings(settings=saml_settings_dict, sp_validation_only=True)
        metadata = settings_obj.get_sp_metadata()
        errors = settings_obj.validate_metadata(metadata)
        if errors:
            logger.error("SP metadata validation errors: %s", errors)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"SP metadata generation failed: {', '.join(errors)}",
            )
        return metadata


# ---------------------------------------------------------------------------
# Utility
# ---------------------------------------------------------------------------


_LOGIN_REQUEST_PREFIX = "saml_login_request:"
LOGIN_REQUEST_TTL = 600


def _login_request_key(login_nonce: str) -> str:
    return f"{_LOGIN_REQUEST_PREFIX}{hashlib.sha256(login_nonce.encode()).hexdigest()}"


def _login_state_redis():
    """Pending sign-ins live in Redis; without it no response can be matched, so refuse."""
    try:
        from src.config.redis import get_redis_async

        redis = get_redis_async()
        if redis is None:
            raise RuntimeError("Redis unavailable")
        return redis
    except Exception as exc:
        logger.error("SAML login state unavailable: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="SSO service temporarily unavailable",
        ) from exc


async def _remember_login_request(tenant_id, request_id: str | None) -> str:
    """Keep the AuthnRequest ID under a nonce only the browser that started the sign-in holds."""
    if not request_id:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to initiate SSO login")
    login_nonce = secrets.token_urlsafe(32)
    payload = json.dumps({"tenant_id": str(tenant_id), "request_id": request_id})
    redis = _login_state_redis()
    try:
        await redis.setex(_login_request_key(login_nonce), LOGIN_REQUEST_TTL, payload)
    except Exception as exc:
        logger.error("SAML login state unavailable: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="SSO service temporarily unavailable",
        ) from exc
    return login_nonce


async def _consume_login_request(tenant_id, login_nonce: str | None) -> str:
    """Return the AuthnRequest ID this browser's sign-in is waiting on, once.

    Raises 400 when the browser presents no login cookie, or one that is unknown, expired,
    already used, or was issued for another tenant.
    """
    refused = HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="This sign-in was not started in this browser. Please try again.",
    )
    if not login_nonce or not isinstance(login_nonce, str):
        logger.warning("SAML response refused for tenant %s: no login cookie", tenant_id)
        raise refused

    redis = _login_state_redis()
    try:
        raw = await redis.getdel(_login_request_key(login_nonce))
    except Exception as exc:
        logger.error("SAML login state unavailable: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="SSO service temporarily unavailable",
        ) from exc

    try:
        pending = json.loads(raw) if raw else {}
    except ValueError:
        pending = {}
    request_id = pending.get("request_id") if isinstance(pending, dict) else None
    if not request_id or pending.get("tenant_id") != str(tenant_id):
        logger.warning("SAML response refused for tenant %s: no pending sign-in for this browser", tenant_id)
        raise refused
    return request_id


def _require_answer_to_request(auth, request_id: str, saml_config) -> None:
    """Refuse a validated response that is not provably the answer to our request, for us.

    python3-saml only compares InResponseTo, Recipient and Audience when the response
    carries them, so a response that simply leaves them out would pass. Here they are
    required. The request ID and recipient are read from the signed assertion, because
    the outer Response is not necessarily signed and could be rewritten.
    """
    refused = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="SAML response does not answer this sign-in request",
    )
    try:
        from onelogin.saml2.xml_utils import OneLogin_Saml2_XML

        if auth.get_last_response_in_response_to() != request_id:
            raise ValueError("Response InResponseTo does not match the request")

        # The library has already checked that the document holds exactly one assertion
        root = OneLogin_Saml2_XML.to_etree(auth.get_last_response_xml())
        assertion = "/samlp:Response/saml:Assertion"

        confirmations = OneLogin_Saml2_XML.query(
            root, f"{assertion}/saml:Subject/saml:SubjectConfirmation[@Method='{_BEARER}']/saml:SubjectConfirmationData"
        )
        if not any(
            node.get("InResponseTo") == request_id and node.get("Recipient") == saml_config.acs_url
            for node in confirmations
        ):
            raise ValueError("assertion is not confirmed for this request and recipient")

        audiences = OneLogin_Saml2_XML.query(
            root, f"{assertion}/saml:Conditions/saml:AudienceRestriction/saml:Audience"
        )
        if saml_config.sp_entity_id not in [(node.text or "").strip() for node in audiences]:
            raise ValueError("assertion is not addressed to this service provider")
    except Exception as exc:
        logger.warning("SAML response refused for tenant %s: %s", saml_config.tenant_id, exc)
        raise refused from None


_REPLAY_KEY_PREFIX = "saml_assertion_seen:"
_REPLAY_DEFAULT_TTL = 3600
_REPLAY_MAX_TTL = 24 * 3600


async def _reject_replayed_assertion(tenant_id, auth) -> None:
    """Remember each accepted assertion ID until it expires and refuse a second use.

    Fails closed: sessions themselves need Redis, so an outage already blocks sign-in.
    """
    import time

    assertion_id = auth.get_last_assertion_id() or auth.get_last_message_id()
    if not assertion_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="SAML assertion has no ID")

    not_on_or_after = auth.get_last_assertion_not_on_or_after()
    ttl = int(not_on_or_after - time.time()) if not_on_or_after else _REPLAY_DEFAULT_TTL
    ttl = min(max(ttl, 60), _REPLAY_MAX_TTL)

    try:
        from src.config.redis import get_redis_async

        redis = get_redis_async()
        if redis is None:
            raise RuntimeError("Redis unavailable")
        first_use = await redis.set(f"{_REPLAY_KEY_PREFIX}{tenant_id}:{assertion_id}", "1", nx=True, ex=ttl)
    except Exception as exc:
        logger.error("SAML replay check unavailable: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="SSO service temporarily unavailable",
        ) from exc

    if not first_use:
        logger.warning("SAML assertion replay rejected for tenant %s", tenant_id)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="SAML assertion has already been used")


async def _reject_replayed_logout_request(tenant_id, request_id: str) -> None:
    """A signed LogoutRequest ends sessions once; a captured copy must not do it again."""
    try:
        from src.config.redis import get_redis_async

        redis = get_redis_async()
        if redis is None:
            raise RuntimeError("Redis unavailable")
        first_use = await redis.set(f"saml_slo_seen:{tenant_id}:{request_id}", "1", nx=True, ex=_REPLAY_MAX_TTL)
    except Exception as exc:
        logger.error("SAML SLO replay check unavailable: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="SSO service temporarily unavailable",
        ) from exc
    if not first_use:
        logger.warning("SAML LogoutRequest replay rejected for tenant %s", tenant_id)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="LogoutRequest has already been used")


def _first_value(attr_value) -> str | None:
    """Return the first value from a SAML attribute (which may be a list)."""
    if attr_value is None:
        return None
    if isinstance(attr_value, list):
        return attr_value[0] if attr_value else None
    return str(attr_value)
