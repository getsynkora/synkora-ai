"""Coverage tests for src/tasks/digest_tasks.py."""

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.tasks import digest_tasks as dt

SESSION = "src.core.database.create_celery_async_session"


class _Retry(Exception):
    pass


def _factory(db):
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=db)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=ctx)


class TestCoordinatorTask:
    def test_explicit_date(self):
        with patch.object(dt, "_dispatch_digest_tasks", new=AsyncMock(return_value={"queued": 2})) as dispatch:
            assert dt.generate_all_daily_digests.run("2026-03-04") == {"queued": 2}
        dispatch.assert_awaited_once_with(date(2026, 3, 4))

    def test_defaults_to_yesterday_utc(self):
        with patch.object(dt, "_dispatch_digest_tasks", new=AsyncMock(return_value={})) as dispatch:
            dt.generate_all_daily_digests.run()
        target = dispatch.await_args.args[0]
        yesterday = (datetime.now(UTC) - timedelta(days=1)).date()
        assert abs((target - yesterday).days) <= 1


class TestSingleDigestTask:
    def test_returns_result(self):
        with patch.object(dt, "_generate_single_digest", new=AsyncMock(return_value={"status": "ok"})) as gen:
            assert dt.generate_data_source_digest.run("42", "2026-03-04") == {"status": "ok"}
        gen.assert_awaited_once_with(42, date(2026, 3, 4))

    def test_failure_retries_with_exponential_countdown(self):
        dt.generate_data_source_digest.push_request(retries=1)
        try:
            with (
                patch.object(dt, "_generate_single_digest", new=AsyncMock(side_effect=RuntimeError("llm"))),
                patch.object(dt.generate_data_source_digest, "retry", side_effect=_Retry()) as retry,
                pytest.raises(_Retry),
            ):
                dt.generate_data_source_digest.run("42", "2026-03-04")
        finally:
            dt.generate_data_source_digest.pop_request()
        assert retry.call_args.kwargs["countdown"] == 600
        assert str(retry.call_args.kwargs["exc"]) == "llm"


async def test_dispatch_queues_supported_sources_only():
    sources = [
        SimpleNamespace(id=1, type="DataSourceType.SLACK"),
        SimpleNamespace(id=2, type="github"),
        SimpleNamespace(id=3, type="DataSourceType.UNSUPPORTED"),
    ]
    db = MagicMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = sources
    db.execute = AsyncMock(return_value=result)
    with (
        patch(SESSION, return_value=_factory(db)),
        patch("src.services.data_sources.digest.registry.supported_source_types", return_value=["SLACK", "GITHUB"]),
        patch.object(dt.generate_data_source_digest, "delay") as delay,
    ):
        out = await dt._dispatch_digest_tasks(date(2026, 3, 4))
    assert out == {"target_date": "2026-03-04", "queued": 2, "skipped": 1}
    assert [c.kwargs for c in delay.call_args_list] == [
        {"data_source_id": "1", "target_date_iso": "2026-03-04"},
        {"data_source_id": "2", "target_date_iso": "2026-03-04"},
    ]


async def test_generate_single_digest_summarises_service_result():
    db = MagicMock()
    service = MagicMock()
    service.generate = AsyncMock(return_value=SimpleNamespace(status="completed", items_processed=9, error=None))
    with (
        patch(SESSION, return_value=_factory(db)),
        patch("src.services.data_sources.digest.service.DigestService", return_value=service) as cls,
    ):
        out = await dt._generate_single_digest(42, date(2026, 3, 4))
    cls.assert_called_once_with(db)
    service.generate.assert_awaited_once_with(42, date(2026, 3, 4))
    assert out == {
        "data_source_id": "42",
        "target_date": "2026-03-04",
        "status": "completed",
        "items_processed": 9,
        "error": None,
    }
