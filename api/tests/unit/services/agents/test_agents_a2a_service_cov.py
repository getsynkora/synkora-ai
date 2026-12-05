"""Unit tests for src/services/agents/a2a_service.py (agent execution and DB mocked)."""

import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.agent_a2a_task import A2ATaskStatus
from src.services.agents import a2a_service as mod
from src.services.agents.a2a_service import A2AService

NOW = datetime(2026, 1, 2, tzinfo=UTC)


def _sse(payload):
    return f"data: {json.dumps(payload)}\n\n"


class _FakeStreamService:
    events: list = []
    error: Exception | None = None
    calls: list = []

    def __init__(self, agent_loader, chat_service):
        pass

    async def stream_agent_response(self, **kwargs):
        type(self).calls.append(kwargs)
        for event in type(self).events:
            yield event
        if type(self).error:
            raise type(self).error


@pytest.fixture
def stream():
    """Replace the chat stack with a canned SSE stream."""
    _FakeStreamService.events = []
    _FakeStreamService.error = None
    _FakeStreamService.calls = []
    with (
        patch("src.services.agents.chat_stream_service.ChatStreamService", _FakeStreamService),
        patch("src.services.agents.agent_manager.AgentManager", MagicMock()),
        patch("src.services.agents.agent_loader_service.AgentLoaderService", MagicMock()),
        patch("src.services.agents.chat_service.ChatService", MagicMock()),
    ):
        yield _FakeStreamService


def _agent(**kw):
    defaults = {
        "id": uuid.uuid4(),
        "tenant_id": uuid.uuid4(),
        "slug": "helper",
        "agent_name": "Helper",
        "description": "Helps",
        "agent_metadata": None,
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


def _task(status=A2ATaskStatus.SUBMITTED, **kw):
    defaults = {
        "id": uuid.uuid4(),
        "task_id": "task-1",
        "context_id": "ctx-1",
        "agent_id": uuid.uuid4(),
        "status": status,
        "updated_at": NOW,
        "output_text": None,
        "error_code": None,
        "error_message": None,
        "input_message": {"parts": [{"type": "text", "text": "hello"}, {"type": "text", "text": "there"}]},
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


def _db(*scalars):
    db = MagicMock()
    results = []
    for value in scalars:
        res = MagicMock()
        res.scalar_one_or_none.return_value = value
        results.append(res)
    db.execute = AsyncMock(side_effect=results)
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    return db


def _events(chunks):
    return [json.loads(c[len("data: ") :]) for c in chunks]


class TestHelpers:
    def test_extract_message_text_ignores_non_text_parts(self):
        message = {
            "parts": [{"type": "text", "text": "a"}, {"type": "file"}, {"type": "text"}, {"type": "text", "text": "b"}]
        }
        assert mod._extract_message_text(message) == "a  b"
        assert mod._extract_message_text({}) == ""

    def test_build_a2a_message(self):
        assert mod._build_a2a_message("hi") == {"role": "agent", "parts": [{"type": "text", "text": "hi"}]}
        assert mod._build_a2a_message("hi", role="user")["role"] == "user"

    def test_task_to_dict_completed(self):
        data = mod._task_to_dict(_task(A2ATaskStatus.COMPLETED, output_text="done"))
        assert data["id"] == "task-1"
        assert data["contextId"] == "ctx-1"
        assert data["status"] == {"state": A2ATaskStatus.COMPLETED, "timestamp": NOW.isoformat()}
        assert data["artifacts"] == [{"name": "response", "parts": [{"type": "text", "text": "done"}]}]

    def test_task_to_dict_failed_uses_default_error(self):
        data = mod._task_to_dict(_task(A2ATaskStatus.FAILED, updated_at=None, output_text="ignored"))
        assert data["status"]["timestamp"] is None
        assert data["status"]["error"] == {"code": "INTERNAL_ERROR", "message": "Agent execution failed"}
        assert "artifacts" not in data

    def test_task_to_dict_failed_with_explicit_error(self):
        data = mod._task_to_dict(_task(A2ATaskStatus.FAILED, error_code="AGENT_NOT_FOUND", error_message="gone"))
        assert data["status"]["error"] == {"code": "AGENT_NOT_FOUND", "message": "gone"}

    async def test_collect_agent_response_joins_chunks(self, stream):
        stream.events = [
            _sse({"type": "start"}),
            "event: keepalive\n\n",
            "data: {broken\n\n",
            _sse({"type": "chunk", "content": "Hel"}),
            _sse({"type": "chunk", "content": ""}),
            _sse({"type": "chunk", "content": "lo"}),
        ]
        db = MagicMock()
        assert await mod._collect_agent_response(_agent(), "hi", "ctx-9", db) == "Hello"
        call = stream.calls[0]
        assert call["agent_name"] == "helper"
        assert call["message"] == "hi"
        assert call["conversation_id"] == "ctx-9"
        assert call["db"] is db


class TestAgentCard:
    def test_default_skill(self):
        agent = _agent()
        card = A2AService().get_agent_card(agent, "https://api.example.com/")
        assert card["name"] == "Helper"
        assert card["url"] == f"https://api.example.com/api/a2a/agents/{agent.id}"
        assert card["skills"] == [{"id": "chat", "name": "Chat", "description": "Helps"}]
        assert card["capabilities"]["streaming"] is True
        assert card["authentication"] == {"schemes": ["Bearer"]}

    def test_default_skill_description_falls_back_to_agent_name(self):
        card = A2AService().get_agent_card(_agent(description=None), "https://api.example.com")
        assert card["description"] == ""
        assert card["skills"][0]["description"] == "Interact with the Helper agent"

    def test_configured_name_and_skills(self):
        skills = [{"id": "research", "name": "Research"}]
        metadata = {"integrations_config": {"a2a_name": "Public Name", "a2a_skills": skills}}
        card = A2AService().get_agent_card(_agent(agent_metadata=metadata), "https://x")
        assert card["name"] == "Public Name"
        assert card["skills"] == skills


class TestSendMessage:
    async def test_success(self):
        payload = {"contextId": "ctx-5", "message": {"parts": [{"type": "text", "text": "ping"}]}}
        agent, db = _agent(), MagicMock()
        with patch.object(mod, "_collect_agent_response", AsyncMock(return_value="pong")) as collect:
            result = await A2AService().send_message(agent, payload, db)
        collect.assert_awaited_once_with(agent, "ping", "ctx-5", db)
        assert result["contextId"] == "ctx-5"
        assert uuid.UUID(result["id"])
        assert result["status"]["state"] == A2ATaskStatus.COMPLETED
        assert result["artifacts"][0]["parts"] == [{"type": "text", "text": "pong"}]

    async def test_failure_returns_failed_task_with_generated_context(self):
        with patch.object(mod, "_collect_agent_response", AsyncMock(side_effect=RuntimeError("llm down"))):
            result = await A2AService().send_message(_agent(), {}, MagicMock())
        assert uuid.UUID(result["contextId"])
        assert result["status"]["state"] == A2ATaskStatus.FAILED
        assert result["status"]["error"] == {"code": "INTERNAL_ERROR", "message": "llm down"}
        assert "artifacts" not in result


class TestTaskLifecycle:
    async def test_create_task_persists_and_queues(self):
        agent, db = _agent(), _db()
        message = {"parts": [{"type": "text", "text": "do it"}]}
        with patch("src.tasks.a2a_tasks.execute_a2a_task") as celery_task:
            task = await A2AService().create_task(
                agent, {"id": "client-task", "contextId": "ctx-7", "message": message}, {"ip": "1.1.1.1"}, db
            )
        assert task.task_id == "client-task"
        assert task.context_id == "ctx-7"
        assert task.agent_id == agent.id
        assert task.tenant_id == agent.tenant_id
        assert task.status == A2ATaskStatus.SUBMITTED
        assert task.input_message == message
        assert task.caller_info == {"ip": "1.1.1.1"}
        assert task.expires_at > datetime.now(UTC)
        db.add.assert_called_once_with(task)
        db.commit.assert_awaited_once()
        celery_task.delay.assert_called_once_with(str(task.id))

    async def test_create_task_generates_ids(self):
        with patch("src.tasks.a2a_tasks.execute_a2a_task"):
            task = await A2AService().create_task(_agent(), {}, None, _db())
        assert uuid.UUID(task.task_id)
        assert uuid.UUID(task.context_id)
        assert task.input_message == {}

    async def test_get_task(self):
        task = _task()
        db = _db(task)
        agent_id = uuid.uuid4()
        assert await A2AService().get_task(str(agent_id), "task-1", db) is task
        params = db.execute.await_args.args[0].compile().params
        assert agent_id in params.values()
        assert "task-1" in params.values()

    @pytest.mark.parametrize("status", [A2ATaskStatus.SUBMITTED, A2ATaskStatus.WORKING, A2ATaskStatus.INPUT_REQUIRED])
    async def test_cancel_active_task(self, status):
        task, db = _task(status), _db()
        result = await A2AService().cancel_task(task, db)
        assert result.status == A2ATaskStatus.CANCELED
        assert result.updated_at > NOW
        db.commit.assert_awaited_once()

    async def test_cancel_finished_task_is_noop(self):
        task, db = _task(A2ATaskStatus.COMPLETED), _db()
        result = await A2AService().cancel_task(task, db)
        assert result.status == A2ATaskStatus.COMPLETED
        db.commit.assert_not_awaited()


class TestStreamTask:
    async def test_streams_chunks_then_completion(self, stream):
        stream.events = [
            _sse({"type": "chunk", "content": "Hel"}),
            "data: {broken\n\n",
            "comment\n\n",
            _sse({"type": "status", "content": "thinking"}),
            _sse({"type": "chunk", "content": "lo"}),
        ]
        task, db = _task(), _db()
        events = _events([e async for e in A2AService().stream_task(_agent(), task, db)])

        assert events[0] == {"id": "task-1", "status": {"state": A2ATaskStatus.WORKING}}
        assert [e["artifact"]["parts"][0]["text"] for e in events[1:3]] == ["Hel", "lo"]
        assert all(e["artifact"]["append"] is True for e in events[1:3])
        final = events[-1]
        assert final["status"]["state"] == A2ATaskStatus.COMPLETED
        assert final["artifacts"][0]["parts"][0]["text"] == "Hello"
        assert task.status == A2ATaskStatus.COMPLETED
        assert task.output_text == "Hello"
        assert db.commit.await_count == 2
        assert stream.calls[0]["message"] == "hello there"
        assert stream.calls[0]["conversation_id"] == "ctx-1"

    async def test_stream_failure_marks_task_failed(self, stream):
        stream.events = [_sse({"type": "chunk", "content": "partial"})]
        stream.error = RuntimeError("model crashed")
        task, db = _task(), _db()
        events = _events([e async for e in A2AService().stream_task(_agent(), task, db)])
        assert events[-1]["status"]["state"] == A2ATaskStatus.FAILED
        assert events[-1]["status"]["error"] == {"code": "INTERNAL_ERROR", "message": "model crashed"}
        assert task.status == A2ATaskStatus.FAILED
        assert task.error_code == "INTERNAL_ERROR"
        assert task.error_message == "model crashed"
        assert task.output_text is None


class TestExecuteTask:
    def _session(self, db):
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=db)
        ctx.__aexit__ = AsyncMock(return_value=False)
        return MagicMock(return_value=ctx)

    async def _run(self, db, collect=None):
        with (
            patch("src.core.database.reset_async_engine") as reset,
            patch("src.core.database.create_celery_async_session", return_value=self._session(db)),
            patch.object(mod, "_collect_agent_response", collect or AsyncMock(return_value="result")) as collected,
        ):
            await A2AService().execute_task(str(uuid.uuid4()))
        reset.assert_called_once_with()
        return collected

    async def test_task_not_found(self):
        db = _db(None)
        collected = await self._run(db)
        collected.assert_not_awaited()
        db.commit.assert_not_awaited()

    async def test_already_processed_task_is_skipped(self):
        task = _task(A2ATaskStatus.WORKING)
        db = _db(task)
        collected = await self._run(db)
        collected.assert_not_awaited()
        assert task.status == A2ATaskStatus.WORKING
        assert db.execute.await_count == 1

    async def test_agent_missing_fails_task(self):
        task = _task()
        db = _db(task, None)
        collected = await self._run(db)
        collected.assert_not_awaited()
        assert task.status == A2ATaskStatus.FAILED
        assert task.error_code == "AGENT_NOT_FOUND"
        assert str(task.agent_id) in task.error_message
        db.commit.assert_awaited_once()

    async def test_successful_execution(self):
        task, agent = _task(), _agent()
        db = _db(task, agent)
        collected = await self._run(db)
        collected.assert_awaited_once_with(agent, "hello there", "ctx-1", db)
        assert task.status == A2ATaskStatus.COMPLETED
        assert task.output_text == "result"
        assert db.commit.await_count == 2

    async def test_execution_error_is_recorded(self):
        task = _task()
        db = _db(task, _agent())
        await self._run(db, AsyncMock(side_effect=RuntimeError("tool exploded")))
        assert task.status == A2ATaskStatus.FAILED
        assert task.error_code == "INTERNAL_ERROR"
        assert task.error_message == "tool exploded"
        assert db.commit.await_count == 2
