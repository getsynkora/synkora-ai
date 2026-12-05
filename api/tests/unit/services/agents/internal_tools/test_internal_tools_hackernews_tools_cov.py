"""Coverage tests for Hacker News internal tools."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.internal_tools import hackernews_tools as hn

MOD = "src.services.agents.internal_tools.hackernews_tools"


def _http_client(status_code: int = 200, payload=None, get_side_effect=None):
    response = MagicMock()
    response.status_code = status_code
    response.json.return_value = payload
    client = MagicMock()
    client.get = AsyncMock(return_value=response, side_effect=get_side_effect)
    factory = MagicMock()
    factory.return_value.__aenter__ = AsyncMock(return_value=client)
    factory.return_value.__aexit__ = AsyncMock(return_value=False)
    return factory, client, response


class TestFetchHelpers:
    async def test_fetch_item_success(self):
        factory, client, _ = _http_client(200, {"id": 5})
        with patch(f"{MOD}.httpx.AsyncClient", factory):
            assert await hn._fetch_item(5) == {"id": 5}
        assert client.get.await_args.args[0] == f"{hn.HN_API_BASE}/item/5.json"

    async def test_fetch_item_not_found(self):
        factory, _, _ = _http_client(404)
        with patch(f"{MOD}.httpx.AsyncClient", factory):
            assert await hn._fetch_item(5) is None

    async def test_fetch_story_ids_limits(self):
        factory, client, _ = _http_client(200, [1, 2, 3, 4])
        with patch(f"{MOD}.httpx.AsyncClient", factory):
            assert await hn._fetch_story_ids("topstories", limit=2) == [1, 2]
        assert client.get.await_args.args[0] == f"{hn.HN_API_BASE}/topstories.json"

    async def test_fetch_story_ids_null_payload(self):
        factory, _, _ = _http_client(200, None)
        with patch(f"{MOD}.httpx.AsyncClient", factory):
            assert await hn._fetch_story_ids("newstories") == []

    async def test_fetch_story_ids_error_status(self):
        factory, _, _ = _http_client(500)
        with patch(f"{MOD}.httpx.AsyncClient", factory):
            assert await hn._fetch_story_ids("newstories") == []


class TestStoryListErrors:
    @pytest.mark.parametrize(
        "func",
        [
            hn.internal_hackernews_get_top_stories,
            hn.internal_hackernews_get_new_stories,
            hn.internal_hackernews_get_best_stories,
            hn.internal_hackernews_get_ask_hn,
            hn.internal_hackernews_get_show_hn,
        ],
    )
    async def test_fetch_failure_returns_error(self, func):
        with patch(f"{MOD}._fetch_story_ids", AsyncMock(side_effect=RuntimeError("network down"))):
            result = await func(limit=3)
        assert result == {"success": False, "error": "network down"}


class TestStoryDetails:
    async def test_error(self):
        with patch(f"{MOD}._fetch_item", AsyncMock(side_effect=RuntimeError("bad"))):
            result = await hn.internal_hackernews_get_story_details(1)
        assert result == {"success": False, "error": "bad"}


class TestSearch:
    async def test_comment_search_with_time_range_by_date(self):
        payload = {
            "hits": [{"objectID": "9", "comment_text": "nice", "story_title": "S", "story_id": 3}],
            "nbHits": 40,
        }
        factory, client, response = _http_client(200, payload)
        with patch(f"{MOD}.httpx.AsyncClient", factory), patch("time.time", return_value=1_000_000):
            result = await hn.internal_hackernews_search(
                "rust", search_type="comment", sort_by="date", time_range="24h", limit=500
            )
        assert result["success"] is True
        assert result["total_hits"] == 40
        assert result["results"][0]["comment_text"] == "nice"
        assert result["results"][0]["story_id"] == 3
        assert client.get.await_args.args[0] == f"{hn.HN_ALGOLIA_API}/search_by_date"
        params = client.get.await_args.kwargs["params"]
        assert params["tags"] == "comment"
        assert params["hitsPerPage"] == 100
        assert params["numericFilters"] == f"created_at_i>{1_000_000 - 86400}"
        response.raise_for_status.assert_called_once()

    async def test_unknown_time_range_is_ignored(self):
        factory, client, _ = _http_client(200, {"hits": []})
        with patch(f"{MOD}.httpx.AsyncClient", factory):
            result = await hn.internal_hackernews_search("rust", search_type="all", time_range="decade")
        assert result["count"] == 0
        params = client.get.await_args.kwargs["params"]
        assert "numericFilters" not in params
        assert "tags" not in params
        assert client.get.await_args.args[0] == f"{hn.HN_ALGOLIA_API}/search"

    async def test_error(self):
        factory, _, _ = _http_client(get_side_effect=RuntimeError("algolia down"))
        with patch(f"{MOD}.httpx.AsyncClient", factory):
            result = await hn.internal_hackernews_search("rust")
        assert result == {"success": False, "error": "algolia down"}


class TestUser:
    async def test_not_found(self):
        factory, _, _ = _http_client(404)
        with patch(f"{MOD}.httpx.AsyncClient", factory):
            result = await hn.internal_hackernews_get_user("ghost")
        assert result == {"success": False, "error": "User 'ghost' not found"}

    async def test_null_user(self):
        factory, _, _ = _http_client(200, None)
        with patch(f"{MOD}.httpx.AsyncClient", factory):
            result = await hn.internal_hackernews_get_user("ghost")
        assert result == {"success": False, "error": "User 'ghost' not found"}

    async def test_error(self):
        factory, _, _ = _http_client(get_side_effect=RuntimeError("timeout"))
        with patch(f"{MOD}.httpx.AsyncClient", factory):
            result = await hn.internal_hackernews_get_user("pg")
        assert result == {"success": False, "error": "timeout"}


class TestTrendingTopics:
    async def test_propagates_top_story_failure(self):
        failure = {"success": False, "error": "x"}
        with patch(f"{MOD}.internal_hackernews_get_top_stories", AsyncMock(return_value=failure)):
            assert await hn.internal_hackernews_get_trending_topics() == failure

    async def test_error(self):
        with patch(f"{MOD}.internal_hackernews_get_top_stories", AsyncMock(side_effect=RuntimeError("boom"))):
            result = await hn.internal_hackernews_get_trending_topics()
        assert result == {"success": False, "error": "boom"}
