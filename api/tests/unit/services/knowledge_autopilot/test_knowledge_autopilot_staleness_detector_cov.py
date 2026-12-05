"""Unit tests for the Knowledge Autopilot StalenessDetector."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.services.knowledge_autopilot.staleness_detector import StalenessDetector


def _db(articles, latest_doc_update=None):
    article_result = MagicMock()
    article_result.scalars.return_value.all.return_value = articles
    doc_result = MagicMock()
    doc_result.scalar_one_or_none.return_value = latest_doc_update
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[article_result, doc_result])
    db.commit = AsyncMock()
    return db


def _article(compiled_at):
    return SimpleNamespace(last_compiled_at=compiled_at, staleness_score=None)


async def test_no_articles_short_circuits():
    db = _db([])
    assert await StalenessDetector(db).update_staleness(1) == {"updated": 0}
    assert db.execute.await_count == 1
    db.commit.assert_not_awaited()


async def test_scores_articles_by_age_and_source_updates():
    now = datetime.now(UTC)
    never_compiled = _article(None)
    fresh = _article(now)
    # 45 days old: time staleness 0.5; docs updated 3.5 days after compile: source staleness 0.5
    aged = _article(now - timedelta(days=45))
    # compiled long ago and sources changed more than a week later -> fully stale
    ancient = _article(now - timedelta(days=200))
    db = _db([never_compiled, fresh, aged, ancient], latest_doc_update=now - timedelta(days=41, hours=12))

    result = await StalenessDetector(db).update_staleness(1)

    assert result == {"updated": 4}
    assert never_compiled.staleness_score == 1.0
    assert fresh.staleness_score == 0.0
    assert aged.staleness_score == pytest.approx(0.5, abs=0.01)
    assert ancient.staleness_score == 1.0
    db.commit.assert_awaited_once()


async def test_time_only_staleness_when_no_source_documents():
    now = datetime.now(UTC)
    article = _article(now - timedelta(days=45))
    db = _db([article], latest_doc_update=None)

    assert await StalenessDetector(db).update_staleness(1) == {"updated": 1}
    assert article.staleness_score == pytest.approx(0.2, abs=0.01)
