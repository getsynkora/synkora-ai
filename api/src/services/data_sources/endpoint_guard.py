"""Where a data-source connector may connect: checks for tenant-supplied base_url / site / host.

A tenant chooses these values, so without a check a connector could be pointed at the platform's
own services, cloud metadata or anything else on the internal network, and the response (or the
connect error) read back. The same check runs when a config is saved and again right before a
connector dials, and HTTP connectors use a client pinned to the checked address with no redirects.
"""

import asyncio
from typing import Any

import httpx

from src.services.security.public_http import _pinned_transport
from src.services.security.url_validator import (
    check_network_target,
    is_valid_hostname,
    private_network_targets_allowed,
)

# Datadog is a hosted service: only its real sites are valid, so `site` is never used to build a free-form URL.
DATADOG_SITES = frozenset(
    {
        "datadoghq.com",
        "us3.datadoghq.com",
        "us5.datadoghq.com",
        "datadoghq.eu",
        "ap1.datadoghq.com",
        "ap2.datadoghq.com",
        "ddog-gov.com",
    }
)
DEFAULT_DATADOG_SITE = "datadoghq.com"

# Data source types (by enum value) whose connector calls a tenant-supplied base_url.
_BASE_URL_TYPES = frozenset({"CONFLUENCE", "JIRA", "GITLAB"})


class EndpointError(ValueError):
    """A tenant-supplied connector endpoint that may not be saved or connected to."""


def base_url_error(base_url: Any) -> str | None:
    """Why this base URL may not be used, or None. Blocking (DNS): call off the event loop."""
    if not isinstance(base_url, str) or not base_url.strip():
        return "A base URL is required"
    base_url = base_url.strip()
    # A query string or fragment would swallow the API path the connector appends ("http://host/x?"),
    # letting the caller choose the full request path.
    if any(ch in base_url for ch in "?#\\") or any(ch.isspace() or ord(ch) < 0x20 for ch in base_url):
        return "Base URL must not contain a query string, fragment, backslash or whitespace"
    try:
        parsed = httpx.URL(base_url)
        port = parsed.port
    except Exception:
        return "Invalid base URL"
    if parsed.scheme not in ("http", "https") or not parsed.host:
        return "Base URL must be an http:// or https:// address"
    if parsed.userinfo:
        return "Base URL must not contain credentials"
    return check_network_target(parsed.host, port or (443 if parsed.scheme == "https" else 80))


def datadog_site(site: Any) -> str:
    """The Datadog site to call; raises EndpointError unless it is one of Datadog's own sites."""
    value = DEFAULT_DATADOG_SITE if site in (None, "") else site
    if not isinstance(value, str) or value.strip().lower() not in DATADOG_SITES:
        raise EndpointError(f"Unknown Datadog site. Use one of: {', '.join(sorted(DATADOG_SITES))}")
    return value.strip().lower()


def clean_hostname(host: Any) -> str:
    """A bare hostname from a tenant-supplied host (an https:// prefix and trailing slash are tolerated)."""
    if not isinstance(host, str):
        return ""
    host = host.strip()
    if host.lower().startswith("https://"):
        host = host[len("https://") :]
    return host.rstrip("/")


def hostname_error(host: Any, port: int = 443) -> str | None:
    """Why this bare hostname may not be dialled, or None. Blocking (DNS): call off the event loop."""
    hostname = clean_hostname(host)
    if not hostname:
        return "Host is required"
    if not is_valid_hostname(hostname):
        return "Invalid host: expected a hostname or IP address"
    return check_network_target(hostname, port)


def config_endpoint_error(ds_type: Any, config: dict | None) -> str | None:
    """Why this data source config's endpoint may not be saved, or None. Blocking (DNS)."""
    kind = str(getattr(ds_type, "value", ds_type)).upper().rsplit(".", 1)[-1]
    config = config or {}
    if kind in _BASE_URL_TYPES:
        # No base_url: the connector uses its fixed default (gitlab.com) or refuses to run, so nothing to check.
        return base_url_error(config["base_url"]) if config.get("base_url") else None
    if kind == "DATADOG":
        try:
            datadog_site(config.get("site"))
        except EndpointError as e:
            return str(e)
        return None
    if kind == "DATABRICKS":
        return hostname_error(config["host"]) if config.get("host") else None
    return None


async def require_allowed_endpoint(ds_type: Any, config: dict | None) -> None:
    """Raise EndpointError if the config points the connector somewhere it may not go."""
    error = await asyncio.to_thread(config_endpoint_error, ds_type, config)
    if error:
        raise EndpointError(error)


async def guarded_client(
    base_url: str,
    *,
    headers: dict | None = None,
    auth: tuple[str, str] | None = None,
    timeout: float = 30.0,
) -> httpx.AsyncClient:
    """HTTP client for a tenant-supplied base URL: checked now, pinned to the checked address, no redirects.

    Pinning stops DNS rebinding between the check and the request; refusing redirects and other
    origins stops the remote server from bouncing the request (and its credentials) to an internal host.
    """
    error = await asyncio.to_thread(base_url_error, base_url)
    if error:
        raise EndpointError(error)
    # Private hosts are reachable only where the operator allows private targets (self-hosted Jira/GitLab/...).
    private_hosts = {httpx.URL(base_url.strip()).host} if private_network_targets_allowed() else None
    return httpx.AsyncClient(
        transport=_pinned_transport(base_url.strip(), private_hosts),
        headers=headers,
        auth=auth,
        timeout=timeout,
        trust_env=False,
        follow_redirects=False,
    )
