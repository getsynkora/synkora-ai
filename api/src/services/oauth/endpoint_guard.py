"""Rules for the parts of an OAuth app's config that decide which host the server talks to.

Client credentials and tokens are sent to the host these values name, so a tenant must not be able to
point them at an arbitrary or internal address, and never for an app that carries the platform's credentials.
"""

import asyncio
import re
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.oauth_app import OAuthApp
from src.services.recall.recall_service import RECALL_REGIONS

# Config keys that choose the provider host the app's client credentials are sent to.
PLATFORM_HOST_KEYS = ("base_url", "subdomain", "data_center", "is_sandbox", "region")
# Config keys holding a full URL of the provider instance.
URL_KEYS = ("base_url", "instance_url", "cloud_url")
# What a tenant may not change on a clone of a platform app.
PLATFORM_LOCKED_KEYS = tuple(dict.fromkeys(PLATFORM_HOST_KEYS + URL_KEYS))

_SUBDOMAIN_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def is_valid_subdomain(value: Any) -> bool:
    """A single DNS label: nothing that could add a dot, port, path or query to the host."""
    return isinstance(value, str) and _SUBDOMAIN_RE.fullmatch(value.strip().lower()) is not None


def endpoint_url_error(url: Any) -> str | None:
    """Shape check for an instance URL that other paths are appended to. No DNS."""
    if not isinstance(url, str) or not url.strip():
        return "must be a URL"
    try:
        parsed = urlsplit(url.strip())
        parsed.port  # noqa: B018 - raises ValueError for a malformed port
    except ValueError:
        return "is not a valid URL"
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return "must be an http(s) URL"
    if parsed.username or parsed.password:
        return "must not contain credentials"
    # A query or fragment would swallow the API path appended later and let the value choose the full request.
    if parsed.query or parsed.fragment or "?" in url or "#" in url:
        return "must not contain a query string or fragment"
    return None


async def validate_endpoint_config(provider: str, config: Any) -> None:
    """Check tenant-supplied host settings before they are saved. Raises ValueError with a safe message."""
    if not isinstance(config, dict):
        return
    from src.services.security.url_validator import private_network_targets_allowed, validate_url

    for key in URL_KEYS:
        value = config.get(key)
        if value in (None, ""):
            continue
        error = endpoint_url_error(value)
        if error:
            raise ValueError(f"config.{key} {error}")
        # Private addresses only where the operator allows them (self-hosted instances in development).
        allow_private = private_network_targets_allowed()
        is_valid, _ = await asyncio.to_thread(validate_url, value.strip(), block_private_ips=not allow_private)
        if not is_valid:
            raise ValueError(f"config.{key} points to an address that is not allowed")

    subdomain = config.get("subdomain")
    if subdomain not in (None, "") and not is_valid_subdomain(subdomain):
        raise ValueError("config.subdomain must be a plain subdomain (letters, digits and hyphens)")

    if str(provider).lower() == "recall":
        region = config.get("region")
        if region not in (None, "") and region not in RECALL_REGIONS:
            raise ValueError(f"config.region must be one of: {', '.join(sorted(RECALL_REGIONS))}")


def platform_source_id(app: OAuthApp) -> str | None:
    """Id of the platform app a tenant row was cloned from, if it is marked as a clone."""
    if getattr(app, "is_platform_app", False) is True or not isinstance(app.config, dict):
        return None
    source_id = app.config.get("platform_app_id")
    return str(source_id) if source_id else None


async def carries_platform_credentials(db: AsyncSession, app: OAuthApp) -> bool:
    """Whether a tenant-owned app holds a platform client secret (a clone of a platform app).

    The clone marker lives in tenant-visible config, so also recognise a clone by the secret itself:
    a clone stores the platform app's ciphertext verbatim, which a tenant cannot produce.
    """
    if getattr(app, "is_platform_app", False) is True:
        return False
    if platform_source_id(app):
        return True
    if not isinstance(app.client_secret, str) or not app.client_secret:
        return False
    result = await db.execute(
        select(OAuthApp.id)
        .where(OAuthApp.is_platform_app.is_(True), OAuthApp.client_secret == app.client_secret)
        .limit(1)
    )
    return result.scalar_one_or_none() is not None


async def provider_config(db: AsyncSession, app: OAuthApp) -> dict:
    """Config to use when sending this app's client credentials to the provider.

    For a clone of a platform app the host settings always come from the platform app, never from the
    tenant's row: otherwise a tenant could redirect the token exchange, and the platform's client
    secret with it, to a host it controls.
    """
    config = dict(app.config) if isinstance(app.config, dict) else {}
    source_id = platform_source_id(app)
    if not source_id:
        return config
    source = None
    if source_id.isdigit():
        result = await db.execute(
            select(OAuthApp).where(OAuthApp.id == int(source_id), OAuthApp.is_platform_app.is_(True))
        )
        source = result.scalar_one_or_none()
    source_config: dict = {}
    if (
        source is not None
        and isinstance(source.config, dict)
        and str(source.provider).lower() == str(app.provider).lower()
    ):
        source_config = source.config
    # No usable source: fall back to the provider's default host rather than trusting the tenant's value.
    for key in PLATFORM_HOST_KEYS:
        config.pop(key, None)
        if key in source_config:
            config[key] = source_config[key]
    return config
