"""Unit tests for TelegramWebhookService (webhook setup, verification and message handling)."""

from __future__ import annotations

import asyncio
import json
from contextlib import ExitStack, contextmanager
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.conversation import Conversation, ConversationStatus
from src.models.message import MessageRole
from src.models.telegram_bot import TelegramConversation
from src.services.telegram import telegram_webhook_service as mod
from src.services.telegram.telegram_webhook_service import TelegramWebhookService, generate_webhook_secret


def _telegram_bot(**overrides):
    bot = MagicMock()
    bot.id = uuid4()
    bot.agent_id = uuid4()
    bot.tenant_id = uuid4()
    bot.bot_name = "TestBot"
    bot.bot_username = "testbot"
    bot.telegram_bot_id = 111
    bot.bot_token = "enc-token"
    bot.webhook_secret = "enc-secret"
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


def _scalar_result(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


def _sse(payload) -> str:
    return "data: " + json.dumps(payload)


def _update_payload(text="hello", is_bot=False, with_user=True):
    message = {"message_id": 30, "date": 1700000000, "chat": {"id": 10, "type": "group", "title": "Team"}}
    if text is not None:
        message["text"] = text
    if with_user:
        message["from"] = {"id": 20, "is_bot": is_bot, "first_name": "F", "last_name": "L", "username": "u"}
    return {"update_id": 1, "message": message}


@pytest.fixture
def db():
    session = AsyncMock(spec=AsyncSession)
    session.add = MagicMock()
    return session


@pytest.fixture
def service(db):
    return TelegramWebhookService(db)


@pytest.fixture
def api_bot():
    bot = AsyncMock()
    bot.get_me.return_value = MagicMock(username="fetched_name", id=777)
    bot.send_message.return_value = MagicMock(message_id=9001)
    return bot


@contextmanager
def _chat_stack(events, action="run"):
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
                AsyncMock(return_value=MagicMock(action=action, reason="r")),
            )
        )
        stack.enter_context(patch.object(mod, "_get_telegram_webhook_chat_service", return_value=stream_service))
        stack.enter_context(
            patch(
                "src.services.conversation_service.ConversationService.get_conversation_history_cached",
                AsyncMock(return_value=[{"role": "user", "content": "old"}]),
            )
        )
        yield stream_service


async def _call_handle(service, telegram_bot, api_bot, **overrides):
    kwargs = {
        "telegram_bot": telegram_bot,
        "bot": api_bot,
        "chat_id": 123,
        "chat_type": "private",
        "chat_title": None,
        "user_id": 456,
        "user_name": "tester",
        "user_first_name": "Test",
        "user_last_name": "User",
        "text": "hello there",
        "message_id": 789,
    }
    kwargs.update(overrides)
    await service._handle_message(**kwargs)


class TestModuleHelpers:
    def test_generate_webhook_secret_is_random_and_telegram_safe(self):
        first, second = generate_webhook_secret(), generate_webhook_secret()
        assert first != second
        assert 1 <= len(first) <= 256
        assert set(first) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")

    def test_chat_service_singleton_is_built_once(self, monkeypatch):
        monkeypatch.setattr(mod, "_telegram_webhook_chat_service", None)
        with (
            patch("src.services.agents.agent_loader_service.AgentLoaderService") as loader_cls,
            patch("src.services.agents.agent_manager.AgentManager") as manager_cls,
            patch("src.services.agents.chat_service.ChatService") as chat_cls,
            patch("src.services.agents.chat_stream_service.ChatStreamService") as stream_cls,
        ):
            first = mod._get_telegram_webhook_chat_service()
            second = mod._get_telegram_webhook_chat_service()

        assert first is second is stream_cls.return_value
        loader_cls.assert_called_once_with(manager_cls.return_value)
        stream_cls.assert_called_once_with(agent_loader=loader_cls.return_value, chat_service=chat_cls.return_value)


class TestSetupWebhook:
    async def test_registers_webhook_with_existing_secret(self, service, db, api_bot):
        telegram_bot = _telegram_bot(bot_username=None, telegram_bot_id=None)
        with (
            patch.object(mod, "decrypt_value", side_effect=lambda v: f"plain:{v}"),
            patch.object(mod, "encrypt_value") as encrypt,
            patch.object(mod, "Bot", return_value=api_bot) as bot_cls,
        ):
            assert await service.setup_webhook(telegram_bot, "https://api.example.com") is True

        bot_cls.assert_called_once_with(token="plain:enc-token")
        expected_url = f"https://api.example.com/api/webhooks/telegram/{telegram_bot.id}"
        api_bot.set_webhook.assert_awaited_once_with(
            url=expected_url,
            secret_token="plain:enc-secret",
            allowed_updates=["message", "edited_message", "callback_query"],
        )
        encrypt.assert_not_called()
        assert telegram_bot.webhook_url == expected_url
        assert telegram_bot.webhook_secret == "enc-secret"
        assert telegram_bot.bot_username == "fetched_name"
        assert telegram_bot.telegram_bot_id == 777
        assert telegram_bot.connection_status == "connected"
        assert telegram_bot.last_error is None
        assert isinstance(telegram_bot.last_connected_at, datetime)
        db.commit.assert_awaited_once()

    async def test_generates_and_stores_secret_for_legacy_bot(self, service, api_bot):
        telegram_bot = _telegram_bot(webhook_secret=None)
        with (
            patch.object(mod, "decrypt_value", return_value="tok"),
            patch.object(mod, "encrypt_value", side_effect=lambda v: f"enc:{v}"),
            patch.object(mod, "generate_webhook_secret", return_value="fresh"),
            patch.object(mod, "Bot", return_value=api_bot),
        ):
            assert await service.setup_webhook(telegram_bot, "https://api.example.com") is True

        assert api_bot.set_webhook.await_args.kwargs["secret_token"] == "fresh"
        assert telegram_bot.webhook_secret == "enc:fresh"
        assert telegram_bot.bot_username == "testbot"
        assert telegram_bot.telegram_bot_id == 111

    async def test_failure_does_not_store_new_secret(self, service, db, api_bot):
        telegram_bot = _telegram_bot(webhook_secret=None)
        api_bot.set_webhook.side_effect = RuntimeError("Bad Request: HTTPS url must be provided")
        with (
            patch.object(mod, "decrypt_value", return_value="tok"),
            patch.object(mod, "encrypt_value") as encrypt,
            patch.object(mod, "Bot", return_value=api_bot),
        ):
            assert await service.setup_webhook(telegram_bot, "http://insecure") is False

        encrypt.assert_not_called()
        assert telegram_bot.webhook_secret is None
        assert telegram_bot.connection_status == "error"
        assert telegram_bot.last_error == "Bad Request: HTTPS url must be provided"
        db.commit.assert_awaited_once()


class TestRemoveWebhook:
    async def test_removes_webhook_and_marks_disconnected(self, service, db, api_bot):
        telegram_bot = _telegram_bot(connection_status="connected")
        with patch.object(mod, "decrypt_value", return_value="tok"), patch.object(mod, "Bot", return_value=api_bot):
            assert await service.remove_webhook(telegram_bot) is True
        api_bot.delete_webhook.assert_awaited_once_with(drop_pending_updates=False)
        assert telegram_bot.connection_status == "disconnected"
        db.commit.assert_awaited_once()

    async def test_failure_returns_false_and_keeps_status(self, service, db, api_bot):
        telegram_bot = _telegram_bot(connection_status="connected")
        api_bot.delete_webhook.side_effect = RuntimeError("network")
        with patch.object(mod, "decrypt_value", return_value="tok"), patch.object(mod, "Bot", return_value=api_bot):
            assert await service.remove_webhook(telegram_bot) is False
        assert telegram_bot.connection_status == "connected"
        db.commit.assert_not_awaited()


class TestVerifyWebhookSecret:
    def test_legacy_bot_without_secret_is_accepted_and_warned_once(self, service, monkeypatch):
        warned: set[str] = set()
        monkeypatch.setattr(mod, "_unsigned_warned", warned)
        telegram_bot = _telegram_bot(webhook_secret=None)
        with patch.object(mod.logger, "warning") as warning:
            assert service.verify_webhook_secret(telegram_bot, None) is True
            assert service.verify_webhook_secret(telegram_bot, "anything") is True
        assert warned == {str(telegram_bot.id)}
        warning.assert_called_once()

    def test_missing_header_is_rejected(self, service):
        assert service.verify_webhook_secret(_telegram_bot(), None) is False
        assert service.verify_webhook_secret(_telegram_bot(), "") is False

    def test_secret_comparison(self, service):
        with patch.object(mod, "decrypt_value", return_value="s3cret"):
            assert service.verify_webhook_secret(_telegram_bot(), "s3cret") is True
            assert service.verify_webhook_secret(_telegram_bot(), "wrong") is False


class TestProcessUpdate:
    @pytest.fixture(autouse=True)
    def _token(self):
        with patch.object(mod, "decrypt_value", return_value="123456:TESTTOKEN"):
            yield

    async def test_text_message_is_dispatched_in_background(self, service):
        telegram_bot = _telegram_bot()
        with patch.object(mod, "_handle_message_in_own_session", AsyncMock()) as handle:
            result = await service.process_update(telegram_bot, _update_payload(text="hi bot"))
            await asyncio.sleep(0)  # let the background task run

        assert result == {"success": True}
        kwargs = handle.await_args.kwargs
        assert kwargs.pop("bot").token == "123456:TESTTOKEN"
        # The bot is passed by id: the work outlives this request, so it loads the bot on a session of its own
        assert kwargs == {
            "telegram_bot_id": telegram_bot.id,
            "chat_id": 10,
            "chat_type": "group",
            "chat_title": "Team",
            "user_id": 20,
            "user_name": "u",
            "user_first_name": "F",
            "user_last_name": "L",
            "text": "hi bot",
            "message_id": 30,
        }

    async def test_invalid_update_data(self, service):
        service._handle_message = AsyncMock()
        with patch.object(mod.Update, "de_json", return_value=None):
            result = await service.process_update(_telegram_bot(), {})
        assert result == {"success": False, "error": "Invalid update data"}
        service._handle_message.assert_not_called()

    async def test_message_without_sender_is_ignored(self, service):
        service._handle_message = AsyncMock()
        result = await service.process_update(_telegram_bot(), _update_payload(with_user=False))
        assert result == {"success": True, "message": "Missing chat or user info"}
        service._handle_message.assert_not_called()

    async def test_bot_messages_are_skipped(self, service):
        service._handle_message = AsyncMock()
        result = await service.process_update(_telegram_bot(), _update_payload(is_bot=True))
        assert result == {"success": True, "message": "Skipped bot message"}
        service._handle_message.assert_not_called()

    async def test_non_text_update_is_not_handled(self, service):
        service._handle_message = AsyncMock()
        result = await service.process_update(_telegram_bot(), _update_payload(text=None))
        assert result == {"success": True, "message": "Update type not handled"}
        service._handle_message.assert_not_called()

    async def test_errors_are_reported(self, service):
        with patch.object(mod, "decrypt_value", side_effect=ValueError("cannot decrypt")):
            result = await service.process_update(_telegram_bot(), _update_payload())
        assert result == {"success": False, "error": "cannot decrypt"}


class TestHandleMessage:
    async def test_start_command_sends_welcome_and_records_message_id(self, service, db, api_bot):
        telegram_bot = _telegram_bot()
        service._get_or_create_conversation = AsyncMock(return_value=MagicMock())
        tg_conv = MagicMock()
        service._get_telegram_conversation = AsyncMock(return_value=tg_conv)

        await _call_handle(service, telegram_bot, api_bot, text="/start", user_first_name=None, user_last_name=None)

        api_bot.send_message.assert_awaited_once_with(
            chat_id=123, text="Hello tester! I'm here to help. What can I do for you?"
        )
        service._get_telegram_conversation.assert_awaited_once_with(telegram_bot.id, 123, 456)
        assert tg_conv.last_bot_message_id == 9001
        db.commit.assert_awaited_once()
        db.add.assert_not_called()

    async def test_start_command_without_mapping_does_not_commit(self, service, db, api_bot):
        service._get_or_create_conversation = AsyncMock(return_value=MagicMock())
        service._get_telegram_conversation = AsyncMock(return_value=None)
        await _call_handle(
            service, _telegram_bot(), api_bot, text="/start", user_name=None, user_first_name=None, user_last_name=None
        )
        assert api_bot.send_message.await_args.kwargs["text"].startswith("Hello User 456!")
        db.commit.assert_not_awaited()

    async def test_missing_gate_agent_sends_error_message(self, service, db, api_bot):
        service._get_or_create_conversation = AsyncMock(return_value=MagicMock())
        db.get.return_value = None
        await _call_handle(service, _telegram_bot(), api_bot)
        db.rollback.assert_awaited_once()
        api_bot.send_message.assert_awaited_once_with(
            chat_id=123, text="Sorry, I encountered an error processing your message. Please try again."
        )
        db.add.assert_not_called()

    async def test_full_flow_streams_response_and_persists_messages(self, service, db, api_bot):
        telegram_bot = _telegram_bot()
        conversation = MagicMock()
        conversation.id = uuid4()
        service._get_or_create_conversation = AsyncMock(return_value=conversation)
        tg_conv = MagicMock()
        service._get_telegram_conversation = AsyncMock(return_value=tg_conv)
        db.get.return_value = _agent(tools_config=None)
        events = [
            _sse({"type": "start"}),
            _sse({"type": "chunk", "content": "Hello "}),
            "event: ping",
            "data: {not json",
            _sse({"type": "chunk", "content": "**world**"}),
        ]

        with _chat_stack(events) as stream_service:
            await _call_handle(service, telegram_bot, api_bot, chat_title="Support")

        stream_kwargs = stream_service.stream_agent_response.call_args.kwargs
        assert stream_kwargs["agent_name"] == "test-agent"
        assert stream_kwargs["message"] == (
            "[Telegram Context: private chat 'Support', User: Test User (@tester)]\n\nhello there"
        )
        assert stream_kwargs["conversation_history"] == [{"role": "user", "content": "old"}]
        assert stream_kwargs["conversation_id"] == str(conversation.id)
        assert stream_kwargs["trigger_source"] == "telegram"

        api_bot.send_message.assert_awaited_once_with(chat_id=123, text="Hello <b>world</b>", parse_mode="HTML")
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
        assert db.commit.await_count == 3
        db.rollback.assert_not_awaited()

    async def test_empty_response_uses_fallback_and_agent_name(self, service, db, api_bot):
        conversation = MagicMock()
        conversation.id = uuid4()
        service._get_or_create_conversation = AsyncMock(return_value=conversation)
        service._get_telegram_conversation = AsyncMock(return_value=None)
        db.get.return_value = _agent(slug=None)

        with _chat_stack([]) as stream_service:
            await _call_handle(service, _telegram_bot(), api_bot)

        stream_kwargs = stream_service.stream_agent_response.call_args.kwargs
        assert stream_kwargs["agent_name"] == "Test Agent"
        assert "chat 'Chat 123'" in stream_kwargs["message"]
        api_bot.send_message.assert_awaited_once_with(
            chat_id=123, text="Done! I&#x27;ve processed your request.", parse_mode="HTML"
        )
        assert db.add.call_args_list[1].args[0].content == "Done! I've processed your request."
        assert db.commit.await_count == 2  # user message + assistant message (no mapping to update)

    async def test_agent_missing_after_gate_reports_error(self, service, db, api_bot):
        conversation = MagicMock()
        conversation.id = uuid4()
        service._get_or_create_conversation = AsyncMock(return_value=conversation)
        db.get.side_effect = [_agent(), None]
        api_bot.send_message.side_effect = RuntimeError("telegram unreachable")

        with _chat_stack([]) as stream_service:
            await _call_handle(service, _telegram_bot(), api_bot)

        stream_service.stream_agent_response.assert_not_called()
        db.rollback.assert_awaited_once()
        assert db.add.call_count == 1  # only the user message was saved
        api_bot.send_message.assert_awaited_once_with(
            chat_id=123, text="Sorry, I encountered an error processing your message. Please try again."
        )


class TestSendTypingContinuously:
    async def test_sends_typing_until_cancelled(self, service, api_bot):
        with patch("asyncio.sleep", AsyncMock(side_effect=[None, asyncio.CancelledError()])) as sleep:
            assert await service._send_typing_continuously(api_bot, 55, interval=2.5) is None
        assert api_bot.send_chat_action.await_count == 2
        api_bot.send_chat_action.assert_awaited_with(chat_id=55, action="typing")
        sleep.assert_awaited_with(2.5)

    async def test_swallows_send_errors(self, service, api_bot):
        api_bot.send_chat_action.side_effect = RuntimeError("blocked by user")
        assert await service._send_typing_continuously(api_bot, 55) is None
        api_bot.send_chat_action.assert_awaited_once()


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

        conversation = await service._get_or_create_conversation(
            telegram_bot, 1, "group", "Team", 2, "uname", "First", "Last", message_text="  " + "x" * 80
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
            _telegram_bot(), 1, "private", None, 42, None, None, None, message_text=None
        )
        assert conversation.name == "Telegram chat with User 42"
        assert db.add.call_args_list[1].args[0].telegram_user_display == "User 42"


class TestBackgroundMessageSession:
    """The handler runs after the webhook request has returned, so it must not use that request's session."""

    def _factory(self, session):
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=session)
        cm.__aexit__ = AsyncMock(return_value=False)
        return MagicMock(return_value=cm), cm

    async def test_the_message_is_handled_on_a_session_opened_and_closed_for_it(self):
        bot_row = _telegram_bot()
        session = MagicMock(get=AsyncMock(return_value=bot_row))
        factory, cm = self._factory(session)
        with (
            patch("src.core.database.get_async_session_factory", return_value=factory),
            patch.object(mod.TelegramWebhookService, "_handle_message", AsyncMock()) as handle,
        ):
            await mod._handle_message_in_own_session(telegram_bot_id=bot_row.id, text="hi", chat_id=1)

        session.get.assert_awaited_once_with(mod.TelegramBot, bot_row.id)
        handle.assert_awaited_once_with(telegram_bot=bot_row, text="hi", chat_id=1)
        cm.__aexit__.assert_awaited_once()  # closed, so its connection goes back to the pool

    async def test_the_session_is_closed_even_when_handling_fails(self):
        session = MagicMock(get=AsyncMock(return_value=_telegram_bot()))
        factory, cm = self._factory(session)
        with (
            patch("src.core.database.get_async_session_factory", return_value=factory),
            patch.object(mod.TelegramWebhookService, "_handle_message", AsyncMock(side_effect=RuntimeError("boom"))),
            pytest.raises(RuntimeError),
        ):
            await mod._handle_message_in_own_session(telegram_bot_id="id", text="hi")
        cm.__aexit__.assert_awaited_once()

    async def test_a_bot_deleted_in_the_meantime_is_ignored(self):
        session = MagicMock(get=AsyncMock(return_value=None))
        factory, _ = self._factory(session)
        with (
            patch("src.core.database.get_async_session_factory", return_value=factory),
            patch.object(mod.TelegramWebhookService, "_handle_message", AsyncMock()) as handle,
        ):
            await mod._handle_message_in_own_session(telegram_bot_id="id", text="hi")
        handle.assert_not_awaited()
