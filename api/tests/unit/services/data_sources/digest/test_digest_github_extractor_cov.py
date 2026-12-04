"""Unit tests for the GitHub daily digest extractor and the extractor base class."""

from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.data_sources.digest.base import DIGEST_JSON_SCHEMA, RawItem
from src.services.data_sources.digest.github_extractor import GithubDigestExtractor

CONNECTOR = "src.services.data_sources.github_connector.GitHubConnector"
START = datetime(2024, 6, 1, tzinfo=UTC)
END = datetime(2024, 6, 2, tzinfo=UTC)


def _connector(connected=True, documents=None, fetch_error=None):
    connector = MagicMock()
    connector.connect = AsyncMock(return_value=connected)
    connector.disconnect = AsyncMock()
    connector.fetch_documents = AsyncMock(return_value=documents or [], side_effect=fetch_error)
    return connector


class TestBase:
    def test_raw_item_defaults_to_independent_metadata(self):
        first, second = RawItem(text="a"), RawItem(text="b")
        first.metadata["k"] = 1
        assert second.metadata == {}

    def test_date_range_covers_whole_utc_day(self):
        start, end = GithubDigestExtractor().date_range(date(2024, 2, 29))
        assert start == datetime(2024, 2, 29, tzinfo=UTC)
        assert end == datetime(2024, 3, 1, tzinfo=UTC)


class TestFetchItems:
    def test_source_type(self):
        assert GithubDigestExtractor().source_type == "GITHUB"

    async def test_returns_empty_when_connection_fails(self):
        connector = _connector(connected=False)
        with patch(CONNECTOR, return_value=connector):
            items = await GithubDigestExtractor().fetch_items(MagicMock(id=1), START, END, AsyncMock())

        assert items == []
        connector.fetch_documents.assert_not_awaited()
        connector.disconnect.assert_not_awaited()

    async def test_formats_documents_into_raw_items(self):
        documents = [
            {
                "text": "body",
                "metadata": {"type": "pull_request", "repository": "acme/api", "title": "Add X", "author": "ann"},
            },
            {"text": "c" * 150, "metadata": {"user": "bob"}},
            {"text": "no metadata at all"},
        ]
        connector = _connector(documents=documents)
        data_source, db = MagicMock(id=1), AsyncMock()

        with patch(CONNECTOR, return_value=connector) as connector_cls:
            items = await GithubDigestExtractor().fetch_items(data_source, START, END, db)

        connector_cls.assert_called_once_with(data_source, db)
        connector.fetch_documents.assert_awaited_once_with(since=START)
        connector.disconnect.assert_awaited_once()
        assert [item.text for item in items] == [
            "[acme/api] [pull_request] Add X — by ann",
            f"[unknown] [item] {'c' * 100} — by bob",
            "[unknown] [item] no metadata at all — by unknown",
        ]
        assert items[0].metadata == documents[0]["metadata"]

    async def test_disconnects_even_when_fetch_fails(self):
        connector = _connector(fetch_error=RuntimeError("api down"))
        with patch(CONNECTOR, return_value=connector), pytest.raises(RuntimeError, match="api down"):
            await GithubDigestExtractor().fetch_items(MagicMock(id=1), START, END, AsyncMock())
        connector.disconnect.assert_awaited_once()


class TestBuildPrompt:
    def test_prompt_lists_items_and_type_counts(self):
        items = [
            RawItem(text="[r] [commit] one", metadata={"type": "commit"}),
            RawItem(text="[r] [commit] two", metadata={"type": "commit"}),
            RawItem(text="[r] [issue] three", metadata={}),
        ]
        prompt = GithubDigestExtractor().build_prompt(items, date(2024, 6, 1))

        assert "GitHub repository activity for 2024-06-01" in prompt
        assert "Activity (3 total: 2 commit(s), 1 other(s)):" in prompt
        assert "- [r] [commit] one\n- [r] [commit] two\n- [r] [issue] three" in prompt
        assert DIGEST_JSON_SCHEMA in prompt
        assert '"repository_breakdown"' in prompt

    def test_prompt_without_items(self):
        prompt = GithubDigestExtractor().build_prompt([], date(2024, 6, 1))
        assert "Activity (0 total: ):\n(no activity)" in prompt
