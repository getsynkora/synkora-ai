"""Bounded fetching of untrusted public URLs with DNS pinning on every redirect."""

import asyncio
import ipaddress

import httpx

from src.services.mcp.http_transport import MCPHTTPTransport, validate_mcp_url
from src.services.security.url_validator import _unwrap_ip

_NAT64 = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("64:ff9b:1::/48"))


def _embedded_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """IPv4 address carried inside an IPv4-mapped, 6to4, Teredo or NAT64 IPv6 address."""
    ip = _unwrap_ip(ip)
    if isinstance(ip, ipaddress.IPv6Address) and any(ip in net for net in _NAT64):
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip


class _EmbeddedIPGuard(httpx.AsyncBaseTransport):
    """Sits under the pinning transport and checks the address actually connected to.

    The pinning transport only unwraps IPv4-mapped addresses, so 6to4/Teredo/NAT64 forms of
    loopback, link-local or private IPv4 addresses would otherwise count as public.
    """

    def __init__(self, pinning: MCPHTTPTransport, inner: httpx.AsyncBaseTransport) -> None:
        self.pinning = pinning
        self.inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        try:
            ip = ipaddress.ip_address(request.url.host)
        except ValueError:
            ip = None
        embedded = _embedded_ip(ip) if ip is not None else None
        if embedded is not None and embedded != ip:
            if (
                embedded.is_loopback
                or embedded.is_reserved
                or embedded.is_link_local
                or embedded.is_multicast
                or embedded.is_unspecified
            ):
                raise ValueError("Destination is forbidden")
            if not embedded.is_global and self.pinning.endpoint.host.lower() not in self.pinning.private_hosts:
                raise ValueError("Private destinations require the deployment's explicit hostname allowlist")
        return await self.inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self.inner.aclose()


def _pinned_transport(url: str, private_hosts: set[str] | None = None) -> httpx.AsyncBaseTransport:
    transport = MCPHTTPTransport(url)
    transport.private_hosts = {h.lower() for h in private_hosts or set()}
    inner = getattr(transport, "transport", None)
    if inner is not None:
        transport.transport = _EmbeddedIPGuard(transport, inner)
    return transport


# The body is buffered already decoded; these headers would make httpx decode/frame it twice.
_BODY_FRAMING_HEADERS = {"content-encoding", "content-length", "transfer-encoding"}


def _buffered_response(response: httpx.Response, content: bytes) -> httpx.Response:
    headers = [(k, v) for k, v in response.headers.items() if k.lower() not in _BODY_FRAMING_HEADERS]
    result = httpx.Response(response.status_code, headers=headers, content=content, request=response.request)
    result.encoding = response.encoding
    return result


def pinned_client(
    url: str, *, timeout: float | httpx.Timeout = 30, private_hosts: set[str] | None = None
) -> httpx.AsyncClient:
    """Client locked to *url*'s origin, connecting to the DNS-checked IP (no rebinding), no redirects.

    *private_hosts* must come from operator/server policy, never from tenant input.
    """
    transport = _pinned_transport(url, private_hosts)
    return httpx.AsyncClient(transport=transport, trust_env=False, follow_redirects=False, timeout=timeout)


async def request_checked_url(
    method: str,
    url: str,
    *,
    headers: dict | None = None,
    json: dict | None = None,
    data: dict | None = None,
    content: bytes | None = None,
    auth: tuple[str, str] | None = None,
    timeout: float = 10,
    max_bytes: int = 1024 * 1024,
    private_hosts: set[str] | None = None,
) -> httpx.Response:
    """One bounded, pinned request. Private hosts must come from operator policy.

    Do not follow redirects, forward proxy environment settings, or reuse a
    caller-supplied Host header. Callers decide how to handle HTTP error statuses.
    """
    method = method.upper()
    if method not in {"GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE"}:
        raise ValueError("Unsupported HTTP method")
    validate_mcp_url(url)
    transport = _pinned_transport(url, private_hosts)
    clean_headers = {
        k: v
        for k, v in (headers or {}).items()
        if k.lower() not in {"host", "connection", "content-length", "transfer-encoding", "proxy-authorization"}
    }
    async with asyncio.timeout(timeout):
        async with httpx.AsyncClient(
            transport=transport,
            trust_env=False,
            follow_redirects=False,
            timeout=timeout,
        ) as client:
            async with client.stream(
                method, url, headers=clean_headers, json=json, data=data, content=content, auth=auth
            ) as response:
                content = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=65536):
                    content.extend(chunk)
                    if len(content) > max_bytes:
                        raise ValueError("Response exceeds size limit")
                return _buffered_response(response, bytes(content))


async def post_public_json(
    url: str, payload: dict, *, timeout: float = 15, headers: dict | None = None, max_bytes: int = 1024 * 1024
) -> httpx.Response:
    """POST to a pinned public destination. Never redirect a credential or payload."""
    validate_mcp_url(url)
    transport = _pinned_transport(url)
    async with asyncio.timeout(timeout):
        async with httpx.AsyncClient(
            transport=transport, trust_env=False, follow_redirects=False, timeout=timeout
        ) as client:
            async with client.stream("POST", url, json=payload, headers=headers) as response:
                response.raise_for_status()
                content = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=65536):
                    content.extend(chunk)
                    if len(content) > max_bytes:
                        raise ValueError("Public response exceeds size limit")
                return httpx.Response(response.status_code, content=bytes(content), request=response.request)


async def fetch_public_url(
    url: str,
    *,
    timeout: float = 15,
    headers: dict | None = None,
    max_bytes: int = 5 * 1024 * 1024,
    https_only: bool = False,
) -> httpx.Response:
    async with asyncio.timeout(timeout):
        for _ in range(6):
            parsed = validate_mcp_url(url)
            if https_only and parsed.scheme != "https":
                raise ValueError("HTTPS is required")
            # Public content must never inherit the MCP private-service allowlist.
            transport = _pinned_transport(url)
            async with httpx.AsyncClient(
                transport=transport, trust_env=False, follow_redirects=False, timeout=timeout
            ) as client:
                async with client.stream("GET", url, headers=headers) as response:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if not location:
                            raise ValueError("Redirect has no destination")
                        url = str(httpx.URL(url).join(location))
                        continue
                    content = bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=65536):
                        content.extend(chunk)
                        if len(content) > max_bytes:
                            raise ValueError("Public response exceeds size limit")
                    return _buffered_response(response, bytes(content))
        raise ValueError("Too many redirects")
