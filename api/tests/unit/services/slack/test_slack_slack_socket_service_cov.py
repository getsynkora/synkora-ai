"""Coverage-focused unit tests for src/services/slack/slack_socket_service.py."""

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.services.slack import slack_socket_service as sss
from src.services.slack.slack_socket_service import SlackSocketService


class _FakeApp:
    """Captures handlers registered through the bolt-style decorators."""

    def __init__(self):
        self.events: dict = {}
        self.actions: dict = {}

    def event(self, name):
        def decorator(fn):
            self.events[name] = fn
            return fn

        return decorator

    def action(self, name):
        def decorator(fn):
            self.actions[name] = fn
            return fn

        return decorator


@pytest.fixture
def db():
    return AsyncMock()


@pytest.fixture
def service(db, monkeypatch):
    monkeypatch.setattr(SlackSocketService, "_active_handlers", {})
    return SlackSocketService(db, agent_manager=MagicMock())


@pytest.fixture
def bot():
    return MagicMock(
        id=uuid4(),
        agent_id=uuid4(),
        bot_name="Bot",
        slack_bot_token="enc-bot",
        slack_app_token="enc-app",
        slack_workspace_id=None,
        slack_workspace_name=None,
        slack_bot_user_id=None,
    )


@pytest.fixture
def registered(service, bot):
    app = _FakeApp()
    service._register_event_handlers(app, bot)
    service._handle_message = AsyncMock()
    service._handle_app_home_opened = AsyncMock()
    service._handle_assistant_thread_started = AsyncMock()
    service._handle_hitl_button = AsyncMock()
    return app


class TestStartBot:
    async def test_workspace_autodetect_failure_does_not_block_start(self, service, bot, db):
        handler = MagicMock()
        handler.start_async = MagicMock(return_value=None)
        created = []

        def fake_create_task(coro):
            created.append(coro)
            return MagicMock()

        with (
            patch.object(sss, "decrypt_value", side_effect=lambda v: f"plain:{v}"),
            patch.object(sss, "AsyncApp") as app_cls,
            patch.object(sss, "AsyncWebClient") as client_cls,
            patch.object(sss, "AsyncSocketModeHandler", return_value=handler) as handler_cls,
            patch.object(sss.asyncio, "create_task", side_effect=fake_create_task),
        ):
            client_cls.return_value.auth_test = AsyncMock(side_effect=RuntimeError("invalid_auth"))
            service._register_event_handlers = MagicMock()

            assert await service.start_bot(bot) is True

        app_cls.assert_called_once_with(token="plain:enc-bot")
        handler_cls.assert_called_once_with(app_cls.return_value, "plain:enc-app")
        handler.start_async.assert_called_once_with()
        assert len(created) == 1
        assert service.active_handlers[str(bot.id)] is handler
        assert bot.connection_status == "connected"
        assert bot.slack_workspace_id is None
        db.commit.assert_awaited_once()


class TestStopBot:
    async def test_close_failure_returns_false_and_keeps_handler(self, service, db):
        bot_id = uuid4()
        handler = MagicMock()
        handler.close_async = AsyncMock(side_effect=RuntimeError("socket stuck"))
        service.active_handlers[str(bot_id)] = handler

        assert await service.stop_bot(bot_id) is False

        assert str(bot_id) in service.active_handlers
        db.get.assert_not_awaited()


class TestRegisteredHandlers:
    def test_all_expected_handlers_are_registered(self, registered):
        assert set(registered.events) == {
            "app_mention",
            "message",
            "app_home_opened",
            "assistant_thread_started",
            "assistant_thread_context_changed",
        }
        assert set(registered.actions) == {"hitl_approve", "hitl_reject"}

    async def test_app_mention_delegates_with_bot_sender_flag(self, registered, service, bot):
        say, client = AsyncMock(), AsyncMock()
        event = {"channel": "C1", "user": "U1", "text": "hi", "ts": "2.0", "thread_ts": "1.0", "bot_id": "B1"}

        await registered.events["app_mention"](event, say, client)

        service._handle_message.assert_awaited_once_with(
            slack_bot=bot,
            channel_id="C1",
            user_id="U1",
            text="hi",
            message_ts="2.0",
            thread_ts="1.0",
            say=say,
            client=client,
            is_bot_sender=True,
        )

    @pytest.mark.parametrize(
        "event",
        [
            {"subtype": "bot_message", "channel": "D1", "user": "U1"},
            {"bot_id": "B1", "channel": "D1", "user": "U1"},
            {"subtype": "message_deleted", "channel": "D1", "user": "U1"},
            {"channel": "C1", "channel_type": "channel", "user": "U1", "text": "not a dm"},
        ],
    )
    async def test_message_event_ignores_non_dm_and_bot_traffic(self, registered, service, event):
        await registered.events["message"](event, AsyncMock(), AsyncMock())

        service._handle_message.assert_not_awaited()

    @pytest.mark.parametrize(
        "event",
        [
            {"channel": "D1", "user": "U1", "text": "hello", "ts": "3.0"},
            {"channel": "G1", "channel_type": "im", "user": "U1", "text": "hello", "ts": "3.0"},
        ],
    )
    async def test_message_event_delegates_dms(self, registered, service, bot, event):
        say, client = AsyncMock(), AsyncMock()

        await registered.events["message"](event, say, client)

        service._handle_message.assert_awaited_once_with(
            slack_bot=bot,
            channel_id=event["channel"],
            user_id="U1",
            text="hello",
            message_ts="3.0",
            thread_ts=None,
            say=say,
            client=client,
        )

    async def test_app_home_and_assistant_thread_events_delegate(self, registered, service, bot):
        client = AsyncMock()
        home_event = {"user": "U1"}
        thread_event = {"assistant_thread": {"channel_id": "D1", "thread_ts": "1"}}

        await registered.events["app_home_opened"](home_event, client)
        await registered.events["assistant_thread_started"](thread_event, client)
        assert await registered.events["assistant_thread_context_changed"]({}, client) is None

        service._handle_app_home_opened.assert_awaited_once_with(slack_bot=bot, event=home_event, client=client)
        service._handle_assistant_thread_started.assert_awaited_once_with(
            slack_bot=bot, event=thread_event, client=client
        )

    @pytest.mark.parametrize(("action", "decision"), [("hitl_approve", "approved"), ("hitl_reject", "rejected")])
    async def test_hitl_actions_ack_then_record_decision(self, registered, service, bot, action, decision):
        ack = AsyncMock()
        body = {"actions": [{"value": "a1"}], "user": {"id": "U1"}}

        await registered.actions[action](ack, body, AsyncMock())

        ack.assert_awaited_once_with()
        service._handle_hitl_button.assert_awaited_once_with(
            body, decision=decision, tenant_id=bot.tenant_id, agent_id=bot.agent_id
        )


TENANT_ID = uuid4()
AGENT_ID = uuid4()


class TestHitlButton:
    @pytest.fixture
    def approval(self):
        @asynccontextmanager
        async def session_cm():
            yield self.session

        self.session = AsyncMock()
        with (
            patch("src.core.database.get_async_session_factory", return_value=lambda: session_cm()),
            patch("src.services.human_approval_service.HumanApprovalService") as svc_cls,
        ):
            svc_cls.return_value.respond_to_approval = AsyncMock(return_value={})
            svc_cls.post_slack_ephemeral = AsyncMock()
            yield svc_cls

    @pytest.mark.parametrize("body", [{}, {"actions": [], "user": {"id": "U1"}}, {"actions": [{"value": "a"}]}])
    async def test_malformed_payload_is_ignored(self, service, approval, body):
        await service._handle_hitl_button(body, decision="approved", tenant_id=TENANT_ID, agent_id=AGENT_ID)

        approval.assert_not_called()

    async def test_records_decision_with_fresh_session(self, service, approval):
        body = {"actions": [{"value": "appr-1"}], "user": {"id": "U7"}, "response_url": "https://resp"}

        await service._handle_hitl_button(body, decision="rejected", tenant_id=TENANT_ID, agent_id=AGENT_ID)

        approval.assert_called_once_with(self.session)
        approval.return_value.respond_to_approval.assert_awaited_once_with(
            "appr-1",
            "rejected",
            feedback_text=None,
            db=self.session,
            responded_by="U7",
            tenant_id=TENANT_ID,
            agent_id=AGENT_ID,
            channel="slack",
        )
        approval.post_slack_ephemeral.assert_not_awaited()

    @pytest.mark.parametrize(
        ("responded_by", "note"),
        [
            ("U9", "This request was already handled by <@U9>."),
            (None, "This request was already handled."),
        ],
    )
    async def test_already_handled_posts_ephemeral_note(self, service, approval, responded_by, note):
        approval.return_value.respond_to_approval.return_value = {
            "already_handled": True,
            "responded_by": responded_by,
        }
        body = {"actions": [{"value": "appr-1"}], "user": {"id": "U7"}, "response_url": "https://resp"}

        await service._handle_hitl_button(body, decision="approved", tenant_id=TENANT_ID, agent_id=AGENT_ID)

        approval.post_slack_ephemeral.assert_awaited_once_with("https://resp", note)

    async def test_already_handled_without_response_url_posts_nothing(self, service, approval):
        approval.return_value.respond_to_approval.return_value = {"already_handled": True}
        body = {"actions": [{"value": "appr-1"}], "user": {"id": "U7"}}

        await service._handle_hitl_button(body, decision="approved", tenant_id=TENANT_ID, agent_id=AGENT_ID)

        approval.post_slack_ephemeral.assert_not_awaited()


class TestHandleMessage:
    async def test_delegates_to_shared_message_handler(self, service, bot, db):
        say, client = AsyncMock(), AsyncMock()
        with patch.object(sss, "SlackMessageHandler") as handler_cls:
            handler_cls.return_value.handle_message = AsyncMock()
            await service._handle_message(bot, "C1", "U1", "hi", "2.0", "1.0", say, client, is_bot_sender=True)

        handler_cls.assert_called_once_with(db, service.agent_manager)
        handler_cls.return_value.handle_message.assert_awaited_once_with(
            slack_bot=bot,
            channel_id="C1",
            user_id="U1",
            text="hi",
            message_ts="2.0",
            thread_ts="1.0",
            client=client,
            say=say,
            is_bot_sender=True,
        )


class TestAssistantThreadStarted:
    async def test_failure_to_set_prompts_is_swallowed(self, service, bot, db):
        db.get.return_value = None
        client = AsyncMock()
        client.assistant_threads_setSuggestedPrompts.side_effect = RuntimeError("slack down")

        await service._handle_assistant_thread_started(
            bot, {"assistant_thread": {"channel_id": "D1", "thread_ts": "1"}}, client
        )

        kwargs = client.assistant_threads_setSuggestedPrompts.call_args.kwargs
        assert kwargs["prompts"] == sss._DEFAULT_SUGGESTED_PROMPTS
        assert kwargs["channel_id"] == "D1"


class TestGetBotStatus:
    async def test_reports_running_state_from_active_handlers(self, service, bot, db):
        from datetime import UTC, datetime

        bot.connection_status = "connected"
        bot.last_connected_at = datetime(2026, 3, 1, tzinfo=UTC)
        service.active_handlers[str(bot.id)] = MagicMock()
        db.get.return_value = bot

        assert await service.get_bot_status(bot.id) == {
            "bot_id": str(bot.id),
            "is_running": True,
            "connection_status": "connected",
            "last_connected_at": "2026-03-01T00:00:00+00:00",
        }

    async def test_unknown_bot_is_not_running(self, service, db):
        db.get.return_value = None
        bot_id = uuid4()

        assert await service.get_bot_status(bot_id) == {
            "bot_id": str(bot_id),
            "is_running": False,
            "connection_status": "unknown",
            "last_connected_at": None,
        }
