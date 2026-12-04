"""SSRF guard, auth fail-closed and per-tenant session cap (fakes only; no browser, no network).

Run with: python -m unittest test_ssrf_guard -v
"""

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import app as scraper_app
import browser_session
from browser_session import BLOCKED_ADDRESS_ERROR, BrowserSession, NetworkGuard, _ip_blocked

PUBLIC = "93.184.216.34"


def _fake_dns(hostname, *args, **kwargs):
    table = {"public.example": PUBLIC, "internal.example": "10.0.0.7", "rebind.example": PUBLIC}
    if hostname not in table:
        raise OSError("unknown host")
    return [(None, None, None, None, (table[hostname], 0))]


class _FakeFrame:
    def __init__(self, url, page=None):
        self.url = url
        self.page = page


class _FakePage:
    def __init__(self, url="https://public.example/", frame_urls=()):
        self.url = url
        self.frames = [_FakeFrame(url, self), *[_FakeFrame(u, self) for u in frame_urls]]
        self.closed = False
        self.goto = AsyncMock(side_effect=self._goto)
        self.handlers = {}

    async def _goto(self, url, **kwargs):
        self.url = url
        self.frames = [_FakeFrame(url, self)]

    def on(self, event, handler):
        self.handlers[event] = handler

    def is_closed(self):
        return self.closed

    async def close(self):
        self.closed = True


def _request(page, url, redirected_from=None):
    request = MagicMock()
    request.url = url
    request.redirected_from = redirected_from
    request.frame = _FakeFrame(url, page)
    return request


def _response(page, url, ip):
    response = MagicMock()
    response.request = _request(page, url)
    response.server_addr = AsyncMock(return_value={"ipAddress": ip, "port": 80} if ip else None)
    return response


@patch.object(browser_session.socket, "getaddrinfo", _fake_dns)
@patch.object(scraper_app.socket, "getaddrinfo", _fake_dns)
class TestNetworkGuard(unittest.IsolatedAsyncioTestCase):
    def test_ip_classification(self):
        for ip in ("127.0.0.1", "10.1.2.3", "169.254.169.254", "192.168.1.1", "::1", "::ffff:127.0.0.1",
                   "::ffff:169.254.169.254", "fd00::1", "[fe80::1]", "0.0.0.0", "not-an-ip"):
            self.assertTrue(_ip_blocked(ip), ip)
        for ip in (PUBLIC, "2606:2800:220:1::1"):
            self.assertFalse(_ip_blocked(ip), ip)

    async def test_response_from_private_ip_closes_the_page(self):
        """DNS rebinding: the URL looked public, Chromium connected to an internal address."""
        page = _FakePage("https://rebind.example/")
        guard = NetworkGuard()
        guard.attach(page)
        page.handlers["response"](_response(page, "https://rebind.example/", "169.254.169.254"))
        self.assertEqual(await scraper_app.page_block_reason(page, guard), BLOCKED_ADDRESS_ERROR)
        self.assertTrue(page.closed)

    async def test_redirect_hop_to_internal_url_closes_the_page(self):
        page = _FakePage("https://public.example/")
        guard = NetworkGuard()
        guard.attach(page)
        first = _request(page, "https://public.example/go")
        page.handlers["request"](_request(page, "http://internal.example/admin", redirected_from=first))
        await guard.drain()
        self.assertTrue(page.closed)
        self.assertEqual(guard.violation_for(page), BLOCKED_ADDRESS_ERROR)

    async def test_public_traffic_is_left_alone(self):
        page = _FakePage("https://public.example/")
        guard = NetworkGuard()
        guard.attach(page)
        first = _request(page, "http://public.example/")
        page.handlers["request"](_request(page, "https://public.example/", redirected_from=first))
        page.handlers["request"](_request(page, "http://internal.example/pixel"))  # route() aborts this one
        page.handlers["response"](_response(page, "https://public.example/", PUBLIC))
        page.handlers["response"](_response(page, "https://public.example/cached", None))
        self.assertIsNone(await scraper_app.page_block_reason(page, guard))
        self.assertFalse(page.closed)

    async def test_final_url_and_frames_are_checked_after_load(self):
        redirected = _FakePage("http://internal.example/secret")
        self.assertEqual(await scraper_app.page_block_reason(redirected), BLOCKED_ADDRESS_ERROR)
        framed = _FakePage("https://public.example/", frame_urls=["http://127.0.0.1:8080/admin"])
        self.assertEqual(await scraper_app.page_block_reason(framed), BLOCKED_ADDRESS_ERROR)
        metadata = _FakePage("https://public.example/", frame_urls=["http://169.254.169.254/latest/meta-data/"])
        self.assertEqual(await scraper_app.page_block_reason(metadata), BLOCKED_ADDRESS_ERROR)
        harmless = _FakePage(
            "https://public.example/", frame_urls=["about:blank", "", "chrome-error://chromewebdata/", "about:srcdoc"]
        )
        self.assertIsNone(await scraper_app.page_block_reason(harmless))

    async def test_ensure_page_allowed_blanks_the_page_and_raises(self):
        page = _FakePage("https://public.example/", frame_urls=["http://10.0.0.7/"])
        with self.assertRaises(PermissionError):
            await scraper_app._ensure_page_allowed(page)
        self.assertEqual(page.url, "about:blank")

    async def _session_endpoint(self, endpoint, request, page):
        session = MagicMock()
        session.guard = NetworkGuard()
        session.get_page = AsyncMock(return_value=page)
        session.current_page_id = "page_1"
        session.get_page_state = MagicMock(return_value=MagicMock())
        with patch.object(BrowserSession, "get_or_create", AsyncMock(return_value=session)):
            return await endpoint(request)

    async def test_session_endpoints_refuse_to_read_an_internal_page(self):
        cases = [
            (scraper_app.browser_evaluate, scraper_app.EvaluateRequest(expression="document.body.innerText")),
            (scraper_app.browser_snapshot, scraper_app.SnapshotRequest()),
            (scraper_app.browser_fast_snapshot, scraper_app.FastSnapshotRequest()),
            (scraper_app.browser_screenshot, scraper_app.ScreenshotRequest()),
            (scraper_app.browser_pdf, scraper_app.PdfRequest()),
        ]
        for endpoint, request in cases:
            page = _FakePage("https://public.example/", frame_urls=["http://internal.example/"])
            page.evaluate = AsyncMock(return_value="SECRET")
            page.screenshot = AsyncMock(return_value=b"SECRET")
            page.pdf = AsyncMock(return_value=b"SECRET")
            result = await self._session_endpoint(endpoint, request, page)
            self.assertFalse(result["success"], endpoint.__name__)
            self.assertEqual(result["error"], BLOCKED_ADDRESS_ERROR)
            self.assertNotIn("SECRET", str(result))
            page.evaluate.assert_not_called()
            page.screenshot.assert_not_called()
            page.pdf.assert_not_called()

    async def test_evaluate_result_is_dropped_if_the_page_moved_during_the_call(self):
        page = _FakePage("https://public.example/")

        async def evaluate(_expression):
            page.url = "http://internal.example/secret"  # e.g. location.href = ... followed by a redirect
            page.frames = [_FakeFrame(page.url, page)]
            return "SECRET"

        page.evaluate = evaluate
        result = await self._session_endpoint(
            scraper_app.browser_evaluate, scraper_app.EvaluateRequest(expression="x"), page
        )
        self.assertFalse(result["success"])
        self.assertNotIn("SECRET", str(result))

    async def test_navigate_reports_blocked_redirect_target(self):
        page = _FakePage("about:blank")

        async def goto(url, **kwargs):
            page.url = "http://internal.example/after-redirect"
            page.frames = [_FakeFrame(page.url, page)]
            return MagicMock(status=200)

        page.goto = AsyncMock(side_effect=goto)
        page.title = AsyncMock(return_value="t")
        result = await self._session_endpoint(
            scraper_app.browser_navigate, scraper_app.NavigateRequest(url="https://public.example/go"), page
        )
        self.assertFalse(result["success"])
        self.assertEqual(result["error"], BLOCKED_ADDRESS_ERROR)


class TestAuthFailsClosed(unittest.IsolatedAsyncioTestCase):
    async def _call(self, headers=None, path="/v1/browser/list-pages"):
        request = MagicMock()
        request.url.path = path
        request.headers = headers or {}
        call_next = AsyncMock(return_value="NEXT")
        response = await scraper_app.require_scraper_key(request, call_next)
        return response, call_next

    async def test_missing_key_configuration_rejects_requests(self):
        with patch.object(scraper_app, "SCRAPER_API_KEY", None), patch.object(
            scraper_app, "SCRAPER_ALLOW_UNAUTHENTICATED", False
        ):
            response, call_next = await self._call()
            self.assertEqual(response.status_code, 503)
            call_next.assert_not_called()
            health, _ = await self._call(path="/health")
            self.assertEqual(health, "NEXT")

    async def test_explicit_dev_flag_allows_unauthenticated(self):
        with patch.object(scraper_app, "SCRAPER_API_KEY", None), patch.object(
            scraper_app, "SCRAPER_ALLOW_UNAUTHENTICATED", True
        ):
            response, _ = await self._call()
            self.assertEqual(response, "NEXT")

    async def test_key_is_required_when_configured(self):
        with patch.object(scraper_app, "SCRAPER_API_KEY", "dev-scraper-key"):
            wrong, call_next = await self._call({"X-Scraper-Key": "nope"})
            self.assertEqual(wrong.status_code, 401)
            call_next.assert_not_called()
            missing, _ = await self._call({})
            self.assertEqual(missing.status_code, 401)
            ok, _ = await self._call({"X-Scraper-Key": "dev-scraper-key"})
            self.assertEqual(ok, "NEXT")
            bad_tenant, _ = await self._call({"X-Scraper-Key": "dev-scraper-key", "X-Tenant-Id": "../x y"})
            self.assertEqual(bad_tenant.status_code, 400)


class TestPerTenantSessionCap(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        BrowserSession._instances = {}
        self._init = patch.object(BrowserSession, "_initialize", AsyncMock())
        self._init.start()
        self.addCleanup(self._init.stop)
        self.addCleanup(lambda: setattr(BrowserSession, "_instances", {}))

    async def _create(self, tenant, session_id):
        token = browser_session.current_tenant.set(tenant)
        try:
            return await BrowserSession.get_or_create(session_id)
        finally:
            browser_session.current_tenant.reset(token)

    async def test_tenant_is_capped_and_other_tenants_are_unaffected(self):
        cap = browser_session.MAX_SESSIONS_PER_TENANT
        self.assertEqual(cap, 5)
        for i in range(cap):
            await self._create("tenant-a", f"label-{i}")
        with self.assertRaises(RuntimeError) as ctx:
            await self._create("tenant-a", "one-too-many")
        self.assertIn("tenant", str(ctx.exception))
        # Re-using an existing label is not a new session.
        await self._create("tenant-a", "label-0")
        await self._create("tenant-b", "label-0")
        self.assertEqual(len(BrowserSession._instances), cap + 1)

    async def test_same_label_is_isolated_between_tenants(self):
        a = await self._create("tenant-a", "default")
        b = await self._create("tenant-b", "default")
        legacy = await self._create(None, "default")
        self.assertIsNot(a, b)
        self.assertIsNot(a, legacy)
        self.assertIs(a, await self._create("tenant-a", "default"))

        token = browser_session.current_tenant.set("tenant-b")
        try:
            with patch.object(BrowserSession, "_cleanup", AsyncMock()):
                await BrowserSession.close_session("default")
        finally:
            browser_session.current_tenant.reset(token)
        self.assertIs(a, await self._create("tenant-a", "default"))
        self.assertIsNot(b, await self._create("tenant-b", "default"))


if __name__ == "__main__":
    unittest.main()
