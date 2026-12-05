"""Additional unit tests for src/services/agents/internal_tools/web_tools.py."""

import socket
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from src.services.agents.internal_tools import web_tools as wt

MOD = "src.services.agents.internal_tools.web_tools"


def _addrinfo(*ips):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0)) for ip in ips]


def _fetch_response(status_code=200, text="", content_type="text/html", final_url="https://example.com/page"):
    response = MagicMock()
    response.status_code = status_code
    response.reason_phrase = "Server Error"
    response.headers = {"content-type": content_type}
    response.text = text
    response.url = final_url
    response.request.url = final_url
    return response


class _Stream:
    def __init__(self, response):
        self._response = response

    async def __aenter__(self):
        return self._response

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _PinnedClient:
    """Stand-in for pinned_client(): each call serves the next queued response."""

    def __init__(self, responses, enter_exception=None):
        self._responses = list(responses)
        self._enter_exception = enter_exception
        self.urls = []

    def __call__(self, url, **kwargs):
        self.urls.append(url)
        return self

    async def __aenter__(self):
        if self._enter_exception:
            raise self._enter_exception
        client = MagicMock()
        client.stream = MagicMock(return_value=_Stream(self._responses.pop(0)))
        return client

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _stream_response(*, is_redirect=False, status_code=200, headers=None, chunks=()):
    response = MagicMock()
    response.is_redirect = is_redirect
    response.status_code = status_code
    response.reason_phrase = "Not Found"
    response.headers = headers or {}

    async def _aiter_bytes():
        for chunk in chunks:
            yield chunk

    response.aiter_bytes = _aiter_bytes
    return response


def _jina_client(response=None, side_effect=None):
    client = MagicMock()
    client.get = AsyncMock(return_value=response, side_effect=side_effect)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=client)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm, client


@pytest.fixture
def safe_url():
    with patch(f"{MOD}._is_url_safe", AsyncMock(return_value=(True, None))) as mock:
        yield mock


@pytest.fixture(autouse=True)
def _no_platform_blocklist(monkeypatch):
    monkeypatch.delenv("AGENT_BLOCKED_DOMAINS", raising=False)


class TestDomainBlocking:
    def test_load_platform_blocked_domains(self, monkeypatch):
        monkeypatch.setenv("AGENT_BLOCKED_DOMAINS", " Evil.com, ,bad.org ")
        assert wt._load_platform_blocked_domains() == ["evil.com", "bad.org"]

    def test_exact_and_subdomain_match(self):
        assert wt._is_domain_blocked("https://evil.com/x", ["EVIL.com"]) is True
        assert wt._is_domain_blocked("https://a.b.evil.com/x", ["evil.com"]) is True
        assert wt._is_domain_blocked("https://notevil.com/x", ["evil.com"]) is False

    def test_url_without_hostname_is_not_blocked(self):
        assert wt._is_domain_blocked("not-a-url", ["evil.com"]) is False

    def test_unparseable_url_is_not_blocked(self):
        with patch(f"{MOD}.urlparse", side_effect=ValueError("bad url")):
            assert wt._is_domain_blocked("https://evil.com", ["evil.com"]) is False


class TestResolveHostname:
    def test_delegates_to_getaddrinfo(self):
        with patch(f"{MOD}.socket.getaddrinfo", return_value=_addrinfo("93.184.216.34")) as gai:
            result = wt._resolve_hostname("example.com")
        assert result == _addrinfo("93.184.216.34")
        gai.assert_called_once_with("example.com", None, socket.AF_UNSPEC, socket.SOCK_STREAM)


class TestIsUrlSafe:
    async def test_no_hostname(self):
        assert await wt._is_url_safe("http:///path") == (False, "Invalid URL: no hostname")

    async def test_blocked_hostname(self):
        assert await wt._is_url_safe("http://LOCALHOST/x") == (False, "Blocked hostname: localhost")

    async def test_blocked_hostname_pattern(self):
        ok, error = await wt._is_url_safe("http://169.254.169.254/latest/meta-data")
        assert ok is False
        assert error == "Blocked hostname pattern: 169.254.169.254"

    async def test_public_ip_is_safe(self):
        with patch(f"{MOD}._resolve_hostname", return_value=_addrinfo("93.184.216.34")) as resolve:
            assert await wt._is_url_safe("https://example.com/a") == (True, None)
        resolve.assert_called_once_with("example.com")

    async def test_private_ip_is_blocked(self):
        with patch(f"{MOD}._resolve_hostname", return_value=_addrinfo("93.184.216.34", "10.0.0.5")):
            ok, error = await wt._is_url_safe("https://internal.example.com/a")
        assert ok is False
        assert error == "URL resolves to blocked IP range: 10.0.0.5"

    async def test_dns_failure(self):
        with patch(f"{MOD}._resolve_hostname", side_effect=socket.gaierror("no such host")):
            ok, error = await wt._is_url_safe("https://nope.invalid/a")
        assert ok is False
        assert error.startswith("Failed to resolve hostname:")

    async def test_dns_timeout(self):
        async def _timeout(awaitable, timeout):
            awaitable.cancel()
            raise TimeoutError

        with (
            patch(f"{MOD}._resolve_hostname", return_value=_addrinfo("93.184.216.34")),
            patch(f"{MOD}.asyncio.wait_for", _timeout),
        ):
            ok, error = await wt._is_url_safe("https://slow.example.com/a")
        assert ok is False
        assert error == "URL validation error: DNS resolution timeout for hostname: slow.example.com"


class TestHtmlToText:
    def test_formats_structure_and_strips_boilerplate(self):
        html = """
        <html><head><style>.x{}</style><script>alert(1)</script></head><body>
        <nav><p>menu</p></nav>
        <h1>Title</h1><h4>Sub</h4><p>Para</p><p>   </p>
        <ul><li>one</li></ul><pre>code()</pre><table><tr><td>cell</td></tr></table>
        <footer><p>foot</p></footer>
        </body></html>
        """
        text = wt._html_to_text(html)

        assert "## Title" in text
        assert "### Sub" in text
        assert "Para" in text
        assert "- one" in text
        assert "```\ncode()\n```" in text
        assert "cell" in text
        assert "menu" not in text
        assert "foot" not in text
        assert "alert" not in text
        assert "\n\n\n" not in text

    def test_truncates_long_content(self):
        text = wt._html_to_text("<p>" + "a" * 100 + "</p>", max_length=10)
        assert text == "a" * 10 + "\n\n[Content truncated...]"


class TestFetchViaJina:
    async def test_success(self):
        cm, client = _jina_client(MagicMock(status_code=200, text="# Markdown"))
        with patch(f"{MOD}.httpx.AsyncClient", return_value=cm):
            result = await wt._fetch_via_jina("https://example.com/a")

        assert result == {
            "url": "https://example.com/a",
            "content": "# Markdown",
            "content_type": "text/markdown",
            "status_code": 200,
            "content_length": 10,
            "is_truncated": False,
            "via_jina": True,
        }
        client.get.assert_awaited_once_with("https://r.jina.ai/https://example.com/a")

    async def test_truncates(self):
        cm, _ = _jina_client(MagicMock(status_code=200, text="x" * 50))
        with patch(f"{MOD}.httpx.AsyncClient", return_value=cm):
            result = await wt._fetch_via_jina("https://example.com/a", max_length=5)

        assert result["is_truncated"] is True
        assert result["content"] == "xxxxx\n\n[Content truncated...]"

    async def test_http_error(self):
        cm, _ = _jina_client(MagicMock(status_code=502, text="bad"))
        with patch(f"{MOD}.httpx.AsyncClient", return_value=cm):
            result = await wt._fetch_via_jina("https://example.com/a")
        assert result == {"url": "https://example.com/a", "error": "HTTP 502 via Jina Reader", "status_code": 502}

    async def test_exception(self):
        cm, _ = _jina_client(side_effect=RuntimeError("down"))
        with patch(f"{MOD}.httpx.AsyncClient", return_value=cm):
            result = await wt._fetch_via_jina("https://example.com/a")
        assert result == {"url": "https://example.com/a", "error": "Jina Reader fetch failed: down"}


class TestDownloadUrlBytesRedirects:
    async def test_follows_relative_redirect(self, safe_url):
        pinned = _PinnedClient(
            [
                _stream_response(is_redirect=True, headers={"location": "/final.png"}),
                _stream_response(headers={"content-type": "image/png"}, chunks=[b"ab", b"cd"]),
            ]
        )
        with patch(f"{MOD}.pinned_client", pinned):
            result = await wt.internal_download_url_bytes("https://example.com/start")

        assert result == {"content": b"abcd", "content_type": "image/png"}
        assert pinned.urls == ["https://example.com/start", "https://example.com/final.png"]
        assert [c.args[0] for c in safe_url.await_args_list] == pinned.urls

    async def test_redirect_without_location(self, safe_url):
        pinned = _PinnedClient([_stream_response(is_redirect=True)])
        with patch(f"{MOD}.pinned_client", pinned):
            result = await wt.internal_download_url_bytes("https://example.com/start")
        assert result == {"error": "Redirect has no destination"}

    async def test_redirect_to_unsupported_scheme(self, safe_url):
        pinned = _PinnedClient([_stream_response(is_redirect=True, headers={"location": "ftp://example.com/f"})])
        with patch(f"{MOD}.pinned_client", pinned):
            result = await wt.internal_download_url_bytes("https://example.com/start")
        assert result == {"error": "Redirect to an unsupported URL scheme"}
        safe_url.assert_awaited_once()

    async def test_too_many_redirects(self, safe_url):
        hops = [_stream_response(is_redirect=True, headers={"location": "/again"}) for _ in range(6)]
        pinned = _PinnedClient(hops)
        with patch(f"{MOD}.pinned_client", pinned):
            result = await wt.internal_download_url_bytes("https://example.com/start")
        assert result == {"error": "Too many redirects"}
        assert len(pinned.urls) == 6

    async def test_connect_error(self, safe_url):
        pinned = _PinnedClient([], enter_exception=httpx.ConnectError("refused"))
        with patch(f"{MOD}.pinned_client", pinned):
            result = await wt.internal_download_url_bytes("https://example.com/start")
        assert result == {"error": "Connection error: refused"}

    async def test_unexpected_error(self, safe_url):
        pinned = _PinnedClient([], enter_exception=RuntimeError("weird"))
        with patch(f"{MOD}.pinned_client", pinned):
            result = await wt.internal_download_url_bytes("https://example.com/start")
        assert result == {"error": "Failed to download URL: weird"}


class TestInternalWebFetch:
    async def test_invalid_url(self):
        assert await wt.internal_web_fetch("file:///etc/passwd") == {
            "error": "Invalid URL. Must start with http:// or https://"
        }

    async def test_blocked_by_ssrf_check(self):
        with patch(f"{MOD}._is_url_safe", AsyncMock(return_value=(False, "Blocked hostname: localhost"))):
            result = await wt.internal_web_fetch("http://localhost/x")
        assert result == {"error": "URL blocked for security: Blocked hostname: localhost"}

    async def test_blocked_by_config_domain_policy(self, safe_url):
        with patch(f"{MOD}.fetch_public_url", new_callable=AsyncMock) as fetch:
            result = await wt.internal_web_fetch("https://sub.evil.com/x", config={"blocked_domains": ["evil.com"]})
        assert result == {"error": "URL blocked by domain policy: sub.evil.com"}
        fetch.assert_not_awaited()

    async def test_use_reader_goes_through_jina(self, safe_url):
        jina_result = {"url": "https://example.com/a", "content": "md", "via_jina": True}
        with (
            patch(f"{MOD}._fetch_via_jina", AsyncMock(return_value=jina_result)) as jina,
            patch(f"{MOD}.fetch_public_url", new_callable=AsyncMock) as fetch,
        ):
            result = await wt.internal_web_fetch("https://example.com/a", use_reader=True, max_length=123)

        assert result == jina_result
        jina.assert_awaited_once_with("https://example.com/a", 123)
        fetch.assert_not_awaited()

    async def test_html_extracts_title_and_text(self, safe_url):
        html = "<html><head><title> My Page </title></head><body><h1>Head</h1><p>Body text</p></body></html>"
        response = _fetch_response(text=html, content_type="text/html; charset=utf-8")
        with patch(f"{MOD}.fetch_public_url", AsyncMock(return_value=response)) as fetch:
            result = await wt.internal_web_fetch("https://example.com/page")

        assert result["title"] == "My Page"
        assert "## Head" in result["content"]
        assert "Body text" in result["content"]
        assert result["status_code"] == 200
        assert result["url"] == "https://example.com/page"
        assert result["content_length"] == len(result["content"])
        assert result["is_truncated"] is False
        assert fetch.await_args.args[0] == "https://example.com/page"
        assert fetch.await_args.kwargs["headers"] == {"User-Agent": wt.USER_AGENT}

    async def test_non_html_is_truncated_raw(self, safe_url):
        response = _fetch_response(text="x" * 40, content_type="application/json")
        with patch(f"{MOD}.fetch_public_url", AsyncMock(return_value=response)):
            result = await wt.internal_web_fetch("https://example.com/data.json", max_length=10)

        assert result["content"] == "x" * 10
        assert result["is_truncated"] is True
        assert "title" not in result

    async def test_html_without_extraction_returns_raw(self, safe_url):
        html = "<html><head><title>T</title></head><body><p>hi</p></body></html>"
        response = _fetch_response(text=html)
        with patch(f"{MOD}.fetch_public_url", AsyncMock(return_value=response)):
            result = await wt.internal_web_fetch("https://example.com/page", extract_text=False)

        assert result["content"] == html
        assert "title" not in result

    async def test_403_falls_back_to_jina(self, safe_url):
        response = _fetch_response(status_code=403, final_url="https://example.com/final")
        jina_result = {"url": "https://example.com/final", "content": "md", "via_jina": True}
        with (
            patch(f"{MOD}.fetch_public_url", AsyncMock(return_value=response)),
            patch(f"{MOD}._fetch_via_jina", AsyncMock(return_value=jina_result)) as jina,
        ):
            result = await wt.internal_web_fetch("https://example.com/page")

        assert result == jina_result
        jina.assert_awaited_once_with("https://example.com/final", wt.MAX_CONTENT_LENGTH)

    async def test_404_without_fallback_returns_error(self, safe_url):
        response = _fetch_response(status_code=404)
        response.reason_phrase = "Not Found"
        with (
            patch(f"{MOD}.fetch_public_url", AsyncMock(return_value=response)),
            patch(f"{MOD}._fetch_via_jina", new_callable=AsyncMock) as jina,
        ):
            result = await wt.internal_web_fetch("https://example.com/page", auto_fallback=False)

        assert result == {"url": "https://example.com/page", "error": "HTTP 404: Not Found", "status_code": 404}
        jina.assert_not_awaited()

    async def test_timeout(self, safe_url):
        with patch(f"{MOD}.fetch_public_url", AsyncMock(side_effect=httpx.TimeoutException("slow"))):
            result = await wt.internal_web_fetch("https://example.com/page")
        assert result == {"url": "https://example.com/page", "error": "Request timed out after 30 seconds"}

    async def test_connect_error(self, safe_url):
        with patch(f"{MOD}.fetch_public_url", AsyncMock(side_effect=httpx.ConnectError("refused"))):
            result = await wt.internal_web_fetch("https://example.com/page")
        assert result == {"url": "https://example.com/page", "error": "Connection error: refused"}

    async def test_unexpected_error(self, safe_url):
        with patch(f"{MOD}.fetch_public_url", AsyncMock(side_effect=RuntimeError("weird"))):
            result = await wt.internal_web_fetch("https://example.com/page")
        assert result == {"url": "https://example.com/page", "error": "Failed to fetch URL: weird"}
