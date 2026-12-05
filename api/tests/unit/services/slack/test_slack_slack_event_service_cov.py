"""Coverage-focused unit tests for src/services/slack/slack_event_service.py."""

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.services.slack import slack_event_service as ses
from src.services.slack.slack_event_service import SlackEventService


@pytest.fixture
def db():
    return AsyncMock()


@pytest.fixture
def service(db):
    svc = SlackEventService(db_session=db, agent_manager=MagicMock())
    svc.message_handler = MagicMock()
    svc.message_handler.handle_message = AsyncMock(return_value="ok")
    return svc


@pytest.fixture
def bot():
    return MagicMock(id=uuid4(), agent_id=uuid4(), bot_name="FallbackBot", signing_secret="enc", slack_bot_token="tok")


@pytest.fixture
def client(service):
    c = AsyncMock()
    service._get_slack_client = AsyncMock(return_value=c)
    return c


class TestVerifyRequest:
    def test_missing_signing_secret_is_rejected(self, service, bot):
        bot.signing_secret = None
        assert service.verify_request(bot, b"{}", "1", "v0=x") is False

    def test_delegates_to_signature_verifier_with_decrypted_secret(self, service, bot):
        with (
            patch.object(ses, "decrypt_value", return_value="plain") as dec,
            patch.object(ses.SignatureVerifier, "verify_slack", return_value=True) as verify,
        ):
            assert service.verify_request(bot, b"body", "123", "v0=abc") is True

        dec.assert_called_once_with("enc")
        verify.assert_called_once_with(timestamp="123", signature_header="v0=abc", payload=b"body", secret="plain")

    def test_decrypt_failure_is_rejected(self, service, bot):
        with patch.object(ses, "decrypt_value", side_effect=ValueError("bad key")):
            assert service.verify_request(bot, b"body", "123", "v0=abc") is False


class TestUrlVerification:
    async def test_echoes_challenge(self, service):
        assert await service.handle_url_verification({"challenge": "abc"}) == {"challenge": "abc"}

    async def test_missing_challenge_is_empty(self, service):
        assert await service.handle_url_verification({}) == {"challenge": ""}


class TestProcessEventDispatch:
    @pytest.mark.parametrize(
        ("event_type", "handler_name"),
        [
            ("app_mention", "_handle_app_mention"),
            ("message", "_handle_message_event"),
            ("app_home_opened", "_handle_app_home_opened"),
            ("assistant_thread_started", "_handle_assistant_thread_started"),
        ],
    )
    async def test_routes_event_to_matching_handler(self, service, bot, event_type, handler_name):
        names = (
            "_handle_app_mention",
            "_handle_message_event",
            "_handle_app_home_opened",
            "_handle_assistant_thread_started",
        )
        for name in names:
            setattr(service, name, AsyncMock())
        event = {"type": event_type}

        result = await service.process_event(bot, {"event": event})

        assert result == {"status": "ok"}
        for name in names:
            mock = getattr(service, name)
            if name == handler_name:
                mock.assert_awaited_once()
                assert mock.call_args.args[:2] == (bot, event)
            else:
                mock.assert_not_awaited()

    @pytest.mark.parametrize("event_type", ["assistant_thread_context_changed", "reaction_added", ""])
    async def test_other_events_are_only_acknowledged(self, service, bot, client, event_type):
        result = await service.process_event(bot, {"event": {"type": event_type}})

        assert result == {"status": "ok"}
        service._get_slack_client.assert_not_awaited()
        service.message_handler.handle_message.assert_not_awaited()


class TestAppMention:
    async def test_delegates_to_message_handler(self, service, bot, client):
        event = {"channel": "C1", "user": "U1", "text": "<@B> hi", "ts": "2.0", "thread_ts": "1.0", "bot_id": "B9"}

        await service._handle_app_mention(bot, event, {"event": event})

        service.message_handler.handle_message.assert_awaited_once_with(
            slack_bot=bot,
            channel_id="C1",
            user_id="U1",
            text="<@B> hi",
            message_ts="2.0",
            thread_ts="1.0",
            client=client,
            say=None,
            is_bot_sender=True,
        )

    @pytest.mark.parametrize("event", [{"user": "U1"}, {"channel": "C1"}])
    async def test_missing_channel_or_user_is_ignored(self, service, bot, client, event):
        await service._handle_app_mention(bot, event, {})

        service._get_slack_client.assert_not_awaited()
        service.message_handler.handle_message.assert_not_awaited()


class TestMessageEvent:
    @pytest.mark.parametrize(
        "event",
        [
            {"subtype": "bot_message", "channel": "D1", "user": "U1"},
            {"bot_id": "B1", "channel": "D1", "user": "U1"},
            {"subtype": "message_changed", "channel": "D1", "user": "U1"},
            {"subtype": "channel_join", "channel": "D1", "user": "U1"},
            {"channel": "C1", "channel_type": "channel", "user": "U1"},
            {"channel": "D1"},
            {"channel_type": "im", "user": "U1"},
        ],
    )
    async def test_ignored_messages(self, service, bot, client, event):
        await service._handle_message_event(bot, event, {})

        service.message_handler.handle_message.assert_not_awaited()

    @pytest.mark.parametrize(
        "event",
        [
            {"channel": "D1", "user": "U1", "text": "hello", "ts": "3.0"},
            {"channel": "G1", "channel_type": "im", "user": "U1", "text": "hello", "ts": "3.0"},
        ],
    )
    async def test_direct_message_is_delegated(self, service, bot, client, event):
        await service._handle_message_event(bot, event, {})

        service.message_handler.handle_message.assert_awaited_once_with(
            slack_bot=bot,
            channel_id=event["channel"],
            user_id="U1",
            text="hello",
            message_ts="3.0",
            thread_ts=None,
            client=client,
            say=None,
        )


class TestAppHomeOpened:
    async def test_no_user_does_nothing(self, service, bot, client):
        await service._handle_app_home_opened(bot, {})
        service._get_slack_client.assert_not_awaited()

    async def test_publishes_home_view_with_description_and_prompts(self, service, bot, client, db):
        db.get.return_value = MagicMock(
            agent_name="Helper",
            description="  I help.  ",
            suggestion_prompts=[
                {"title": "One", "description": "first"},
                {"title": "Two"},
                {"description": "no title"},
            ],
        )

        await service._handle_app_home_opened(bot, {"user": "U1"})

        kwargs = client.views_publish.call_args.kwargs
        assert kwargs["user_id"] == "U1"
        assert kwargs["view"]["type"] == "home"
        blocks = kwargs["view"]["blocks"]
        assert blocks[0]["text"]["text"] == "Welcome to Helper"
        assert blocks[1]["text"]["text"] == "I help."
        assert blocks[-1]["text"]["text"] == "*Try asking:*\n• *One* — _first_\n• *Two*"

    async def test_missing_agent_falls_back_to_bot_name(self, service, bot, client, db):
        db.get.return_value = None

        await service._handle_app_home_opened(bot, {"user": "U1"})

        blocks = client.views_publish.call_args.kwargs["view"]["blocks"]
        assert blocks[0]["text"]["text"] == "Welcome to FallbackBot"
        assert [b["type"] for b in blocks] == ["header", "divider", "section"]

    async def test_prompts_without_titles_add_no_section(self, service, bot, client, db):
        db.get.return_value = MagicMock(agent_name="Helper", description=None, suggestion_prompts=[{"x": 1}])

        await service._handle_app_home_opened(bot, {"user": "U1"})

        blocks = client.views_publish.call_args.kwargs["view"]["blocks"]
        assert [b["type"] for b in blocks] == ["header", "divider", "section"]

    async def test_publish_failure_is_swallowed(self, service, bot, client, db):
        db.get.return_value = None
        client.views_publish.side_effect = RuntimeError("slack down")

        await service._handle_app_home_opened(bot, {"user": "U1"})

        client.views_publish.assert_awaited_once()


class TestAssistantThreadStarted:
    @pytest.mark.parametrize("thread", [{}, {"channel_id": "D1"}, {"thread_ts": "1.0"}])
    async def test_incomplete_thread_is_ignored(self, service, bot, client, thread):
        await service._handle_assistant_thread_started(bot, {"assistant_thread": thread})
        service._get_slack_client.assert_not_awaited()

    async def test_default_prompts_when_agent_has_none(self, service, bot, client, db):
        db.get.return_value = MagicMock(suggestion_prompts=None)

        await service._handle_assistant_thread_started(
            bot, {"assistant_thread": {"channel_id": "D1", "thread_ts": "1"}}
        )

        kwargs = client.assistant_threads_setSuggestedPrompts.call_args.kwargs
        assert kwargs["channel_id"] == "D1"
        assert kwargs["thread_ts"] == "1"
        assert [p["title"] for p in kwargs["prompts"]] == [
            "What can you do?",
            "Summarize recent messages",
            "Help me draft a message",
        ]

    async def test_agent_prompts_are_mapped_and_capped_at_four(self, service, bot, client, db):
        db.get.return_value = MagicMock(
            suggestion_prompts=[
                {"title": "A", "prompt": "do a"},
                {"title": "B", "description": "about b"},
                {"title": "C"},
                {"prompt": "untitled"},
                {"title": "E", "prompt": "do e"},
            ]
        )

        await service._handle_assistant_thread_started(
            bot, {"assistant_thread": {"channel_id": "D1", "thread_ts": "1"}}
        )

        assert client.assistant_threads_setSuggestedPrompts.call_args.kwargs["prompts"] == [
            {"title": "A", "message": "do a"},
            {"title": "B", "message": "about b"},
            {"title": "C", "message": "C"},
        ]

    async def test_untitled_agent_prompts_fall_back_to_defaults(self, service, bot, client, db):
        db.get.return_value = MagicMock(suggestion_prompts=[{"prompt": "untitled"}])

        await service._handle_assistant_thread_started(
            bot, {"assistant_thread": {"channel_id": "D1", "thread_ts": "1"}}
        )

        assert len(client.assistant_threads_setSuggestedPrompts.call_args.kwargs["prompts"]) == 3

    async def test_failure_is_swallowed(self, service, bot, client, db):
        db.get.side_effect = RuntimeError("db down")

        await service._handle_assistant_thread_started(
            bot, {"assistant_thread": {"channel_id": "D1", "thread_ts": "1"}}
        )

        client.assistant_threads_setSuggestedPrompts.assert_not_awaited()


class TestGetSlackClient:
    async def test_builds_client_from_decrypted_token(self, db, bot):
        svc = SlackEventService(db_session=db, agent_manager=MagicMock())
        with patch.object(ses, "decrypt_value", return_value="xoxb-plain") as dec:
            client = await svc._get_slack_client(bot)

        dec.assert_called_once_with("tok")
        assert client.token == "xoxb-plain"

    def test_constructor_wires_shared_message_handler(self, db):
        manager = MagicMock()
        svc = SlackEventService(db_session=db, agent_manager=manager)

        assert svc.agent_manager is manager
        assert svc.message_handler.db_session is db
        assert svc.message_handler.agent_manager is manager
