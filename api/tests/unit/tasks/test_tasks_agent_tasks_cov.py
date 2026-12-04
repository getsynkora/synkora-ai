"""Coverage tests for src/tasks/agent_tasks.py (error handling, retries, spawn task)."""

import asyncio
import json
from contextlib import ExitStack, contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.tasks import agent_tasks
from src.tasks.agent_tasks import (
    PermanentTaskError,
    RetryableTaskError,
    _update_event_failure,
    execute_spawn_agent_task,
    process_webhook_event,
)


class _Retry(Exception):
    pass


class _CM:
    def __init__(self, db):
        self._db = db

    async def __aenter__(self):
        return self._db

    async def __aexit__(self, *args):
        return False


def _chunk(text):
    return "data: " + json.dumps({"type": "chunk", "content": text})


def _query(first):
    q = MagicMock()
    q.filter.return_value.first.return_value = first
    return q


@pytest.fixture(autouse=True)
def _restore_event_loop_policy_state():
    """The tasks call asyncio.set_event_loop() with a loop they later close; clear it afterwards."""
    yield
    asyncio.set_event_loop(None)


@contextmanager
def _env(db, stream, output_service=None):
    """Patch every collaborator of the two agent tasks; yields the ChatStreamService instance mock."""
    async_db = AsyncMock()
    async_db.add = MagicMock()
    stream_instance = MagicMock()
    stream_instance.stream_agent_response = stream
    with ExitStack() as stack:
        stack.enter_context(patch.object(agent_tasks, "SessionLocal", return_value=db))
        stack.enter_context(patch("src.services.agents.agent_manager.AgentManager"))
        stack.enter_context(patch("src.services.agents.agent_loader_service.AgentLoaderService"))
        stack.enter_context(patch("src.services.agents.chat_service.ChatService"))
        stack.enter_context(
            patch("src.services.agents.chat_stream_service.ChatStreamService", return_value=stream_instance)
        )
        stack.enter_context(patch("src.core.database.reset_async_engine"))
        stack.enter_context(patch("src.core.database.create_celery_async_session", return_value=lambda: _CM(async_db)))
        if output_service is not None:
            stack.enter_context(
                patch("src.services.agent_output_service.AgentOutputService", return_value=output_service)
            )
        yield stream_instance


@contextmanager
def _retries(task, n):
    task.push_request(retries=n)
    try:
        yield
    finally:
        task.pop_request()


def _webhook_db(event, extra_event_lookups=0, agent=True):
    webhook = SimpleNamespace(id=uuid4(), agent_id=uuid4(), provider="github")
    agent_db = SimpleNamespace(id=uuid4(), agent_name="bot", tenant_id=uuid4()) if agent else None
    db = MagicMock()
    db.query.side_effect = [_query(webhook), _query(event), _query(agent_db)] + [
        _query(event) for _ in range(extra_event_lookups)
    ]
    return db


def _event(status="pending"):
    return SimpleNamespace(id=uuid4(), status=status, retry_count=0, error_message=None, processing_completed_at=None)


def _call_webhook(event):
    return process_webhook_event.run(str(uuid4()), str(event.id), {"event_type": "push"})


class TestProcessWebhookEvent:
    def test_non_pending_event_is_skipped(self):
        event = _event(status="processing")
        db = _webhook_db(event)
        with _env(db, MagicMock()) as stream:
            assert _call_webhook(event) is None
        assert event.status == "processing"
        stream.stream_agent_response.assert_not_called()
        db.commit.assert_not_called()
        db.close.assert_called_once()

    def test_retry_attempt_with_tool_only_response(self):
        """Non-chunk and malformed SSE events yield no text; event still completes and no outputs are sent."""
        event = _event()
        db = _webhook_db(event)

        async def stream(**_kwargs):
            asyncio.get_running_loop().create_task(asyncio.sleep(0))
            yield "data: {not json"
            yield "event: ping"
            yield "data: " + json.dumps({"type": "tool_call"})

        output = MagicMock()
        output.send_outputs = AsyncMock()
        with _env(db, stream, output), _retries(process_webhook_event, 2):
            assert _call_webhook(event) is None
        assert event.status == "completed"
        assert event.retry_count == 2
        assert event.processing_completed_at is not None
        output.send_outputs.assert_not_called()

    def test_failed_delivery_does_not_fail_event(self):
        event = _event()
        db = _webhook_db(event)

        async def stream(**_kwargs):
            yield _chunk("hello ")
            yield _chunk("world")

        ok = SimpleNamespace(status="delivered", provider=SimpleNamespace(value="slack"), error_message=None)
        bad = SimpleNamespace(status="failed", provider=SimpleNamespace(value="email"), error_message="smtp down")
        output = MagicMock()
        output.send_outputs = AsyncMock(return_value=[ok, bad])
        with _env(db, stream, output):
            _call_webhook(event)
        assert event.status == "completed"
        kwargs = output.send_outputs.await_args.kwargs
        assert kwargs["agent_response"] == "hello world"
        assert kwargs["trigger_type"] == "webhook"
        assert kwargs["context"]["agent_name"] == "bot"
        assert kwargs["context"]["event_type"] == "push"

    def test_permanent_task_error_marks_failed_without_retry(self):
        event = _event()
        db = _webhook_db(event, extra_event_lookups=1)

        async def stream(**_kwargs):
            raise PermanentTaskError("config gone")
            yield

        with _env(db, stream), patch.object(process_webhook_event, "retry") as retry:
            assert _call_webhook(event) is None
        retry.assert_not_called()
        assert event.status == "failed"
        assert event.error_message == "config gone"
        assert event.processing_completed_at is not None

    def test_retryable_task_error_reraised_and_marked_retrying(self):
        event = _event()
        db = _webhook_db(event, extra_event_lookups=1)

        async def stream(**_kwargs):
            raise RetryableTaskError("timeout")
            yield

        with _env(db, stream), _retries(process_webhook_event, 1), pytest.raises(RetryableTaskError):
            _call_webhook(event)
        assert event.status == "retrying"
        assert event.retry_count == 1
        assert event.error_message == "timeout"

    def test_generic_permanent_message_not_retried(self):
        event = _event()
        db = _webhook_db(event, extra_event_lookups=1)

        async def stream(**_kwargs):
            raise RuntimeError("Repository not found")
            yield

        with _env(db, stream), patch.object(process_webhook_event, "retry") as retry:
            assert _call_webhook(event) is None
        retry.assert_not_called()
        assert event.status == "failed"
        assert event.error_message == "Repository not found"

    def test_max_retries_exhausted(self):
        event = _event()
        db = _webhook_db(event, extra_event_lookups=1)

        async def stream(**_kwargs):
            raise RuntimeError("connection reset")
            yield

        with (
            _env(db, stream),
            _retries(process_webhook_event, process_webhook_event.max_retries),
            patch.object(process_webhook_event, "retry") as retry,
        ):
            assert _call_webhook(event) is None
        retry.assert_not_called()
        assert event.status == "failed"
        assert event.error_message == "Max retries exhausted. Last error: connection reset"

    def test_transient_error_schedules_retry(self):
        event = _event()
        db = _webhook_db(event, extra_event_lookups=1)

        async def stream(**_kwargs):
            raise RuntimeError("connection reset")
            yield

        with (
            _env(db, stream),
            patch.object(process_webhook_event, "retry", side_effect=_Retry()) as retry,
            pytest.raises(_Retry),
        ):
            _call_webhook(event)
        assert str(retry.call_args.kwargs["exc"]) == "connection reset"
        assert event.status == "retrying"
        db.close.assert_called_once()


class TestUpdateEventFailure:
    def test_final_failure_truncates_message(self):
        event = _event()
        db = MagicMock()
        db.query.return_value = _query(event)
        _update_event_failure(db, str(event.id), "e" * 1500, is_final=True, retry_count=3)
        assert event.status == "failed"
        assert event.retry_count == 3
        assert event.error_message == "e" * 1000
        assert event.processing_completed_at is not None
        db.commit.assert_called_once()

    def test_empty_message_stored_as_none_when_retrying(self):
        event = _event()
        db = MagicMock()
        db.query.return_value = _query(event)
        _update_event_failure(db, str(event.id), "", is_final=False)
        assert event.status == "retrying"
        assert event.error_message is None
        assert event.processing_completed_at is None

    def test_missing_event_is_noop(self):
        db = MagicMock()
        db.query.return_value = _query(None)
        _update_event_failure(db, str(uuid4()), "x", is_final=True)
        db.commit.assert_not_called()

    def test_db_error_is_swallowed(self):
        db = MagicMock()
        db.query.side_effect = RuntimeError("db down")
        assert _update_event_failure(db, str(uuid4()), "x", is_final=True) is None
        db.commit.assert_not_called()


def _spawn(db, **kwargs):
    return execute_spawn_agent_task.run(str(uuid4()), str(uuid4()), "Find the bug", **kwargs)


def _spawn_db(parent=True):
    db = MagicMock()
    agent = SimpleNamespace(agent_name="parent-agent", tenant_id=uuid4()) if parent else None
    db.query.return_value = _query(agent)
    return db, agent


class TestExecuteSpawnAgentTask:
    def test_parent_agent_not_found(self):
        db, _ = _spawn_db(parent=False)
        with _env(db, MagicMock()) as stream:
            out = _spawn(db)
        assert out["success"] is False
        assert "not found" in out["error"]
        stream.stream_agent_response.assert_not_called()
        db.close.assert_called_once()

    def test_worker_prompt_self_clone_returns_text(self):
        db, agent = _spawn_db()
        seen = {}

        async def stream(**kwargs):
            seen.update(kwargs)
            asyncio.get_running_loop().create_task(asyncio.sleep(0))
            yield _chunk("found ")
            yield "data: {broken"
            yield "comment"
            yield _chunk("it")

        with _env(db, stream):
            out = _spawn(db)
        assert out == {"success": True, "result": "found it"}
        assert seen["agent_name"] == "parent-agent"
        assert seen["tenant_id"] == str(agent.tenant_id)
        assert seen["override_system_prompt"] == agent_tasks._WORKER_SYSTEM_PROMPT
        assert seen["override_agentic_config"] == {"parallel_tools": True}
        assert "Find the bug" in seen["message"]

    def test_registered_sub_agent_without_text_response(self):
        db, _ = _spawn_db()
        seen = {}

        async def stream(**kwargs):
            seen.update(kwargs)
            yield "data: " + json.dumps({"type": "tool_call"})

        with _env(db, stream):
            out = _spawn(db, target_agent_name="researcher", use_worker_prompt=False)
        assert out == {"success": True, "result": "Task completed (agent used tools to handle the request)"}
        assert seen["agent_name"] == "researcher"
        assert "override_system_prompt" not in seen

    def test_hung_background_tasks_are_cancelled(self):
        db, _ = _spawn_db()
        background = []

        async def stream(**_kwargs):
            background.append(asyncio.get_running_loop().create_task(asyncio.sleep(3600)))
            yield _chunk("done")

        async def fake_wait(tasks, timeout=None):
            assert timeout == 5.0
            return set(), set(tasks)

        with _env(db, stream), patch("asyncio.wait", new=fake_wait):
            out = _spawn(db)
        assert out == {"success": True, "result": "done"}
        assert background[0].cancelled()

    def test_permanent_error_returned_without_retry(self):
        db, _ = _spawn_db()

        async def stream(**_kwargs):
            raise RuntimeError("Unauthorized")
            yield

        with _env(db, stream), patch.object(execute_spawn_agent_task, "retry") as retry:
            out = _spawn(db)
        assert out == {"success": False, "error": "Unauthorized"}
        retry.assert_not_called()

    def test_max_retries_exhausted(self):
        db, _ = _spawn_db()

        async def stream(**_kwargs):
            raise RuntimeError("timed out")
            yield

        with _env(db, stream), _retries(execute_spawn_agent_task, execute_spawn_agent_task.max_retries):
            out = _spawn(db)
        assert out == {"success": False, "error": "Max retries exhausted. Last error: timed out"}

    def test_transient_error_schedules_retry(self):
        db, _ = _spawn_db()

        async def stream(**_kwargs):
            raise RuntimeError("timed out")
            yield

        with (
            _env(db, stream),
            patch.object(execute_spawn_agent_task, "retry", side_effect=_Retry()) as retry,
            pytest.raises(_Retry),
        ):
            _spawn(db)
        assert str(retry.call_args.kwargs["exc"]) == "timed out"
        db.close.assert_called_once()
