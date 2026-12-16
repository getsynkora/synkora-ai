"""Outbound HTTP for agent tools whose destination comes from tenant configuration.

A tenant can type any host into an integration's settings (self-hosted GitLab, a custom API base,
a helpdesk subdomain). Requests to such a host are made from inside the platform's network, so they
must never reach internal addresses, and a hostname must not be able to pass the check and then
resolve to an internal address for the real connection.
"""

import asyncio
import re
from typing import Any
from urllib.parse import urlsplit

import httpx

_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def dns_label(value: Any, what: str) -> str:
    """Return *value* as one lowercase DNS label, or raise ValueError.

    Used where configuration is placed in front of a vendor domain (``{subdomain}.vendor.com``):
    anything with a dot, slash, colon, ``@`` or ``#`` would change which host receives the request
    and the credentials sent with it.
    """
    label = str(value or "").strip().lower()
    if not _DNS_LABEL.fullmatch(label):
        raise ValueError(f"{what} must be a single subdomain name (letters, digits and hyphens only)")
    return label


def checked_base_url(value: Any, what: str) -> str:
    """Return a tenant-configured API base URL without a trailing slash, or raise ValueError.

    A query string or fragment would swallow the path the tool appends, and embedded credentials
    would change who the request authenticates to, so neither is accepted.
    """
    base_url = str(value or "").strip()
    try:
        parts = urlsplit(base_url)
        host = parts.hostname
    except ValueError as e:
        raise ValueError(f"{what} is not a valid URL") from e
    if parts.scheme not in ("http", "https") or not host:
        raise ValueError(f"{what} must be an http(s) URL")
    if parts.username or parts.password or parts.query or parts.fragment or "?" in base_url or "#" in base_url:
        raise ValueError(f"{what} must not contain credentials, a query string or a fragment")
    return base_url.rstrip("/")


async def guarded_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
    json: Any = None,
    timeout: float = 30.0,
    max_bytes: int = 10 * 1024 * 1024,
) -> httpx.Response:
    """One request to a tenant-configured host: public addresses only, DNS-pinned, no redirects.

    Private hosts are reachable only where the operator allows private network targets
    (ALLOW_PRIVATE_NETWORK_TARGETS, for self-hosted deployments). Raises ValueError when the
    destination is refused.
    """
    from src.services.security.public_http import request_checked_url
    from src.services.security.url_validator import private_network_targets_allowed, validate_url

    if params:
        url = str(httpx.URL(url).copy_merge_params({k: v for k, v in params.items() if v is not None}))
    allow_private = private_network_targets_allowed()
    is_valid, error = await asyncio.to_thread(validate_url, url, block_private_ips=not allow_private)
    if not is_valid:
        raise ValueError(f"Destination is not allowed: {error}")
    private_hosts = {(urlsplit(url).hostname or "").lower()} if allow_private else None
    return await request_checked_url(
        method, url, headers=headers, json=json, timeout=timeout, max_bytes=max_bytes, private_hosts=private_hosts
    )


async def get_from_configured_base(
    url: str,
    *,
    base_url: str,
    vendor_base_url: str,
    headers: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
    timeout: float = 30.0,
) -> httpx.Response:
    """GET *url*, which was built on *base_url*.

    The vendor's own host is called directly; any other base URL was typed in by the tenant and
    goes through the guarded request.
    """
    if vendor_base_url and base_url.rstrip("/") == vendor_base_url.rstrip("/"):
        async with httpx.AsyncClient(timeout=timeout) as client:
            return await client.get(url, headers=headers, params=params)
    return await guarded_request("GET", url, headers=headers, params=params, timeout=timeout)
