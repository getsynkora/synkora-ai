"""Additional coverage tests for browser_tools (scraper delegation and string wrappers)."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.internal_tools import browser_tools
from src.services.agents.internal_tools.browser_tools import BrowserTools

SCRAPER = "src.core.scraper_client.get_scraper_client"


@pytest.fixture
def scraper():
    client = MagicMock()
    client.browser_simple_navigate = AsyncMock(return_value={"success": True, "title": "T", "text_content": "body"})
    client.browser_extract_links = AsyncMock(
        return_value={"success": True, "count": 1, "links": [{"text": "Home", "href": "https://e.com/"}]}
    )
    client.browser_extract_structured_data = AsyncMock(
        return_value={"success": True, "count": 2, "data": [{"text": "a"}, {"text": "b"}]}
    )
    client.browser_check_element_exists = AsyncMock(return_value={"success": True, "exists": True, "text": "hi"})
    with patch(SCRAPER, return_value=client), patch.object(BrowserTools, "_is_url_allowed", return_value=True):
        yield client


class TestUrlAllowed:
    def test_exception_during_parse_returns_false(self):
        with patch("src.services.agents.internal_tools.browser_tools.urlparse", side_effect=ValueError("bad")):
            assert BrowserTools._is_url_allowed("http://x") is False


class TestDelegation:
    async def test_navigate_delegates(self, scraper):
        result = await BrowserTools.navigate_to_url("https://e.com", wait_for="load")
        assert result["title"] == "T"
        scraper.browser_simple_navigate.assert_awaited_once_with(url="https://e.com", wait_for="load")

    async def test_extract_links_delegates(self, scraper):
        result = await BrowserTools.extract_links("https://e.com")
        assert result["count"] == 1
        scraper.browser_extract_links.assert_awaited_once_with(url="https://e.com")

    async def test_extract_structured_data_delegates(self, scraper):
        result = await BrowserTools.extract_structured_data("https://e.com", "h1")
        assert result["count"] == 2
        scraper.browser_extract_structured_data.assert_awaited_once_with(url="https://e.com", selector="h1")

    async def test_check_element_exists_delegates(self, scraper):
        result = await BrowserTools.check_element_exists("https://e.com", "#a")
        assert result["exists"] is True
        scraper.browser_check_element_exists.assert_awaited_once_with(url="https://e.com", selector="#a")


class TestStringWrappers:
    async def test_navigate_success(self, scraper):
        assert await browser_tools.navigate_to_url("https://e.com") == "Page Title: T\n\nContent:\nbody"

    async def test_navigate_error(self):
        with patch.object(BrowserTools, "_is_url_allowed", return_value=False):
            assert await browser_tools.navigate_to_url("ftp://e.com") == "Error: URL not allowed: ftp://e.com"

    async def test_extract_links_success(self, scraper):
        assert await browser_tools.extract_links("https://e.com") == "Found 1 links:\n- Home: https://e.com/"

    async def test_extract_links_error_default_message(self, scraper):
        scraper.browser_extract_links.return_value = {"success": False}
        assert await browser_tools.extract_links("https://e.com") == "Error: Unknown error"

    async def test_extract_structured_data_success(self, scraper):
        out = await browser_tools.extract_structured_data("https://e.com", "li")
        assert out == "Found 2 elements matching 'li':\n- a\n- b"

    async def test_extract_structured_data_error(self, scraper):
        scraper.browser_extract_structured_data.return_value = {"success": False, "error": "timeout"}
        assert await browser_tools.extract_structured_data("https://e.com", "li") == "Error: timeout"

    async def test_check_element_exists_true(self, scraper):
        assert await browser_tools.check_element_exists("https://e.com", "#a") == "Element '#a' exists. Text: hi"

    async def test_check_element_missing(self, scraper):
        scraper.browser_check_element_exists.return_value = {"success": True, "exists": False}
        out = await browser_tools.check_element_exists("https://e.com", "#a")
        assert out == "Element '#a' does not exist on the page."

    async def test_check_element_error(self, scraper):
        scraper.browser_check_element_exists.return_value = {"success": False, "error": "nav failed"}
        assert await browser_tools.check_element_exists("https://e.com", "#a") == "Error: nav failed"
