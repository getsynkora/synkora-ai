"""Unit tests for TelegramPollingService (long-polling lifecycle and message handling)."""

from __future__ import annotations

import asyncio
import json
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from telegram.ext import CommandHandler, MessageHandler

from src.models.conversation import Conversation, ConversationStatus
from src.models.message import MessageRole
from src.models.telegram_bot import TelegramBot, TelegramConversation
from src.services.telegram import telegram_polling_service as mod
from src.services.telegram.telegram_polling_service import TelegramPollingService


def _telegram_bot(**overrides):
    bot = MagicMock()
    bot.id = uuid4()
    bot.agent_id = uuid4()
    bot.tenant_id = uuid4()
    bot.created_by = uuid4()
    bot.bot_name = "TestBot"
    bot.bot_username = "testbot"
    bot.telegram_bot_id = 111
    bot.bot_token = "encrypted"
    bot.connection_status = "disconnected"
    bot.last_error = "stale"
    for key, value in overrides.items():
        setattr(bot, key, value)
    return bot


def _agent(**overrides):
    agent = MagicMock()
    agent.agent_name = "Test Agent"
    agent.slug = "test-agent"
    agent.description = "desc"
    agent.tools_config = {}
    for key, value in overrides.items():
        setattr(agent, key, value)
    return agent


def _decision(action="run"):
    return MagicMock(action=action, reason="r", actionable=0.9)


def _scalar_result(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


def _sse(payload) -> str:
    return "data: " + json.dumps(payload)


@pytest.fixture
def db():
    session = AsyncMock(spec=AsyncSession)
    session.add = MagicMock()
    return session


@pytest.fixture
def service(db, monkeypatch):
    monkeypatch.setattr(TelegramPollingService, "_active_applications", {})
    return TelegramPollingService(db, agent_manager=MagicMock())


@pytest.fixture
def context():
    ctx = MagicMock()
    ctx.bot = AsyncMock()
    ctx.bot.send_message.return_value = MagicMock(message_id=9001)
    return ctx


@contextmanager
def _chat_stack(events, decision=None, history=None):
    """Patch the gate + chat streaming infrastructure used by _handle_message."""

    async def _stream(**_kwargs):
        for event in events:
            yield event

    stream_service = MagicMock()
    stream_service.stream_agent_response = MagicMock(side_effect=_stream)
    with ExitStack() as stack:
        stack.enter_context(
            patch(
                "src.services.agents.context_relevance_pruner.resolve_typesafe_client_for_pruning",
                AsyncMock(return_value=None),
            )
        )
        stack.enter_context(
            patch(
                "src.services.slack.slack_bot_gate.evaluate_slack_message",
                AsyncMock(return_value=decision or _decision()),
            )
        )
        stack.enter_context(patch("src.services.agents.agent_loader_service.AgentLoaderService"))
        stack.enter_context(patch("src.services.agents.chat_service.ChatService"))
        stack.enter_context(
            patch("src.services.agents.chat_stream_service.ChatStreamService", return_value=stream_service)
        )
        stack.enter_context(
            patch(
                "src.services.conversation_service.ConversationService.get_conversation_history_cached",
                AsyncMock(return_value=history if history is not None else [{"role": "user", "content": "old"}]),
            )
        )
        yield stream_service


async def _call_handle(service, telegram_bot, context, **overrides):
    kwargs = {
        "telegram_bot": telegram_bot,
        "chat_id": 123,
        "chat_type": "private",
        "chat_title": None,
        "user_id": 456,
        "user_name": "tester",
        "user_first_name": "Test",
        "user_last_name": "User",
        "text": "hello there",
        "message_id": 789,
        "context": context,
    }
    kwargs.update(overrides)
    await service._handle_message(**kwargs)


class TestInit:
    def test_active_applications_is_shared_class_storage(self, service, db):
        other = TelegramPollingService(db, agent_manager=MagicMock())
        service.active_applications["abc"] = "app"
        assert other.active_applications == {"abc": "app"}

    def test_creates_agent_manager_when_not_supplied(self, db):
        with patch.object(mod, "AgentManager") as manager_cls:
            svc = TelegramPollingService(db)
        assert svc.agent_manager is manager_cls.return_value


class TestStartBot:
    async def test_start_bot_success(self, service, db):
        telegram_bot = _telegram_bot(bot_username=None, telegram_bot_id=None)
        application = MagicMock()
        application.initialize = AsyncMock()
        api_bot = AsyncMock()
        api_bot.get_me.return_value = MagicMock(username="fetched_name", id=777)
        service._run_polling = AsyncMock()
        service._register_handlers = MagicMock()

        with (
            patch.object(mod, "decrypt_value", return_value="123:tok") as decrypt,
            patch.object(mod, "Application") as application_cls,
            patch.object(mod, "Bot", return_value=api_bot) as bot_cls,
        ):
            application_cls.builder.return_value.token.return_value.build.return_value = application
            assert await service.start_bot(telegram_bot) is True
            await asyncio.sleep(0)  # let the background polling task run

        decrypt.assert_called_once_with("encrypted")
        application_cls.builder.return_value.token.assert_called_once_with("123:tok")
        bot_cls.assert_called_once_with(token="123:tok")
        assert telegram_bot.bot_username == "fetched_name"
        assert telegram_bot.telegram_bot_id == 777
        api_bot.delete_webhook.assert_awaited_once_with(drop_pending_updates=False)
        service._register_handlers.assert_called_once_with(application, telegram_bot)
        application.initialize.assert_awaited_once()
        service._run_polling.assert_awaited_once_with(application, telegram_bot)
        assert service.active_applications[str(telegram_bot.id)] is application
        assert telegram_bot.connection_status == "connected"
        assert telegram_bot.last_error is None
        assert isinstance(telegram_bot.last_connected_at, datetime)
        db.commit.assert_awaited_once()

    async def test_start_bot_keeps_existing_bot_identity(self, service):
        telegram_bot = _telegram_bot()
        api_bot = AsyncMock()
        api_bot.get_me.return_value = MagicMock(username="other", id=999)
        service._run_polling = AsyncMock()
        with (
            patch.object(mod, "decrypt_value", return_value="t"),
            patch.object(mod, "Application") as application_cls,
            patch.object(mod, "Bot", return_value=api_bot),
        ):
            application_cls.builder.return_value.token.return_value.build.return_value = MagicMock(
                initialize=AsyncMock()
            )
            assert await service.start_bot(telegram_bot) is True
            await asyncio.sleep(0)
        assert telegram_bot.bot_username == "testbot"
        assert telegram_bot.telegram_bot_id == 111

    async def test_start_bot_failure_records_error(self, service, db):
        telegram_bot = _telegram_bot()
        with patch.object(mod, "decrypt_value", side_effect=ValueError("bad key")):
            assert await service.start_bot(telegram_bot) is False
        assert telegram_bot.connection_status == "error"
        assert telegram_bot.last_error == "bad key"
        assert service.active_applications == {}
        db.commit.assert_awaited_once()


class TestRunPolling:
    async def test_polls_until_bot_removed_from_active_applications(self, service, db):
        telegram_bot = _telegram_bot()
        application = MagicMock()
        application.start = AsyncMock()
        application.updater.start_polling = AsyncMock()
        service.active_applications[str(telegram_bot.id)] = application

        async def _fake_sleep(_seconds):
            service.active_applications.pop(str(telegram_bot.id))

        with patch("asyncio.sleep", AsyncMock(side_effect=_fake_sleep)) as sleep:
            await service._run_polling(application, telegram_bot)

        application.start.assert_awaited_once()
        application.updater.start_polling.assert_awaited_once_with(
            drop_pending_updates=False, allowed_updates=mod.Update.ALL_TYPES
        )
        sleep.assert_awaited_once_with(1)
        db.commit.assert_not_awaited()

    async def test_polling_error_marks_bot_as_errored(self, service, db):
        telegram_bot = _telegram_bot()
        application = MagicMock()
        application.start = AsyncMock(side_effect=RuntimeError("conflict"))
        await service._run_polling(application, telegram_bot)
        assert telegram_bot.connection_status == "error"
        assert telegram_bot.last_error == "conflict"
        db.commit.assert_awaited_once()


class TestStopBot:
    async def test_stops_running_application(self, service, db):
        bot_id = uuid4()
        application = MagicMock()
        application.updater.running = True
        application.updater.stop = AsyncMock()
        application.running = True
        application.stop = AsyncMock()
        application.shutdown = AsyncMock()
        service.active_applications[str(bot_id)] = application
        record = _telegram_bot(connection_status="connected")
        db.get.return_value = record

        assert await service.stop_bot(bot_id) is True

        application.updater.stop.assert_awaited_once()
        application.stop.assert_awaited_once()
        application.shutdown.assert_awaited_once()
        assert str(bot_id) not in service.active_applications
        db.get.assert_awaited_once_with(TelegramBot, bot_id)
        assert record.connection_status == "disconnected"
        db.commit.assert_awaited_once()

    async def test_skips_stop_calls_for_idle_application(self, service, db):
        bot_id = uuid4()
        application = MagicMock()
        application.updater.running = False
        application.updater.stop = AsyncMock()
        application.running = False
        application.stop = AsyncMock()
        application.shutdown = AsyncMock()
        service.active_applications[str(bot_id)] = application
        db.get.return_value = None

        assert await service.stop_bot(bot_id) is True

        application.updater.stop.assert_not_awaited()
        application.stop.assert_not_awaited()
        application.shutdown.assert_awaited_once()
        db.commit.assert_not_awaited()

    async def test_bot_not_running_still_marks_disconnected(self, service, db):
        record = _telegram_bot(connection_status="connected")
        db.get.return_value = record
        assert await service.stop_bot(uuid4()) is True
        assert record.connection_status == "disconnected"

    async def test_failure_returns_false(self, service, db):
        bot_id = uuid4()
        application = MagicMock()
        application.updater = None
        application.running = False
        application.shutdown = AsyncMock(side_effect=RuntimeError("shutdown failed"))
        service.active_applications[str(bot_id)] = application
        assert await service.stop_bot(bot_id) is False
        db.get.assert_not_awaited()


class TestRegisterHandlers:
    def _register(self, service, telegram_bot):
        application = MagicMock()
        service._handle_message = AsyncMock()
        service._register_handlers(application, telegram_bot)
        handlers = [call.args[0] for call in application.add_handler.call_args_list]
        assert isinstance(handlers[0], CommandHandler)
        assert isinstance(handlers[1], MessageHandler)
        return handlers[0].callback, handlers[1].callback

    def _update(self, text="hi", is_bot=False):
        update = MagicMock()
        update.effective_chat.id = 10
        update.effective_chat.type = "group"
        update.effective_chat.title = "Team"
        update.effective_user.id = 20
        update.effective_user.username = "u"
        update.effective_user.first_name = "F"
        update.effective_user.last_name = "L"
        update.effective_user.is_bot = is_bot
        update.message.text = text
        update.message.message_id = 30
        return update

    async def test_start_command_handler(self, service):
        telegram_bot = _telegram_bot()
        handle_start, _ = self._register(service, telegram_bot)
        ctx = MagicMock()
        await handle_start(self._update(), ctx)
        service._handle_message.assert_awaited_once_with(
            telegram_bot=telegram_bot,
            chat_id=10,
            chat_type="group",
            chat_title="Team",
            user_id=20,
            user_name="u",
            user_first_name="F",
            user_last_name="L",
            text="/start",
            message_id=30,
            context=ctx,
            is_start_command=True,
        )

    async def test_start_command_without_message_or_chat(self, service):
        handle_start, _ = self._register(service, _telegram_bot())
        update = self._update()
        update.message = None
        await handle_start(update, MagicMock())
        assert service._handle_message.await_args.kwargs["message_id"] is None

        service._handle_message.reset_mock()
        update.effective_chat = None
        await handle_start(update, MagicMock())
        service._handle_message.assert_not_awaited()

    async def test_text_message_handler(self, service):
        telegram_bot = _telegram_bot()
        _, handle_message = self._register(service, telegram_bot)
        ctx = MagicMock()
        await handle_message(self._update(text="what's up"), ctx)
        service._handle_message.assert_awaited_once_with(
            telegram_bot=telegram_bot,
            chat_id=10,
            chat_type="group",
            chat_title="Team",
            user_id=20,
            user_name="u",
            user_first_name="F",
            user_last_name="L",
            text="what's up",
            message_id=30,
            context=ctx,
        )

    async def test_text_message_handler_ignores_unusable_updates(self, service):
        _, handle_message = self._register(service, _telegram_bot())

        no_text = self._update(text=None)
        no_user = self._update()
        no_user.effective_user = None
        from_bot = self._update(is_bot=True)
        for update in (no_text, no_user, from_bot):
            await handle_message(update, MagicMock())

        service._handle_message.assert_not_awaited()


class TestHandleMessage:
    async def test_start_command_sends_welcome_and_records_message_id(self, service, db, context):
        telegram_bot = _telegram_bot()
        service._get_or_create_conversation = AsyncMock(return_value=MagicMock())
        tg_conv = MagicMock()
        service._get_telegram_conversation = AsyncMock(return_value=tg_conv)

        await _call_handle(
            service,
            telegram_bot,
            context,
            text="/start",
            user_first_name=None,
            user_last_name=None,
            is_start_command=True,
        )

        context.bot.send_message.assert_awaited_once_with(
            chat_id=123, text="Hello tester! I'm here to help. What can I do for you?"
        )
        service._get_telegram_conversation.assert_awaited_once_with(telegram_bot.id, 123, 456)
        assert tg_conv.last_bot_message_id == 9001
        db.commit.assert_awaited_once()
        db.add.assert_not_called()

    async def test_start_command_without_mapping_does_not_commit(self, service, db, context):
        service._get_or_create_conversation = AsyncMock(return_value=MagicMock())
        service._get_telegram_conversation = AsyncMock(return_value=None)
        await _call_handle(
            service,
            _telegram_bot(),
            context,
            user_name=None,
            user_first_name=None,
            user_last_name=None,
            is_start_command=True,
        )
        assert context.bot.send_message.await_args.kwargs["text"].startswith("Hello User 456!")
        db.commit.assert_not_awaited()

    async def test_missing_gate_agent_sends_error_message(self, service, db, context):
        service._get_or_create_conversation = AsyncMock(return_value=MagicMock())
        db.get.return_value = None
        await _call_handle(service, _telegram_bot(), context)
        db.rollback.assert_awaited_once()
        context.bot.send_message.assert_awaited_once_with(
            chat_id=123, text="Sorry, I encountered an error processing your message. Please try again."
        )
        db.add.assert_not_called()

    async def test_full_flow_streams_response_and_persists_messages(self, service, db, context):
        telegram_bot = _telegram_bot()
        conversation = MagicMock()
        conversation.id = uuid4()
        service._get_or_create_conversation = AsyncMock(return_value=conversation)
        tg_conv = MagicMock()
        service._get_telegram_conversation = AsyncMock(return_value=tg_conv)
        agent = _agent(tools_config="not-a-dict")
        db.get.return_value = agent
        events = [
            _sse({"type": "start"}),
            _sse({"type": "chunk", "content": "Hello "}),
            "event: ping",
            "data: {not json",
            _sse({"type": "chunk", "content": "**world**"}),
        ]

        with _chat_stack(events) as stream_service:
            await _call_handle(service, telegram_bot, context, chat_title="Support")

        stream_kwargs = stream_service.stream_agent_response.call_args.kwargs
        assert stream_kwargs["agent_name"] == "test-agent"
        assert stream_kwargs["message"] == (
            "[Telegram Context: private chat 'Support', User: Test User (@tester)]\n\nhello there"
        )
        assert stream_kwargs["conversation_history"] == [{"role": "user", "content": "old"}]
        assert stream_kwargs["conversation_id"] == str(conversation.id)
        assert stream_kwargs["user_id"] is None  # a channel sender never runs as the bot's creator
        assert stream_kwargs["tenant_id"] == telegram_bot.tenant_id
        assert stream_kwargs["trigger_source"] == "telegram"

        context.bot.send_message.assert_awaited_once_with(chat_id=123, text="Hello <b>world</b>", parse_mode="HTML")
        assert tg_conv.last_bot_message_id == 9001

        user_msg, assistant_msg = (call.args[0] for call in db.add.call_args_list)
        assert user_msg.role == MessageRole.USER
        assert user_msg.conversation_id == conversation.id
        assert user_msg.content == stream_kwargs["message"]
        assert user_msg.message_metadata == {
            "telegram_chat_id": 123,
            "telegram_chat_type": "private",
            "telegram_user_id": 456,
            "telegram_user_name": "tester",
            "telegram_user_display": "Test User",
            "telegram_message_id": 789,
            "original_text": "hello there",
        }
        assert assistant_msg.role == MessageRole.ASSISTANT
        assert assistant_msg.content == "Hello **world**"
        assert conversation.increment_message_count.call_count == 2
        db.flush.assert_awaited_once()
        db.commit.assert_awaited_once()
        db.rollback.assert_not_awaited()

    async def test_empty_response_uses_fallback_and_agent_name(self, service, db, context):
        telegram_bot = _telegram_bot(created_by=None)
        conversation = MagicMock()
        conversation.id = uuid4()
        service._get_or_create_conversation = AsyncMock(return_value=conversation)
        service._get_telegram_conversation = AsyncMock(return_value=None)
        db.get.return_value = _agent(slug=None)

        with _chat_stack([_sse({"type": "chunk", "content": "   "})]) as stream_service:
            await _call_handle(service, telegram_bot, context)

        stream_kwargs = stream_service.stream_agent_response.call_args.kwargs
        assert stream_kwargs["agent_name"] == "Test Agent"
        assert stream_kwargs["user_id"] is None
        assert "chat 'Chat 123'" in stream_kwargs["message"]
        context.bot.send_message.assert_awaited_once_with(
            chat_id=123, text="Done! I&#x27;ve processed your request.", parse_mode="HTML"
        )
        assert db.add.call_args_list[1].args[0].content == "Done! I've processed your request."
        db.commit.assert_awaited_once()

    async def test_agent_missing_after_gate_cancels_typing_and_reports_error(self, service, db, context):
        conversation = MagicMock()
        conversation.id = uuid4()
        service._get_or_create_conversation = AsyncMock(return_value=conversation)
        db.get.side_effect = [_agent(), None]
        context.bot.send_message.side_effect = RuntimeError("telegram unreachable")

        with _chat_stack([]) as stream_service:
            await _call_handle(service, _telegram_bot(), context)

        stream_service.stream_agent_response.assert_not_called()
        db.rollback.assert_awaited_once()
        db.commit.assert_not_awaited()
        assert db.add.call_count == 1  # only the user message was staged
        context.bot.send_message.assert_awaited_once_with(
            chat_id=123, text="Sorry, I encountered an error processing your message. Please try again."
        )


class TestSendTypingContinuously:
    async def test_sends_typing_until_cancelled(self, service, context):
        with patch("asyncio.sleep", AsyncMock(side_effect=[None, asyncio.CancelledError()])) as sleep:
            assert await service._send_typing_continuously(context, 55, interval=2.5) is None
        assert context.bot.send_chat_action.await_count == 2
        context.bot.send_chat_action.assert_awaited_with(chat_id=55, action="typing")
        sleep.assert_awaited_with(2.5)

    async def test_swallows_send_errors(self, service, context):
        context.bot.send_chat_action.side_effect = RuntimeError("blocked by user")
        assert await service._send_typing_continuously(context, 55) is None
        context.bot.send_chat_action.assert_awaited_once()


class TestConversationMapping:
    async def test_get_telegram_conversation_filters_by_bot_chat_and_user(self, service, db):
        tg_conv = MagicMock()
        db.execute.return_value = _scalar_result(tg_conv)
        bot_id = uuid4()

        assert await service._get_telegram_conversation(bot_id, 1, 2) is tg_conv

        params = db.execute.await_args.args[0].compile().params
        assert set(params.values()) == {bot_id, 1, 2}

    async def test_returns_existing_conversation(self, service, db):
        conversation_id = uuid4()
        db.execute.return_value = _scalar_result(MagicMock(conversation_id=conversation_id))
        existing = MagicMock()
        db.get.return_value = existing

        result = await service._get_or_create_conversation(_telegram_bot(), 1, "private", None, 2, "u", "F", "L")

        assert result is existing
        db.get.assert_awaited_once_with(Conversation, conversation_id)
        db.add.assert_not_called()

    async def test_creates_conversation_named_after_message(self, service, db):
        telegram_bot = _telegram_bot()
        db.execute.return_value = _scalar_result(None)
        long_text = "  " + "x" * 80

        conversation = await service._get_or_create_conversation(
            telegram_bot, 1, "group", "Team", 2, "uname", "First", "Last", message_text=long_text
        )

        assert isinstance(conversation, Conversation)
        assert conversation.agent_id == telegram_bot.agent_id
        assert conversation.name == "x" * 60
        assert conversation.status == ConversationStatus.ACTIVE
        mapping = db.add.call_args_list[1].args[0]
        assert isinstance(mapping, TelegramConversation)
        assert mapping.telegram_bot_id == telegram_bot.id
        assert mapping.telegram_chat_id == 1
        assert mapping.telegram_chat_type == "group"
        assert mapping.telegram_chat_title == "Team"
        assert mapping.telegram_user_id == 2
        assert mapping.telegram_user_name == "uname"
        assert mapping.telegram_user_display == "First Last"
        assert db.commit.await_count == 2
        db.refresh.assert_awaited_once_with(conversation)

    async def test_creates_conversation_with_fallback_name(self, service, db):
        db.execute.return_value = _scalar_result(None)
        conversation = await service._get_or_create_conversation(
            _telegram_bot(), 1, "private", None, 42, None, None, None, message_text="   "
        )
        assert conversation.name == "Telegram chat with User 42"
        assert db.add.call_args_list[1].args[0].telegram_user_display == "User 42"


class TestGetBotStatus:
    async def test_running_bot_status(self, service, db):
        bot_id = uuid4()
        service.active_applications[str(bot_id)] = MagicMock()
        connected_at = datetime(2026, 5, 6, tzinfo=UTC)
        db.get.return_value = _telegram_bot(
            connection_status="connected", last_connected_at=connected_at, last_error=None
        )
        assert await service.get_bot_status(bot_id) == {
            "bot_id": str(bot_id),
            "is_running": True,
            "connection_status": "connected",
            "last_connected_at": connected_at.isoformat(),
            "last_error": None,
        }

    async def test_unknown_bot_status(self, service, db):
        bot_id = uuid4()
        db.get.return_value = None
        assert await service.get_bot_status(bot_id) == {
            "bot_id": str(bot_id),
            "is_running": False,
            "connection_status": "unknown",
            "last_connected_at": None,
            "last_error": None,
        }
