"""Unit tests for public_http embedded-IP guarding and redirect handling (DNS and transport are mocked)."""

import asyncio
import ipaddress
import socket
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from src.services.mcp.http_transport import MCPHTTPTransport
from src.services.security import public_http
from src.services.security.public_http import _embedded_ip, _EmbeddedIPGuard


def _guard(private_hosts=()):
    pinning = MagicMock()
    pinning.endpoint.host = "Internal.Example"
    pinning.private_hosts = set(private_hosts)
    inner = MagicMock()
    inner.handle_async_request = AsyncMock(return_value=httpx.Response(204))
    inner.aclose = AsyncMock()
    return _EmbeddedIPGuard(pinning, inner), inner


def _public_dns(monkeypatch):
    monkeypatch.setattr(
        asyncio.get_running_loop(),
        "getaddrinfo",
        AsyncMock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]),
    )


def _transport(monkeypatch, handler):
    monkeypatch.setattr(
        public_http, "MCPHTTPTransport", lambda url: MCPHTTPTransport(url, transport=httpx.MockTransport(handler))
    )


class TestEmbeddedIp:
    def test_local_use_nat64_prefix_is_unwrapped(self):
        assert _embedded_ip(ipaddress.ip_address("64:ff9b:1::7f00:1")) == ipaddress.ip_address("127.0.0.1")

    def test_plain_addresses_are_unchanged(self):
        assert _embedded_ip(ipaddress.ip_address("8.8.8.8")) == ipaddress.ip_address("8.8.8.8")
        assert _embedded_ip(ipaddress.ip_address("2001:4860:4860::8888")) == ipaddress.ip_address(
            "2001:4860:4860::8888"
        )


class TestEmbeddedIpGuard:
    async def test_hostnames_and_plain_ips_pass_through(self):
        guard, inner = _guard()
        for url in ("https://example.com/", "https://8.8.8.8/"):
            request = httpx.Request("GET", url)
            assert (await guard.handle_async_request(request)).status_code == 204
            inner.handle_async_request.assert_awaited_with(request)

    @pytest.mark.parametrize("host", ["[64:ff9b::7f00:1]", "[64:ff9b::a9fe:a9fe]", "[64:ff9b:1::]"])
    async def test_embedded_loopback_and_link_local_are_forbidden(self, host):
        guard, inner = _guard()
        with pytest.raises(ValueError, match="Destination is forbidden"):
            await guard.handle_async_request(httpx.Request("GET", f"http://{host}/"))
        inner.handle_async_request.assert_not_awaited()

    async def test_embedded_private_address_requires_allowlisted_host(self):
        guard, inner = _guard()
        request = httpx.Request("GET", "http://[64:ff9b::a00:1]/")
        with pytest.raises(ValueError, match="explicit hostname allowlist"):
            await guard.handle_async_request(request)
        inner.handle_async_request.assert_not_awaited()

        guard, inner = _guard(private_hosts={"internal.example"})
        assert (await guard.handle_async_request(request)).status_code == 204
        inner.handle_async_request.assert_awaited_once_with(request)

    async def test_embedded_public_address_is_allowed(self):
        guard, inner = _guard()
        request = httpx.Request("GET", "http://[64:ff9b::808:808]/")
        assert (await guard.handle_async_request(request)).status_code == 204

    async def test_aclose_closes_inner_transport(self):
        guard, inner = _guard()
        await guard.aclose()
        inner.aclose.assert_awaited_once_with()


class TestRequests:
    async def test_unsupported_method_is_rejected_before_any_io(self, monkeypatch):
        factory = MagicMock()
        monkeypatch.setattr(public_http, "MCPHTTPTransport", factory)
        with pytest.raises(ValueError, match="Unsupported HTTP method"):
            await public_http.request_checked_url("trace", "https://api.example/x")
        factory.assert_not_called()

    async def test_request_checked_url_strips_hop_headers_and_buffers_body(self, monkeypatch):
        _public_dns(monkeypatch)
        seen = []

        async def handler(request):
            seen.append(request)
            return httpx.Response(201, content=b"created")

        _transport(monkeypatch, handler)
        response = await public_http.request_checked_url(
            "post", "https://api.example/x", headers={"Host": "evil.example", "X-Token": "t"}, json={"a": 1}
        )
        assert (response.status_code, response.content) == (201, b"created")
        assert len(seen) == 1
        assert seen[0].method == "POST"
        assert seen[0].headers["x-token"] == "t"
        assert "evil.example" not in seen[0].headers["host"]

    async def test_request_checked_url_enforces_size_limit(self, monkeypatch):
        _public_dns(monkeypatch)

        async def handler(request):
            return httpx.Response(200, content=b"x" * 32)

        _transport(monkeypatch, handler)
        with pytest.raises(ValueError, match="Response exceeds size limit"):
            await public_http.request_checked_url("GET", "https://api.example/x", max_bytes=8)

    async def test_fetch_requires_https_when_asked(self):
        with pytest.raises(ValueError, match="HTTPS is required"):
            await public_http.fetch_public_url("http://files.example/a", https_only=True)

    async def test_fetch_redirect_without_location(self, monkeypatch):
        _public_dns(monkeypatch)

        async def handler(request):
            return httpx.Response(302)

        _transport(monkeypatch, handler)
        with pytest.raises(ValueError, match="Redirect has no destination"):
            await public_http.fetch_public_url("https://files.example/a")

    async def test_fetch_follows_redirect_then_returns_body(self, monkeypatch):
        _public_dns(monkeypatch)
        paths = []

        async def handler(request):
            paths.append(request.url.path)
            if request.url.path == "/a":
                return httpx.Response(302, headers={"Location": "/b"})
            return httpx.Response(200, content=b"final")

        _transport(monkeypatch, handler)
        response = await public_http.fetch_public_url("https://files.example/a")
        assert response.content == b"final"
        assert paths == ["/a", "/b"]

    async def test_fetch_gives_up_after_too_many_redirects(self, monkeypatch):
        _public_dns(monkeypatch)
        calls = []

        async def handler(request):
            calls.append(request.url.path)
            return httpx.Response(302, headers={"Location": "/loop"})

        _transport(monkeypatch, handler)
        with pytest.raises(ValueError, match="Too many redirects"):
            await public_http.fetch_public_url("https://files.example/a")
        assert len(calls) == 6
