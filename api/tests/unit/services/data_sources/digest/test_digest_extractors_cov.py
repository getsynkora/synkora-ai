"""Unit tests for the Gmail/Slack digest extractors and the extractor registry."""

from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.data_sources.digest import registry
from src.services.data_sources.digest.base import RawItem
from src.services.data_sources.digest.gmail_extractor import GmailDigestExtractor
from src.services.data_sources.digest.slack_extractor import SlackDigestExtractor

START = datetime(2025, 3, 10, tzinfo=UTC)
END = START + timedelta(days=1)
DAY = date(2025, 3, 10)


def _connector(connected=True, documents=None):
    connector = MagicMock()
    connector.connect = AsyncMock(return_value=connected)
    connector.fetch_documents = AsyncMock(return_value=documents or [])
    connector.disconnect = AsyncMock()
    return connector


class TestRegistry:
    def test_get_extractor_is_case_insensitive(self):
        assert isinstance(registry.get_extractor("slack"), SlackDigestExtractor)
        assert isinstance(registry.get_extractor("GMAIL"), GmailDigestExtractor)

    def test_get_extractor_unknown_type_returns_none(self):
        assert registry.get_extractor("NOTION") is None

    def test_supported_source_types(self):
        assert registry.supported_source_types() == ["SLACK", "GMAIL", "GITHUB"]


class TestGmailDigestExtractor:
    def test_source_type_and_date_range(self):
        extractor = GmailDigestExtractor()
        assert extractor.source_type == "GMAIL"
        assert extractor.date_range(DAY) == (START, END)

    async def test_fetch_items_returns_empty_when_not_connected(self):
        connector = _connector(connected=False)
        with patch("src.services.data_sources.gmail_connector.GmailConnector", return_value=connector):
            items = await GmailDigestExtractor().fetch_items(MagicMock(id=1), START, END, AsyncMock())

        assert items == []
        connector.fetch_documents.assert_not_awaited()

    async def test_fetch_items_filters_by_day_and_labels_items(self):
        docs = [
            {
                "text": "x" * 600,
                "metadata": {
                    "timestamp": "2025-03-10T09:00:00+00:00",
                    "subject": "Launch",
                    "from": "amy@example.com",
                },
            },
            {"text": "yesterday", "metadata": {"timestamp": "2025-03-09T09:00:00+00:00"}},
            {"text": "bad ts", "metadata": {"timestamp": "not-a-date"}},
            {"text": "no meta"},
        ]
        connector = _connector(documents=docs)
        with patch("src.services.data_sources.gmail_connector.GmailConnector", return_value=connector):
            items = await GmailDigestExtractor().fetch_items(MagicMock(id=1), START, END, AsyncMock())

        connector.fetch_documents.assert_awaited_once_with(since=START)
        connector.disconnect.assert_awaited_once()
        assert len(items) == 3
        assert items[0].text == "[From: amy@example.com] [Launch] " + "x" * 500
        assert items[0].metadata["subject"] == "Launch"
        assert items[1].text == "[From: unknown] [(no subject)] bad ts"
        assert items[2].text == "[From: unknown] [(no subject)] no meta"

    async def test_fetch_items_disconnects_when_fetch_fails(self):
        connector = _connector()
        connector.fetch_documents.side_effect = RuntimeError("boom")
        with (
            patch("src.services.data_sources.gmail_connector.GmailConnector", return_value=connector),
            pytest.raises(RuntimeError, match="boom"),
        ):
            await GmailDigestExtractor().fetch_items(MagicMock(id=1), START, END, AsyncMock())

        connector.disconnect.assert_awaited_once()

    def test_build_prompt_with_and_without_items(self):
        extractor = GmailDigestExtractor()
        prompt = extractor.build_prompt([RawItem(text="first"), RawItem(text="second")], DAY)
        assert "2025-03-10" in prompt
        assert "Emails (2 total):\n- first\n- second" in prompt
        assert '"top_senders"' in prompt

        empty = extractor.build_prompt([], DAY)
        assert "Emails (0 total):\n(no emails)" in empty


class TestSlackDigestExtractor:
    def test_source_type(self):
        assert SlackDigestExtractor().source_type == "SLACK"

    async def test_fetch_items_returns_empty_when_not_connected(self):
        connector = _connector(connected=False)
        with patch("src.services.data_sources.slack_connector.SlackConnector", return_value=connector):
            items = await SlackDigestExtractor().fetch_items(MagicMock(id=1), START, END, AsyncMock())

        assert items == []
        connector.disconnect.assert_not_awaited()

    async def test_fetch_items_treats_naive_timestamps_as_utc_and_filters(self):
        docs = [
            {"text": "hello", "metadata": {"timestamp": "2025-03-10T12:00:00", "channel": "general", "user": "Bob"}},
            {"text": "old", "metadata": {"timestamp": "2025-03-08T12:00:00", "channel": "general", "user": "Bob"}},
            {"text": "garbled", "metadata": {"timestamp": "???"}},
            {"text": "bare"},
        ]
        connector = _connector(documents=docs)
        with patch("src.services.data_sources.slack_connector.SlackConnector", return_value=connector):
            items = await SlackDigestExtractor().fetch_items(MagicMock(id=1), START, END, AsyncMock())

        connector.fetch_documents.assert_awaited_once_with(since=START)
        connector.disconnect.assert_awaited_once()
        assert [i.text for i in items] == ["[#general] Bob: hello", "garbled", "bare"]

    def test_build_prompt_empty(self):
        prompt = SlackDigestExtractor().build_prompt([], DAY)
        assert "No messages found." in prompt
        assert "2025-03-10" in prompt

    def test_build_prompt_groups_by_channel(self):
        items = [
            RawItem(text="a", metadata={"channel": "dev"}),
            RawItem(text="b", metadata={"channel": "ops"}),
            RawItem(text="c", metadata={"channel": "dev"}),
            RawItem(text="d"),
        ]
        prompt = SlackDigestExtractor().build_prompt(items, DAY)

        assert "4 messages across 3 channel(s):" in prompt
        assert "#dev (2 messages):\n  - a\n  - c" in prompt
        assert "#ops (1 messages):\n  - b" in prompt
        assert "#unknown (1 messages):\n  - d" in prompt
        assert '"channel_breakdown"' in prompt
