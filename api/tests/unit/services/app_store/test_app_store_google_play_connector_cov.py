"""Unit tests for GooglePlayConnector (scraper + DB fully mocked)."""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.app_review import AppReview
from src.services.app_store import google_play_connector as mod
from src.services.app_store.google_play_connector import GooglePlayConnector


def _source(**overrides):
    base = {
        "id": uuid.uuid4(),
        "app_id": "com.example.app",
        "app_name": "Example",
        "config": {"country": "de", "language": "de"},
        "knowledge_base_id": None,
        "sync_frequency": "daily",
        "total_reviews_collected": None,
        "status": "pending",
        "last_sync_at": None,
        "next_sync_at": None,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _result(scalar=None, items=None):
    res = MagicMock()
    res.scalar_one_or_none.return_value = scalar
    res.scalar_one.return_value = scalar
    res.scalars.return_value.all.return_value = items or []
    return res


def _db(*results):
    db = AsyncMock()
    db.add = MagicMock()
    db.execute = AsyncMock(side_effect=list(results))
    return db


def test_init_defaults_config_to_empty_dict():
    connector = GooglePlayConnector(_source(config=None), AsyncMock())
    assert connector.config == {}
    assert connector.app_id == "com.example.app"


async def test_fetch_reviews_uses_scraper_with_defaults():
    client = MagicMock()
    client.scrape_google_play = AsyncMock(return_value=[{"reviewId": "1"}])
    connector = GooglePlayConnector(_source(config={}), AsyncMock())

    with patch("src.core.scraper_client.get_scraper_client", return_value=client):
        result = await connector.fetch_reviews(count=7)

    assert result == {"reviews": [{"reviewId": "1"}], "continuation_token": None}
    client.scrape_google_play.assert_awaited_once_with(app_id="com.example.app", country="us", lang="en", count=7)


async def test_sync_reviews_saves_updates_and_collects_errors():
    existing_with_reply = SimpleNamespace(has_response=False, response_text=None, response_date=None)
    existing_plain = SimpleNamespace(has_response=False, response_text=None, response_date=None)
    replied_at = datetime(2026, 3, 1, tzinfo=UTC)
    raw = [
        {"content": "no id"},
        {
            "reviewId": "new-1",
            "userName": "Bob",
            "score": 5,
            "content": "Nice",
            "reviewCreatedVersion": "2.0",
            "at": "2026-01-02T03:04:05Z",
            "thumbsUpCount": 3,
            "replyContent": "Thanks Bob",
            "repliedAt": replied_at,
        },
        {"reviewId": "new-2", "at": "garbage"},
        {"reviewId": "old-1", "score": 4, "content": "C", "thumbsUpCount": 9, "replyContent": "R", "repliedAt": "x"},
        {"reviewId": "old-2", "score": 1, "at": datetime(2026, 1, 1, tzinfo=UTC)},
        {"reviewId": "boom"},
    ]
    db = _db(
        _result(None),
        _result(None),
        _result(existing_with_reply),
        _result(existing_plain),
        RuntimeError("db down"),
    )
    source = _source(total_reviews_collected=1, sync_frequency="weekly")
    connector = GooglePlayConnector(source, db)
    connector.fetch_reviews = AsyncMock(return_value={"reviews": raw, "continuation_token": None})

    result = await connector.sync_reviews(batch_size=25)

    connector.fetch_reviews.assert_awaited_once_with(count=25)
    assert result["success"] is True
    assert result["reviews_fetched"] == 6
    assert result["reviews_saved"] == 2
    assert result["reviews_updated"] == 2
    assert result["errors"] == ["Error processing review boom: db down"]
    assert "kb_sync" not in result

    first, second = (c.args[0] for c in db.add.call_args_list)
    assert isinstance(first, AppReview)
    assert first.review_id == "new-1"
    assert first.author_name == "Bob"
    assert first.rating == 5
    assert first.review_date == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert first.thumbs_up_count == 3
    assert first.has_response is True
    assert first.response_text == "Thanks Bob"
    assert first.response_date == replied_at
    assert first.language == "de"
    assert second.author_name == "Anonymous"
    assert second.rating == 0
    assert second.has_response is False
    assert isinstance(second.review_date, datetime)

    assert existing_with_reply.rating == 4
    assert existing_with_reply.thumbs_up_count == 9
    assert existing_with_reply.has_response is True
    assert existing_with_reply.response_text == "R"
    assert existing_with_reply.response_date == "x"
    assert existing_plain.rating == 1
    assert existing_plain.content == ""
    assert existing_plain.has_response is False

    assert source.status == "active"
    assert source.total_reviews_collected == 3
    assert timedelta(days=6) < source.next_sync_at - source.last_sync_at < timedelta(days=8)
    assert db.commit.await_count == 2


async def test_sync_reviews_syncs_to_knowledge_base():
    stored = [MagicMock()]
    db = _db(_result(None), _result(items=stored))
    source = _source(knowledge_base_id=uuid.uuid4())
    connector = GooglePlayConnector(source, db)
    connector.fetch_reviews = AsyncMock(return_value={"reviews": [{"reviewId": "r1", "score": 3}]})
    sync_service = MagicMock()
    sync_service.sync_reviews_to_kb = AsyncMock(return_value={"reviews_synced": 1})

    with patch.object(mod, "ReviewSyncService", return_value=sync_service) as svc_cls:
        result = await connector.sync_reviews()

    svc_cls.assert_called_once_with(db)
    sync_service.sync_reviews_to_kb.assert_awaited_once_with(source, stored)
    assert result["kb_sync"] == {"reviews_synced": 1}


async def test_sync_reviews_records_kb_sync_failure():
    db = _db(_result(None), _result(items=[]))
    source = _source(knowledge_base_id=uuid.uuid4())
    connector = GooglePlayConnector(source, db)
    connector.fetch_reviews = AsyncMock(return_value={"reviews": [{"reviewId": "r1"}]})
    sync_service = MagicMock()
    sync_service.sync_reviews_to_kb = AsyncMock(side_effect=RuntimeError("no embeddings"))

    with patch.object(mod, "ReviewSyncService", return_value=sync_service):
        result = await connector.sync_reviews()

    assert result["success"] is True
    assert result["errors"] == ["Error syncing to knowledge base: no embeddings"]
    assert "kb_sync" not in result


async def test_sync_reviews_fetch_failure_marks_source_error():
    db = _db()
    source = _source()
    connector = GooglePlayConnector(source, db)
    connector.fetch_reviews = AsyncMock(side_effect=RuntimeError("scraper 500"))

    result = await connector.sync_reviews()

    assert result["success"] is False
    assert result["errors"] == ["Sync failed: scraper 500"]
    assert source.status == "error"
    db.commit.assert_awaited_once()


@pytest.mark.parametrize(
    ("frequency", "delta"),
    [
        ("hourly", timedelta(hours=1)),
        ("weekly", timedelta(weeks=1)),
        ("monthly", timedelta(days=30)),
        (None, timedelta(days=1)),
        ("other", timedelta(days=1)),
    ],
)
def test_calculate_next_sync(frequency, delta):
    connector = GooglePlayConnector(_source(sync_frequency=frequency), AsyncMock())
    before = datetime.now(UTC)
    next_sync = connector._calculate_next_sync()
    after = datetime.now(UTC)
    assert before + delta <= next_sync <= after + delta


async def test_test_connection_success_and_failure():
    connector = GooglePlayConnector(_source(), AsyncMock())
    connector.fetch_reviews = AsyncMock(return_value={"reviews": [{"reviewId": "1"}]})
    assert await connector.test_connection() == {
        "success": True,
        "message": "Successfully connected to Google Play Store",
        "reviews_available": True,
    }
    connector.fetch_reviews.assert_awaited_once_with(count=5)

    connector.fetch_reviews = AsyncMock(return_value={"reviews": []})
    assert (await connector.test_connection())["reviews_available"] is False

    connector.fetch_reviews = AsyncMock(side_effect=RuntimeError("nope"))
    assert await connector.test_connection() == {"success": False, "message": "Failed to connect: nope"}


async def test_get_review_count():
    db = _db(_result(scalar=7))
    connector = GooglePlayConnector(_source(), db)
    assert await connector.get_review_count() == 7
    assert "count(" in str(db.execute.await_args.args[0]).lower()
