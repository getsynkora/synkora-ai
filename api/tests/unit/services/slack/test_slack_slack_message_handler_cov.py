"""Coverage-focused unit tests for src/services/slack/slack_message_handler.py."""

import asyncio
import json
import sys
import types
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from slack_sdk.errors import SlackApiError
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.message import MessageRole
from src.models.slack_bot import SlackBot, SlackConversation
from src.services.slack import slack_message_handler as smh
from src.services.slack import slack_rich_blocks  # noqa: F401  (must be cached before the renderer is hidden)
from src.services.slack.slack_message_handler import (
    SlackMessageHandler,
    _convert_image_blocks_to_links,
    _fire_and_forget,
    _to_tool_status,
)


@pytest.fixture
def db():
    session = AsyncMock(spec=AsyncSession)
    session.add = MagicMock()
    return session


@pytest.fixture
def handler(db):
    return SlackMessageHandler(db_session=db, agent_manager=MagicMock())


@pytest.fixture
def bot():
    b = MagicMock(spec=SlackBot)
    b.id = uuid4()
    b.agent_id = uuid4()
    b.tenant_id = uuid4()
    b.slack_bot_user_id = "U0BOT"
    b.created_by = uuid4()
    b.allow_external_shared_channels = False
    return b


@pytest.fixture
def client():
    c = AsyncMock()
    c.conversations_info.return_value = {"channel": {"is_ext_shared": False, "name": "general"}}
    c.users_info.return_value = {"user": {"real_name": "Alice", "name": "alice"}}
    return c


@pytest.fixture
def redis():
    r = AsyncMock()
    r.get.return_value = None
    with patch("src.config.redis.get_redis_async", return_value=r):
        yield r


def _sse(payload: dict) -> str:
    return f"data: {json.dumps(payload)}"


def _decision(action="run"):
    return MagicMock(action=action, reason="r", actionable=True, latency_ms=1)


class _Wired:
    """Patches every external seam of handle_message so the full flow can run."""

    def __init__(self, handler, db, events, action="run", history=None):
        self.handler = handler
        self.db = db
        self.events = events
        self.action = action
        self.history = history or []
        self.stream_kwargs: dict = {}
        self.status = MagicMock()
        for name in ("set_thinking", "set_generating", "set_custom_status", "clear_status"):
            setattr(self.status, name, AsyncMock())
        self._stack = ExitStack()

    def __enter__(self):
        events = self.events
        captured = self.stream_kwargs

        async def fake_stream(**kwargs):
            captured.update(kwargs)
            for ev in events:
                yield ev

        s = self._stack
        s.enter_context(
            patch(
                "src.services.agents.context_relevance_pruner.resolve_typesafe_client_for_pruning",
                new=AsyncMock(return_value=None),
            )
        )
        s.enter_context(
            patch(
                "src.services.slack.slack_bot_gate.evaluate_slack_message",
                new=AsyncMock(return_value=_decision(self.action)),
            )
        )
        s.enter_context(
            patch(
                "src.services.conversation_service.ConversationService.get_conversation_history_cached",
                new=AsyncMock(return_value=self.history),
            )
        )
        stream_cls = s.enter_context(patch("src.services.agents.chat_stream_service.ChatStreamService"))
        stream_cls.return_value.stream_agent_response = fake_stream
        s.enter_context(patch.object(smh, "SlackStatusService", return_value=self.status))
        return self

    def __exit__(self, *exc):
        self._stack.close()
        return False


def _conversation(handoff_status=None):
    return MagicMock(id=uuid4(), handoff_status=handoff_status, increment_message_count=MagicMock())


def _agent():
    return MagicMock(slug="my-agent", agent_name="my_agent", description="d", tools_config=None)


async def _drain_background():
    pending = list(smh._background_tasks)
    if pending:
        await asyncio.gather(*pending)


# ---------------------------------------------------------------------------
# Module-level helpers
# ---------------------------------------------------------------------------


class TestModuleHelpers:
    def test_to_tool_status_normalises_and_adds_ellipsis(self):
        assert _to_tool_status("Searching the web...") == "is searching the web..."

    def test_to_tool_status_keeps_existing_is_prefix(self):
        assert _to_tool_status("Is running query.") == "is running query..."

    def test_to_tool_status_empty_after_stripping_emoji(self):
        assert _to_tool_status("\U0001f50d ...") == ""

    def test_to_tool_status_truncates_to_fifty_chars(self):
        out = _to_tool_status("x" * 200)
        assert len(out) == 50
        assert out.startswith("is x")
        assert out.endswith("...")

    def test_convert_image_blocks_to_links(self):
        blocks = [
            {"type": "image", "image_url": "https://x/y.png", "alt_text": "pic"},
            {"type": "image", "image_url": "https://x/z.png"},
            {"type": "image"},
            {"type": "section", "text": {"type": "mrkdwn", "text": "hi"}},
        ]
        out = _convert_image_blocks_to_links(blocks)
        assert out[0] == {"type": "section", "text": {"type": "mrkdwn", "text": "<https://x/y.png|pic>"}}
        assert out[1]["text"]["text"] == "<https://x/z.png|image>"
        assert out[2] == {"type": "image"}
        assert out[3] is blocks[3]

    async def test_fire_and_forget_tracks_task_until_done(self):
        marker = []

        async def work():
            marker.append(1)

        _fire_and_forget(work())
        assert len(smh._background_tasks) >= 1
        await _drain_background()
        await asyncio.sleep(0)
        assert marker == [1]
        assert not smh._background_tasks


# ---------------------------------------------------------------------------
# handle_message: early interception branches
# ---------------------------------------------------------------------------


class TestFeedbackIntercept:
    async def test_thumbs_up_records_positive_feedback_via_say(self, handler, bot, client, db):
        msg = MagicMock(id=uuid4())
        db.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=msg))
        say = AsyncMock()
        with patch("src.services.eval.feedback_service.record_feedback") as record:
            result = await handler.handle_message(bot, "C1", "U1", " :thumbsup: ", "1.0", "0.5", client, say=say)

        assert result == "Thanks for the feedback!"
        say.assert_awaited_once_with("Thanks for the feedback!")
        kwargs = record.call_args.kwargs
        assert kwargs["rating"] == 1
        assert kwargs["message_id"] == str(msg.id)
        assert kwargs["agent_id"] == bot.agent_id
        assert kwargs["channel"] == "slack"

    async def test_thumbs_down_records_negative_feedback_via_client(self, handler, bot, client, db):
        db.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=MagicMock(id=uuid4())))
        with patch("src.services.eval.feedback_service.record_feedback") as record:
            result = await handler.handle_message(bot, "C1", "U1", "-1", "1.0", None, client)

        assert result == "Thanks, I'll try to do better!"
        assert record.call_args.kwargs["rating"] == -1
        client.chat_postMessage.assert_awaited_once_with(channel="C1", text=result, thread_ts=None)

    async def test_feedback_lookup_failure_falls_through_to_normal_flow(self, handler, bot, client, db, redis):
        db.execute.side_effect = RuntimeError("db down")
        handler._get_or_create_conversation = AsyncMock(return_value=_conversation("active"))
        say = AsyncMock()

        result = await handler.handle_message(bot, "C1", "U1", "+1", "1.0", None, client, say=say)

        # Feedback intercept failed quietly; the handoff branch answered instead.
        assert "human support agent" in result
        say.assert_awaited_once_with(result)


class TestHitlReply:
    @pytest.mark.parametrize(
        ("outcome", "expected", "cleared"),
        [
            ("approved", "Got it! Proceeding with the action.", True),
            ("rejected", "Got it! Action cancelled.", True),
            ("feedback", "Got it! I'll revise and ask again shortly.", True),
            ("unclear", "I didn't quite understand.", False),
            ("expired", "This approval request has expired.", True),
        ],
    )
    async def test_pending_approval_reply(self, handler, bot, client, db, redis, outcome, expected, cleared):
        approval_id = uuid4()
        redis.get.return_value = str(approval_id)
        with patch("src.services.human_approval_service.HumanApprovalService") as svc_cls:
            svc_cls.return_value.handle_reply = AsyncMock(return_value=outcome)
            result = await handler.handle_message(bot, "C9", "U1", "yes", "5.0", None, client)

        assert result.startswith(expected)
        key = f"hitl:slack:{bot.agent_id}:C9"
        redis.get.assert_awaited_once_with(key)
        svc_cls.return_value.handle_reply.assert_awaited_once_with(
            approval_id, "yes", db, tenant_id=bot.tenant_id, agent_id=bot.agent_id
        )
        if cleared:
            redis.delete.assert_awaited_once_with(key)
        else:
            redis.delete.assert_not_awaited()
        client.chat_postMessage.assert_awaited_once_with(channel="C9", text=result, thread_ts="5.0")


class TestHandoffAndGate:
    async def test_active_handoff_without_say_posts_wait_message(self, handler, bot, client, redis):
        handler._get_or_create_conversation = AsyncMock(return_value=_conversation("active"))

        result = await handler.handle_message(bot, "C1", "U1", "hello", "1.0", "0.9", client)

        assert "human support agent" in result
        client.chat_postMessage.assert_awaited_once_with(channel="C1", text=result, thread_ts="0.9")
        # thread root is normalised to thread_ts when present
        assert handler._get_or_create_conversation.call_args.kwargs["thread_ts"] == "0.9"

    async def test_missing_agent_rolls_back_and_sends_error(self, handler, bot, client, db, redis):
        handler._get_or_create_conversation = AsyncMock(return_value=_conversation())
        db.get.return_value = None
        say = AsyncMock()

        result = await handler.handle_message(bot, "C1", "U1", "hello", "1.0", None, client, say=say)

        assert result is None
        db.rollback.assert_awaited_once()
        assert "encountered an error" in say.call_args.kwargs["text"]

    async def test_gate_skip_returns_none_without_reply(self, handler, bot, client, db, redis):
        handler._get_or_create_conversation = AsyncMock(return_value=_conversation())
        db.get.return_value = _agent()
        db.get.return_value.tools_config = {"slack_bot_gate": {"mode": "enforce"}}  # only enforce mode can skip
        with _Wired(handler, db, [], action="skip") as wired:
            result = await handler.handle_message(bot, "C1", "U1", "hello", "1.0", None, client)

        assert result is None
        client.reactions_add.assert_not_awaited()
        client.chat_postMessage.assert_not_awaited()
        assert wired.stream_kwargs == {}


# ---------------------------------------------------------------------------
# handle_message: full flow
# ---------------------------------------------------------------------------


class TestFullFlow:
    async def test_stream_events_are_dispatched_to_slack(self, handler, bot, client, db, redis):
        conv = _conversation()
        handler._get_or_create_conversation = AsyncMock(return_value=conv)
        thread_ctx = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}]
        handler._fetch_thread_context = AsyncMock(return_value=thread_ctx)
        handler._send_response = AsyncMock()
        handler._upload_charts = AsyncMock()
        handler._upload_diagrams = AsyncMock()
        handler._post_card_set = AsyncMock()
        handler._post_video = AsyncMock()
        handler._notify_requester_if_callback = AsyncMock()
        db.get.return_value = _agent()
        events = [
            "event: ping",
            "data: {not json",
            _sse({"type": "tool_status", "status": "started", "tool_name": "internal_query_database"}),
            _sse({"type": "tool_status", "status": "started", "description": "\U0001f50d"}),
            _sse({"type": "chunk", "content": "Found 8 rows "}),
            _sse({"type": "chunk", "content": "in BigQuery sales.orders"}),
            _sse({"type": "error", "content": " oops"}),
            _sse({"type": "chart", "chart": {"title": "C"}}),
            _sse({"type": "diagram", "diagram": {"title": "D"}}),
            _sse({"type": "card_set", "cards": [{"title": "card"}]}),
            _sse({"type": "card_set", "cards": "bad"}),
            _sse({"type": "video", "video": {"title": "V"}}),
            _sse({"type": "done", "sources": [{"document_id": "d1", "title": "Doc", "score": 0.5}]}),
        ]

        with _Wired(handler, db, events, history=[{"role": "user", "content": "old"}]) as wired:
            result = await handler.handle_message(bot, "D123", "U1", "<@U0BOT> how many?", "1.0", None, client)
            await _drain_background()

        assert result == "Found 8 rows in BigQuery sales.orders oops"
        # stream call wiring
        kw = wired.stream_kwargs
        assert kw["agent_name"] == "my-agent"
        assert kw["message"] == "how many?"
        assert kw["conversation_history"] == thread_ctx
        assert kw["conversation_id"] == str(conv.id)
        assert kw["user_id"] is None  # a channel sender never runs as the bot's creator
        assert kw["trigger_detail"] == "#general"
        assert kw["shared_state"]["slack_user_name"] == "Alice"
        assert kw["user_message_metadata"]["original_text"] == "<@U0BOT> how many?"
        assert kw["trust_provided_history"] is True
        # ack + status
        client.reactions_add.assert_awaited_once_with(channel="D123", timestamp="1.0", name="eyes")
        wired.status.set_thinking.assert_awaited_once_with("D123", "1.0")
        wired.status.set_generating.assert_awaited_once_with("D123", "1.0")
        wired.status.set_custom_status.assert_awaited_once_with("D123", "1.0", "is internal_query_database...")
        # response + rich content
        assert handler._send_response.call_args.kwargs["response"] == result
        assert handler._upload_charts.call_args.kwargs["charts"] == [{"title": "C"}]
        assert handler._upload_diagrams.call_args.kwargs["diagrams"] == [{"title": "D"}]
        handler._post_card_set.assert_awaited_once()
        assert handler._post_card_set.call_args.kwargs["cards"] == [{"title": "card"}]
        assert handler._post_video.call_args.kwargs["video"] == {"title": "V"}
        # metadata + KB footers
        texts = [c.kwargs["text"] for c in client.chat_postMessage.call_args_list]
        assert texts == ["Query metadata", "Knowledge base sources"]
        meta_blocks = client.chat_postMessage.call_args_list[0].kwargs["blocks"]
        assert meta_blocks[0]["elements"][0]["text"] == ":bar_chart: *8 rows*"
        # non-empty response is persisted by ChatStreamService, not here
        db.add.assert_not_called()
        db.commit.assert_awaited_once()
        # DM => report-back check
        cb = handler._notify_requester_if_callback.call_args.kwargs
        assert cb["dm_channel_id"] == "D123"
        assert cb["replier_name"] == "Alice"
        assert cb["reply_text"] == "how many?"

    async def test_empty_human_response_uses_fallback_and_saves_message(self, handler, bot, client, db, redis):
        conv = _conversation()
        handler._get_or_create_conversation = AsyncMock(return_value=conv)
        handler._fetch_thread_context = AsyncMock(return_value=[])
        handler._send_response = AsyncMock()
        db.get.return_value = _agent()
        client.conversations_info.side_effect = RuntimeError("no scope")
        client.users_info.side_effect = RuntimeError("no scope")
        client.reactions_add.side_effect = SlackApiError("already_reacted", response={"error": "already_reacted"})
        bot.created_by = None

        with _Wired(handler, db, [_sse({"type": "chunk", "content": "  "})]) as wired:
            result = await handler.handle_message(bot, "C77", "U42", "<@U0BOT>", "2.0", None, client)

        assert result == "Done! I've processed your request."
        kw = wired.stream_kwargs
        # bare mention is replaced with a greeting, names fall back to ids
        assert kw["message"] == "Hi!"
        assert kw["user_id"] is None
        assert kw["trigger_detail"] == "#C77"
        assert kw["shared_state"]["slack_user_name"] == "U42"
        saved = db.add.call_args.args[0]
        assert saved.role == MessageRole.ASSISTANT
        assert saved.content == result
        assert saved.conversation_id == conv.id
        conv.increment_message_count.assert_called_once()
        db.commit.assert_awaited_once()
        client.chat_postMessage.assert_not_awaited()

    async def test_bot_sender_gets_skip_permission_and_silence_is_respected(self, handler, bot, client, db, redis):
        handler._get_or_create_conversation = AsyncMock(return_value=_conversation())
        handler._fetch_thread_context = AsyncMock(return_value=[])
        handler._send_response = AsyncMock()
        db.get.return_value = _agent()

        with _Wired(handler, db, []) as wired:
            result = await handler.handle_message(bot, "C1", "UB", "ping", "3.0", "2.5", client, is_bot_sender=True)

        assert result is None
        assert wired.stream_kwargs["message"].startswith("[This message is from another bot/agent (Alice)")
        assert wired.stream_kwargs["message"].endswith("ping")
        wired.status.clear_status.assert_awaited_once_with("C1", "2.5")
        handler._send_response.assert_not_awaited()

    async def test_footer_post_failures_do_not_fail_the_turn(self, handler, bot, client, db, redis):
        handler._get_or_create_conversation = AsyncMock(return_value=_conversation())
        handler._fetch_thread_context = AsyncMock(return_value=[])
        handler._send_response = AsyncMock()
        db.get.return_value = _agent()
        client.chat_postMessage.side_effect = RuntimeError("slack down")
        events = [
            _sse({"type": "tool_status", "status": "started", "tool_name": "internal_query_and_chart"}),
            _sse({"type": "chunk", "content": "42 records from Snowflake"}),
            _sse({"type": "done", "sources": [{"title": "T", "score": 0.9}]}),
        ]

        with _Wired(handler, db, events):
            result = await handler.handle_message(bot, "C1", "U1", "q", "3.0", None, client)

        assert result == "42 records from Snowflake"
        assert client.chat_postMessage.await_count == 2
        db.commit.assert_awaited_once()


# ---------------------------------------------------------------------------
# _send_response / _post_with_image_fallback
# ---------------------------------------------------------------------------


def _image_fetch_error():
    return SlackApiError(
        "invalid_blocks",
        response=MagicMock(data={"error": "invalid_blocks", "errors": ["downloading image failed"]}),
    )


class TestSendResponse:
    async def test_falls_back_to_plain_section_when_no_blocks(self, handler, client):
        with patch("src.services.slack.formatters.create_slack_blocks", return_value=[]):
            await handler._send_response(client, None, "C1", "1.0", "hello")

        kwargs = client.chat_postMessage.call_args.kwargs
        assert kwargs["blocks"] == [{"type": "section", "text": {"type": "mrkdwn", "text": "hello"}}]
        assert kwargs["channel"] == "C1"
        assert kwargs["thread_ts"] == "1.0"

    async def test_multiple_chunks_are_posted_in_order_with_continuation_text(self, handler, client):
        chunks = [[{"type": "divider"}], [{"type": "divider"}, {"type": "divider"}]]
        say = AsyncMock()
        with patch("src.services.slack.formatters.chunk_blocks", return_value=chunks):
            await handler._send_response(client, say, "C1", None, "hello world")

        assert say.await_count == 2
        assert say.call_args_list[0].kwargs["blocks"] == chunks[0]
        assert say.call_args_list[0].kwargs["text"] == "hello world"
        assert say.call_args_list[1].kwargs == {"text": "(continued 2/2)", "blocks": chunks[1], "thread_ts": None}
        client.chat_postMessage.assert_not_awaited()


class TestPostWithImageFallback:
    BLOCKS = [{"type": "image", "image_url": "https://x/i.png", "alt_text": "chart"}]

    async def test_client_retry_converts_image_blocks_to_links(self, handler, client):
        client.chat_postMessage.side_effect = [_image_fetch_error(), None]

        await handler._post_with_image_fallback(client, None, "C1", "1.0", "t", self.BLOCKS)

        assert client.chat_postMessage.await_count == 2
        retry = client.chat_postMessage.call_args_list[1].kwargs
        assert retry["blocks"] == [{"type": "section", "text": {"type": "mrkdwn", "text": "<https://x/i.png|chart>"}}]
        assert retry["text"] == "t"

    async def test_say_retry_converts_image_blocks_to_links(self, handler, client):
        say = AsyncMock(side_effect=[_image_fetch_error(), None])

        await handler._post_with_image_fallback(client, say, "C1", "1.0", "t", self.BLOCKS)

        assert say.await_count == 2
        assert say.call_args_list[1].kwargs["blocks"][0]["type"] == "section"
        client.chat_postMessage.assert_not_awaited()

    async def test_other_slack_errors_are_reraised(self, handler, client):
        err = SlackApiError("channel_not_found", response=MagicMock(data={"error": "channel_not_found"}))
        client.chat_postMessage.side_effect = err

        with pytest.raises(SlackApiError) as exc_info:
            await handler._post_with_image_fallback(client, None, "C1", None, "t", self.BLOCKS)

        assert exc_info.value is err
        assert client.chat_postMessage.await_count == 1

    async def test_error_without_response_is_reraised(self, handler, client):
        client.chat_postMessage.side_effect = SlackApiError("boom", response=None)

        with pytest.raises(SlackApiError):
            await handler._post_with_image_fallback(client, None, "C1", None, "t", self.BLOCKS)


# ---------------------------------------------------------------------------
# _fetch_thread_context
# ---------------------------------------------------------------------------


class TestFetchThreadContext:
    async def test_dm_history_is_chronological_and_skips_current_and_empty(self, handler, client):
        client.conversations_history.return_value = {
            "messages": [
                {"ts": "4", "text": "current"},
                {"ts": "3", "text": "bot reply", "bot_id": "B1"},
                {"ts": "2", "text": "   "},
                {"ts": "1.5", "text": "legacy bot", "subtype": "bot_message"},
                {"ts": "1", "text": "first"},
            ]
        }

        ctx = await handler._fetch_thread_context(client, "D1", None, "4")

        assert ctx == [
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": "legacy bot"},
            {"role": "assistant", "content": "bot reply"},
        ]
        client.conversations_history.assert_awaited_once_with(channel="D1", limit=50)

    async def test_dm_history_failure_returns_empty(self, handler, client):
        client.conversations_history.side_effect = RuntimeError("nope")
        assert await handler._fetch_thread_context(client, "D1", None, "4") == []

    @pytest.mark.parametrize("thread_ts", [None, "9.0"])
    async def test_no_thread_or_root_message_returns_empty(self, handler, client, thread_ts):
        assert await handler._fetch_thread_context(client, "C1", thread_ts, "9.0") == []
        client.conversations_replies.assert_not_awaited()

    @pytest.mark.parametrize("payload", [{"ok": False, "messages": [{"ts": "1"}]}, {"ok": True, "messages": []}])
    async def test_unusable_replies_payload_returns_empty(self, handler, client, payload):
        client.conversations_replies.return_value = payload
        assert await handler._fetch_thread_context(client, "C1", "1.0", "9.0") == []

    async def test_thread_replies_resolve_user_names(self, handler, client):
        client.conversations_replies.return_value = {
            "ok": True,
            "messages": [
                {"ts": "1.0", "text": "root", "user": "U1"},
                {"ts": "2.0", "text": "answer", "bot_id": "B1"},
                {"ts": "3.0", "text": "  ", "user": "U1"},
                {"ts": "4.0", "text": "who?", "user": "U2"},
                {"ts": "5.0", "text": "anon"},
                {"ts": "9.0", "text": "current", "user": "U1"},
            ],
        }

        async def users_info(user):
            if user == "U2":
                raise RuntimeError("user lookup failed")
            return {"user": {"id": user, "real_name": "", "name": "bob"}}

        client.users_info = AsyncMock(side_effect=users_info)

        ctx = await handler._fetch_thread_context(client, "C1", "1.0", "9.0")

        assert ctx == [
            {"role": "user", "content": "[bob]: root"},
            {"role": "assistant", "content": "answer"},
            {"role": "user", "content": "[User]: who?"},
            {"role": "user", "content": "[User]: anon"},
        ]
        client.conversations_replies.assert_awaited_once_with(channel="C1", ts="1.0", limit=50, inclusive=True)
        assert {c.kwargs["user"] for c in client.users_info.call_args_list} == {"U1", "U2"}

    async def test_thread_fetch_failure_returns_empty(self, handler, client):
        client.conversations_replies.side_effect = RuntimeError("rate limited")
        assert await handler._fetch_thread_context(client, "C1", "1.0", "9.0") == []


# ---------------------------------------------------------------------------
# _get_or_create_conversation
# ---------------------------------------------------------------------------


def _scalars_first(value):
    result = MagicMock()
    result.scalars.return_value.first.return_value = value
    return result


class TestGetOrCreateConversation:
    async def test_existing_dm_mapping_returns_linked_conversation(self, handler, bot, db):
        mapping = MagicMock(conversation_id=uuid4())
        existing = MagicMock()
        db.execute.return_value = _scalars_first(mapping)
        db.get.return_value = existing

        result = await handler._get_or_create_conversation(bot, "D1", "U1", "1.0")

        assert result is existing
        assert db.get.call_args.args[1] == mapping.conversation_id
        db.add.assert_not_called()
        # DM lookups ignore the thread timestamp
        assert "slack_thread_ts" not in str(db.execute.call_args.args[0]).split("WHERE")[1]

    async def test_new_channel_conversation_and_mapping_are_created(self, handler, bot, db):
        db.execute.return_value = _scalars_first(None)

        async def refresh(obj):
            obj.id = uuid4()

        db.refresh.side_effect = refresh

        conv = await handler._get_or_create_conversation(bot, "C1", "U1", "1.0", message_text="  " + "x" * 80)

        assert conv.name == "x" * 60
        assert conv.agent_id == bot.agent_id
        assert conv.source == "slack"
        assert "slack_thread_ts" in str(db.execute.call_args.args[0]).split("WHERE")[1]
        mapping = db.add.call_args_list[1].args[0]
        assert isinstance(mapping, SlackConversation)
        assert mapping.conversation_id == conv.id
        assert mapping.slack_channel_id == "C1"
        assert mapping.slack_user_id == "U1"
        assert mapping.slack_thread_ts == "1.0"
        assert db.commit.await_count == 2

    async def test_blank_message_text_uses_default_name(self, handler, bot, db):
        db.execute.return_value = _scalars_first(None)

        conv = await handler._get_or_create_conversation(bot, "C1", "U7", None, message_text="   ")

        assert conv.name == "Slack conversation with U7"


# ---------------------------------------------------------------------------
# _notify_requester_if_callback
# ---------------------------------------------------------------------------


class TestNotifyRequester:
    async def test_no_callback_stored(self, handler, bot, client, redis):
        await handler._notify_requester_if_callback(client, bot, "D1", "Bob", "ok")

        redis.get.assert_awaited_once_with(f"slack:dm_callback:{bot.agent_id}:D1")
        client.chat_postMessage.assert_not_awaited()

    async def test_callback_without_requester_channel_is_ignored(self, handler, bot, client, redis):
        redis.get.return_value = json.dumps({"other": 1})

        await handler._notify_requester_if_callback(client, bot, "D1", "Bob", "ok")

        redis.delete.assert_not_awaited()
        client.chat_postMessage.assert_not_awaited()

    async def test_same_turn_callback_is_skipped(self, handler, bot, client, redis):
        redis.get.return_value = json.dumps({"requester_channel_id": "C9", "request_message_ts": "7.0"})

        await handler._notify_requester_if_callback(client, bot, "D1", "Bob", "ok", current_message_ts="7.0")

        redis.delete.assert_not_awaited()
        client.chat_postMessage.assert_not_awaited()

    async def test_requester_is_notified_once(self, handler, bot, client, redis):
        redis.get.return_value = json.dumps({"requester_channel_id": "C9", "request_message_ts": "6.0"})

        await handler._notify_requester_if_callback(client, bot, "D1", "Bob", "sure", current_message_ts="7.0")

        redis.delete.assert_awaited_once_with(f"slack:dm_callback:{bot.agent_id}:D1")
        client.chat_postMessage.assert_awaited_once_with(channel="C9", text="*[Update]* *Bob replied:* sure")

    async def test_redis_failure_is_swallowed(self, handler, bot, client, redis):
        redis.get.side_effect = RuntimeError("redis down")

        await handler._notify_requester_if_callback(client, bot, "D1", "Bob", "sure")

        client.chat_postMessage.assert_not_awaited()


# ---------------------------------------------------------------------------
# Rich content posting
# ---------------------------------------------------------------------------


_UNSUPPORTED_CHART = {"chart_type": "doughnut", "library": "chartjs", "data": {"labels": ["A"], "datasets": []}}


class TestUploadChartsEdges:
    async def test_renderer_unavailable_skips_png_fallback(self, handler, client, monkeypatch):
        monkeypatch.setitem(sys.modules, "src.services.slack.slack_chart_renderer", None)

        await handler._upload_charts(client, "C1", None, [_UNSUPPORTED_CHART])

        client.files_upload_v2.assert_not_awaited()
        client.chat_postMessage.assert_not_awaited()

    async def test_empty_png_is_not_uploaded(self, handler, client):
        with patch("src.services.slack.slack_chart_renderer.render_chart_to_png", return_value=None) as render:
            await handler._upload_charts(client, "C1", None, [_UNSUPPORTED_CHART])

        render.assert_called_once_with(_UNSUPPORTED_CHART)
        client.files_upload_v2.assert_not_awaited()

    async def test_upload_failure_does_not_stop_remaining_charts(self, handler, client):
        client.files_upload_v2.side_effect = [RuntimeError("upload failed"), None]
        with patch("src.services.slack.slack_chart_renderer.render_chart_to_png", return_value=b"png"):
            await handler._upload_charts(client, "C1", "1.0", [_UNSUPPORTED_CHART, _UNSUPPORTED_CHART])

        assert client.files_upload_v2.await_count == 2
        second = client.files_upload_v2.call_args_list[1].kwargs
        assert second["filename"] == "chart_2.png"
        assert second["title"] == "Chart 2"
        assert second["thread_ts"] == "1.0"


class TestCardAndVideoPostFailures:
    async def test_card_set_post_failure_is_swallowed(self, handler, client):
        client.chat_postMessage.side_effect = RuntimeError("slack down")

        await handler._post_card_set(client, "C1", None, [{"title": "A"}])

        assert client.chat_postMessage.await_count == 1
        assert client.chat_postMessage.call_args.kwargs["blocks"][0]["type"] == "card"

    async def test_video_post_failure_is_swallowed(self, handler, client):
        client.chat_postMessage.side_effect = RuntimeError("slack down")
        video = {"video_url": "https://v/embed", "thumbnail_url": "https://v/t.jpg", "title": "Clip"}

        await handler._post_video(client, "C1", "1.0", video)

        kwargs = client.chat_postMessage.call_args.kwargs
        assert kwargs["text"] == "Clip"
        assert kwargs["blocks"][0]["type"] == "video"


class TestUploadDiagramsEdges:
    async def test_missing_cairosvg_skips_upload(self, handler, client, monkeypatch):
        monkeypatch.setitem(sys.modules, "cairosvg", None)

        await handler._upload_diagrams(client, "C1", None, [{"svg_content": "<svg/>"}])

        client.files_upload_v2.assert_not_awaited()

    async def test_empty_png_skipped_and_conversion_errors_isolated(self, handler, client, monkeypatch):
        fake = types.ModuleType("cairosvg")
        fake.svg2png = MagicMock(side_effect=[b"", RuntimeError("bad svg"), b"png"])
        monkeypatch.setitem(sys.modules, "cairosvg", fake)
        diagrams = [{"svg_content": "<svg/>"}, {"svg_content": "<svg/>"}, {"svg_content": "<svg/>"}]

        await handler._upload_diagrams(client, "C1", "1.0", diagrams)

        assert fake.svg2png.call_count == 3
        client.files_upload_v2.assert_awaited_once()
        kwargs = client.files_upload_v2.call_args.kwargs
        assert kwargs["filename"] == "diagram_3.png"
        assert kwargs["title"] == "Diagram 3"
        assert kwargs["content"] == b"png"


# ---------------------------------------------------------------------------
# Context-block builders and mention extraction
# ---------------------------------------------------------------------------


class TestMetadataContext:
    def test_extracts_rows_source_and_table(self, handler):
        ctx = handler._build_metadata_context("Found 1,234 results in PostgreSQL table clientdb.account")

        assert ctx["type"] == "context"
        assert [e["text"] for e in ctx["elements"]] == [
            ":bar_chart: *1,234 rows*",
            ":database: PostgreSQL",
            "`clientdb.account`",
        ]

    def test_domain_like_tokens_are_not_reported_as_tables(self, handler):
        assert handler._build_metadata_context("See example.com for details") is None

    def test_no_metadata_returns_none(self, handler):
        assert handler._build_metadata_context("Nothing to see here") is None


class TestKbSourcesContext:
    def test_empty_sources_returns_none(self, handler):
        assert handler._build_kb_sources_context([]) is None

    def test_sources_without_any_key_return_none(self, handler):
        assert handler._build_kb_sources_context([{"score": 0.9}]) is None

    def test_dedupes_by_document_keeps_best_and_caps_at_three(self, handler):
        sources = [
            {"document_id": "a", "title": "Alpha", "kb_name": "KB", "score": 0.4},
            {"document_id": "a", "title": "Alpha", "kb_name": "KB", "score": 0.91},
            {"document_id": "b", "title": "Beta in KB", "kb_name": "KB", "score": 0.7},
            {"segment_id": "c", "kb_name": "Docs", "score": None},
            {"title": "Delta", "score": 0.6},
            {"score": 1.0},
        ]

        ctx = handler._build_kb_sources_context(sources)

        assert [e["text"] for e in ctx["elements"]] == [
            ":books: *Sources:*",
            "Alpha (KB) — 91%",
            "Beta in KB — 70%",
            "Delta — 60%",
        ]


class TestExtractUserMentions:
    async def test_no_mentions(self, handler, client):
        assert await handler._extract_user_mentions("hello there", client) == []
        client.users_info.assert_not_awaited()

    async def test_bots_and_failed_lookups_are_filtered(self, handler, client):
        async def users_info(user):
            if user == "U1":
                return {"user": {"id": "U1", "real_name": "Human One", "name": "h1"}}
            if user == "U2":
                return {"user": {"id": "U2", "name": "robot", "is_bot": True}}
            if user == "W3":
                return {"user": {"id": "W3", "name": "appuser", "is_app_user": True}}
            if user == "U4":
                return {"user": {"id": "U4", "real_name": None}}
            raise RuntimeError("user_not_found")

        client.users_info = AsyncMock(side_effect=users_info)

        result = await handler._extract_user_mentions("<@U1> <@U2> <@W3> <@U4> <@U5> <@U1>", client)

        assert sorted(result, key=lambda u: u["id"]) == [
            {"id": "U1", "name": "Human One"},
            {"id": "U4", "name": "Unknown"},
        ]
        assert client.users_info.await_count == 5
