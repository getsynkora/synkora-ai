"""WhatsApp Cloud API webhooks: the edges around one message (Redis trouble, feedback, HITL, sending)."""

import json
import sys
import uuid
from datetime import timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.conversation import Conversation
from src.models.whatsapp_bot import WhatsAppBot, WhatsAppConversation
from src.services.whatsapp import whatsapp_format as fmt
from src.services.whatsapp import whatsapp_webhook_service as svc
from src.services.whatsapp.whatsapp_identity import NOT_CONFIGURED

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


class BrokenRedis:
    """A Redis whose every call fails."""

    async def get(self, key):
        raise ConnectionError("down")

    async def set(self, key, value, ex=None, nx=False):
        raise ConnectionError("down")

    async def delete(self, key):
        raise ConnectionError("down")


class FakeStream:
    def __init__(self, *events):
        self.events, self.calls = list(events), []

    async def stream_agent_response(self, **kwargs):
        self.calls.append(kwargs)
        for event in self.events:
            yield event


def _chunk(text):
    return "data: " + json.dumps({"type": "chunk", "content": text})


def _message(text=None, message_id="wamid.1", **extra):
    message = {"from": PHONE, "id": message_id, "type": "text"}
    if text is not None:
        message["text"] = {"body": text}
    message.update(extra)
    return message


def _bot():
    return SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        created_by=uuid.uuid4(),
        is_active=True,
        deleted_at=None,
        access_token="enc-token",
        phone_number_id="123",
        verify_token="verify-me",
        last_message_at=None,
    )


@pytest.fixture
def world():
    bot = _bot()
    conversation = SimpleNamespace(id=uuid.uuid4(), handoff_status=None, external_user_id=None, external_org_id=None)
    db = AsyncMock()
    db.add = MagicMock()
    db.get = AsyncMock(return_value=SimpleNamespace(slug="", agent_name="Support"))
    sent = []

    async def post(_bot, payload, timeout=30.0):
        sent.append(payload)
        return MagicMock()

    service = svc.WhatsAppWebhookService(db)
    service.signature_verified = True
    service._get_or_create_conversation = AsyncMock(return_value=conversation)
    # a chat that was active a minute ago; a new conversation when one is started
    service._last_message_at = AsyncMock(return_value=svc.datetime.now(svc.UTC).replace(tzinfo=None))
    fresh = SimpleNamespace(id=uuid.uuid4(), handoff_status="none", external_user_id=None, external_org_id=None)
    service._start_fresh_conversation = AsyncMock(return_value=fresh)
    service._post = post
    redis = FakeRedis()
    with (
        patch.object(svc, "_redis", return_value=redis),
        patch.object(svc, "resolve_sender", AsyncMock(return_value=NOT_CONFIGURED)),
    ):
        yield SimpleNamespace(bot=bot, service=service, sent=sent, redis=redis, conversation=conversation, db=db)


def _texts(sent):
    return [p["text"]["body"] for p in sent if p.get("type") == "text"]


# --------------------------------------------------------------------------- module helpers


def test_chat_service_singleton_is_built_once(monkeypatch):
    stream_cls = MagicMock()
    monkeypatch.setattr(svc, "_whatsapp_chat_service", None)
    monkeypatch.setattr("src.services.agents.chat_stream_service.ChatStreamService", stream_cls)
    monkeypatch.setattr("src.services.agents.agent_loader_service.AgentLoaderService", MagicMock())
    monkeypatch.setattr("src.services.agents.agent_manager.AgentManager", MagicMock())
    monkeypatch.setattr("src.services.agents.chat_service.ChatService", MagicMock())

    first = svc._get_whatsapp_chat_service()
    second = svc._get_whatsapp_chat_service()

    assert first is second is stream_cls.return_value
    stream_cls.assert_called_once()
    assert set(stream_cls.call_args.kwargs) == {"agent_loader", "chat_service"}


def test_redis_helper_returns_client_or_none(monkeypatch):
    client = object()
    monkeypatch.setattr("src.config.redis.get_redis_async", lambda: client)
    assert svc._redis() is client
    monkeypatch.setattr("src.config.redis.get_redis_async", MagicMock(side_effect=RuntimeError("no redis")))
    assert svc._redis() is None


def _use_settings(monkeypatch, **values):
    # src.config re-exports the settings object under the submodule's name, so reach the module itself.
    monkeypatch.setattr(sys.modules["src.config.settings"], "settings", SimpleNamespace(**values))


def test_platform_app_secret_prefers_whatsapp_then_meta(monkeypatch):
    _use_settings(monkeypatch, whatsapp_app_secret="wa", meta_app_secret="meta")
    assert svc.platform_app_secret() == "wa"
    _use_settings(monkeypatch, whatsapp_app_secret="", meta_app_secret="meta")
    assert svc.platform_app_secret() == "meta"
    _use_settings(monkeypatch, whatsapp_app_secret=None, meta_app_secret="")
    assert svc.platform_app_secret() is None


def test_platform_app_secret_is_none_when_settings_cannot_be_read(monkeypatch):
    _use_settings(monkeypatch)
    assert svc.platform_app_secret() is None


async def test_sender_lock_carries_on_when_acquire_fails():
    lock = MagicMock()
    lock.acquire = AsyncMock(side_effect=ConnectionError("down"))
    lock.release = AsyncMock()
    redis = MagicMock()
    redis.lock.return_value = lock

    async with svc._SenderLock(redis, "whatsapp:lock:x") as held:
        assert held._held is False

    lock.release.assert_not_awaited()
    redis.lock.assert_called_once_with(
        "whatsapp:lock:x", timeout=svc.SENDER_LOCK_SECONDS, blocking_timeout=svc.SENDER_LOCK_WAIT_SECONDS
    )


async def test_sender_lock_swallows_release_failure():
    lock = MagicMock()
    lock.acquire = AsyncMock(return_value=True)
    lock.release = AsyncMock(side_effect=ConnectionError("expired"))
    redis = MagicMock()
    redis.lock.return_value = lock

    async with svc._SenderLock(redis, "whatsapp:lock:x") as held:
        assert held._held is True

    lock.release.assert_awaited_once()


# --------------------------------------------------------------------------- verify / handle webhook


async def test_verify_webhook_returns_challenge_for_matching_token():
    db = AsyncMock()
    db.get.return_value = _bot()
    service = svc.WhatsAppWebhookService(db)
    assert await service.verify_webhook("subscribe", "verify-me", "challenge-1", uuid.uuid4()) == "challenge-1"
    assert await service.verify_webhook("subscribe", "wrong", "challenge-1", uuid.uuid4()) is None
    assert await service.verify_webhook("unsubscribe", "verify-me", "challenge-1", uuid.uuid4()) is None


async def test_verify_webhook_unknown_bot_or_db_error():
    db = AsyncMock()
    db.get.return_value = None
    service = svc.WhatsAppWebhookService(db)
    assert await service.verify_webhook("subscribe", "verify-me", "c", uuid.uuid4()) is None

    db.get.side_effect = RuntimeError("db down")
    assert await service.verify_webhook("subscribe", "verify-me", "c", uuid.uuid4()) is None


async def test_handle_webhook_processes_every_message():
    bot = _bot()
    db = AsyncMock()
    db.get.return_value = bot
    service = svc.WhatsAppWebhookService(db)
    service._process_message = AsyncMock()
    value = {"messages": [{"id": "a"}, {"id": "b"}]}
    payload = {"entry": [{"changes": [{"value": value}, {"value": None}]}, {"changes": None}]}

    await service.handle_webhook(bot.id, payload, signature_verified=True)

    assert service.signature_verified is True
    assert [c.args for c in service._process_message.await_args_list] == [
        (bot, {"id": "a"}, value),
        (bot, {"id": "b"}, value),
    ]
    db.get.assert_awaited_once_with(WhatsAppBot, bot.id)


async def test_handle_webhook_ignores_inactive_bot():
    bot = _bot()
    bot.is_active = False
    db = AsyncMock()
    db.get.return_value = bot
    service = svc.WhatsAppWebhookService(db)
    service._process_message = AsyncMock()

    await service.handle_webhook(bot.id, {"entry": [{"changes": [{"value": {"messages": [{}]}}]}]})

    service._process_message.assert_not_awaited()


async def test_handle_webhook_rolls_back_on_error():
    db = AsyncMock()
    db.get.side_effect = RuntimeError("db down")
    service = svc.WhatsAppWebhookService(db)

    await service.handle_webhook(uuid.uuid4(), {"entry": []})

    db.rollback.assert_awaited_once()


# --------------------------------------------------------------------------- Redis extras degrade gracefully


async def test_first_delivery_when_dedupe_is_unavailable(world):
    assert await world.service._first_delivery(BrokenRedis(), world.bot, "wamid.1") is True
    assert await world.service._first_delivery(None, world.bot, "wamid.1") is True
    world.service.signature_verified = False
    assert await world.service._first_delivery(world.redis, world.bot, None) is False


async def test_offered_options_without_or_with_broken_redis(world):
    assert await world.service._offered_options(None, world.bot, PHONE) == []
    assert await world.service._offered_options(BrokenRedis(), world.bot, PHONE) == []
    world.redis.store[world.service._options_key(world.bot, PHONE)] = json.dumps({"not": "a list"})
    assert await world.service._offered_options(world.redis, world.bot, PHONE) == []


async def test_remember_options_sets_clears_and_tolerates_failure(world):
    key = world.service._options_key(world.bot, PHONE)
    await world.service._remember_options(world.redis, world.bot, PHONE, ["A", "B"])
    assert json.loads(world.redis.store[key]) == ["A", "B"]
    await world.service._remember_options(world.redis, world.bot, PHONE, [])
    assert key not in world.redis.store
    assert await world.service._remember_options(None, world.bot, PHONE, ["A"]) is None
    assert await world.service._remember_options(BrokenRedis(), world.bot, PHONE, ["A"]) is None


# --------------------------------------------------------------------------- _process_message / _answer


async def test_message_without_sender_is_ignored(world):
    await world.service._process_message(world.bot, {"id": "wamid.1", "type": "text", "text": {"body": "hi"}}, {})
    assert world.sent == [] and world.redis.store == {}


async def test_unreadable_message_gets_the_unsupported_notice(world):
    await world.service._process_message(world.bot, _message(type="sticker"), {})
    assert _texts(world.sent) == [fmt.UNSUPPORTED_TEXT]


async def test_send_failure_is_logged_and_rolled_back(world):
    world.service._post = AsyncMock(side_effect=RuntimeError("meta down"))

    await world.service._process_message(world.bot, _message(type="sticker"), {})

    world.service._post.assert_awaited_once()
    world.db.rollback.assert_awaited_once()


@pytest.mark.parametrize(("reaction", "rating"), [("👍", 1), ("+1", 1), ("👎", -1), (":thumbsdown:", -1)])
async def test_thumb_reply_is_recorded_as_feedback_not_sent_to_the_agent(world, reaction, rating):
    last = SimpleNamespace(id=uuid.uuid4())
    result = MagicMock()
    result.scalar_one_or_none.return_value = last
    world.db.execute.return_value = result
    agent = FakeStream(_chunk("should not run"))
    with (
        patch("src.services.eval.feedback_service.record_feedback") as record,
        patch.object(svc, "_get_whatsapp_chat_service", return_value=agent),
    ):
        await world.service._process_message(world.bot, _message(f" {reaction} "), {})

    record.assert_called_once_with(
        message_id=str(last.id),
        agent_id=world.bot.agent_id,
        tenant_id=world.bot.tenant_id,
        channel="whatsapp",
        rating=rating,
    )
    assert agent.calls == [] and world.sent == []


async def test_thumb_reply_with_no_earlier_answer_records_nothing(world):
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    world.db.execute.return_value = result
    with patch("src.services.eval.feedback_service.record_feedback") as record:
        await world.service._process_message(world.bot, _message("👍"), {})
    record.assert_not_called()
    assert world.sent == []


async def test_thumb_reply_survives_a_feedback_lookup_error(world):
    world.db.execute.side_effect = RuntimeError("db down")
    with patch("src.services.eval.feedback_service.record_feedback") as record:
        await world.service._process_message(world.bot, _message("-1"), {})
    record.assert_not_called()
    world.db.rollback.assert_not_awaited()


async def test_unclear_reply_to_a_pending_approval_asks_again(world):
    key = f"hitl:whatsapp:{world.bot.id}:{PHONE}"
    world.redis.store[key] = str(uuid.uuid4())

    await world.service._process_message(world.bot, _message("hmm what is this"), {})

    assert _texts(world.sent) == ["Reply YES to proceed or NO to cancel."]
    assert key in world.redis.store  # still pending


async def test_missing_agent_sends_nothing(world):
    world.db.get = AsyncMock(return_value=None)
    agent = FakeStream(_chunk("hello"))
    with patch.object(svc, "_get_whatsapp_chat_service", return_value=agent):
        await world.service._process_message(world.bot, _message("hi"), {})
    assert agent.calls == []
    assert _texts(world.sent) == []


async def test_reply_ignores_malformed_stream_events_and_skips_read_receipt_without_id(world):
    agent = FakeStream("data: {not json", "event: ping", _chunk("Hello "), _chunk("there"))
    with patch.object(svc, "_get_whatsapp_chat_service", return_value=agent):
        await world.service._process_message(world.bot, _message("hi", message_id=None), {})

    assert world.sent == [{"to": PHONE, "type": "text", "text": {"body": "Hello there"}}]  # no "read" call
    call = agent.calls[0]
    assert call["agent_name"] == "Support"
    assert call["user_id"] == str(world.bot.created_by)
    assert call["shared_state"] is None and call["page_context"] is None
    assert world.bot.last_message_at is not None
    world.db.commit.assert_awaited()


async def test_empty_agent_answer_sends_the_apology(world):
    with patch.object(svc, "_get_whatsapp_chat_service", return_value=FakeStream()):
        await world.service._process_message(world.bot, _message("hi"), {})
    assert _texts(world.sent) == [svc.SORRY_TEXT]


async def test_mark_as_read_failure_does_not_stop_the_reply(world):
    sent = []

    async def post(_bot, payload, timeout=30.0):
        if payload.get("status") == "read":
            raise RuntimeError("read receipts refused")
        sent.append(payload)
        return MagicMock()

    world.service._post = post
    with patch.object(svc, "_get_whatsapp_chat_service", return_value=FakeStream(_chunk("Done"))):
        await world.service._process_message(world.bot, _message("hi"), {})

    assert _texts(sent) == ["Done"]


# --------------------------------------------------------------------------- conversations


async def test_get_or_create_conversation_returns_the_mapped_one():
    bot, existing = _bot(), SimpleNamespace(id=uuid.uuid4())
    db = AsyncMock()
    db.add = MagicMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = SimpleNamespace(conversation_id=existing.id)
    db.execute.return_value = result
    db.get.return_value = existing

    assert await svc.WhatsAppWebhookService(db)._get_or_create_conversation(bot, PHONE) is existing
    db.get.assert_awaited_once_with(Conversation, existing.id)
    db.add.assert_not_called()


@pytest.mark.parametrize(
    ("text", "name"),
    [
        (" " + "y" * 70, "y" * 60),
        (None, f"WhatsApp conversation with {PHONE}"),
        ("  ", f"WhatsApp conversation with {PHONE}"),
    ],
)
async def test_get_or_create_conversation_creates_and_maps_a_new_one(text, name):
    bot = _bot()
    db = AsyncMock()
    db.add = MagicMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    db.execute.return_value = result

    conversation = await svc.WhatsAppWebhookService(db)._get_or_create_conversation(bot, PHONE, message_text=text)

    assert isinstance(conversation, Conversation)
    assert (conversation.name, conversation.source, conversation.agent_id) == (name, "whatsapp", bot.agent_id)
    mapping = db.add.call_args_list[1].args[0]
    assert isinstance(mapping, WhatsAppConversation)
    assert (mapping.whatsapp_bot_id, mapping.whatsapp_user_id) == (bot.id, PHONE)
    assert db.commit.await_count == 2
    db.refresh.assert_awaited_once_with(conversation)


# --------------------------------------------------------------------------- sending


async def test_post_calls_the_graph_api_with_the_decrypted_token(monkeypatch):
    bot = _bot()
    response = MagicMock()
    client = MagicMock()
    client.post = AsyncMock(return_value=response)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(svc, "httpx", SimpleNamespace(AsyncClient=MagicMock(return_value=client)))
    monkeypatch.setattr(svc, "decrypt_value", lambda value: f"plain:{value}")

    result = await svc.WhatsAppWebhookService(AsyncMock())._post(bot, {"to": PHONE, "type": "text"}, timeout=5.0)

    assert result is response
    client.post.assert_awaited_once_with(
        f"{svc.WHATSAPP_API_URL}/123/messages",
        headers={"Authorization": "Bearer plain:enc-token", "Content-Type": "application/json"},
        json={"messaging_product": "whatsapp", "to": PHONE, "type": "text"},
        timeout=5.0,
    )


async def test_send_message_raises_when_meta_refuses(world):
    response = MagicMock()
    response.raise_for_status.side_effect = RuntimeError("HTTP 400")
    world.service._post = AsyncMock(return_value=response)

    with pytest.raises(RuntimeError, match="HTTP 400"):
        await world.service._send_message(world.bot, PHONE, "hello")


async def test_mark_as_read_sends_read_status_with_typing_indicator(world):
    world.service._post = AsyncMock()
    await world.service._mark_as_read(world.bot, "wamid.9")
    world.service._post.assert_awaited_once_with(
        world.bot,
        {"status": "read", "message_id": "wamid.9", "typing_indicator": {"type": "text"}},
        timeout=10.0,
    )
    world.service._post.reset_mock()
    await world.service._mark_as_read(world.bot, None)
    world.service._post.assert_not_awaited()


# --------------------------------------------------------------------------- signatures and approvals


def test_resolve_app_secret_prefers_the_bots_own_secret(monkeypatch):
    monkeypatch.setattr(svc, "decrypt_value", lambda value: f"plain:{value}")
    monkeypatch.setattr(svc, "platform_app_secret", lambda: "platform")
    assert svc.resolve_app_secret(SimpleNamespace(app_secret="enc")) == "plain:enc"
    assert svc.resolve_app_secret(SimpleNamespace(app_secret=None)) == "platform"


async def test_unsigned_webhook_rate_limit(monkeypatch):
    redis = AsyncMock()
    redis.incr.return_value = 1
    monkeypatch.setattr(svc, "_redis", lambda: redis)

    assert await svc.unsigned_webhook_allowed("bot-1") is True
    redis.expire.assert_awaited_once_with("whatsapp:unsigned_rate:bot-1", 60)

    redis.incr.return_value = svc.UNSIGNED_WEBHOOKS_PER_MINUTE + 1
    assert await svc.unsigned_webhook_allowed("bot-1") is False
    redis.expire.assert_awaited_once()  # only the first call of a minute starts the window


async def test_unsigned_webhook_is_allowed_when_redis_is_missing_or_failing(monkeypatch):
    monkeypatch.setattr(svc, "_redis", lambda: None)
    assert await svc.unsigned_webhook_allowed("bot-1") is True
    redis = AsyncMock()
    redis.incr.side_effect = ConnectionError("down")
    monkeypatch.setattr(svc, "_redis", lambda: redis)
    assert await svc.unsigned_webhook_allowed("bot-1") is True


def test_warn_unsigned_once_logs_a_bot_only_once(monkeypatch):
    monkeypatch.setattr(svc, "_unsigned_warned", set())
    warning = MagicMock()
    monkeypatch.setattr(svc.logger, "warning", warning)
    svc.warn_unsigned_once("bot-1")
    svc.warn_unsigned_once("bot-1")
    svc.warn_unsigned_once("bot-2")
    assert [c.args[1] for c in warning.call_args_list] == ["bot-1", "bot-2"]


async def test_unsigned_webhook_can_never_answer_an_approval(world):
    key = f"hitl:whatsapp:{world.bot.id}:{PHONE}"
    world.redis.store[key] = str(uuid.uuid4())
    world.service.signature_verified = False

    await world.service._process_message(world.bot, _message("yes"), {})

    assert _texts(world.sent) == [svc.UNVERIFIED_APPROVAL_TEXT]
    assert key in world.redis.store


@pytest.mark.parametrize(("text", "reply"), [("yes", "Got it! Proceeding."), ("no", "Got it! Action cancelled.")])
async def test_signed_reply_to_a_pending_approval_is_handled(world, text, reply):
    approval_id = uuid.uuid4()
    key = f"hitl:whatsapp:{world.bot.id}:{PHONE}"
    world.redis.store[key] = str(approval_id)
    handle = AsyncMock()

    with patch("src.services.human_approval_service.HumanApprovalService.handle_reply", handle):
        await world.service._process_message(world.bot, _message(text), {})

    handle.assert_awaited_once_with(
        approval_id, text, world.db, tenant_id=world.bot.tenant_id, agent_id=world.bot.agent_id
    )
    assert _texts(world.sent) == [reply]
    assert key not in world.redis.store


# --------------------------------------------------------------------------- starting over


async def test_start_fresh_conversation_points_the_number_at_a_new_one():
    bot = _bot()
    mapping = SimpleNamespace(conversation_id=uuid.uuid4())
    db = AsyncMock()
    db.add = MagicMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = mapping
    db.execute.return_value = result

    conversation = await svc.WhatsAppWebhookService(db)._start_fresh_conversation(bot, PHONE, " menu ")

    assert isinstance(conversation, Conversation)
    assert conversation.name == "menu"
    assert conversation.source == "whatsapp"
    assert mapping.conversation_id == conversation.id
    db.add.assert_called_once_with(conversation)  # the mapping is reused, not duplicated
    db.commit.assert_awaited()


async def test_start_fresh_conversation_maps_a_number_without_one():
    db = AsyncMock()
    db.add = MagicMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    db.execute.return_value = result

    conversation = await svc.WhatsAppWebhookService(db)._start_fresh_conversation(_bot(), PHONE, "  ")

    assert conversation.name == f"WhatsApp conversation with {PHONE}"
    mapping = db.add.call_args_list[1].args[0]
    assert (mapping.conversation_id, mapping.whatsapp_user_id) == (conversation.id, PHONE)


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        (None, None),
        (svc.datetime(2026, 12, 13, 10, 0), svc.datetime(2026, 12, 13, 10, 0)),
        (svc.datetime(2026, 12, 13, 18, 0, tzinfo=timezone(timedelta(hours=8))), svc.datetime(2026, 12, 13, 10, 0)),
    ],
)
async def test_last_message_at_is_naive_utc(stored, expected):
    db = AsyncMock()
    result = MagicMock()
    result.scalar.return_value = stored
    db.execute.return_value = result
    assert await svc.WhatsAppWebhookService(db)._last_message_at(SimpleNamespace(id=uuid.uuid4())) == expected
