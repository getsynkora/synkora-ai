"""Tests for SlackMessageHandler externally-shared-channel blocking."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.slack_bot import SlackBot
from src.services.slack.slack_message_handler import SlackMessageHandler


@pytest.fixture
def mock_db_session():
    session = AsyncMock(spec=AsyncSession)
    session.add = MagicMock()
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    session.rollback = AsyncMock()
    session.get = AsyncMock()
    session.execute = AsyncMock()
    return session


def _make_gate_run_decision():
    """Return a mock SlackBotGateDecision with action='run'."""
    decision = MagicMock()
    decision.action = "run"
    decision.reason = "shadow mode"
    decision.actionable = True
    decision.latency_ms = 0
    return decision


@pytest.fixture
def handler(mock_db_session):
    return SlackMessageHandler(db_session=mock_db_session, agent_manager=MagicMock())


@pytest.fixture
def mock_slack_bot():
    bot = MagicMock(spec=SlackBot)
    bot.id = uuid4()
    bot.agent_id = uuid4()
    bot.tenant_id = uuid4()
    bot.slack_app_id = "A123"
    bot.created_by = None
    bot.allow_external_shared_channels = False
    return bot


@pytest.fixture
def mock_client():
    client = AsyncMock()
    return client


class TestRemoveBotMention:
    """_remove_bot_mention must strip using the bot's Slack *user* id, not its App ID —
    Slack's <@...> mention syntax embeds the former, never the latter."""

    def test_strips_matching_bot_user_id(self, handler):
        assert handler._remove_bot_mention("<@U0BOTID> please review", "U0BOTID") == "please review"

    def test_leaves_text_unchanged_when_bot_user_id_is_none(self, handler):
        """Bots not yet backfilled with a slack_bot_user_id must not crash; text passes through."""
        assert handler._remove_bot_mention("<@U0BOTID> hello", None) == "<@U0BOTID> hello"

    def test_does_not_strip_a_different_users_mention(self, handler):
        assert handler._remove_bot_mention("<@U0OTHER> hi <@U0BOTID>", "U0BOTID") == "<@U0OTHER> hi"


class TestExternalSharedChannelBlock:
    @pytest.mark.asyncio
    async def test_blocked_when_ext_shared_and_not_allowed(self, handler, mock_slack_bot, mock_client, mock_db_session):
        mock_client.conversations_info = AsyncMock(
            return_value={"channel": {"is_ext_shared": True, "is_org_shared": False}}
        )
        say = AsyncMock()

        result = await handler.handle_message(
            slack_bot=mock_slack_bot,
            channel_id="C123",
            user_id="U123",
            text="hello",
            message_ts="123.456",
            thread_ts=None,
            client=mock_client,
            say=say,
        )

        say.assert_called_once()
        assert "externally-shared channels" in say.call_args.args[0]
        mock_db_session.add.assert_not_called()
        mock_db_session.commit.assert_not_called()
        assert result is not None

    @pytest.mark.asyncio
    async def test_blocked_uses_chat_postmessage_when_no_say(
        self, handler, mock_slack_bot, mock_client, mock_db_session
    ):
        mock_client.conversations_info = AsyncMock(
            return_value={"channel": {"is_ext_shared": True, "is_org_shared": False}}
        )
        mock_client.chat_postMessage = AsyncMock()

        await handler.handle_message(
            slack_bot=mock_slack_bot,
            channel_id="C123",
            user_id="U123",
            text="hello",
            message_ts="123.456",
            thread_ts="100.000",
            client=mock_client,
            say=None,
        )

        mock_client.chat_postMessage.assert_called_once()
        assert mock_client.chat_postMessage.call_args.kwargs["thread_ts"] == "100.000"
        mock_db_session.add.assert_not_called()

    @pytest.mark.asyncio
    async def test_allowed_when_flag_enabled(self, handler, mock_slack_bot, mock_client, mock_db_session):
        mock_slack_bot.allow_external_shared_channels = True
        mock_client.conversations_info = AsyncMock(
            return_value={"channel": {"is_ext_shared": True, "is_org_shared": False}}
        )
        mock_client.users_info = AsyncMock(side_effect=Exception("no scope"))

        # Force the flow to bail out cleanly right after the top-of-handler check,
        # so we only assert the check was *skipped*, not the full downstream flow.
        handler._get_or_create_conversation = AsyncMock(side_effect=RuntimeError("stop-here"))
        say = AsyncMock()

        result = await handler.handle_message(
            slack_bot=mock_slack_bot,
            channel_id="C123",
            user_id="U123",
            text="hello",
            message_ts="123.456",
            thread_ts=None,
            client=mock_client,
            say=say,
        )

        # The blocking decline message must NOT have been sent.
        for call in say.call_args_list:
            sent_text = call.args[0] if call.args else call.kwargs.get("text", "")
            assert "externally-shared channels" not in sent_text
        assert result is None  # generic error path returns None after RuntimeError

    @pytest.mark.asyncio
    async def test_allowed_when_not_externally_shared(self, handler, mock_slack_bot, mock_client, mock_db_session):
        mock_client.conversations_info = AsyncMock(
            return_value={"channel": {"is_ext_shared": False, "is_org_shared": False}}
        )
        handler._get_or_create_conversation = AsyncMock(side_effect=RuntimeError("stop-here"))
        say = AsyncMock()

        await handler.handle_message(
            slack_bot=mock_slack_bot,
            channel_id="C123",
            user_id="U123",
            text="hello",
            message_ts="123.456",
            thread_ts=None,
            client=mock_client,
            say=say,
        )

        for call in say.call_args_list:
            sent_text = call.args[0] if call.args else call.kwargs.get("text", "")
            assert "externally-shared channels" not in sent_text

    @pytest.mark.asyncio
    async def test_fails_open_when_conversations_info_raises(
        self, handler, mock_slack_bot, mock_client, mock_db_session
    ):
        mock_client.conversations_info = AsyncMock(side_effect=Exception("missing scope"))
        handler._get_or_create_conversation = AsyncMock(side_effect=RuntimeError("stop-here"))
        say = AsyncMock()

        await handler.handle_message(
            slack_bot=mock_slack_bot,
            channel_id="C123",
            user_id="U123",
            text="hello",
            message_ts="123.456",
            thread_ts=None,
            client=mock_client,
            say=say,
        )

        # Fail-open: normal flow proceeds (reaches _get_or_create_conversation, which raises)
        handler._get_or_create_conversation.assert_called_once()
        for call in say.call_args_list:
            sent_text = call.args[0] if call.args else call.kwargs.get("text", "")
            assert "externally-shared channels" not in sent_text

    @pytest.mark.asyncio
    async def test_org_shared_is_not_blocked(self, handler, mock_slack_bot, mock_client, mock_db_session):
        """is_org_shared (same Enterprise Grid org) must NOT trigger the block."""
        mock_client.conversations_info = AsyncMock(
            return_value={"channel": {"is_ext_shared": False, "is_org_shared": True}}
        )
        handler._get_or_create_conversation = AsyncMock(side_effect=RuntimeError("stop-here"))
        say = AsyncMock()

        await handler.handle_message(
            slack_bot=mock_slack_bot,
            channel_id="C123",
            user_id="U123",
            text="hello",
            message_ts="123.456",
            thread_ts=None,
            client=mock_client,
            say=say,
        )

        handler._get_or_create_conversation.assert_called_once()


class TestAckReactionAndThinkingStatus:
    """Every incoming message should get an immediate 'eyes' reaction and Slack's
    native 'is thinking...' status indicator, before the agent is invoked."""

    @pytest.mark.asyncio
    async def test_adds_eyes_reaction_and_sets_thinking_status_before_agent_call(
        self, handler, mock_slack_bot, mock_client, mock_db_session
    ):
        mock_client.conversations_info = AsyncMock(
            return_value={"channel": {"is_ext_shared": False, "is_org_shared": False}}
        )
        mock_client.reactions_add = AsyncMock()
        mock_client.api_call = AsyncMock(return_value={"ok": True})
        handler._get_or_create_conversation = AsyncMock(return_value=MagicMock(handoff_status=None))
        # Agent must resolve (it's now also needed for the pre-ack TypeSafe gate check);
        # short-circuit happens later instead, once the ack/status calls are done.
        mock_db_session.get = AsyncMock(
            return_value=MagicMock(slug="test-agent", agent_name="test_agent", tools_config=None, description=None)
        )

        with patch(
            "src.services.conversation_service.ConversationService.get_conversation_history_cached",
            new=AsyncMock(side_effect=RuntimeError("stop-here")),
        ):
            await handler.handle_message(
                slack_bot=mock_slack_bot,
                channel_id="C123",
                user_id="U123",
                text="hello",
                message_ts="123.456",
                thread_ts=None,
                client=mock_client,
                say=AsyncMock(),
            )

        await asyncio.sleep(0)  # the acknowledgement is sent without the agent waiting for it
        mock_client.reactions_add.assert_called_once_with(channel="C123", timestamp="123.456", name="eyes")
        mock_client.api_call.assert_called_once()
        assert mock_client.api_call.call_args.kwargs["api_method"] == "assistant.threads.setStatus"
        assert mock_client.api_call.call_args.kwargs["json"]["status"] == "is thinking..."

    @pytest.mark.asyncio
    async def test_reaction_failure_does_not_block_message_handling(
        self, handler, mock_slack_bot, mock_client, mock_db_session
    ):
        mock_client.conversations_info = AsyncMock(
            return_value={"channel": {"is_ext_shared": False, "is_org_shared": False}}
        )
        from slack_sdk.errors import SlackApiError

        mock_client.reactions_add = AsyncMock(
            side_effect=SlackApiError("already_reacted", response={"error": "already_reacted"})
        )
        mock_client.api_call = AsyncMock(return_value={"ok": True})
        handler._get_or_create_conversation = AsyncMock(side_effect=RuntimeError("stop-here"))

        result = await handler.handle_message(
            slack_bot=mock_slack_bot,
            channel_id="C123",
            user_id="U123",
            text="hello",
            message_ts="123.456",
            thread_ts=None,
            client=mock_client,
            say=AsyncMock(),
        )

        handler._get_or_create_conversation.assert_called_once()
        assert result is None  # generic error path returns None after RuntimeError


class TestBotSenderReplyGating:
    """Ping-pong between two Synkora bots is fine, but each bot must only reply when it
    actually has something to say. When is_bot_sender=True: (1) the agent is told in-context
    it may skip replying, and (2) a genuinely empty response is honored as "no reply" instead
    of being replaced with a filler message. Human-facing messages are unaffected."""

    @pytest.fixture
    def wired_handler(self, handler, mock_client, mock_db_session):
        """Wire handle_message's internals up to (mocked) agent/conversation/streaming seams
        so execution reaches the empty-response branch instead of erroring out early."""
        mock_client.conversations_info = AsyncMock(
            return_value={"channel": {"is_ext_shared": False, "is_org_shared": False}}
        )
        mock_client.users_info = AsyncMock(return_value={"user": {"real_name": "OtherBot", "name": "otherbot"}})
        mock_client.reactions_add = AsyncMock()
        mock_client.api_call = AsyncMock(return_value={"ok": True})

        handler._get_or_create_conversation = AsyncMock(
            return_value=MagicMock(id=uuid4(), handoff_status=None, increment_message_count=MagicMock())
        )
        handler._fetch_thread_context = AsyncMock(return_value=[])
        mock_db_session.get = AsyncMock(return_value=MagicMock(slug="test-agent", agent_name="test_agent"))

        return handler

    async def _run(self, wired_handler, mock_client, is_bot_sender, response_chunks, text="<@U0BOTID> hello"):
        captured_kwargs = {}

        async def fake_stream(**kwargs):
            captured_kwargs.update(kwargs)
            for chunk in response_chunks:
                yield f"data: {json.dumps({'type': 'chunk', 'content': chunk})}"

        with (
            patch(
                "src.services.conversation_service.ConversationService.get_conversation_history_cached",
                new=AsyncMock(return_value=[]),
            ),
            patch("src.services.agents.chat_stream_service.ChatStreamService") as MockChatStreamService,
        ):
            MockChatStreamService.return_value.stream_agent_response = fake_stream
            result = await wired_handler.handle_message(
                slack_bot=MagicMock(
                    id=uuid4(), agent_id=uuid4(), tenant_id=uuid4(), created_by=None, slack_bot_user_id="U0BOTID"
                ),
                channel_id="C123",
                user_id="U-BOT",
                text=text,
                message_ts="123.456",
                thread_ts=None,
                client=mock_client,
                say=None,  # force the client.chat_postMessage path so we can assert on it
                is_bot_sender=is_bot_sender,
            )
        return result, captured_kwargs

    @pytest.mark.asyncio
    async def test_bot_sender_empty_response_sends_nothing(self, wired_handler, mock_client):
        result, _ = await self._run(wired_handler, mock_client, is_bot_sender=True, response_chunks=[])

        assert result is None
        mock_client.chat_postMessage.assert_not_called()

    @pytest.mark.asyncio
    async def test_bot_sender_context_message_includes_permission_to_skip(self, wired_handler, mock_client):
        _, captured_kwargs = await self._run(wired_handler, mock_client, is_bot_sender=True, response_chunks=["ok"])

        sent_message = captured_kwargs["message"]
        assert "from another bot/agent" in sent_message
        assert "respond with" in sent_message
        assert sent_message.endswith("hello")  # the mention itself is still stripped

    @pytest.mark.asyncio
    async def test_human_sender_context_message_has_no_bot_note(self, wired_handler, mock_client):
        _, captured_kwargs = await self._run(wired_handler, mock_client, is_bot_sender=False, response_chunks=["ok"])

        assert captured_kwargs["message"] == "hello"

    @pytest.mark.asyncio
    async def test_human_sender_empty_response_gets_filler_message(self, wired_handler, mock_client):
        result, _ = await self._run(wired_handler, mock_client, is_bot_sender=False, response_chunks=[])

        assert result == "Done! I've processed your request."
        mock_client.chat_postMessage.assert_called_once()
        assert mock_client.chat_postMessage.call_args.kwargs["text"] == "Done! I've processed your request."

    @pytest.mark.asyncio
    async def test_bot_sender_non_empty_response_still_sent(self, wired_handler, mock_client):
        result, _ = await self._run(wired_handler, mock_client, is_bot_sender=True, response_chunks=["Thanks, done."])

        assert result == "Thanks, done."
        mock_client.chat_postMessage.assert_called_once()
        assert mock_client.chat_postMessage.call_args.kwargs["text"] == "Thanks, done."

    @pytest.mark.asyncio
    async def test_bare_mention_with_no_other_text_is_not_sent_as_empty_message(self, wired_handler, mock_client):
        """A message that's just "@bot" with nothing else must never reach the agent as an
        empty string — some tool-calling code paths silently drop an empty-content turn,
        which can collapse the whole messages list to zero entries and get a 400 back from
        the LLM provider ("at least one message is required")."""
        _, captured_kwargs = await self._run(
            wired_handler, mock_client, is_bot_sender=False, response_chunks=["Hi there!"], text="<@U0BOTID>"
        )

        assert captured_kwargs["message"].strip() != ""


class TestUploadDiagrams:
    """internal_generate_diagram/internal_generate_quick_diagram render SVG for the web
    chat UI's inline preview, but Slack has no inline SVG rendering — _upload_diagrams
    must convert to PNG (like chart events already do) and upload as an image file."""

    _TINY_SVG = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><rect width="10" height="10" fill="red"/></svg>'
    )
    _FAKE_PNG = b"\x89PNG\r\n\x1a\nfake-png-bytes"

    @pytest.fixture
    def stub_cairosvg(self, monkeypatch):
        """cairosvg is an optional extra (needs native cairo libs) not installed in
        CI/dev environments, and it's imported lazily inside _upload_diagrams — so it
        must be stubbed via sys.modules rather than patched on the handler module."""
        import sys
        import types

        fake_module = types.ModuleType("cairosvg")
        fake_module.svg2png = MagicMock(return_value=self._FAKE_PNG)
        monkeypatch.setitem(sys.modules, "cairosvg", fake_module)
        return fake_module.svg2png

    @pytest.mark.asyncio
    async def test_upload_diagram_with_svg_content(self, handler, mock_client, stub_cairosvg):
        mock_client.files_upload_v2 = AsyncMock()
        diagrams = [{"title": "My Diagram", "svg_content": self._TINY_SVG}]

        await handler._upload_diagrams(client=mock_client, channel_id="C1", thread_ts="1.1", diagrams=diagrams)

        mock_client.files_upload_v2.assert_called_once()
        kwargs = mock_client.files_upload_v2.call_args.kwargs
        assert kwargs["channel"] == "C1"
        assert kwargs["thread_ts"] == "1.1"
        assert kwargs["title"] == "My Diagram"
        assert kwargs["content"].startswith(b"\x89PNG")

    @pytest.mark.asyncio
    async def test_upload_diagram_fetches_svg_url_when_content_missing(
        self, handler, mock_client, monkeypatch, stub_cairosvg
    ):
        import httpx

        class _FakeResponse:
            text = TestUploadDiagrams._TINY_SVG

            def raise_for_status(self):
                pass

        class _FakeAsyncClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url):
                return _FakeResponse()

        monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)
        mock_client.files_upload_v2 = AsyncMock()
        diagrams = [{"title": "Remote Diagram", "svg_url": "https://example.com/d.svg"}]

        await handler._upload_diagrams(client=mock_client, channel_id="C1", thread_ts=None, diagrams=diagrams)

        mock_client.files_upload_v2.assert_called_once()
        assert mock_client.files_upload_v2.call_args.kwargs["content"].startswith(b"\x89PNG")

    @pytest.mark.asyncio
    async def test_upload_diagram_skips_when_no_content_or_url(self, handler, mock_client):
        mock_client.files_upload_v2 = AsyncMock()
        diagrams = [{"title": "Empty"}]

        await handler._upload_diagrams(client=mock_client, channel_id="C1", thread_ts=None, diagrams=diagrams)

        mock_client.files_upload_v2.assert_not_called()


def _bar_chart(title="Chart"):
    return {
        "chart_type": "bar",
        "library": "chartjs",
        "title": title,
        "data": {"labels": ["A", "B"], "datasets": [{"label": "S1", "data": [1, 2]}]},
    }


def _unsupported_chart(title="Weird Chart"):
    return {
        "chart_type": "doughnut",
        "library": "chartjs",
        "title": title,
        "data": {"labels": ["A"], "datasets": [{"data": [1]}]},
    }


class TestUploadCharts:
    """internal_generate_chart events should post native `data_visualization` blocks
    where the chart shape is supported (Slack allows at most 2 per message), and fall
    back to the existing rendered-PNG upload path for anything else."""

    @pytest.mark.asyncio
    async def test_supported_chart_posts_native_data_visualization_block(self, handler, mock_client):
        mock_client.chat_postMessage = AsyncMock()
        mock_client.files_upload_v2 = AsyncMock()
        charts = [_bar_chart(title="Sales")]

        await handler._upload_charts(client=mock_client, channel_id="C1", thread_ts="1.1", charts=charts)

        mock_client.chat_postMessage.assert_called_once()
        kwargs = mock_client.chat_postMessage.call_args.kwargs
        assert kwargs["channel"] == "C1"
        assert kwargs["thread_ts"] == "1.1"
        assert kwargs["blocks"][0]["type"] == "data_visualization"
        mock_client.files_upload_v2.assert_not_called()

    @pytest.mark.asyncio
    async def test_unsupported_chart_falls_back_to_png_upload(self, handler, mock_client):
        mock_client.chat_postMessage = AsyncMock()
        mock_client.files_upload_v2 = AsyncMock()
        charts = [_unsupported_chart()]

        await handler._upload_charts(client=mock_client, channel_id="C1", thread_ts=None, charts=charts)

        mock_client.chat_postMessage.assert_not_called()
        mock_client.files_upload_v2.assert_called_once()
        assert mock_client.files_upload_v2.call_args.kwargs["title"] == "Weird Chart"

    @pytest.mark.asyncio
    async def test_at_most_two_native_blocks_third_falls_back_to_png(self, handler, mock_client):
        mock_client.chat_postMessage = AsyncMock()
        mock_client.files_upload_v2 = AsyncMock()
        charts = [_bar_chart("Chart 1"), _bar_chart("Chart 2"), _bar_chart("Chart 3")]

        await handler._upload_charts(client=mock_client, channel_id="C1", thread_ts=None, charts=charts)

        assert mock_client.chat_postMessage.call_count == 2
        mock_client.files_upload_v2.assert_called_once()
        assert mock_client.files_upload_v2.call_args.kwargs["title"] == "Chart 3"


class TestPostCardSet:
    """internal_youtube_search_videos/internal_web_search/GitHub issue tools emit a
    `card_set` SSE event (one `card` dict per result); _post_card_set posts them all
    as `card` blocks in a single Slack message."""

    @pytest.mark.asyncio
    async def test_posts_one_card_block_per_item(self, handler, mock_client):
        mock_client.chat_postMessage = AsyncMock()
        cards = [
            {"title": "Video A", "subtitle": "Channel 1", "hero_image_url": "https://x/a.jpg"},
            {"title": "Video B", "subtitle": "Channel 2", "hero_image_url": "https://x/b.jpg"},
        ]

        await handler._post_card_set(client=mock_client, channel_id="C1", thread_ts="1.1", cards=cards)

        mock_client.chat_postMessage.assert_called_once()
        kwargs = mock_client.chat_postMessage.call_args.kwargs
        assert kwargs["channel"] == "C1"
        assert kwargs["thread_ts"] == "1.1"
        blocks = kwargs["blocks"]
        assert len(blocks) == 2
        assert blocks[0]["type"] == "card"
        assert blocks[0]["title"]["text"] == "Video A"
        assert blocks[1]["title"]["text"] == "Video B"

    @pytest.mark.asyncio
    async def test_empty_card_list_does_not_call_slack(self, handler, mock_client):
        mock_client.chat_postMessage = AsyncMock()

        await handler._post_card_set(client=mock_client, channel_id="C1", thread_ts=None, cards=[])

        mock_client.chat_postMessage.assert_not_called()

    @pytest.mark.asyncio
    async def test_malformed_card_is_skipped_others_still_posted(self, handler, mock_client):
        mock_client.chat_postMessage = AsyncMock()
        cards = [{"not_a_valid_kwarg": "boom"}, {"title": "Video B"}]

        await handler._post_card_set(client=mock_client, channel_id="C1", thread_ts=None, cards=cards)

        mock_client.chat_postMessage.assert_called_once()
        blocks = mock_client.chat_postMessage.call_args.kwargs["blocks"]
        assert len(blocks) == 1
        assert blocks[0]["title"]["text"] == "Video B"


class TestPostVideo:
    """internal_youtube_get_transcript/internal_youtube_get_transcript_segment emit a
    `video` SSE event; _post_video posts it as a single `video` block."""

    @pytest.mark.asyncio
    async def test_posts_video_block(self, handler, mock_client):
        mock_client.chat_postMessage = AsyncMock()
        video = {
            "video_url": "https://www.youtube.com/embed/abc123",
            "thumbnail_url": "https://i.ytimg.com/vi/abc123/hqdefault.jpg",
            "title": "How Slack Works",
        }

        await handler._post_video(client=mock_client, channel_id="C1", thread_ts="1.1", video=video)

        mock_client.chat_postMessage.assert_called_once()
        kwargs = mock_client.chat_postMessage.call_args.kwargs
        assert kwargs["channel"] == "C1"
        assert kwargs["thread_ts"] == "1.1"
        assert kwargs["blocks"][0]["type"] == "video"
        assert kwargs["blocks"][0]["title"]["text"] == "How Slack Works"

    @pytest.mark.asyncio
    async def test_malformed_video_does_not_call_slack(self, handler, mock_client):
        mock_client.chat_postMessage = AsyncMock()

        await handler._post_video(client=mock_client, channel_id="C1", thread_ts=None, video={"bogus": "data"})

        mock_client.chat_postMessage.assert_not_called()


class TestSlackLookupsRunTogether:
    """Independent reads from Slack must not queue one behind another in front of the agent."""

    @pytest.mark.asyncio
    async def test_the_senders_name_is_looked_up_while_the_channel_is_checked(
        self, handler, mock_slack_bot, mock_client, mock_db_session
    ):
        in_flight = {"now": 0, "most": 0}

        async def slow(result):
            in_flight["now"] += 1
            in_flight["most"] = max(in_flight["most"], in_flight["now"])
            await asyncio.sleep(0.02)
            in_flight["now"] -= 1
            return result

        async def channel_info(**_):
            return await slow({"channel": {"is_ext_shared": False, "is_org_shared": False}})

        async def user_info(**_):
            return await slow({"user": {"real_name": "Ann", "name": "ann"}})

        mock_client.conversations_info = channel_info
        mock_client.users_info = user_info
        handler._get_or_create_conversation = AsyncMock(side_effect=RuntimeError("stop-here"))

        await handler.handle_message(
            slack_bot=mock_slack_bot,
            channel_id="C123",
            user_id="U123",
            text="hello",
            message_ts="123.456",
            thread_ts=None,
            client=mock_client,
            say=AsyncMock(),
        )
        await asyncio.sleep(0.05)

        assert in_flight["most"] == 2

    @pytest.mark.asyncio
    async def test_a_declined_channel_is_never_read(self, handler, mock_slack_bot, mock_client):
        """The channel's history is only fetched once the external-share check has let the message through."""
        mock_slack_bot.allow_external_shared_channels = False
        mock_client.conversations_info = AsyncMock(return_value={"channel": {"is_ext_shared": True}})
        handler._fetch_thread_context = AsyncMock(return_value=[])

        await handler.handle_message(
            slack_bot=mock_slack_bot,
            channel_id="C123",
            user_id="U123",
            text="hello",
            message_ts="123.456",
            thread_ts=None,
            client=mock_client,
            say=AsyncMock(),
        )
        await asyncio.sleep(0)

        handler._fetch_thread_context.assert_not_called()
