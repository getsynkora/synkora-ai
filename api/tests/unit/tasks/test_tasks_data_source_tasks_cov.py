"""Coverage tests for src/tasks/data_source_tasks.py."""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.data_source import DataSourceStatus, SyncStatus
from src.tasks import data_source_tasks as dst

SESSION = "src.core.database.create_celery_async_session"
GET_CONNECTOR = "src.controllers.data_sources.get_connector"


class _Retry(Exception):
    pass


def _factory(db):
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=db)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=ctx)


def _scalar(value):
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    return res


def _sync_db(ds, job):
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[_scalar(ds), _scalar(job)])
    db.commit = AsyncMock()
    return db


def _ds():
    return SimpleNamespace(id=1, last_sync_at=None, last_error=None, status="ERROR")


def _job():
    return SimpleNamespace(status=SyncStatus.IN_PROGRESS, completed_at=None, error_message=None)


class TestTaskWrappers:
    def test_sync_task_returns_result(self):
        with patch.object(dst, "_run_sync", new=AsyncMock(return_value={"success": True})) as run_sync:
            assert dst.sync_data_source_task.run(1, 2, True) == {"success": True}
        run_sync.assert_awaited_once_with(1, 2, True)

    def test_sync_task_failure_marks_job_and_retries_with_backoff(self):
        dst.sync_data_source_task.push_request(retries=2)
        try:
            with (
                patch.object(dst, "_run_sync", new=AsyncMock(side_effect=RuntimeError("api down"))),
                patch.object(dst, "_mark_sync_job_failed", new=AsyncMock()) as mark,
                patch.object(dst.sync_data_source_task, "retry", side_effect=_Retry()) as retry,
                pytest.raises(_Retry),
            ):
                dst.sync_data_source_task.run(1, 2)
        finally:
            dst.sync_data_source_task.pop_request()
        mark.assert_awaited_once_with(2, "api down")
        assert retry.call_args.kwargs["countdown"] == 1200

    def test_sync_all_dispatches(self):
        with patch.object(dst, "_dispatch_all_syncs", new=AsyncMock(return_value={"queued": 1, "failed": 0})) as d:
            assert dst.sync_all_data_sources_task.run("tenant") == {"queued": 1, "failed": 0}
        d.assert_awaited_once_with("tenant")


class TestRunSync:
    async def test_data_source_not_found(self):
        db = _sync_db(None, None)
        with patch(SESSION, return_value=_factory(db)), pytest.raises(ValueError, match="DataSource 1 not found"):
            await dst._run_sync(1, 2, False)

    async def test_sync_job_not_found(self):
        db = _sync_db(_ds(), None)
        with patch(SESSION, return_value=_factory(db)), pytest.raises(ValueError, match="SyncJob 2 not found"):
            await dst._run_sync(1, 2, False)

    async def test_successful_sync_updates_job_and_source(self):
        ds, job = _ds(), _job()
        db = _sync_db(ds, job)
        connector = MagicMock()
        connector.sync = AsyncMock(
            return_value={"status": "completed", "documents_processed": 5, "documents_added": 3, "errors": []}
        )
        with patch(SESSION, return_value=_factory(db)), patch(GET_CONNECTOR, return_value=connector) as get_conn:
            out = await dst._run_sync(1, 2, full_sync=True)
        get_conn.assert_called_once_with(ds, db)
        connector.sync.assert_awaited_once_with(incremental=False)
        assert out["success"] is True and out["data_source_id"] == 1 and out["documents_processed"] == 5
        assert job.status == SyncStatus.COMPLETED
        assert (job.documents_processed, job.documents_added, job.documents_updated, job.documents_failed) == (
            5,
            3,
            0,
            0,
        )
        assert job.error_message is None and job.completed_at is not None
        assert ds.status == DataSourceStatus.ACTIVE
        assert ds.last_sync_at is not None and ds.last_error is None
        db.commit.assert_awaited_once()

    async def test_connector_reports_failed_status(self):
        ds, job = _ds(), _job()
        db = _sync_db(ds, job)
        connector = MagicMock()
        connector.sync = AsyncMock(return_value={"status": "failed", "errors": ["rate limited", "timeout"]})
        with patch(SESSION, return_value=_factory(db)), patch(GET_CONNECTOR, return_value=connector):
            out = await dst._run_sync(1, 2, full_sync=False)
        connector.sync.assert_awaited_once_with(incremental=True)
        assert out["status"] == "failed"
        assert job.status == SyncStatus.FAILED
        assert job.error_message == "rate limited; timeout"
        assert ds.last_error == "rate limited; timeout"
        assert ds.status == "ERROR"  # only a COMPLETED sync re-activates the source

    async def test_connector_exception_marks_failed_and_reraises(self):
        ds, job = _ds(), _job()
        db = _sync_db(ds, job)
        connector = MagicMock()
        connector.sync = AsyncMock(side_effect=RuntimeError("e" * 700))
        with (
            patch(SESSION, return_value=_factory(db)),
            patch(GET_CONNECTOR, return_value=connector),
            pytest.raises(RuntimeError),
        ):
            await dst._run_sync(1, 2, False)
        assert job.status == SyncStatus.FAILED
        assert job.error_message == "e" * 500
        assert ds.last_error == "e" * 500
        db.commit.assert_awaited_once()


class TestMarkSyncJobFailed:
    async def test_in_progress_job_is_failed(self):
        job = _job()
        db = MagicMock()
        db.get = AsyncMock(return_value=job)
        db.commit = AsyncMock()
        with patch(SESSION, return_value=_factory(db)):
            await dst._mark_sync_job_failed(2, "x" * 600)
        assert job.status == SyncStatus.FAILED
        assert job.error_message == "x" * 500
        db.commit.assert_awaited_once()

    @pytest.mark.parametrize("job", [None, SimpleNamespace(status=SyncStatus.COMPLETED)])
    async def test_missing_or_finished_job_untouched(self, job):
        db = MagicMock()
        db.get = AsyncMock(return_value=job)
        db.commit = AsyncMock()
        with patch(SESSION, return_value=_factory(db)):
            await dst._mark_sync_job_failed(2, "err")
        db.commit.assert_not_awaited()

    async def test_errors_are_swallowed(self):
        with patch(SESSION, side_effect=RuntimeError("no db")):
            assert await dst._mark_sync_job_failed(2, "err") is None


class TestDispatchAllSyncs:
    async def test_queues_only_due_sources_and_counts_failures(self):
        now = datetime.now(UTC)
        tenant = uuid.uuid4()
        never_synced = SimpleNamespace(id=1, tenant_id=tenant, last_sync_at=None, sync_frequency_minutes=60)
        overdue = SimpleNamespace(
            id=2, tenant_id=tenant, last_sync_at=now - timedelta(hours=3), sync_frequency_minutes=60
        )
        fresh = SimpleNamespace(
            id=3, tenant_id=tenant, last_sync_at=now - timedelta(minutes=5), sync_frequency_minutes=60
        )
        db = MagicMock()
        result = MagicMock()
        result.scalars.return_value.all.return_value = [never_synced, overdue, fresh]
        db.execute = AsyncMock(return_value=result)
        db.flush = AsyncMock()
        db.commit = AsyncMock()

        with (
            patch(SESSION, return_value=_factory(db)),
            patch.object(dst.sync_data_source_task, "delay", side_effect=[None, RuntimeError("broker")]) as delay,
        ):
            out = await dst._dispatch_all_syncs(str(tenant))

        assert out == {"queued": 1, "failed": 1}
        assert [c.kwargs["data_source_id"] for c in delay.call_args_list] == [1, 2]
        assert all(c.kwargs["full_sync"] is False for c in delay.call_args_list)
        added = [c.args[0] for c in db.add.call_args_list]
        assert [(j.data_source_id, j.status) for j in added] == [
            (1, SyncStatus.IN_PROGRESS),
            (2, SyncStatus.IN_PROGRESS),
        ]
        db.commit.assert_awaited_once()

    async def test_no_tenant_filter_and_nothing_due(self):
        db = MagicMock()
        result = MagicMock()
        result.scalars.return_value.all.return_value = []
        db.execute = AsyncMock(return_value=result)
        db.commit = AsyncMock()
        with patch(SESSION, return_value=_factory(db)), patch.object(dst.sync_data_source_task, "delay") as delay:
            assert await dst._dispatch_all_syncs(None) == {"queued": 0, "failed": 0}
        delay.assert_not_called()
