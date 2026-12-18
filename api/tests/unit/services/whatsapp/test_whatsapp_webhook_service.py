"""One WhatsApp message through the bot: dedupe, option numbers, the sender's MCP token, and the reply's buttons."""

import json
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.message import MessageRole
from src.services.whatsapp import whatsapp_format as fmt
from src.services.whatsapp import whatsapp_webhook_service as svc
from src.services.whatsapp.whatsapp_identity import NOT_CONFIGURED, SenderIdentity

PHONE = "15551234567"


class FakeLock:
    async def acquire(self):
        return True

    async def release(self):
        return None


class FakeRedis:
    def __init__(self):
        self.store = {}

    async def get(self, key):
        return self.store.get(key)

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.store:
            return None
        self.store[key] = value
        return True

    async def delete(self, key):
        self.store.pop(key, None)

    def lock(self, name, timeout=None, blocking_timeout=None):
        return FakeLock()


class FakeStream:
    """The agent: records what it was given and answers with the next scripted reply."""

    def __init__(self, *replies):
        self.replies, self.calls = list(replies), []

    async def stream_agent_response(self, **kwargs):
        self.calls.append(kwargs)
        yield "data: " + json.dumps({"type": "status", "content": "thinking"})
        yield "data: " + json.dumps({"type": "chunk", "content": self.replies.pop(0)})


def _message(text=None, message_id=None, **extra):
    message = {"from": PHONE, "id": message_id or f"wamid.{uuid.uuid4().hex}", "type": "text"}
    if text is not None:
        message["text"] = {"body": text}
    message.update(extra)
    return message


@pytest.fixture
def world():
    """A bot, its agent and conversation, a fake Redis and agent, and a record of what was sent to Meta."""
    bot = SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        created_by=None,
        is_active=True,
        access_token="token",
        phone_number_id="123",
        last_message_at=None,
    )
    conversation = SimpleNamespace(id=uuid.uuid4(), handoff_status=None, external_user_id=None, external_org_id=None)
    db = AsyncMock()
    db.get = AsyncMock(return_value=SimpleNamespace(slug="support-agent", agent_name="Support"))
    sent = []

    async def post(_bot, payload, timeout=30.0):
        sent.append(payload)
        response = MagicMock()
        response.raise_for_status = MagicMock()
        return response

    service = svc.WhatsAppWebhookService(db)
    service._get_or_create_conversation = AsyncMock(return_value=conversation)
    # a chat that was active a minute ago; a new conversation when one is started
    service._last_message_at = AsyncMock(return_value=svc.datetime.now(svc.UTC).replace(tzinfo=None))
    fresh = SimpleNamespace(id=uuid.uuid4(), handoff_status="none", external_user_id=None, external_org_id=None)
    service._start_fresh_conversation = AsyncMock(return_value=fresh)
    service._post = post
    redis = FakeRedis()
    identity = SenderIdentity(
        configured=True,
        registered=True,
        user_id="user-1",
        organization_id="org-1",
        mcp_user_token="mcp-jwt",
        mcp_user_key="w1:org-1:user-1",
    )
    resolve = AsyncMock(return_value=identity)
    with patch.object(svc, "_redis", return_value=redis), patch.object(svc, "resolve_sender", resolve):
        yield SimpleNamespace(
            bot=bot,
            service=service,
            sent=sent,
            redis=redis,
            conversation=conversation,
            fresh=fresh,
            resolve=resolve,
            db=db,
        )


def _replies(sent):
    return [p for p in sent if p.get("type") in ("text", "interactive")]


async def test_signed_in_rider_turn_passes_the_mcp_token_and_shows_buttons(world):
    agent = FakeStream("Welcome back!<options>My Account|New Order|Support</options>")
    with patch.object(svc, "_get_whatsapp_chat_service", return_value=agent):
        await world.service._process_message(world.bot, _message("hi", "wamid.1"), {})

    call = agent.calls[0]
    assert call["shared_state"] == {"mcp_user_token": "mcp-jwt", "mcp_user_key": "w1:org-1:user-1"}
    assert call["page_context"] == {"channel": "whatsapp", "signed_in": True}
    assert call["db"] is None  # the stream service saves the turn itself: no second copy
    assert call["conversation_id"] == str(world.conversation.id)
    assert call["user_message_metadata"]["whatsapp_message_id"] == "wamid.1"
    assert world.resolve.await_args.args[1] == PHONE  # identity comes from Meta's sender number

    reply = _replies(world.sent)[-1]
    assert reply["type"] == "interactive" and reply["to"] == PHONE
    assert [b["reply"]["title"] for b in reply["interactive"]["action"]["buttons"]] == [
        "My Account",
        "New Order",
        "Support",
    ]
    assert (world.conversation.external_user_id, world.conversation.external_org_id) == ("user-1", "org-1")
    read = world.sent[0]
    assert read["status"] == "read" and read["typing_indicator"] == {"type": "text"}


async def test_typed_number_and_tapped_button_reach_the_agent_as_the_option(world):
    agent = FakeStream("Menu<options>My Account|New Order|Support</options>", "ok", "ok")
    with patch.object(svc, "_get_whatsapp_chat_service", return_value=agent):
        await world.service._process_message(world.bot, _message("hi"), {})
        await world.service._process_message(world.bot, _message("2"), {})
    assert agent.calls[1]["message"] == "New Order"

    world.redis.store[f"whatsapp:options:{world.bot.id}:{PHONE}"] = json.dumps(["My Account", "New Order"])
    tapped = _message(type="interactive", interactive={"button_reply": {"id": "opt_0", "title": "My Account"}})
    with patch.object(svc, "_get_whatsapp_chat_service", return_value=agent):
        await world.service._process_message(world.bot, tapped, {})
    assert agent.calls[2]["message"] == "My Account"


async def test_reply_without_options_forgets_the_old_ones(world):
    agent = FakeStream("Menu<options>A|B</options>", "Plain answer", "x")
    with patch.object(svc, "_get_whatsapp_chat_service", return_value=agent):
        await world.service._process_message(world.bot, _message("hi"), {})
        await world.service._process_message(world.bot, _message("1"), {})
        await world.service._process_message(world.bot, _message("1"), {})
    assert [c["message"] for c in agent.calls] == ["hi", "A", "1"]


async def test_a_turn_records_the_last_message_time_as_naive_utc(world):
    # The column is TIMESTAMP WITHOUT TIME ZONE: an aware datetime made saving it fail after every reply.
    agent = FakeStream("**Done**")
    with patch.object(svc, "_get_whatsapp_chat_service", return_value=agent):
        await world.service._process_message(world.bot, _message("hi"), {})
    assert world.bot.last_message_at is not None
    assert world.bot.last_message_at.tzinfo is None
    assert world.sent[-1]["text"]["body"] == "*Done*"


async def test_redelivered_message_is_answered_once(world):
    agent = FakeStream("Hello", "Hello again")
    with patch.object(svc, "_get_whatsapp_chat_service", return_value=agent):
        await world.service._process_message(world.bot, _message("hi", "wamid.same"), {})
        await world.service._process_message(world.bot, _message("hi", "wamid.same"), {})
    assert len(agent.calls) == 1


async def test_guest_gets_no_token_and_the_agent_knows_they_are_not_signed_in(world):
    world.resolve.return_value = SenderIdentity(configured=True)
    agent = FakeStream("Welcome!<options>Sign Up|Sign In|Support</options>")
    with patch.object(svc, "_get_whatsapp_chat_service", return_value=agent):
        await world.service._process_message(world.bot, _message("hi"), {})
    assert agent.calls[0]["shared_state"] is None
    assert agent.calls[0]["page_context"] == {"channel": "whatsapp", "signed_in": False}
    assert world.conversation.external_user_id is None


async def test_bot_without_identity_settings_behaves_as_before(world):
    world.resolve.return_value = NOT_CONFIGURED
    agent = FakeStream("Hello")
    with patch.object(svc, "_get_whatsapp_chat_service", return_value=agent):
        await world.service._process_message(world.bot, _message("hi"), {})
    assert agent.calls[0]["shared_state"] is None
    assert agent.calls[0]["page_context"] is None
    assert _replies(world.sent)[-1] == {"to": PHONE, "type": "text", "text": {"body": "Hello"}}


async def test_unreadable_message_gets_the_unsupported_notice(world):
    agent = FakeStream()
    with patch.object(svc, "_get_whatsapp_chat_service", return_value=agent):
        await world.service._process_message(world.bot, _message(type="audio", audio={"id": "a"}), {})
        await world.service._process_message(world.bot, _message(type="reaction", reaction={"emoji": "👍"}), {})
    assert agent.calls == []
    assert [p["text"]["body"] for p in _replies(world.sent)] == [fmt.UNSUPPORTED_TEXT]


async def test_refused_interactive_message_falls_back_to_numbered_text(world):
    calls = []

    async def post(_bot, payload, timeout=30.0):
        calls.append(payload)
        response = MagicMock()
        if payload.get("type") == "interactive":
            response.raise_for_status = MagicMock(side_effect=Exception("400 Bad Request"))
        else:
            response.raise_for_status = MagicMock()
        return response

    world.service._post = post
    options = await world.service.send_reply(world.bot, PHONE, "Pick<options>Yes|No</options>")
    assert options == ["Yes", "No"]
    assert calls[-1]["text"]["body"] == "Pick\n\n1. Yes\n2. No\n\n" + fmt.NUMBER_HINT


class ToolStream:
    """The agent says something, uses a tool, then answers: the stream events the chat service emits."""

    def __init__(self, before, after, tool_seconds=0.0):
        self.before, self.after, self.tool_seconds = before, after, tool_seconds
        self.tool_ran_at = None

    async def stream_agent_response(self, **kwargs):
        import asyncio

        for chunk in self.before:
            yield "data: " + json.dumps({"type": "chunk", "content": chunk})
        yield "data: " + json.dumps({"type": "tool_status", "tool_name": "lookup", "status": "started"})
        self.tool_ran_at = asyncio.get_running_loop().time()
        await asyncio.sleep(self.tool_seconds)  # the tool, then the model, take time
        yield "data: " + json.dumps({"type": "tool_status", "tool_name": "lookup", "status": "completed"})
        yield "data: " + json.dumps({"type": "chunk", "content": self.after})


async def test_what_the_agent_says_before_a_tool_goes_out_first_then_typing_shows_again(world):
    agent = ToolStream(
        ["Let me check ", "your order…"], "It shipped today.<options>Track|Menu</options>", tool_seconds=0.01
    )
    with patch.object(svc, "_get_whatsapp_chat_service", return_value=agent):
        await world.service._process_message(world.bot, _message("where is it?", "wamid.7"), {})

    replies = _replies(world.sent)
    assert replies[0]["text"]["body"] == "Let me check your order…"
    assert [b["reply"]["title"] for b in replies[1]["interactive"]["action"]["buttons"]] == ["Track", "Menu"]
    assert "Let me check" not in replies[1]["interactive"]["body"]["text"]
    progress_at = world.sent.index(replies[0])
    typing_again = world.sent[progress_at + 1]
    assert typing_again == {"status": "read", "message_id": "wamid.7", "typing_indicator": {"type": "text"}}


def _slow_meta(world, seconds):
    """Make every call to Meta take [seconds], recording the order in which they finished."""
    import asyncio

    async def post(_bot, payload, timeout=30.0):
        await asyncio.sleep(seconds)
        world.sent.append(payload)
        response = MagicMock()
        response.raise_for_status = MagicMock()
        return response

    world.service._post = post


async def test_the_tool_does_not_wait_for_meta_to_take_the_progress_line(world):
    import asyncio

    _slow_meta(world, 0.05)
    agent = ToolStream(["Let me check."], "It shipped today.", tool_seconds=0.2)
    with patch.object(svc, "_get_whatsapp_chat_service", return_value=agent):
        started = asyncio.get_running_loop().time()
        await world.service._process_message(world.bot, _message("where is it?", "wamid.11"), {})

    # The stream moved on to the tool at once; sending the line and "typing…" (0.1 s) ran alongside it.
    assert agent.tool_ran_at - started < 0.04
    bodies = [r["text"]["body"] for r in _replies(world.sent)]
    assert bodies == ["Let me check.", "It shipped today."]
    progress_at = world.sent.index(_replies(world.sent)[0])
    assert world.sent[progress_at + 1].get("status") == "read"  # typing shown again while the tool ran


async def test_the_reply_never_overtakes_a_progress_line_that_meta_is_slow_to_take(world):
    _slow_meta(world, 0.05)
    agent = ToolStream(["Let me check."], "It shipped today.")  # the reply is ready before Meta took the line
    with patch.object(svc, "_get_whatsapp_chat_service", return_value=agent):
        await world.service._process_message(world.bot, _message("where is it?", "wamid.12"), {})

    assert [r["text"]["body"] for r in _replies(world.sent)] == ["Let me check.", "It shipped today."]
    # With the reply already waiting, "typing…" is not shown again after the progress line
    progress_at = world.sent.index(_replies(world.sent)[0])
    assert world.sent[progress_at + 1]["text"]["body"] == "It shipped today."


async def test_a_progress_line_meta_refuses_does_not_lose_the_reply(world):
    async def post(_bot, payload, timeout=30.0):
        if (payload.get("text") or {}).get("body") == "Let me check.":
            raise RuntimeError("meta down")
        world.sent.append(payload)
        response = MagicMock()
        response.raise_for_status = MagicMock()
        return response

    world.service._post = post
    agent = ToolStream(["Let me check."], "It shipped today.", tool_seconds=0.01)
    with patch.object(svc, "_get_whatsapp_chat_service", return_value=agent):
        await world.service._process_message(world.bot, _message("where is it?", "wamid.13"), {})
    assert [r["text"]["body"] for r in _replies(world.sent)] == ["It shipped today."]


async def test_calls_to_meta_share_one_keep_alive_client(monkeypatch):
    monkeypatch.setattr(svc, "_graph_client", None)
    first = svc._get_graph_client()
    try:
        assert svc._get_graph_client() is first
    finally:
        await first.aclose()
    assert svc._get_graph_client() is not first  # a closed client is replaced
    await svc._get_graph_client().aclose()


async def test_a_tool_call_with_nothing_said_before_it_sends_no_progress(world):
    agent = ToolStream([], "Done.")
    with patch.object(svc, "_get_whatsapp_chat_service", return_value=agent):
        await world.service._process_message(world.bot, _message("go"), {})
    assert [r["text"]["body"] for r in _replies(world.sent)] == ["Done."]


async def test_typing_is_shown_again_while_a_long_turn_runs(world, monkeypatch):
    import asyncio

    monkeypatch.setattr(svc, "TYPING_REFRESH_SECONDS", 0.01)

    class SlowStream:
        async def stream_agent_response(self, **kwargs):
            await asyncio.sleep(0.05)
            yield "data: " + json.dumps({"type": "chunk", "content": "Here you go."})

    with patch.object(svc, "_get_whatsapp_chat_service", return_value=SlowStream()):
        await world.service._process_message(world.bot, _message("hi", "wamid.9"), {})

    typing = [p for p in world.sent if p.get("status") == "read"]
    assert len(typing) >= 3  # marked read once, then shown again while the agent worked
    reply_at = world.sent.index(_replies(world.sent)[-1])
    count_after_reply = len(world.sent)
    await asyncio.sleep(0.05)
    assert len(world.sent) == count_after_reply  # stopped once the reply was ready
    assert reply_at == count_after_reply - 1


async def test_empty_agent_reply_says_sorry(world):
    agent = FakeStream("")
    with patch.object(svc, "_get_whatsapp_chat_service", return_value=agent):
        await world.service._process_message(world.bot, _message("hi"), {})
    assert _replies(world.sent)[-1]["text"]["body"] == svc.SORRY_TEXT


def _in_handoff(world):
    world.conversation.handoff_status = "active"
    world.conversation.message_count = 0
    world.conversation.increment_message_count = lambda: setattr(
        world.conversation, "message_count", world.conversation.message_count + 1
    )
    world.db.add = MagicMock()


async def test_a_message_during_a_handoff_goes_to_the_support_agent(world):
    _in_handoff(world)
    agent = FakeStream("should not run")
    with patch.object(svc, "_get_whatsapp_chat_service", return_value=agent):
        await world.service._process_message(world.bot, _message("hello?"), {})
    assert agent.calls == []
    saved = world.db.add.call_args.args[0]
    assert (saved.content, saved.role) == ("hello?", MessageRole.USER)
    assert saved.conversation_id == world.conversation.id
    assert _replies(world.sent)[-1]["text"]["body"] == svc.HANDOFF_TEXT


async def test_the_handoff_notice_is_not_repeated_for_every_message(world):
    _in_handoff(world)
    with patch.object(svc, "_get_whatsapp_chat_service", return_value=FakeStream()):
        await world.service._process_message(world.bot, _message("one"), {})
        await world.service._process_message(world.bot, _message("two"), {})
    assert [r["text"]["body"] for r in _replies(world.sent)] == [svc.HANDOFF_TEXT]
    assert world.db.add.call_count == 2  # both messages are kept for the support agent


async def test_tapping_a_bot_button_during_a_handoff_goes_back_to_the_assistant(world):
    _in_handoff(world)
    agent = FakeStream("Main menu<options>My Account|Support</options>")
    tapped = _message(type="interactive", interactive={"button_reply": {"id": "opt_0", "title": "Menu"}})
    with patch.object(svc, "_get_whatsapp_chat_service", return_value=agent):
        await world.service._process_message(world.bot, tapped, {})
    assert world.conversation.handoff_status == "resolved"
    assert agent.calls[0]["message"] == "Menu"
    # the assistant starts over: the handed-off conversation's history does not steer it
    world.service._start_fresh_conversation.assert_awaited_once_with(world.bot, PHONE, "Menu")
    assert agent.calls[0]["conversation_id"] == str(world.fresh.id)
    assert _replies(world.sent)[-1]["type"] == "interactive"


async def test_typing_menu_during_a_handoff_goes_back_to_the_assistant(world):
    _in_handoff(world)
    agent = FakeStream("Main menu")
    with patch.object(svc, "_get_whatsapp_chat_service", return_value=agent):
        await world.service._process_message(world.bot, _message(" Menu "), {})
    assert world.conversation.handoff_status == "resolved"
    assert len(agent.calls) == 1
    assert agent.calls[0]["conversation_id"] == str(world.fresh.id)


async def test_typing_menu_starts_a_new_conversation(world):
    agent = FakeStream("Main menu")
    with patch.object(svc, "_get_whatsapp_chat_service", return_value=agent):
        await world.service._process_message(world.bot, _message("menu"), {})
    world.service._start_fresh_conversation.assert_awaited_once()
    assert agent.calls[0]["conversation_id"] == str(world.fresh.id)


async def test_tapping_a_button_outside_a_handoff_keeps_the_conversation(world):
    agent = FakeStream("Your account")
    tapped = _message(type="interactive", interactive={"button_reply": {"id": "opt_0", "title": "My Account"}})
    with patch.object(svc, "_get_whatsapp_chat_service", return_value=agent):
        await world.service._process_message(world.bot, tapped, {})
    world.service._start_fresh_conversation.assert_not_awaited()
    assert agent.calls[0]["conversation_id"] == str(world.conversation.id)


async def test_a_chat_quiet_for_a_day_starts_a_new_conversation(world):
    world.service._last_message_at.return_value = svc.datetime.now(svc.UTC).replace(tzinfo=None) - timedelta(
        seconds=svc.FRESH_AFTER_SECONDS + 60
    )
    agent = FakeStream("Hi!")
    with patch.object(svc, "_get_whatsapp_chat_service", return_value=agent):
        await world.service._process_message(world.bot, _message("hello"), {})
    assert agent.calls[0]["conversation_id"] == str(world.fresh.id)


async def test_a_handoff_nobody_picked_up_for_a_day_ends(world):
    _in_handoff(world)
    world.service._last_message_at.return_value = svc.datetime.now(svc.UTC).replace(tzinfo=None) - timedelta(
        seconds=svc.FRESH_AFTER_SECONDS + 60
    )
    agent = FakeStream("Hi!")
    with patch.object(svc, "_get_whatsapp_chat_service", return_value=agent):
        await world.service._process_message(world.bot, _message("hello"), {})
    assert world.conversation.handoff_status == "resolved"
    assert agent.calls[0]["conversation_id"] == str(world.fresh.id)


async def test_menu_as_the_first_message_uses_the_new_conversation(world):
    world.service._last_message_at.return_value = None
    agent = FakeStream("Main menu")
    with patch.object(svc, "_get_whatsapp_chat_service", return_value=agent):
        await world.service._process_message(world.bot, _message("menu"), {})
    world.service._start_fresh_conversation.assert_not_awaited()
    assert agent.calls[0]["conversation_id"] == str(world.conversation.id)


async def test_a_support_agents_message_is_sent_to_the_whatsapp_user(world):
    result = MagicMock()
    result.first.return_value = (world.bot, PHONE)
    world.db.execute = AsyncMock(return_value=result)
    with patch.object(
        svc.WhatsAppWebhookService, "_post", lambda _self, bot, payload, timeout=30.0: world.service._post(bot, payload)
    ):
        delivered = await svc.deliver_to_whatsapp(world.db, world.conversation.id, "Hi, this is Sam from support.")
    assert delivered is True
    assert _replies(world.sent)[-1] == {"to": PHONE, "type": "text", "text": {"body": "Hi, this is Sam from support."}}


async def test_a_conversation_not_on_whatsapp_is_left_alone(world):
    result = MagicMock()
    result.first.return_value = None
    world.db.execute = AsyncMock(return_value=result)
    assert await svc.deliver_to_whatsapp(world.db, world.conversation.id, "Hi") is False
    assert world.sent == []


async def test_every_entry_and_change_in_a_webhook_is_handled(world):
    world.db.get = AsyncMock(return_value=world.bot)
    world.service._process_message = AsyncMock()
    payload = {
        "entry": [
            {"changes": [{"value": {"messages": [_message("a"), _message("b")]}}]},
            {"changes": [{"value": {"statuses": [{"status": "read"}]}}, {"value": {"messages": [_message("c")]}}]},
        ]
    }
    await world.service.handle_webhook(world.bot.id, payload)
    assert [c.args[1]["text"]["body"] for c in world.service._process_message.await_args_list] == ["a", "b", "c"]


def test_signature_check():
    import hashlib
    import hmac

    body = b'{"entry": []}'
    good = "sha256=" + hmac.new(b"secret", body, hashlib.sha256).hexdigest()
    assert svc.signature_valid("secret", body, good)
    assert not svc.signature_valid("secret", body + b" ", good)
    assert not svc.signature_valid("other", body, good)
    assert not svc.signature_valid("secret", body, None)
    assert not svc.signature_valid("secret", body, good[len("sha256=") :])


async def test_photo_reaches_the_agent_as_a_link_to_pass_to_tools(world):
    agent = FakeStream("Got it.")
    photo = _message(type="image", image={"id": "MEDIA9", "caption": "damaged on arrival"})
    with (
        patch.object(svc, "_get_whatsapp_chat_service", return_value=agent),
        patch.object(svc, "photo_link", AsyncMock(return_value="https://files.example.com/p.jpg?sig=1")) as link,
    ):
        await world.service._process_message(world.bot, photo, {})
    assert link.await_args.args[1] == "MEDIA9"
    message = agent.calls[0]["message"]
    assert (
        message.startswith("damaged on arrival\n[Photo received.")
        and "https://files.example.com/p.jpg?sig=1" in message
    )


async def test_provisional_sender_gets_a_token_and_is_not_signed_in(world):
    world.resolve.return_value = SenderIdentity(
        configured=True,
        provisional=True,
        user_id="phone:+15551234567",
        mcp_user_token="provisional-jwt",
        mcp_user_key="w1:None:phone:+15551234567",
    )
    agent = FakeStream("Welcome!")
    with patch.object(svc, "_get_whatsapp_chat_service", return_value=agent):
        await world.service._process_message(world.bot, _message("hi"), {})
    assert agent.calls[0]["shared_state"] == {
        "mcp_user_token": "provisional-jwt",
        "mcp_user_key": "w1:None:phone:+15551234567",
    }
    assert agent.calls[0]["page_context"] == {"channel": "whatsapp", "signed_in": False, "verified_number": True}
    assert world.conversation.external_user_id is None


@pytest.mark.parametrize(
    ("saved", "sent", "ok"),
    [("tok", "tok", True), ("tok", "bad", False), ("", "", False), (None, None, False), ("tok", None, False)],
)
async def test_verify_webhook_needs_a_matching_non_empty_token(saved, sent, ok):
    db = MagicMock()
    db.get = AsyncMock(return_value=SimpleNamespace(verify_token=saved))
    service = svc.WhatsAppWebhookService(db)
    result = await service.verify_webhook(mode="subscribe", token=sent, challenge="42", bot_id=uuid.uuid4())
    assert (result == "42") is ok


async def test_the_handlers_connection_is_given_back_before_the_agent_runs(world):
    """While the agent works the handler must not sit on a pool connection: the agent opens sessions of its own, and
    a handler that holds one and waits for another stalls every message once the pool is that busy."""
    commits_when_the_agent_started = []

    class Agent(FakeStream):
        async def stream_agent_response(self, **kwargs):
            commits_when_the_agent_started.append(world.db.commit.await_count)
            async for event in super().stream_agent_response(**kwargs):
                yield event

    with patch.object(svc, "_get_whatsapp_chat_service", return_value=Agent("Hello!")):
        await world.service._process_message(world.bot, _message("hi"), {})

    assert commits_when_the_agent_started and commits_when_the_agent_started[0] >= 1
