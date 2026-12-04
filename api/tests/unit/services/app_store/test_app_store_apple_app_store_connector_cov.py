"""Unit tests for AppleAppStoreConnector (scraper + DB fully mocked)."""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.app_review import AppReview
from src.services.app_store import apple_app_store_connector as mod
from src.services.app_store.apple_app_store_connector import AppleAppStoreConnector


def _source(**overrides):
    base = {
        "id": uuid.uuid4(),
        "app_id": "12345",
        "app_name": "My App",
        "config": {"country": "gb", "language": "en"},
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
    source = _source(config=None)
    connector = AppleAppStoreConnector(source, AsyncMock())
    assert connector.config == {}
    assert connector.app_id == "12345"
    assert connector.app_name == "My App"


async def test_fetch_reviews_uses_scraper_and_truncates():
    client = MagicMock()
    client.scrape_apple = AsyncMock(return_value=[{"reviewId": "1"}, {"reviewId": "2"}, {"reviewId": "3"}])
    connector = AppleAppStoreConnector(_source(), AsyncMock())

    with patch("src.core.scraper_client.get_scraper_client", return_value=client):
        reviews = await connector.fetch_reviews(count=2)

    assert reviews == [{"reviewId": "1"}, {"reviewId": "2"}]
    client.scrape_apple.assert_awaited_once_with(app_id="12345", country="gb", count=2)


async def test_sync_reviews_saves_updates_and_collects_errors():
    existing_with_reply = SimpleNamespace(has_response=False, response_text=None, response_date=None)
    existing_plain = SimpleNamespace(has_response=False, response_text=None, response_date=None)
    raw = [
        {"content": "no id, skipped"},
        {
            "reviewId": "new-1",
            "author": "Ann",
            "rating": 5,
            "title": "Great",
            "content": "Love it",
            "version": "1.2",
            "date": "2026-01-02T03:04:05Z",
            "developerResponse": {"body": "Thanks", "modified": "2026-01-03"},
        },
        {"reviewId": "new-2", "rating": 2, "content": "meh", "date": "not-a-date"},
        {
            "reviewId": "old-1",
            "rating": 4,
            "title": "T",
            "content": "C",
            "date": datetime(2026, 1, 1, tzinfo=UTC),
            "developerResponse": {"body": "Reply", "modified": "m"},
        },
        {"reviewId": "old-2", "rating": 1},
        {"reviewId": "boom"},
    ]
    db = _db(
        _result(None),
        _result(None),
        _result(existing_with_reply),
        _result(existing_plain),
        RuntimeError("db down"),
    )
    source = _source(total_reviews_collected=10, sync_frequency="hourly")
    connector = AppleAppStoreConnector(source, db)
    connector.fetch_reviews = AsyncMock(return_value=raw)

    result = await connector.sync_reviews(batch_size=50)

    connector.fetch_reviews.assert_awaited_once_with(count=50)
    assert result["success"] is True
    assert result["reviews_fetched"] == 6
    assert result["reviews_saved"] == 2
    assert result["reviews_updated"] == 2
    assert result["errors"] == ["Error processing review: db down"]
    assert "kb_sync" not in result
    assert result["completed_at"] >= result["started_at"]

    added = [c.args[0] for c in db.add.call_args_list]
    assert all(isinstance(r, AppReview) for r in added)
    first, second = added
    assert first.review_id == "new-1"
    assert first.author_name == "Ann"
    assert first.review_date == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert first.has_response is True
    assert first.response_text == "Thanks"
    assert first.country == "gb"
    assert second.author_name == "Anonymous"
    assert second.has_response is False
    assert second.response_text is None
    assert isinstance(second.review_date, datetime)

    assert existing_with_reply.rating == 4
    assert existing_with_reply.has_response is True
    assert existing_with_reply.response_text == "Reply"
    assert existing_with_reply.response_date == "m"
    assert existing_plain.rating == 1
    assert existing_plain.title == ""
    assert existing_plain.has_response is False

    assert source.status == "active"
    assert source.total_reviews_collected == 12
    assert source.next_sync_at - source.last_sync_at < timedelta(hours=1, seconds=5)
    assert db.commit.await_count == 2


async def test_sync_reviews_syncs_to_knowledge_base():
    stored = [MagicMock(), MagicMock()]
    db = _db(_result(None), _result(items=stored))
    source = _source(knowledge_base_id=uuid.uuid4())
    connector = AppleAppStoreConnector(source, db)
    connector.fetch_reviews = AsyncMock(return_value=[{"reviewId": "r1", "rating": 3, "date": "2026-02-01"}])
    sync_service = MagicMock()
    sync_service.sync_reviews_to_kb = AsyncMock(return_value={"reviews_synced": 2})

    with patch.object(mod, "ReviewSyncService", return_value=sync_service) as svc_cls:
        result = await connector.sync_reviews()

    svc_cls.assert_called_once_with(db)
    sync_service.sync_reviews_to_kb.assert_awaited_once_with(source, stored)
    assert result["kb_sync"] == {"reviews_synced": 2}
    assert result["reviews_saved"] == 1
    assert source.total_reviews_collected == 1


async def test_sync_reviews_records_kb_sync_failure():
    db = _db(_result(None), _result(items=[]))
    source = _source(knowledge_base_id=uuid.uuid4())
    connector = AppleAppStoreConnector(source, db)
    connector.fetch_reviews = AsyncMock(return_value=[{"reviewId": "r1"}])
    sync_service = MagicMock()
    sync_service.sync_reviews_to_kb = AsyncMock(side_effect=RuntimeError("vector db offline"))

    with patch.object(mod, "ReviewSyncService", return_value=sync_service):
        result = await connector.sync_reviews()

    assert result["success"] is True
    assert result["errors"] == ["Error syncing to knowledge base: vector db offline"]
    assert "kb_sync" not in result


async def test_sync_reviews_fetch_failure_marks_source_error():
    db = _db()
    source = _source()
    connector = AppleAppStoreConnector(source, db)
    connector.fetch_reviews = AsyncMock(side_effect=RuntimeError("scraper 500"))

    result = await connector.sync_reviews()

    assert result["success"] is False
    assert result["errors"] == ["Sync failed: scraper 500"]
    assert result["reviews_fetched"] == 0
    assert source.status == "error"
    db.commit.assert_awaited_once()


@pytest.mark.parametrize(
    ("frequency", "delta"),
    [
        ("hourly", timedelta(hours=1)),
        ("weekly", timedelta(weeks=1)),
        ("monthly", timedelta(days=30)),
        ("daily", timedelta(days=1)),
        (None, timedelta(days=1)),
        ("unknown", timedelta(days=1)),
    ],
)
def test_calculate_next_sync(frequency, delta):
    connector = AppleAppStoreConnector(_source(sync_frequency=frequency), AsyncMock())
    before = datetime.now(UTC)
    next_sync = connector._calculate_next_sync()
    after = datetime.now(UTC)
    assert before + delta <= next_sync <= after + delta


async def test_test_connection_success_and_failure():
    connector = AppleAppStoreConnector(_source(), AsyncMock())
    connector.fetch_reviews = AsyncMock(return_value=[{"reviewId": "1"}])
    ok = await connector.test_connection()
    assert ok == {
        "success": True,
        "message": "Successfully connected to Apple App Store",
        "reviews_available": True,
    }
    connector.fetch_reviews.assert_awaited_once_with(count=5)

    connector.fetch_reviews = AsyncMock(return_value=[])
    assert (await connector.test_connection())["reviews_available"] is False

    connector.fetch_reviews = AsyncMock(side_effect=RuntimeError("nope"))
    assert await connector.test_connection() == {"success": False, "message": "Failed to connect: nope"}


async def test_get_review_count():
    db = _db(_result(scalar=42))
    connector = AppleAppStoreConnector(_source(), db)
    assert await connector.get_review_count() == 42
    stmt = db.execute.await_args.args[0]
    assert "count(" in str(stmt).lower()
