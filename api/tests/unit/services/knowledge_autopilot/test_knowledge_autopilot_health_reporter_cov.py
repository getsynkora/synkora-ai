"""Unit tests for the Knowledge Autopilot HealthReporter."""

from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

from src.services.knowledge_autopilot.health_reporter import HealthReporter


def _db(stats_row, categories, fresh, stale, compilations):
    stats = MagicMock()
    stats.one.return_value = stats_row
    cats = MagicMock()
    cats.all.return_value = categories
    scalars = []
    for value in (fresh, stale, compilations):
        res = MagicMock()
        res.scalar.return_value = value
        scalars.append(res)
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[stats, cats, *scalars])
    return db


async def test_generate_report_aggregates_statistics():
    db = _db((10, 0.256, 0.0, 0.9), [("projects", 6), ("people", 4)], 5, 2, 3)

    report = await HealthReporter(db).generate_report("kb-1", "tenant-1")

    generated_at = report.pop("generated_at")
    assert datetime.fromisoformat(generated_at).tzinfo is not None
    assert report == {
        "knowledge_base_id": "kb-1",
        "health_score": 0.74,
        "total_articles": 10,
        "avg_staleness": 0.26,
        "min_staleness": 0.0,
        "max_staleness": 0.9,
        "categories": {"projects": 6, "people": 4},
        "freshness_distribution": {"fresh": 5, "moderate": 3, "stale": 2},
        "recent_compilations_7d": 3,
    }
    assert db.execute.await_count == 5


async def test_generate_report_handles_empty_knowledge_base():
    db = _db((None, None, None, None), [], None, None, None)

    report = await HealthReporter(db).generate_report("kb-2", "tenant-1")

    assert report["total_articles"] == 0
    assert report["health_score"] == 1.0
    assert report["avg_staleness"] == 0.0
    assert report["categories"] == {}
    assert report["freshness_distribution"] == {"fresh": 0, "moderate": 0, "stale": 0}
    assert report["recent_compilations_7d"] == 0


async def test_health_score_is_clamped_to_zero():
    db = _db((1, 1.5, 1.5, 1.5), [("general", 1)], 0, 1, 0)

    report = await HealthReporter(db).generate_report("kb-3", "tenant-1")

    assert report["health_score"] == 0.0
