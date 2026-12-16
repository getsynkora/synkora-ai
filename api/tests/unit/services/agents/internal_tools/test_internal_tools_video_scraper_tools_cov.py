"""Unit tests for the video scraper tool."""

import io
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from bs4 import BeautifulSoup
from PIL import Image

from src.services.agents.internal_tools import video_scraper_tools as mod

IS_SAFE = "src.services.agents.internal_tools.web_tools._is_url_safe"

PAGE = """
<html><head>
<title>Fallback Title</title>
<meta property="og:title" content="  Acme Widget  ">
<meta property="og:description" content=" The best widget ">
<meta property="og:image" content="/img/hero.png">
</head><body>
<h1>Heading</h1>
<ul><li>Lasts for a very long time</li><li>short</li><li>Works in every weather</li>
<li>Third long benefit here</li><li>Fourth long benefit here</li></ul>
<ul><li>Second list benefit one</li><li>Second list benefit two</li><li>Second list benefit three</li></ul>
<ul><li>Never reached benefit item</li></ul>
<a href="/x">Go</a><button>Buy now today</button>
</body></html>
"""


def _soup(html):
    return BeautifulSoup(html, "html.parser")


def _response(status=200, text="", headers=None):
    return SimpleNamespace(status_code=status, text=text, headers=headers or {})


def _client(*responses, error=None):
    client = MagicMock()
    client.get = AsyncMock(side_effect=error or list(responses))
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=client)
    cm.__aexit__ = AsyncMock(return_value=False)
    return client, cm


class TestExtractors:
    def test_title_prefers_og(self):
        assert mod._extract_title(_soup(PAGE)) == "Acme Widget"

    def test_title_falls_back_to_title_tag_then_h1_then_empty(self):
        assert mod._extract_title(_soup("<title> T </title><h1>H</h1>")) == "T"
        assert mod._extract_title(_soup("<h1> H </h1>")) == "H"
        assert mod._extract_title(_soup("<p>x</p>")) == ""

    def test_description(self):
        assert mod._extract_description(_soup(PAGE)) == "The best widget"
        assert mod._extract_description(_soup('<meta name="description" content=" plain ">')) == "plain"
        assert mod._extract_description(_soup("<p>x</p>")) == ""

    def test_benefits_takes_three_per_list_up_to_six(self):
        assert mod._extract_benefits(_soup(PAGE)) == [
            "Lasts for a very long time",
            "Works in every weather",
            "Third long benefit here",
            "Second list benefit one",
            "Second list benefit two",
            "Second list benefit three",
        ]
        assert mod._extract_benefits(_soup("<p>none</p>")) == []

    def test_cta(self):
        assert mod._extract_cta(_soup(PAGE)) == "Buy now today"
        assert mod._extract_cta(_soup("<a>Get</a><a>About us</a>")) == "Learn more"

    def test_hero_image(self):
        assert mod._extract_hero_image(_soup(PAGE), "https://acme.test/p") == "https://acme.test/img/hero.png"
        absolute = '<meta property="og:image" content="https://cdn.test/a.png">'
        assert mod._extract_hero_image(_soup(absolute), "https://acme.test") == "https://cdn.test/a.png"
        assert mod._extract_hero_image(_soup("<p>x</p>"), "https://acme.test") is None


class TestFetchHtml:
    """The page is fetched through fetch_public_url, which checks and pins every hop."""

    async def test_success_truncates(self, monkeypatch):
        monkeypatch.setattr(mod, "_MAX_CONTENT_BYTES", 5)
        with patch.object(mod, "fetch_public_url", AsyncMock(return_value=_response(200, "abcdefghij"))) as fetch:
            assert await mod._fetch_html("https://acme.test") == "abcde"
        fetch.assert_awaited_once_with("https://acme.test", timeout=30, headers={"User-Agent": mod._USER_AGENT})

    async def test_does_not_open_its_own_http_client(self):
        with (
            patch.object(mod, "fetch_public_url", AsyncMock(return_value=_response(200, "ok"))),
            patch.object(mod.httpx, "AsyncClient") as plain_client,
        ):
            assert await mod._fetch_html("https://acme.test") == "ok"
        plain_client.assert_not_called()

    async def test_non_200(self):
        with patch.object(mod, "fetch_public_url", AsyncMock(return_value=_response(403))):
            result = await mod._fetch_html("https://acme.test")
        assert result["success"] is False
        assert result["error"].startswith("HTTP 403.")

    async def test_refused_destination_or_redirect(self):
        refused = ValueError("Private MCP destinations require the deployment's explicit hostname allowlist")
        with patch.object(mod, "fetch_public_url", AsyncMock(side_effect=refused)):
            result = await mod._fetch_html("https://acme.test/old")
        assert result == {"success": False, "error": f"Failed to fetch URL: {refused}"}

    @pytest.mark.parametrize("error", [httpx.TimeoutException("slow"), TimeoutError()])
    async def test_timeout(self, error):
        with patch.object(mod, "fetch_public_url", AsyncMock(side_effect=error)):
            result = await mod._fetch_html("https://acme.test")
        assert result == {"success": False, "error": "Request timed out. Try a direct product page URL."}

    async def test_generic_error(self):
        with patch.object(mod, "fetch_public_url", AsyncMock(side_effect=RuntimeError("dns"))):
            result = await mod._fetch_html("https://acme.test")
        assert result == {"success": False, "error": "Failed to fetch URL: dns"}


class TestDominantColor:
    async def test_returns_bucketed_hex(self):
        buf = io.BytesIO()
        Image.new("RGB", (10, 10), (200, 100, 40)).save(buf, format="PNG")
        resp = SimpleNamespace(status_code=200, content=buf.getvalue())
        with patch.object(mod, "fetch_public_url", AsyncMock(return_value=resp)) as fetch:
            assert await mod._extract_dominant_color("https://cdn.test/a.png") == "#C06020"
        fetch.assert_awaited_once_with("https://cdn.test/a.png", timeout=10)

    async def test_non_200_returns_none(self):
        resp = SimpleNamespace(status_code=404, content=b"")
        with patch.object(mod, "fetch_public_url", AsyncMock(return_value=resp)):
            assert await mod._extract_dominant_color("https://cdn.test/a.png") is None

    async def test_invalid_image_returns_none(self):
        resp = SimpleNamespace(status_code=200, content=b"not an image")
        with patch.object(mod, "fetch_public_url", AsyncMock(return_value=resp)):
            assert await mod._extract_dominant_color("https://cdn.test/a.png") is None


class TestScrape:
    async def test_unsafe_url(self):
        with patch(IS_SAFE, AsyncMock(return_value=(False, "blocked host"))):
            result = await mod.internal_scrape_website_for_video("http://localhost")
        assert result == {"success": False, "error": "URL not allowed: blocked host"}

    async def test_fetch_error_passthrough(self):
        err = {"success": False, "error": "HTTP 500."}
        with (
            patch(IS_SAFE, AsyncMock(return_value=(True, None))),
            patch.object(mod, "_fetch_html", AsyncMock(return_value=err)),
        ):
            assert await mod.internal_scrape_website_for_video("https://acme.test") is err

    async def test_success_with_hero_image(self):
        with (
            patch(IS_SAFE, AsyncMock(return_value=(True, None))),
            patch.object(mod, "_fetch_html", AsyncMock(return_value=PAGE)),
            patch.object(mod, "_extract_dominant_color", AsyncMock(return_value="#112233")) as color,
        ):
            result = await mod.internal_scrape_website_for_video("https://acme.test/p")

        color.assert_awaited_once_with("https://acme.test/img/hero.png")
        assert result["success"] is True
        assert result["url"] == "https://acme.test/p"
        assert result["title"] == "Acme Widget"
        assert result["description"] == "The best widget"
        assert len(result["benefits"]) == 6
        assert result["cta"] == "Buy now today"
        assert result["brand_color"] == "#112233"
        assert result["hero_image_url"] == "https://acme.test/img/hero.png"

    async def test_success_color_extraction_failed_uses_default(self):
        with (
            patch(IS_SAFE, AsyncMock(return_value=(True, None))),
            patch.object(mod, "_fetch_html", AsyncMock(return_value=PAGE)),
            patch.object(mod, "_extract_dominant_color", AsyncMock(return_value=None)),
        ):
            result = await mod.internal_scrape_website_for_video("https://acme.test/p")
        assert result["brand_color"] == "#1A1A2E"

    async def test_success_minimal_page_defaults(self):
        with (
            patch(IS_SAFE, AsyncMock(return_value=(True, None))),
            patch.object(mod, "_fetch_html", AsyncMock(return_value="<p>hi</p>")),
            patch.object(mod, "_extract_dominant_color", AsyncMock()) as color,
        ):
            result = await mod.internal_scrape_website_for_video("https://acme.test/p")

        color.assert_not_awaited()
        assert result == {
            "success": True,
            "url": "https://acme.test/p",
            "title": "acme.test",
            "description": "",
            "benefits": [],
            "cta": "Learn more",
            "brand_color": "#1A1A2E",
            "hero_image_url": None,
        }
