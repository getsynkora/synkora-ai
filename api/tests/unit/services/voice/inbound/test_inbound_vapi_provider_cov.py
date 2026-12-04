"""Unit tests for src/services/voice/inbound/vapi_provider.py."""

import json
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.conversation import Conversation, ConversationStatus
from src.models.message import Message, MessageRole
from src.models.phone_call import PhoneCall, PhoneCallStatus
from src.services.voice.inbound import vapi_provider as vp
from src.services.voice.inbound.vapi_provider import VapiProvider

MODULE = "src.services.voice.inbound.vapi_provider"


@pytest.fixture
def provider():
    return VapiProvider()


@pytest.fixture
def db():
    """Async session mock whose add() assigns primary keys like a flush would."""
    session = MagicMock()
    session.added = []

    def _add(obj):
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        session.added.append(obj)

    session.add = MagicMock(side_effect=_add)
    session.flush = AsyncMock()
    session.commit = AsyncMock()
    session.get = AsyncMock()
    session.execute = AsyncMock()
    return session


@pytest.fixture
def redis():
    client = MagicMock()
    client.setex = AsyncMock()
    client.get = AsyncMock(return_value=None)
    client.delete = AsyncMock()
    with patch(f"{MODULE}.get_redis_async", return_value=client):
        yield client


def _agent(**overrides):
    agent = MagicMock()
    agent.id = uuid.uuid4()
    agent.tenant_id = uuid.uuid4()
    agent.is_active = True
    agent.phone_config = {}
    agent.agent_name = "Support"
    agent.slug = "support"
    for key, value in overrides.items():
        setattr(agent, key, value)
    return agent


def _phone_record(agent):
    record = MagicMock()
    record.id = uuid.uuid4()
    record.agent_id = agent.id
    record.tenant_id = uuid.uuid4()
    return record


def _started_payload(call_id="call-1", caller="+15550001", number="+15559999", assistant_id=""):
    return {
        "message": {
            "type": "call-started",
            "call": {
                "id": call_id,
                "customer": {"number": caller},
                "phoneNumber": {"number": number},
                "assistantId": assistant_id,
            },
        }
    }


class TestBasics:
    def test_get_webhook_url(self, provider):
        assert (
            provider.get_webhook_url("https://api.example.com") == "https://api.example.com/api/v1/phone/webhook/vapi"
        )

    def test_verify_signature_matches(self, provider):
        assert provider.verify_signature(b"{}", {"x-vapi-secret": "s3cret"}, "s3cret") is True

    def test_verify_signature_mismatch(self, provider):
        assert provider.verify_signature(b"{}", {"x-vapi-secret": "wrong"}, "s3cret") is False

    def test_verify_signature_missing_header_or_secret(self, provider):
        assert provider.verify_signature(b"{}", {}, "s3cret") is False
        assert provider.verify_signature(b"{}", {"x-vapi-secret": "s3cret"}, "") is False


class TestHandleWebhookDispatch:
    @pytest.mark.parametrize(
        ("event", "handler"),
        [
            ("call-started", "_handle_call_started"),
            ("conversation-update", "_handle_conversation_update"),
            ("end-of-call-report", "_handle_end_of_call_report"),
        ],
    )
    async def test_routes_message_type(self, provider, db, event, handler):
        payload = {"message": {"type": event}}
        with patch.object(provider, handler, AsyncMock(return_value={"handled": event})) as mocked:
            result = await provider.handle_webhook(payload, {}, db)

        assert result == {"handled": event}
        mocked.assert_awaited_once_with(payload, db)

    async def test_falls_back_to_top_level_type(self, provider, db):
        payload = {"type": "call-started"}
        with patch.object(provider, "_handle_call_started", AsyncMock(return_value={"ok": 1})) as mocked:
            assert await provider.handle_webhook(payload, {}, db) == {"ok": 1}
        mocked.assert_awaited_once_with(payload, db)

    async def test_unknown_event_returns_empty(self, provider, db):
        assert await provider.handle_webhook({"message": {"type": "speech-update"}}, {}, db) == {}
        assert await provider.handle_webhook({}, {}, db) == {}


class TestCallStarted:
    async def test_phone_call_creates_records_and_session(self, provider, db, redis):
        agent = _agent(phone_config={"greeting": "Welcome!", "max_duration_seconds": 120})
        record = _phone_record(agent)
        db.get.return_value = agent

        with patch.object(provider, "_find_phone_number", AsyncMock(return_value=record)) as find:
            result = await provider._handle_call_started(_started_payload(assistant_id="asst-1"), db)

        assert result == {"assistant": {"firstMessage": "Welcome!"}}
        find.assert_awaited_once_with("+15559999", db, "asst-1")
        db.get.assert_awaited_once()
        assert db.get.await_args.args[1] == record.agent_id

        conversation, phone_call = db.added
        assert isinstance(conversation, Conversation)
        assert conversation.agent_id == agent.id
        assert conversation.name == "Call from +15550001"
        assert conversation.status == ConversationStatus.ACTIVE
        assert isinstance(phone_call, PhoneCall)
        assert phone_call.tenant_id == record.tenant_id
        assert phone_call.agent_id == agent.id
        assert phone_call.phone_number_id == record.id
        assert phone_call.conversation_id == conversation.id
        assert phone_call.provider == "vapi"
        assert phone_call.provider_call_id == "call-1"
        assert phone_call.caller_number == "+15550001"
        assert phone_call.status == PhoneCallStatus.ACTIVE
        assert phone_call.started_at is not None
        db.flush.assert_awaited_once()
        db.commit.assert_awaited_once()

        key, ttl, raw = redis.setex.await_args.args
        assert key == "phone:call:call-1"
        assert ttl == 120
        assert json.loads(raw) == {
            "conversation_id": str(conversation.id),
            "agent_id": str(agent.id),
            "tenant_id": str(record.tenant_id),
            "phone_number_id": str(record.id),
            "phone_call_id": str(phone_call.id),
        }

    async def test_web_call_resolves_agent_by_assistant_id(self, provider, db, redis):
        agent = _agent()
        payload = {"type": "call-started", "callId": "web-9", "call": {"assistantId": "asst-7"}}

        with (
            patch.object(provider, "_find_phone_number", AsyncMock(return_value=None)),
            patch.object(provider, "_find_agent_by_assistant_id", AsyncMock(return_value=agent)) as find_agent,
        ):
            result = await provider._handle_call_started(payload, db)

        assert result == {"assistant": {"firstMessage": "Hi, how can I help you today?"}}
        find_agent.assert_awaited_once_with("asst-7", db)
        db.get.assert_not_awaited()

        conversation, phone_call = db.added
        assert conversation.name == "Web call"
        assert phone_call.tenant_id == agent.tenant_id
        assert phone_call.phone_number_id is None
        assert phone_call.caller_number is None
        assert phone_call.provider_call_id == "web-9"

        key, ttl, raw = redis.setex.await_args.args
        assert key == "phone:call:web-9"
        assert ttl == vp._DEFAULT_MAX_DURATION
        session = json.loads(raw)
        assert session["tenant_id"] == str(agent.tenant_id)
        assert session["phone_number_id"] == ""

    async def test_no_phone_and_no_assistant_returns_empty(self, provider, db, redis):
        with patch.object(provider, "_find_phone_number", AsyncMock(return_value=None)):
            result = await provider._handle_call_started(_started_payload(), db)

        assert result == {}
        db.add.assert_not_called()
        redis.setex.assert_not_awaited()

    async def test_unknown_assistant_returns_empty(self, provider, db, redis):
        with (
            patch.object(provider, "_find_phone_number", AsyncMock(return_value=None)),
            patch.object(provider, "_find_agent_by_assistant_id", AsyncMock(return_value=None)),
        ):
            result = await provider._handle_call_started(_started_payload(assistant_id="ghost"), db)

        assert result == {}
        db.add.assert_not_called()

    async def test_inactive_agent_returns_empty(self, provider, db, redis):
        agent = _agent(is_active=False)
        db.get.return_value = agent

        with patch.object(provider, "_find_phone_number", AsyncMock(return_value=_phone_record(agent))):
            result = await provider._handle_call_started(_started_payload(), db)

        assert result == {}
        db.add.assert_not_called()
        db.commit.assert_not_awaited()
        redis.setex.assert_not_awaited()


class _FakeChatStream:
    """Stand-in for ChatStreamService capturing the call and replaying SSE events."""

    events: list[str] = []
    last_kwargs: dict = {}
    init_kwargs: dict = {}

    def __init__(self, **kwargs):
        type(self).init_kwargs = kwargs

    async def stream_agent_response(self, **kwargs):
        type(self).last_kwargs = kwargs
        for event in type(self).events:
            yield event


class TestConversationUpdate:
    @pytest.fixture
    def session_ids(self, redis):
        ids = {
            "conversation_id": str(uuid.uuid4()),
            "agent_id": str(uuid.uuid4()),
            "tenant_id": str(uuid.uuid4()),
            "phone_number_id": "",
            "phone_call_id": str(uuid.uuid4()),
        }
        redis.get.return_value = json.dumps(ids)
        return ids

    @staticmethod
    def _payload(transcript):
        return {"message": {"type": "conversation-update", "call": {"id": "call-1"}, "transcript": transcript}}

    async def test_no_session_returns_empty(self, provider, db, redis):
        result = await provider._handle_conversation_update(self._payload([]), db)

        assert result == {}
        redis.get.assert_awaited_once_with("phone:call:call-1")
        db.get.assert_not_awaited()

    async def test_no_user_text_returns_empty(self, provider, db, session_ids):
        transcript = [{"role": "assistant", "transcript": "hello"}, {"role": "user", "transcript": "   "}]

        assert await provider._handle_conversation_update(self._payload(transcript), db) == {}
        db.get.assert_not_awaited()

    async def test_agent_not_found_returns_empty(self, provider, db, session_ids):
        db.get.return_value = None

        result = await provider._handle_conversation_update(self._payload([{"role": "user", "transcript": "hi"}]), db)

        assert result == {}
        assert db.get.await_args.args[1] == uuid.UUID(session_ids["agent_id"])

    async def test_runs_agent_and_joins_chunks(self, provider, db, session_ids):
        agent = _agent(slug="support-bot")
        db.get.return_value = agent
        history = [{"role": "user", "content": "earlier"}]
        _FakeChatStream.events = [
            'data: {"type": "start"}',
            'data: {"type": "chunk", "content": "Hello"}',
            "data: not-json",
            ": keepalive",
            'data: {"type": "chunk", "content": " there"}',
            'data: {"type": "chunk"}',
        ]
        transcript = [
            {"role": "user", "transcript": "old question"},
            {"role": "assistant", "transcript": "old answer"},
            {"role": "user", "transcript": "  what are your hours?  "},
            {"role": "assistant", "transcript": "..."},
        ]

        with (
            patch(
                "src.services.conversation_service.ConversationService.get_conversation_history_cached",
                AsyncMock(return_value=history),
            ) as get_history,
            patch("src.services.agents.agent_manager.AgentManager", MagicMock(return_value="manager")),
            patch(
                "src.services.agents.agent_loader_service.AgentLoaderService", MagicMock(return_value="loader")
            ) as ldr,
            patch("src.services.agents.chat_service.ChatService", MagicMock(return_value="chat")),
            patch("src.services.agents.chat_stream_service.ChatStreamService", _FakeChatStream),
        ):
            result = await provider._handle_conversation_update(self._payload(transcript), db)

        assert result == {"messageResponse": {"role": "assistant", "content": "Hello there"}}
        conversation_id = uuid.UUID(session_ids["conversation_id"])
        get_history.assert_awaited_once_with(db=db, conversation_id=conversation_id, limit=30)
        ldr.assert_called_once_with("manager")
        assert _FakeChatStream.init_kwargs == {"agent_loader": "loader", "chat_service": "chat"}
        assert _FakeChatStream.last_kwargs == {
            "agent_name": "support-bot",
            "message": "what are your hours?",
            "conversation_history": history,
            "conversation_id": str(conversation_id),
            "attachments": None,
            "llm_config_id": None,
            "db": db,
            "user_id": None,
            "tenant_id": uuid.UUID(session_ids["tenant_id"]),
            "trigger_source": "phone",
            "trigger_detail": "call-1",
        }


class TestEndOfCallReport:
    @staticmethod
    def _db_with_call(db, phone_call):
        result = MagicMock()
        result.scalar_one_or_none.return_value = phone_call
        db.execute.return_value = result

    async def test_unknown_call_returns_empty(self, provider, db, redis):
        self._db_with_call(db, None)

        result = await provider._handle_end_of_call_report({"message": {"call": {"id": "nope"}}}, db)

        assert result == {}
        db.commit.assert_not_awaited()
        redis.delete.assert_not_awaited()

    async def test_updates_call_and_saves_transcript(self, provider, db, redis):
        phone_call = MagicMock()
        phone_call.conversation_id = uuid.uuid4()
        self._db_with_call(db, phone_call)
        payload = {
            "message": {
                "type": "end-of-call-report",
                "call": {"id": "call-1"},
                "endedReason": "customer-ended-call",
                "durationSeconds": 42.7,
                "recordingUrl": "https://rec/1.mp3",
                "cost": "0.125",
                "artifact": {
                    "transcript": [
                        {"role": "user", "transcript": "hello"},
                        {"role": "assistant", "content": "hi there"},
                        {"role": "system", "transcript": "ignored role"},
                        {"role": "user", "transcript": ""},
                    ]
                },
            }
        }

        result = await provider._handle_end_of_call_report(payload, db)

        assert result == {}
        assert phone_call.status == PhoneCallStatus.COMPLETED
        assert phone_call.ended_at is not None
        assert phone_call.duration_seconds == 42
        assert phone_call.recording_url == "https://rec/1.mp3"
        assert phone_call.cost_cents == 12
        assert phone_call.call_metadata == {"ended_reason": "customer-ended-call"}

        assert len(db.added) == 2
        assert all(isinstance(m, Message) for m in db.added)
        user_msg, assistant_msg = db.added
        assert (user_msg.role, user_msg.content) == (MessageRole.USER, "hello")
        assert (assistant_msg.role, assistant_msg.content) == (MessageRole.ASSISTANT, "hi there")
        assert user_msg.conversation_id == phone_call.conversation_id
        assert user_msg.message_metadata == {"source": "phone_transcript", "vapi_call_id": "call-1"}
        db.commit.assert_awaited_once()
        redis.delete.assert_awaited_once_with("phone:call:call-1")

    async def test_fallback_fields_and_string_transcript(self, provider, db, redis):
        phone_call = MagicMock()
        phone_call.conversation_id = uuid.uuid4()
        phone_call.duration_seconds = "unset"
        phone_call.recording_url = "unset"
        phone_call.cost_cents = "unset"
        self._db_with_call(db, phone_call)
        payload = {
            "type": "end-of-call-report",
            "callId": "call-2",
            "call": {"duration": 9, "recordingUrl": "https://rec/2.mp3"},
            "artifact": {"transcript": "User: hi\nAI: hello"},
        }

        assert await provider._handle_end_of_call_report(payload, db) == {}

        assert phone_call.duration_seconds == 9
        assert phone_call.recording_url == "https://rec/2.mp3"
        assert phone_call.cost_cents == "unset"
        assert phone_call.call_metadata == {"ended_reason": ""}
        # A plain-text transcript cannot be split into turns, so no messages are stored
        assert db.added == []
        redis.delete.assert_awaited_once_with("phone:call:call-2")

    async def test_no_conversation_skips_messages(self, provider, db, redis):
        phone_call = MagicMock()
        phone_call.conversation_id = None
        phone_call.duration_seconds = "unset"
        phone_call.recording_url = "unset"
        self._db_with_call(db, phone_call)
        payload = {"message": {"call": {"id": "c3"}, "transcript": [{"role": "user", "transcript": "hi"}]}}

        assert await provider._handle_end_of_call_report(payload, db) == {}

        assert db.added == []
        assert phone_call.duration_seconds == "unset"
        assert phone_call.recording_url == "unset"
        db.commit.assert_awaited_once()


class TestHelpers:
    async def test_find_phone_number_delegates(self, provider, db):
        record = object()
        with patch(
            f"{MODULE}.PhoneConfigService.find_active_phone_number", AsyncMock(return_value=record)
        ) as find_active:
            assert await provider._find_phone_number("+1555", db, "asst") is record
            assert await provider._find_phone_number("+1555", db, "") is record

        assert find_active.await_args_list[0].args == ("+1555", db, "asst")
        assert find_active.await_args_list[1].args == ("+1555", db, None)

    async def test_find_agent_by_assistant_id_empty(self, provider, db):
        assert await provider._find_agent_by_assistant_id("", db) is None
        db.execute.assert_not_awaited()
