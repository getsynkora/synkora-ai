"""Coverage tests for src/tasks/analysis_tasks.py."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.analysis_job import JobStatus
from src.services.agents.internal_tools import database_tools
from src.tasks import analysis_tasks as at

SESSION = "src.core.database.create_celery_async_session"
TOOLS = "src.services.agents.internal_tools.database_tools"


def _factory(db):
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=db)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=ctx)


def _job(**kw):
    defaults = {
        "id": uuid.uuid4(),
        "connection_id": uuid.uuid4(),
        "tenant_id": uuid.uuid4(),
        "conversation_id": uuid.uuid4(),
        "query": "SELECT 1",
        "status": JobStatus.PENDING,
        "started_at": None,
        "completed_at": None,
        "error": None,
        "rows_processed": None,
        "result_summary": None,
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


def _conn_db(connection):
    db = MagicMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = connection
    db.execute = AsyncMock(return_value=result)
    return db


def test_load_job_queries_by_id():
    db = MagicMock()
    job = _job()
    db.query.return_value.filter.return_value.first.return_value = job
    assert at._load_job("job-1", db) is job


class TestExecuteJobQuery:
    async def test_connection_not_found(self):
        job = _job()
        with patch(SESSION, return_value=_factory(_conn_db(None))):
            out = await at._execute_job_query(job)
        assert out == {"success": False, "error": f"Connection {job.connection_id} not found"}

    async def test_unsupported_database_type(self):
        conn = SimpleNamespace(database_type="oracle")
        with patch(SESSION, return_value=_factory(_conn_db(conn))):
            out = await at._execute_job_query(_job())
        assert out == {"success": False, "error": "Unsupported database type: ORACLE"}

    @pytest.mark.parametrize(
        ("db_type", "executor"),
        [
            ("postgresql", "_execute_postgresql_query"),
            ("ELASTICSEARCH", "_execute_elasticsearch_query"),
            ("sqlite", "_execute_sqlite_query"),
            ("MySQL", "_execute_generic_query"),
        ],
    )
    async def test_dispatches_to_executor_for_type(self, db_type, executor):
        conn = SimpleNamespace(database_type=db_type)
        job = _job()
        raw = {"success": True, "rows": [{"a": 1}, {"a": 2}], "row_count": 2000, "columns": ["a"]}
        with (
            patch(SESSION, return_value=_factory(_conn_db(conn))),
            patch(f"{TOOLS}.{executor}", new=AsyncMock(return_value=raw)) as run,
            patch(f"{TOOLS}._truncate_rows_for_llm", return_value=([{"a": 1}], "showing 1 of 2")) as trunc,
        ):
            out = await at._execute_job_query(job)
        run.assert_awaited_once_with(conn, job.query)
        trunc.assert_called_once_with(raw["rows"], 2)
        assert out == {
            "success": True,
            "rows": [{"a": 1}],
            "row_count": 2000,
            "columns": ["a"],
            "truncation_note": "showing 1 of 2",
        }

    async def test_elasticsearch_data_field_normalised_without_note(self):
        conn = SimpleNamespace(database_type="elasticsearch")
        raw = {"data": [{"h": 1}], "total_hits": 42}
        with (
            patch(SESSION, return_value=_factory(_conn_db(conn))),
            patch(f"{TOOLS}._execute_elasticsearch_query", new=AsyncMock(return_value=raw)),
            patch(f"{TOOLS}._truncate_rows_for_llm", return_value=([{"h": 1}], None)),
        ):
            out = await at._execute_job_query(_job())
        assert out["rows"] == [{"h": 1}]
        assert out["row_count"] == 42
        assert "truncation_note" not in out

    async def test_empty_result_counts_zero_rows(self):
        conn = SimpleNamespace(database_type="sqlite")
        with (
            patch(SESSION, return_value=_factory(_conn_db(conn))),
            patch(f"{TOOLS}._execute_sqlite_query", new=AsyncMock(return_value={})),
            patch(f"{TOOLS}._truncate_rows_for_llm", return_value=([], None)),
        ):
            out = await at._execute_job_query(_job())
        assert out == {"rows": [], "row_count": 0}


async def test_save_result_as_message_uses_chat_service():
    db = MagicMock()
    job = _job()
    with (
        patch(SESSION, return_value=_factory(db)),
        patch("src.services.agents.chat_service.ChatService.save_assistant_message", new=AsyncMock()) as save,
    ):
        await at._save_result_as_message(job, "done")
    save.assert_awaited_once_with(conversation_id=job.conversation_id, content="done", db=db)


class TestNotifyConversation:
    async def test_sends_room_event(self):
        job = _job(status=JobStatus.COMPLETED)
        with patch("src.core.websocket.connection_manager.send_to_room", new=AsyncMock()) as send:
            await at._notify_conversation(job)
        room, payload = send.await_args.args
        assert room == f"conversation:{job.conversation_id}"
        assert payload == {
            "type": "analysis_job_completed",
            "data": {"job_id": str(job.id), "conversation_id": str(job.conversation_id), "status": "completed"},
        }

    async def test_delivery_failure_is_best_effort(self):
        job = _job(status=JobStatus.FAILED)
        with patch(
            "src.core.websocket.connection_manager.send_to_room", new=AsyncMock(side_effect=RuntimeError("ws"))
        ) as send:
            assert await at._notify_conversation(job) is None
        send.assert_awaited_once()


class TestCell:
    def test_none_is_empty(self):
        assert at._cell(None) == ""

    def test_nested_values_are_json(self):
        assert at._cell({"a": [1, "é"]}) == '{"a": [1, "é"]}'

    def test_unserialisable_nested_value_falls_back_to_str(self):
        value = [object()]
        assert at._cell(value) == str(value)

    def test_escapes_pipes_and_newlines(self):
        assert at._cell("a|b\nc\rd") == "a\\|b cd"

    def test_truncates_long_text(self):
        assert at._cell("x" * 10, max_len=4) == "xxxx…"


def test_format_result_content_appends_truncation_note():
    content = at._format_result_content(
        _job(), {"rows": [{"a": 1, "b": None}], "row_count": 1234, "truncation_note": "truncated"}
    )
    assert content.splitlines()[0] == "**Background analysis complete** (1,234 rows processed)"
    assert "a | b" in content and "--- | ---" in content and "1 | " in content
    assert content.endswith("\n_truncated_")


class TestRunAnalysisJob:
    def _db(self, job):
        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = job
        return db

    def test_job_not_found(self):
        db = self._db(None)
        with patch.object(at, "get_db", return_value=iter([db])):
            out = at.run_analysis_job.run("missing")
        assert out == {"status": "error", "reason": "job not found"}
        db.close.assert_called_once()
        db.commit.assert_not_called()

    def test_success_stores_summary_and_notifies(self):
        job = _job()
        db = self._db(job)
        rows = [{"n": i} for i in range(60)]
        result = {"success": True, "rows": rows, "row_count": 60, "columns": ["n"]}
        database_tools._connector_cache["stale"] = ("conn", 0.0)
        try:
            with (
                patch.object(at, "get_db", return_value=iter([db])),
                patch.object(at, "_execute_job_query", new=AsyncMock(return_value=result)),
                patch.object(at, "_save_result_as_message", new=AsyncMock()) as save,
                patch.object(at, "_notify_conversation", new=AsyncMock()) as notify,
            ):
                out = at.run_analysis_job.run(str(job.id))
            assert "stale" not in database_tools._connector_cache
        finally:
            database_tools._connector_cache.pop("stale", None)
        assert out == {"status": "completed", "job_id": str(job.id)}
        assert job.rows_processed == 60
        assert job.result_summary == {"rows": rows[:50], "row_count": 60, "columns": ["n"]}
        assert job.started_at is not None and job.completed_at is not None
        assert save.await_args.args[1].startswith("**Background analysis complete** (60 rows processed)")
        notify.assert_awaited_once_with(job)
        assert db.commit.call_count == 2
        db.close.assert_called_once()

    def test_query_error_result_marks_failed(self):
        job = _job()
        db = self._db(job)
        with (
            patch.object(at, "get_db", return_value=iter([db])),
            patch.object(at, "_execute_job_query", new=AsyncMock(return_value={"success": False, "error": "bad sql"})),
            patch.object(at, "_save_result_as_message", new=AsyncMock()) as save,
            patch.object(at, "_notify_conversation", new=AsyncMock()),
        ):
            out = at.run_analysis_job.run(str(job.id))
        assert out["status"] == "failed"
        assert job.error == "bad sql"
        assert save.await_args.args[1] == "Background analysis failed: bad sql"

    def test_exception_posts_error_message(self):
        job = _job()
        db = self._db(job)
        with (
            patch.object(at, "get_db", return_value=iter([db])),
            patch.object(at, "_execute_job_query", new=AsyncMock(side_effect=RuntimeError("driver crashed"))),
            patch.object(at, "_save_result_as_message", new=AsyncMock()) as save,
            patch.object(at, "_notify_conversation", new=AsyncMock()) as notify,
        ):
            out = at.run_analysis_job.run(str(job.id))
        assert out["status"] == "failed"
        assert job.error == "driver crashed"
        assert job.completed_at is not None
        assert save.await_args.args[1] == "Background analysis encountered an error: driver crashed"
        notify.assert_awaited_once_with(job)

    def test_exception_survives_failing_error_report_and_missing_cache(self, monkeypatch):
        monkeypatch.delattr(database_tools, "_connector_cache")
        job = _job()
        db = self._db(job)
        with (
            patch.object(at, "get_db", return_value=iter([db])),
            patch.object(at, "_execute_job_query", new=AsyncMock(side_effect=RuntimeError("driver crashed"))),
            patch.object(at, "_save_result_as_message", new=AsyncMock(side_effect=RuntimeError("no db"))),
            patch.object(at, "_notify_conversation", new=AsyncMock()) as notify,
        ):
            out = at.run_analysis_job.run(str(job.id))
        assert out == {"status": "failed", "job_id": str(job.id)}
        assert job.error == "driver crashed"
        notify.assert_not_awaited()
        db.close.assert_called_once()
