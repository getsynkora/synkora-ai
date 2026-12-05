"""Coverage tests for browser_geolocation (country data helpers and scraper proxies)."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.internal_tools import browser_geolocation as geo

MOD = "src.services.agents.internal_tools.browser_geolocation"


@pytest.fixture
def scraper():
    client = MagicMock()
    for name in (
        "browser_set_country",
        "browser_set_geolocation",
        "browser_get_location",
        "browser_set_proxy",
        "browser_clear_proxy",
    ):
        setattr(client, name, AsyncMock(return_value={"success": True, "via": name}))
    with patch(f"{MOD}._scraper", return_value=client):
        yield client


class TestScraperAccessor:
    def test_returns_shared_scraper_client(self):
        sentinel = object()
        with patch("src.core.scraper_client.get_scraper_client", return_value=sentinel):
            assert geo._scraper() is sentinel


class TestCountryHelpers:
    def test_get_country_config_is_case_insensitive(self):
        country = geo.get_country_config("am")
        assert country is not None
        assert country.name == "Armenia"
        assert country.timezone == "Asia/Yerevan"

    def test_get_country_config_unknown(self):
        assert geo.get_country_config("ZZ") is None

    def test_list_supported_countries(self):
        countries = geo.list_supported_countries()
        assert len(countries) == len(geo.COUNTRY_DATA)
        assert {"code": "AM", "name": "Armenia", "timezone": "Asia/Yerevan"} in countries

    def test_accept_language_default(self):
        assert geo.build_accept_language_header([]) == "en-US,en;q=0.9"

    def test_accept_language_quality_decreases(self):
        assert geo.build_accept_language_header(["hy", "ru", "en"]) == "hy,ru;q=0.9,en;q=0.8"

    def test_accept_language_quality_floor(self):
        header = geo.build_accept_language_header([f"l{i}" for i in range(12)])
        assert header.split(",")[-1] == "l11;q=0.1"

    def test_user_agent_default_and_override(self):
        assert "Chrome/" in geo.get_country_user_agent("AM")
        assert geo.get_country_user_agent("AM", base_user_agent="Custom/1.0") == "Custom/1.0"


class TestParseProxyUrl:
    def test_without_credentials(self):
        assert geo.parse_proxy_url("http://proxy.example.com:8080") == {"server": "http://proxy.example.com:8080"}

    def test_with_credentials(self):
        assert geo.parse_proxy_url("socks5://user:pass@proxy.example.com:1080") == {
            "server": "socks5://proxy.example.com:1080",
            "username": "user",
            "password": "pass",
        }


class TestSetCountry:
    async def test_delegates_to_scraper(self, scraper):
        result = await geo.internal_browser_set_country(
            "AM", session_id="s1", apply_to_existing=False, proxy_url="http://p:1", custom_timezone="UTC"
        )
        assert result == {"success": True, "via": "browser_set_country"}
        scraper.browser_set_country.assert_awaited_once_with(
            country_code="AM",
            session_id="s1",
            apply_to_existing=False,
            proxy_url="http://p:1",
            custom_latitude=None,
            custom_longitude=None,
            custom_timezone="UTC",
            custom_locale=None,
        )

    async def test_scraper_error(self, scraper):
        scraper.browser_set_country.side_effect = RuntimeError("scraper down")
        assert await geo.internal_browser_set_country("AM") == {"success": False, "error": "scraper down"}


class TestSetGeolocation:
    async def test_invalid_latitude(self, scraper):
        result = await geo.internal_browser_set_geolocation(latitude=91, longitude=0)
        assert result == {"success": False, "error": "Latitude must be between -90 and 90"}
        scraper.browser_set_geolocation.assert_not_called()

    async def test_invalid_longitude(self, scraper):
        result = await geo.internal_browser_set_geolocation(latitude=0, longitude=-181)
        assert result == {"success": False, "error": "Longitude must be between -180 and 180"}
        scraper.browser_set_geolocation.assert_not_called()

    async def test_delegates_to_scraper(self, scraper):
        result = await geo.internal_browser_set_geolocation(40.1, 44.5, accuracy=10, session_id="s1")
        assert result["via"] == "browser_set_geolocation"
        scraper.browser_set_geolocation.assert_awaited_once_with(
            latitude=40.1, longitude=44.5, accuracy=10, session_id="s1"
        )

    async def test_scraper_error(self, scraper):
        scraper.browser_set_geolocation.side_effect = RuntimeError("no session")
        result = await geo.internal_browser_set_geolocation(0, 0)
        assert result == {"success": False, "error": "no session"}


class TestListCountries:
    async def test_all_countries(self):
        result = await geo.internal_browser_list_countries()
        assert result["success"] is True
        assert result["count"] == result["total_supported"] == len(geo.COUNTRY_DATA)

    async def test_region_filter(self):
        result = await geo.internal_browser_list_countries(region="Middle East")
        codes = {c["code"] for c in result["countries"]}
        assert codes
        assert codes <= {"AE", "SA", "IL", "TR"}
        assert result["count"] == len(codes)
        assert result["total_supported"] == len(geo.COUNTRY_DATA)

    async def test_unknown_region_returns_everything(self):
        result = await geo.internal_browser_list_countries(region="atlantis")
        assert result["count"] == len(geo.COUNTRY_DATA)


class TestCountryInfo:
    async def test_known_country(self):
        result = await geo.internal_browser_get_country_info("AM")
        assert result["success"] is True
        country = result["country"]
        assert country["code"] == "AM"
        assert country["capital"] == "Yerevan"
        assert country["coordinates"] == {"latitude": 40.1792, "longitude": 44.4991}
        assert country["currency"] == "AMD"
        assert country["accept_language_header"] == "hy,ru;q=0.9,en;q=0.8"

    async def test_unknown_country(self):
        result = await geo.internal_browser_get_country_info("ZZ")
        assert result == {"success": False, "error": "Country code 'ZZ' not found"}


class TestLocationAndProxy:
    async def test_get_current_location(self, scraper):
        result = await geo.internal_browser_get_current_location(session_id="s1")
        assert result["via"] == "browser_get_location"
        scraper.browser_get_location.assert_awaited_once_with(session_id="s1")

    async def test_get_current_location_error(self, scraper):
        scraper.browser_get_location.side_effect = RuntimeError("gone")
        assert await geo.internal_browser_get_current_location() == {"success": False, "error": "gone"}

    async def test_set_proxy(self, scraper):
        result = await geo.internal_browser_set_proxy("http://p:8080", session_id="s1")
        assert result["via"] == "browser_set_proxy"
        scraper.browser_set_proxy.assert_awaited_once_with(proxy_url="http://p:8080", session_id="s1")

    async def test_set_proxy_error(self, scraper):
        scraper.browser_set_proxy.side_effect = RuntimeError("bad proxy")
        assert await geo.internal_browser_set_proxy("http://p:8080") == {"success": False, "error": "bad proxy"}

    async def test_clear_proxy(self, scraper):
        result = await geo.internal_browser_clear_proxy(session_id="s1")
        assert result["via"] == "browser_clear_proxy"
        scraper.browser_clear_proxy.assert_awaited_once_with(session_id="s1")

    async def test_clear_proxy_error(self, scraper):
        scraper.browser_clear_proxy.side_effect = RuntimeError("gone")
        assert await geo.internal_browser_clear_proxy() == {"success": False, "error": "gone"}
