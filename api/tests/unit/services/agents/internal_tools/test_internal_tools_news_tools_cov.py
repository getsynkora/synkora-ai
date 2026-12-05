"""Coverage tests for news_tools.py."""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.services.agents.internal_tools import news_tools as mod


def _result(value):
    r = MagicMock()
    r.scalar_one_or_none.return_value = value
    return r


def _ctx(results):
    db = MagicMock()
    db.execute = AsyncMock(side_effect=results)
    return SimpleNamespace(agent_id=uuid.uuid4(), tenant_id=uuid.uuid4(), user_id=None, db_session=db)


@pytest.fixture
def resolver(monkeypatch):
    inst = MagicMock()
    inst.get_personal_token_record = AsyncMock(return_value=None)
    monkeypatch.setattr("src.services.agents.credential_resolver.CredentialResolver", MagicMock(return_value=inst))
    monkeypatch.setattr("src.services.agents.security.decrypt_value", lambda v: f"dec:{v}")
    return inst


def _patch_http(monkeypatch, response=None, exc=None):
    client = MagicMock()
    client.get = AsyncMock(return_value=response, side_effect=exc)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=client)
    cm.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(mod.httpx, "AsyncClient", MagicMock(return_value=cm))
    return client


def _resp(status=200, payload=None):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = payload or {}
    return r


class TestGetNewsapiKey:
    async def test_no_agent_tool(self, resolver):
        with pytest.raises(ValueError, match="No OAuth app configured for internal_news_search"):
            await mod._get_newsapi_key(_ctx([_result(None)]))

    async def test_no_oauth_app(self, resolver):
        ctx = _ctx([_result(SimpleNamespace(oauth_app_id=3)), _result(None)])
        with pytest.raises(ValueError, match="No active NewsAPI OAuth app found"):
            await mod._get_newsapi_key(ctx)

    async def test_user_token_preferred(self, resolver):
        app = SimpleNamespace(id=3, app_name="n", api_token="app-enc")
        resolver.get_personal_token_record.return_value = SimpleNamespace(access_token="user-enc")
        ctx = _ctx([_result(SimpleNamespace(oauth_app_id=3)), _result(app)])
        assert await mod._get_newsapi_key(ctx) == "dec:user-enc"
        resolver.get_personal_token_record.assert_awaited_once_with(3, db=ctx.db_session)

    async def test_app_token_fallback(self, resolver):
        app = SimpleNamespace(id=3, app_name="n", api_token="app-enc")
        ctx = _ctx([_result(SimpleNamespace(oauth_app_id=3)), _result(app)])
        assert await mod._get_newsapi_key(ctx) == "dec:app-enc"

    async def test_no_key_available(self, resolver):
        app = SimpleNamespace(id=3, app_name="n", api_token=None)
        ctx = _ctx([_result(SimpleNamespace(oauth_app_id=3)), _result(app)])
        with pytest.raises(ValueError, match="No NewsAPI key available"):
            await mod._get_newsapi_key(ctx)


class TestNewsSearch:
    async def test_requires_context(self):
        assert (await mod.internal_news_search("q"))["error"] == "Runtime context is required"

    async def test_requires_query(self):
        assert (await mod.internal_news_search("", runtime_context=object()))["error"] == "Search query is required"

    async def test_success(self, monkeypatch):
        monkeypatch.setattr(mod, "_get_newsapi_key", AsyncMock(return_value="KEY"))
        payload = {
            "status": "ok",
            "totalResults": 42,
            "articles": [
                {
                    "title": "T",
                    "description": "D",
                    "url": "https://x",
                    "source": {"name": "Src"},
                    "publishedAt": "2025-01-01T00:00:00Z",
                    "content": "C",
                },
                {},
            ],
        }
        client = _patch_http(monkeypatch, _resp(payload=payload))
        result = await mod.internal_news_search(
            "ai", category="technology", from_date="2025-01-01", page_size=500, runtime_context=object()
        )
        assert result["success"] is True
        assert result["total_results"] == 42
        assert result["articles"][0] == {
            "title": "T",
            "description": "D",
            "url": "https://x",
            "source": "Src",
            "published_at": "2025-01-01T00:00:00Z",
            "content": "C",
        }
        assert result["articles"][1]["source"] == ""
        params = client.get.await_args.kwargs["params"]
        assert params["q"] == "ai technology"
        assert params["pageSize"] == 100
        assert params["from"] == "2025-01-01"
        assert params["apiKey"] == "KEY"
        assert client.get.await_args.args[0] == "https://newsapi.org/v2/everything"

    @pytest.mark.parametrize(("status", "fragment"), [(401, "Invalid NewsAPI key"), (429, "rate limit exceeded")])
    async def test_auth_and_rate_limit(self, monkeypatch, status, fragment):
        monkeypatch.setattr(mod, "_get_newsapi_key", AsyncMock(return_value="KEY"))
        _patch_http(monkeypatch, _resp(status=status))
        result = await mod.internal_news_search("ai", runtime_context=object())
        assert result["success"] is False
        assert fragment in result["error"]

    async def test_status_not_ok(self, monkeypatch):
        monkeypatch.setattr(mod, "_get_newsapi_key", AsyncMock(return_value="KEY"))
        _patch_http(monkeypatch, _resp(payload={"status": "error", "message": "bad param"}))
        result = await mod.internal_news_search("ai", runtime_context=object())
        assert result == {"success": False, "error": "bad param"}

    async def test_value_error_from_key_lookup(self, monkeypatch):
        monkeypatch.setattr(mod, "_get_newsapi_key", AsyncMock(side_effect=ValueError("no app")))
        result = await mod.internal_news_search("ai", runtime_context=object())
        assert result == {"success": False, "error": "no app"}

    async def test_unexpected_error(self, monkeypatch):
        monkeypatch.setattr(mod, "_get_newsapi_key", AsyncMock(return_value="KEY"))
        _patch_http(monkeypatch, exc=RuntimeError("net down"))
        result = await mod.internal_news_search("ai", runtime_context=object())
        assert result == {"success": False, "error": "News search failed: net down"}


class TestParseRssDate:
    def test_none_and_empty(self):
        assert mod._parse_rss_date(None) is None
        assert mod._parse_rss_date("") is None

    def test_rfc2822(self):
        assert mod._parse_rss_date(" Mon, 06 Jan 2025 10:00:00 +0000 ") == "2025-01-06T10:00:00+00:00"

    def test_iso_z(self):
        assert mod._parse_rss_date("2025-01-06T10:00:00Z") == "2025-01-06T10:00:00+00:00"

    def test_iso_with_offset(self):
        assert mod._parse_rss_date("2025-01-06T10:00:00+0200") == "2025-01-06T10:00:00+02:00"

    def test_date_only(self):
        assert mod._parse_rss_date("2025-01-06") == "2025-01-06T00:00:00+00:00"

    def test_unparseable_returned_as_is(self):
        assert mod._parse_rss_date("sometime") == "sometime"


def _iso(delta_hours):
    return (datetime.now(tz=UTC) - timedelta(hours=delta_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


class TestParseFeed:
    def test_atom_feed_filters_and_limits(self):
        xml = f"""<feed>
          <title> My Atom </title>
          <entry><title>Fresh</title><link href="https://a/1"/><content> S1 </content>
            <updated>{_iso(1)}</updated></entry>
          <entry><title>Old</title><link href="https://a/2"/><content>S2</content>
            <updated>{_iso(100)}</updated></entry>
          <entry><title>Undated</title><link>https://a/3</link><content>Body</content></entry>
          <entry><title>BadDate</title><updated>not-a-date</updated></entry>
          <entry><title>Extra</title></entry>
        </feed>"""
        parsed = mod._parse_feed(xml, max_items=3, filter_hours=24)
        assert parsed["feed_title"] == "My Atom"
        assert [i["title"] for i in parsed["items"]] == ["Fresh", "Undated", "BadDate"]
        fresh, undated, bad = parsed["items"]
        assert fresh["url"] == "https://a/1"
        assert fresh["summary"] == "S1"
        assert fresh["source"] == "My Atom"
        assert undated == {
            "title": "Undated",
            "summary": "Body",
            "url": "https://a/3",
            "published_at": "",
            "source": "My Atom",
        }
        assert bad["published_at"] == "not-a-date"
        assert bad["url"] == ""

    def test_atom_no_filter_keeps_old(self):
        xml = f"<feed><entry><title>Old</title><updated>{_iso(500)}</updated></entry></feed>"
        parsed = mod._parse_feed(xml, max_items=10, filter_hours=0)
        assert len(parsed["items"]) == 1
        assert parsed["feed_title"] == ""

    def test_rss_feed(self):
        ns = 'xmlns:dc="http://purl.org/dc/elements/1.1/"'
        xml = f"""<rss {ns}><channel>
          <title>My RSS</title>
          <item><title> One </title><link> https://r/1 </link>
            <description>&lt;p&gt;Hello &lt;b&gt;there&lt;/b&gt;&lt;/p&gt;</description>
            <dc:date>{_iso(2)}</dc:date></item>
          <item><title>Stale</title><link>https://r/2</link><dc:date>{_iso(72)}</dc:date></item>
          <item><title>Naive</title><dc:date>{datetime.now(tz=UTC).strftime("%Y-%m-%d")}</dc:date></item>
          <item><title>Weird</title><dc:date>garbage</dc:date></item>
          <item><title>Five</title></item>
        </channel></rss>"""
        parsed = mod._parse_feed(xml, max_items=4, filter_hours=30)
        assert parsed["feed_title"] == "My RSS"
        assert [i["title"] for i in parsed["items"]] == ["One", "Naive", "Weird", "Five"]
        one = parsed["items"][0]
        assert one["url"] == "https://r/1"
        assert one["summary"] == "Hello there"
        assert one["published_at"].endswith("+00:00")
        assert parsed["items"][2]["published_at"] == "garbage"

    def test_rss_max_items(self):
        xml = "<rss><channel><item><title>1</title></item><item><title>2</title></item></channel></rss>"
        parsed = mod._parse_feed(xml, max_items=1, filter_hours=0)
        assert [i["title"] for i in parsed["items"]] == ["1"]


class TestFetchRssFeed:
    @pytest.mark.parametrize("url", ["", "ftp://x", "example.com/feed"])
    async def test_invalid_url(self, url):
        result = await mod.internal_fetch_rss_feed(url)
        assert result == {"success": False, "error": "Invalid URL. Must start with http:// or https://"}

    async def test_http_error(self, monkeypatch):
        fetch = AsyncMock(return_value=SimpleNamespace(status_code=404, text=""))
        monkeypatch.setattr("src.services.security.public_http.fetch_public_url", fetch)
        result = await mod.internal_fetch_rss_feed("https://x/feed")
        assert result == {"success": False, "error": "HTTP 404 fetching feed: https://x/feed"}

    async def test_success(self, monkeypatch):
        xml = "<rss><channel><title>F</title><item><title>A</title></item></channel></rss>"
        fetch = AsyncMock(return_value=SimpleNamespace(status_code=200, text=xml))
        monkeypatch.setattr("src.services.security.public_http.fetch_public_url", fetch)
        result = await mod.internal_fetch_rss_feed("https://x/feed", max_items=5, filter_hours=0)
        assert result["success"] is True
        assert result["count"] == 1
        assert result["feed_title"] == "F"
        assert result["items"][0]["title"] == "A"
        assert fetch.await_args.args[0] == "https://x/feed"
        assert fetch.await_args.kwargs["timeout"] == mod.REQUEST_TIMEOUT
