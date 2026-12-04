"""Unit tests for src/core/scraper_client.py."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from src.core import scraper_client as mod
from src.core.scraper_client import ScraperServiceClient, _current_tenant_id, get_scraper_client


def _response(payload):
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.json.return_value = payload
    return resp


@pytest.fixture
def client():
    c = ScraperServiceClient(base_url="http://scraper.test", api_key="k" * 8)
    http = MagicMock()
    http.is_closed = False
    http.post = AsyncMock(return_value=_response({"ok": True}))
    http.aclose = AsyncMock()
    c._client = http
    return c


@pytest.fixture(autouse=True)
def _no_tenant():
    with patch.object(mod, "_current_tenant_id", return_value=None):
        yield


class TestCurrentTenantId:
    def test_returns_string_tenant(self):
        with patch(
            "src.services.agents.runtime_context.get_runtime_context",
            return_value=SimpleNamespace(tenant_id=123),
        ):
            assert _current_tenant_id() == "123"

    def test_no_tenant_on_context(self):
        with patch("src.services.agents.runtime_context.get_runtime_context", return_value=SimpleNamespace()):
            assert _current_tenant_id() is None

    def test_context_lookup_failure_returns_none(self):
        with patch("src.services.agents.runtime_context.get_runtime_context", side_effect=RuntimeError("no ctx")):
            assert _current_tenant_id() is None


class TestHeadersAndClient:
    def test_headers_with_key_and_tenant(self):
        c = ScraperServiceClient(base_url="http://x", api_key="secret")
        with patch.object(mod, "_current_tenant_id", return_value="t-1"):
            assert c._headers() == {"X-Scraper-Key": "secret", "X-Tenant-Id": "t-1"}

    def test_headers_without_key_or_tenant(self):
        c = ScraperServiceClient(base_url="http://x", api_key=None)
        assert c._headers() == {}

    async def test_get_client_creates_and_reuses(self):
        c = ScraperServiceClient(base_url="http://scraper.test", api_key=None)
        first = c._get_client()
        try:
            assert isinstance(first, httpx.AsyncClient)
            assert str(first.base_url).startswith("http://scraper.test")
            assert c._get_client() is first
        finally:
            await c.close()
        assert first.is_closed
        # A closed client is replaced
        second = c._get_client()
        assert second is not first
        await c.close()

    async def test_close_without_client_is_noop(self):
        c = ScraperServiceClient(base_url="http://x", api_key=None)
        await c.close()
        assert c._client is None

    async def test_close_skips_already_closed(self, client):
        client._client.is_closed = True
        await client.close()
        client._client.aclose.assert_not_awaited()


class TestAppStore:
    async def test_scrape_google_play(self, client):
        client._client.post.return_value = _response({"reviews": [{"id": 1}]})
        result = await client.scrape_google_play("com.app", country="gb", lang="fr", count=5)
        assert result == [{"id": 1}]
        client._client.post.assert_awaited_once_with(
            "/v1/scrape/google-play",
            json={"app_id": "com.app", "country": "gb", "lang": "fr", "count": 5},
            headers={"X-Scraper-Key": "k" * 8},
            timeout=180.0,
        )

    async def test_scrape_apple(self, client):
        client._client.post.return_value = _response({"reviews": [{"id": 2}]})
        result = await client.scrape_apple("123", count=7)
        assert result == [{"id": 2}]
        args, kwargs = client._client.post.call_args
        assert args == ("/v1/scrape/apple",)
        assert kwargs["json"] == {"app_id": "123", "country": "us", "count": 7}

    async def test_scrape_raises_on_http_error(self, client):
        resp = _response({})
        resp.raise_for_status.side_effect = httpx.HTTPStatusError("boom", request=MagicMock(), response=MagicMock())
        client._client.post.return_value = resp
        with pytest.raises(httpx.HTTPStatusError):
            await client.scrape_apple("123")


class TestBrowserHelper:
    async def test_browser_returns_json(self, client):
        result = await client._browser("/v1/browser/x", {"a": 1}, timeout=5.0)
        assert result == {"ok": True}
        client._client.post.assert_awaited_once_with(
            "/v1/browser/x", json={"a": 1}, headers={"X-Scraper-Key": "k" * 8}, timeout=5.0
        )

    async def test_browser_logs_and_reraises(self, client):
        client._client.post.side_effect = httpx.ConnectError("down")
        with patch.object(mod.logger, "error") as log_error, pytest.raises(httpx.ConnectError):
            await client._browser("/v1/browser/x", {})
        log_error.assert_called_once()


# (method name, args, kwargs, expected path, expected payload, expected timeout)
_SID = {"session_id": "s1"}
BROWSER_CASES = [
    (
        "browser_render_html",
        ("<p>hi</p>",),
        {"session_id": "s1"},
        "/v1/browser/render-html",
        {"html": "<p>hi</p>", "session_id": "s1", "viewport_width": 1200, "viewport_height": 900},
        30.0,
    ),
    (
        "browser_navigate",
        ("http://a",),
        {"session_id": "s1", "wait": 1},
        "/v1/browser/navigate",
        {"url": "http://a", "session_id": "s1", "wait": 1},
        60.0,
    ),
    ("browser_snapshot", (), {"session_id": "s1", "x": 1}, "/v1/browser/snapshot", {**_SID, "x": 1}, 60.0),
    ("browser_screenshot", (), _SID, "/v1/browser/screenshot", _SID, 60.0),
    (
        "browser_fast_snapshot",
        (),
        {"session_id": "s1", "page_id": "p"},
        "/v1/browser/fast-snapshot",
        {"session_id": "s1", "page_id": "p"},
        60.0,
    ),
    (
        "browser_fast_act",
        ({"kind": "click"},),
        {"session_id": "s1", "text": "t"},
        "/v1/browser/fast-act",
        {
            "session_id": "s1",
            "page_id": None,
            "action": {"kind": "click"},
            "text": "t",
            "page_key": None,
            "guards": {},
            "marker": None,
            "frame_data": {},
            "files": [],
        },
        60.0,
    ),
    ("browser_pdf", (), _SID, "/v1/browser/pdf", _SID, 60.0),
    ("browser_click", ("e1",), _SID, "/v1/browser/click", {"ref": "e1", **_SID}, 60.0),
    ("browser_fill", ("e1", "txt"), _SID, "/v1/browser/fill", {"ref": "e1", "text": "txt", **_SID}, 60.0),
    ("browser_type", ("e1", "txt"), _SID, "/v1/browser/type", {"ref": "e1", "text": "txt", **_SID}, 60.0),
    ("browser_fill_form", ([{"ref": "a"}],), _SID, "/v1/browser/fill-form", {"fields": [{"ref": "a"}], **_SID}, 60.0),
    ("browser_select", ("e1", ["v"]), _SID, "/v1/browser/select", {"ref": "e1", "values": ["v"], **_SID}, 60.0),
    ("browser_check", ("e1",), _SID, "/v1/browser/check", {"ref": "e1", **_SID}, 60.0),
    ("browser_press", ("Enter",), _SID, "/v1/browser/press", {"key": "Enter", **_SID}, 60.0),
    ("browser_hover", ("e1",), _SID, "/v1/browser/hover", {"ref": "e1", **_SID}, 60.0),
    (
        "browser_drag",
        ("a", "b"),
        _SID,
        "/v1/browser/drag",
        {"source_ref": "a", "target_ref": "b", **_SID},
        60.0,
    ),
    ("browser_scroll_into_view", ("e1",), _SID, "/v1/browser/scroll-into-view", {"ref": "e1", **_SID}, 60.0),
    ("browser_evaluate", ("1+1",), _SID, "/v1/browser/evaluate", {"expression": "1+1", **_SID}, 60.0),
    ("browser_wait", (), {"session_id": "s1", "ms": 5}, "/v1/browser/wait", {**_SID, "ms": 5}, 120.0),
    ("browser_wait_for_new_page", (), _SID, "/v1/browser/wait-for-new-page", _SID, 30.0),
    ("browser_get_cookies", (), _SID, "/v1/browser/get-cookies", _SID, 60.0),
    ("browser_set_cookies", ([{"n": "v"}],), _SID, "/v1/browser/set-cookies", {"cookies": [{"n": "v"}], **_SID}, 60.0),
    ("browser_clear_cookies", (), _SID, "/v1/browser/clear-cookies", _SID, 60.0),
    ("browser_get_storage", (), _SID, "/v1/browser/get-storage", _SID, 60.0),
    ("browser_set_storage", (), {"session_id": "s1", "k": "v"}, "/v1/browser/set-storage", {**_SID, "k": "v"}, 60.0),
    ("browser_clear_storage", (), _SID, "/v1/browser/clear-storage", _SID, 60.0),
    ("browser_new_page", (), _SID, "/v1/browser/new-page", _SID, 60.0),
    ("browser_close_page", ("p1",), _SID, "/v1/browser/close-page", {"page_id": "p1", **_SID}, 60.0),
    ("browser_list_pages", (), _SID, "/v1/browser/list-pages", _SID, 60.0),
    ("browser_list_frames", (), _SID, "/v1/browser/list-frames", _SID, 60.0),
    ("browser_close_session", (), _SID, "/v1/browser/close-session", _SID, 60.0),
    ("browser_resize", (800, 600), _SID, "/v1/browser/resize", {"width": 800, "height": 600, **_SID}, 60.0),
    ("browser_handle_dialog", (), _SID, "/v1/browser/handle-dialog", _SID, 60.0),
    (
        "browser_upload_file",
        ("f1", [{"name": "a.txt"}]),
        _SID,
        "/v1/browser/upload-file",
        {"file_ref": "f1", "files": [{"name": "a.txt"}], **_SID},
        60.0,
    ),
    ("browser_get_console", (), _SID, "/v1/browser/get-console", _SID, 60.0),
    ("browser_get_errors", (), _SID, "/v1/browser/get-errors", _SID, 60.0),
    ("browser_get_network_requests", (), _SID, "/v1/browser/get-network", _SID, 60.0),
    ("browser_set_offline", (True,), _SID, "/v1/browser/set-offline", {"offline": True, **_SID}, 60.0),
    (
        "browser_set_extra_headers",
        ({"X-A": "1"},),
        _SID,
        "/v1/browser/set-extra-headers",
        {"headers": {"X-A": "1"}, **_SID},
        60.0,
    ),
    (
        "browser_set_http_credentials",
        ("u", "p"),
        _SID,
        "/v1/browser/set-http-credentials",
        {"username": "u", "password": "p", **_SID},
        60.0,
    ),
    ("browser_focus_page", (), _SID, "/v1/browser/focus-page", _SID, 60.0),
    (
        "browser_simple_navigate",
        ("http://a",),
        {},
        "/v1/browser/simple-navigate",
        {"url": "http://a", "wait_for": "domcontentloaded"},
        60.0,
    ),
    ("browser_extract_links", ("http://a",), {}, "/v1/browser/extract-links", {"url": "http://a"}, 60.0),
    (
        "browser_extract_structured_data",
        ("http://a", ".c"),
        {},
        "/v1/browser/extract-structured-data",
        {"url": "http://a", "selector": ".c"},
        60.0,
    ),
    (
        "browser_check_element_exists",
        ("http://a", ".c"),
        {},
        "/v1/browser/check-element-exists",
        {"url": "http://a", "selector": ".c"},
        60.0,
    ),
    (
        "browser_set_country",
        ("DE",),
        {"session_id": "s1", "proxy_url": "http://p"},
        "/v1/browser/set-country",
        {
            "country_code": "DE",
            "session_id": "s1",
            "apply_to_existing": True,
            "proxy_url": "http://p",
            "custom_latitude": None,
            "custom_longitude": None,
            "custom_timezone": None,
            "custom_locale": None,
        },
        60.0,
    ),
    (
        "browser_set_geolocation",
        (1.5, 2.5),
        _SID,
        "/v1/browser/set-geolocation",
        {"latitude": 1.5, "longitude": 2.5, "accuracy": 100, "session_id": "s1"},
        60.0,
    ),
    ("browser_get_location", (), _SID, "/v1/browser/get-location", _SID, 60.0),
    ("browser_set_proxy", ("http://p",), _SID, "/v1/browser/set-proxy", {"proxy_url": "http://p", **_SID}, 60.0),
    ("browser_clear_proxy", (), _SID, "/v1/browser/clear-proxy", _SID, 60.0),
]


@pytest.mark.parametrize(("method", "args", "kwargs", "path", "payload", "timeout"), BROWSER_CASES)
async def test_browser_method_posts_expected_payload(client, method, args, kwargs, path, payload, timeout):
    result = await getattr(client, method)(*args, **kwargs)
    assert result == {"ok": True}
    client._client.post.assert_awaited_once_with(
        path, json=payload, headers={"X-Scraper-Key": "k" * 8}, timeout=timeout
    )


async def test_browser_fast_act_passes_optional_fields(client):
    await client.browser_fast_act(
        {"kind": "upload"},
        page_id="p1",
        page_key="pk",
        guards={"g": 1},
        marker="m",
        frame_data={"f": 1},
        files=[{"name": "a"}],
    )
    payload = client._client.post.call_args.kwargs["json"]
    assert payload["guards"] == {"g": 1}
    assert payload["frame_data"] == {"f": 1}
    assert payload["files"] == [{"name": "a"}]
    assert payload["page_id"] == "p1"
    assert payload["page_key"] == "pk"
    assert payload["marker"] == "m"
    assert payload["session_id"] == "default"


def test_get_scraper_client_is_singleton(monkeypatch):
    monkeypatch.setattr(mod, "_scraper_client", None)
    first = get_scraper_client()
    assert isinstance(first, ScraperServiceClient)
    assert get_scraper_client() is first
