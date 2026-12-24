"""Additional unit tests for src/services/agents/chat_service.py."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.message import MessageRole, MessageStatus
from src.services.agents import chat_service as mod
from src.services.agents.chat_service import ChatService

CONV_ID = uuid.uuid4()


def _db(conversation=None, execute_error=None):
    db = MagicMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = conversation
    db.execute = AsyncMock(return_value=result, side_effect=execute_error)
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    db.rollback = AsyncMock()
    return db


def _conversation(count=3):
    return SimpleNamespace(message_count=count, increment_message_count=MagicMock())


@pytest.fixture
def cache():
    service = MagicMock()
    service.append_message = AsyncMock()
    service.set_conversation_metadata = AsyncMock()
    with patch.object(mod, "get_conversation_cache", return_value=service):
        yield service


async def _drain_background_tasks():
    import asyncio

    pending = list(mod._bg_cache_tasks)
    if pending:
        await asyncio.gather(*pending)


class TestSaveUserMessage:
    async def test_missing_conversation(self, cache):
        db = _db(None)
        assert await ChatService.save_user_message(CONV_ID, "hi", db) is None
        db.add.assert_not_called()

    async def test_db_failure_rolls_back(self, cache):
        db = _db(_conversation())
        db.commit.side_effect = RuntimeError("deadlock")
        assert await ChatService.save_user_message(CONV_ID, "hi", db) is None
        db.rollback.assert_awaited_once()

    async def test_a_saved_message_is_cached_with_how_many_files_came_with_it(self, cache):
        db = _db(_conversation())
        db.get = AsyncMock(return_value=_conversation())
        files = [{"file_name": "a.md"}, {"file_name": "b.png"}]

        assert await ChatService.save_user_message(CONV_ID, "", db, attachments=files) is not None
        assert await ChatService.save_user_message(CONV_ID, "plain", db) is not None
        await _drain_background_tasks()

        sent = [call.kwargs["message"] for call in cache.append_message.call_args_list]
        assert sent == [{"role": "user", "content": "", "attachment_count": 2}, {"role": "user", "content": "plain"}]


class TestSaveAssistantMessage:
    async def test_missing_conversation(self, cache):
        db = _db(None)
        assert await ChatService.save_assistant_message(CONV_ID, "answer", db=db) is None
        db.add.assert_not_called()

    async def test_saves_message_with_metadata_and_updates_caches(self, cache):
        conversation = _conversation(count=4)
        db = _db(conversation)
        message = await ChatService.save_assistant_message(
            CONV_ID,
            "answer",
            sources=[{"title": "doc"}],
            usage={"total_tokens": 99},
            reasoning_content="because",
            db=db,
        )
        await _drain_background_tasks()

        assert message.role == MessageRole.ASSISTANT
        assert message.status == MessageStatus.COMPLETED
        assert message.content == "answer"
        assert message.conversation_id == CONV_ID
        assert message.message_metadata["reasoning_content"] == "because"
        db.add.assert_called_once_with(message)
        conversation.increment_message_count.assert_called_once()
        db.commit.assert_awaited_once()
        # Neither row is read back after the commit: that was a second transaction before the reply was done.
        db.refresh.assert_not_awaited()

        append = cache.append_message.call_args.kwargs
        assert append["conversation_id"] == str(CONV_ID)
        assert append["message"] == {"role": "assistant", "content": "answer", "reasoning_content": "because"}
        meta = cache.set_conversation_metadata.call_args.kwargs
        assert meta["conversation_id"] == str(CONV_ID)
        assert meta["metadata"]["total_messages"] == 5  # the four before, plus this reply
        assert meta["metadata"]["total_tokens"] == 99

    async def test_without_usage_does_not_touch_metadata_cache(self, cache):
        db = _db(_conversation())
        message = await ChatService.save_assistant_message(CONV_ID, "answer", db=db)
        await _drain_background_tasks()
        assert message is not None
        assert "reasoning_content" not in message.message_metadata
        cache.set_conversation_metadata.assert_not_called()
        assert cache.append_message.call_args.kwargs["message"] == {"role": "assistant", "content": "answer"}

    async def test_db_failure_rolls_back(self, cache):
        db = _db(execute_error=RuntimeError("connection lost"))
        assert await ChatService.save_assistant_message(CONV_ID, "answer", db=db) is None
        db.rollback.assert_awaited_once()


class TestCacheHelpers:
    def test_append_failure_is_swallowed(self):
        with patch.object(mod, "get_conversation_cache", side_effect=RuntimeError("redis down")):
            assert ChatService._append_message_to_cache("c", "user", "hi") is None

    def test_metadata_failure_is_swallowed(self):
        with patch.object(mod, "get_conversation_cache", side_effect=RuntimeError("redis down")):
            assert ChatService._update_conversation_metadata_cache("c", 1, 2) is None


class TestUpdateAgentStats:
    async def test_success_increments_both_counters(self):
        db = _db()
        agent = SimpleNamespace(id=uuid.uuid4())
        await ChatService.update_agent_stats(agent, True, db)
        sql = str(db.execute.await_args.args[0])
        assert "execution_count=(agents.execution_count +" in sql
        assert "success_count=(agents.success_count +" in sql
        db.commit.assert_awaited_once()

    async def test_failure_only_increments_execution_count(self):
        db = _db()
        await ChatService.update_agent_stats(SimpleNamespace(id=uuid.uuid4()), False, db)
        sql = str(db.execute.await_args.args[0])
        assert "execution_count=" in sql
        assert "success_count=" not in sql

    async def test_db_error_rolls_back(self):
        db = _db(execute_error=RuntimeError("db"))
        await ChatService.update_agent_stats(SimpleNamespace(id=uuid.uuid4()), True, db)
        db.rollback.assert_awaited_once()
        db.commit.assert_not_awaited()


class TestQueueCreditDeduction:
    def _call(self, **kw):
        ids = {k: uuid.uuid4() for k in ("tenant_id", "agent_id", "conversation_id", "message_id")}
        ChatService.queue_credit_deduction(**ids, agent_name="bot", model="gpt-4", content="hello", **kw)
        return ids

    def test_queues_celery_task(self):
        action = SimpleNamespace(name="CHAT_MESSAGE_GPT4")
        with (
            patch.object(mod, "get_chat_action_type", return_value=action) as get_action,
            patch.object(mod, "deduct_credits_async") as task,
        ):
            ids = self._call(quota_key="quota:1")
        get_action.assert_called_once_with("gpt-4")
        kwargs = task.delay.call_args.kwargs
        assert kwargs["tenant_id"] == str(ids["tenant_id"])
        assert kwargs["agent_id"] == str(ids["agent_id"])
        assert kwargs["user_id"] is None
        assert kwargs["action_type"] == "CHAT_MESSAGE_GPT4"
        assert "quota:1" in str(kwargs)

    def test_broker_failure_is_swallowed(self):
        with patch.object(mod, "deduct_credits_async") as task:
            task.delay.side_effect = ConnectionError("broker down")
            self._call()
        task.delay.assert_called_once()


class TestMarkMessageFailed:
    async def test_marks_failed(self):
        db = _db()
        message = SimpleNamespace(id=uuid.uuid4())
        await ChatService.mark_message_failed(message, "LLM timeout", db)
        stmt = db.execute.await_args.args[0]
        params = stmt.compile().params
        assert params["status"] == MessageStatus.FAILED
        assert params["error"] == "LLM timeout"
        db.commit.assert_awaited_once()

    async def test_db_error_rolls_back(self):
        db = _db(execute_error=RuntimeError("db"))
        await ChatService.mark_message_failed(SimpleNamespace(id=uuid.uuid4()), "x", db)
        db.rollback.assert_awaited_once()
