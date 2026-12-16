"""Unit tests for the Microsoft Teams Bot Framework webhook service."""

from __future__ import annotations

import json
import time
from contextlib import ExitStack, contextmanager
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import jwt
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.conversation import Conversation, ConversationStatus
from src.models.message import MessageRole
from src.models.teams_bot import TeamsBot, TeamsConversation
from src.services.teams import teams_webhook_service as mod
from src.services.teams.teams_webhook_service import (
    TeamsAuthError,
    TeamsWebhookService,
    is_allowed_service_url,
    verify_bot_framework_token,
)

SERVICE_URL = "https://smba.trafficmanager.net/amer/"


def _teams_bot(**overrides):
    bot = MagicMock()
    bot.id = uuid4()
    bot.agent_id = uuid4()
    bot.tenant_id = uuid4()
    bot.bot_id = "28:bot-id"
    bot.app_id = "app-123"
    bot.app_password = "enc-password"
    bot.is_active = True
    bot.deleted_at = None
    bot.welcome_message = None
    bot.last_message_at = None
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


def _conversation(handoff_status=None):
    conversation = MagicMock()
    conversation.id = uuid4()
    conversation.handoff_status = handoff_status
    return conversation


def _activity(text="hello agent", **overrides):
    activity = {
        "type": "message",
        "text": text,
        "from": {"id": "user-1", "name": "Test User"},
        "conversation": {"id": "conv-1"},
        "serviceUrl": SERVICE_URL,
        "id": "act-1",
    }
    activity.update(overrides)
    return activity


def _scalar_result(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


def _sse(payload) -> str:
    return "data: " + json.dumps(payload)


def _http_client(response=None, post_error=None):
    """Build a mock httpx.AsyncClient class whose instances work as async context managers."""
    client = MagicMock()
    client.get = AsyncMock(return_value=response)
    client.post = AsyncMock(return_value=response, side_effect=post_error)
    client_cls = MagicMock()
    client_cls.return_value.__aenter__ = AsyncMock(return_value=client)
    client_cls.return_value.__aexit__ = AsyncMock(return_value=False)
    # Replies, typing and the token request go out on one shared client, used without a context manager
    client_cls.return_value.post = client.post
    client_cls.return_value.get = client.get
    return client_cls, client


@pytest.fixture(autouse=True)
def _no_cached_bot_tokens():
    mod._bot_tokens.clear()
    yield
    mod._bot_tokens.clear()


@contextmanager
def _chat_stack(events, action="run"):
    async def _stream(**_kwargs):
        for event in events:
            yield event

    stream = MagicMock(side_effect=_stream)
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
                AsyncMock(return_value=MagicMock(action=action, reason="r", actionable=0.9)),
            )
        )
        stack.enter_context(
            patch(
                "src.services.teams.teams_webhook_service._get_teams_chat_service",
                return_value=MagicMock(stream_agent_response=stream),
            )
        )
        stack.enter_context(
            patch(
                "src.services.conversation_service.ConversationService.get_conversation_history_cached",
                AsyncMock(return_value=[{"role": "user", "content": "old"}]),
            )
        )
        yield stream


@pytest.fixture
def db():
    session = AsyncMock(spec=AsyncSession)
    session.add = MagicMock()
    return session


@pytest.fixture
def service(db):
    return TeamsWebhookService(db)


class TestIsAllowedServiceUrl:
    @pytest.mark.parametrize(
        "url",
        [
            "https://smba.trafficmanager.net/amer/",
            "https://SMBA.trafficmanager.net./emea",
            "https://europe.api.botframework.com",
            "https://botframework.com/x",
            "https://api.teams.microsoft.com",
        ],
    )
    def test_allows_bot_framework_hosts(self, url):
        assert is_allowed_service_url(url) is True

    @pytest.mark.parametrize(
        "url",
        [
            None,
            "",
            12345,
            "http://smba.trafficmanager.net/amer/",
            "https://evil.trafficmanager.net/",
            "https://smba.trafficmanager.net.evil.com/",
            "https://evilbotframework.com/",
            "https://user:pw@smba.trafficmanager.net/",
            "https://user@smba.trafficmanager.net/",
            "https:///no-host",
            "https://[not-an-ip/",
        ],
    )
    def test_rejects_everything_else(self, url):
        assert is_allowed_service_url(url) is False


class TestGetJwksClient:
    @pytest.fixture(autouse=True)
    def _reset_cache(self, monkeypatch):
        monkeypatch.setattr(mod, "_jwks_client", None)
        monkeypatch.setattr(mod, "_jwks_client_loaded_at", 0.0)

    def _openid_response(self, jwks_uri):
        response = MagicMock()
        response.json.return_value = {"jwks_uri": jwks_uri}
        return response

    async def test_fetches_openid_config_once_and_caches_client(self):
        response = self._openid_response("https://login.botframework.com/v1/.well-known/keys")
        client_cls, client = _http_client(response)
        with patch.object(mod.httpx, "AsyncClient", client_cls), patch.object(mod, "PyJWKClient") as jwk_cls:
            first = await mod._get_jwks_client()
            second = await mod._get_jwks_client()

        assert first is second is jwk_cls.return_value
        client.get.assert_awaited_once_with(mod.BOT_FRAMEWORK_OPENID_CONFIG_URL, timeout=10.0)
        response.raise_for_status.assert_called_once()
        jwk_cls.assert_called_once_with(
            "https://login.botframework.com/v1/.well-known/keys",
            cache_keys=True,
            lifespan=mod._OPENID_CONFIG_TTL_SECONDS,
            cooldown_duration=mod._JWKS_REFETCH_MIN_INTERVAL_SECONDS,
        )

    async def test_refetches_after_ttl_expires(self, monkeypatch):
        stale = MagicMock(name="stale-client")
        monkeypatch.setattr(mod, "_jwks_client", stale)
        monkeypatch.setattr(mod, "_jwks_client_loaded_at", time.monotonic() - mod._OPENID_CONFIG_TTL_SECONDS - 60)
        client_cls, client = _http_client(self._openid_response("https://login.botframework.com/keys"))
        with patch.object(mod.httpx, "AsyncClient", client_cls), patch.object(mod, "PyJWKClient") as jwk_cls:
            refreshed = await mod._get_jwks_client()

        assert refreshed is jwk_cls.return_value
        assert refreshed is not stale
        client.get.assert_awaited_once()

    async def test_fresh_cached_client_is_reused_without_network(self, monkeypatch):
        cached = MagicMock(name="cached-client")
        monkeypatch.setattr(mod, "_jwks_client", cached)
        monkeypatch.setattr(mod, "_jwks_client_loaded_at", time.monotonic())
        client_cls, client = _http_client(MagicMock())
        with patch.object(mod.httpx, "AsyncClient", client_cls):
            assert await mod._get_jwks_client() is cached
        client.get.assert_not_awaited()

    @pytest.mark.parametrize(
        "jwks_uri",
        [None, "http://login.botframework.com/keys", "https://attacker.example.com/keys", "https:///keys"],
    )
    async def test_rejects_unexpected_jwks_uri(self, jwks_uri):
        client_cls, _ = _http_client(self._openid_response(jwks_uri))
        with (
            patch.object(mod.httpx, "AsyncClient", client_cls),
            patch.object(mod, "PyJWKClient") as jwk_cls,
            pytest.raises(TeamsAuthError, match="Unexpected Bot Framework jwks_uri"),
        ):
            await mod._get_jwks_client()
        jwk_cls.assert_not_called()
        assert mod._jwks_client is None


class TestVerifyBotFrameworkToken:
    @pytest.fixture
    def jwks(self):
        client = MagicMock()
        client.get_signing_key_from_jwt.return_value = MagicMock(key="public-key")
        with patch.object(mod, "_get_jwks_client", AsyncMock(return_value=client)):
            yield client

    @pytest.mark.parametrize("header", [None, "", "Basic abc", "token-without-scheme"])
    async def test_missing_bearer_token(self, header):
        with pytest.raises(TeamsAuthError, match="Missing bearer token"):
            await verify_bot_framework_token(header, "app-123", SERVICE_URL)

    async def test_blank_token_or_app_id(self):
        with pytest.raises(TeamsAuthError, match="Missing token or app id"):
            await verify_bot_framework_token("Bearer    ", "app-123", SERVICE_URL)
        with pytest.raises(TeamsAuthError, match="Missing token or app id"):
            await verify_bot_framework_token("Bearer abc", "", SERVICE_URL)

    async def test_valid_token_with_matching_service_url(self, jwks):
        claims = {"aud": "app-123", "serviceurl": "https://smba.trafficmanager.net/amer"}
        with patch.object(mod.jwt, "decode", return_value=claims) as decode:
            assert await verify_bot_framework_token("bearer  tok.en ", "app-123", SERVICE_URL) == claims

        jwks.get_signing_key_from_jwt.assert_called_once_with("tok.en")
        decode.assert_called_once_with(
            "tok.en",
            "public-key",
            algorithms=["RS256"],
            audience="app-123",
            issuer="https://api.botframework.com",
            leeway=300,
            options={"require": ["exp", "iss", "aud"]},
        )

    async def test_token_without_service_url_claim_is_accepted(self, jwks):
        claims = {"aud": "app-123"}
        with patch.object(mod.jwt, "decode", return_value=claims):
            assert await verify_bot_framework_token("Bearer tok", "app-123", SERVICE_URL) == claims

    async def test_camel_case_service_url_claim_must_match(self, jwks):
        with (
            patch.object(mod.jwt, "decode", return_value={"serviceUrl": "https://other.botframework.com"}),
            pytest.raises(TeamsAuthError, match="serviceUrl does not match token"),
        ):
            await verify_bot_framework_token("Bearer tok", "app-123", SERVICE_URL)

    async def test_claim_present_but_activity_has_no_service_url(self, jwks):
        with (
            patch.object(mod.jwt, "decode", return_value={"serviceurl": SERVICE_URL}),
            pytest.raises(TeamsAuthError, match="serviceUrl does not match token"),
        ):
            await verify_bot_framework_token("Bearer tok", "app-123", None)

    async def test_decode_failure_is_wrapped(self, jwks):
        with (
            patch.object(mod.jwt, "decode", side_effect=jwt.ExpiredSignatureError("expired")),
            pytest.raises(TeamsAuthError, match="Invalid Bot Framework token: ExpiredSignatureError"),
        ):
            await verify_bot_framework_token("Bearer tok", "app-123", SERVICE_URL)

    async def test_auth_error_from_key_lookup_is_propagated_unchanged(self):
        with (
            patch.object(mod, "_get_jwks_client", AsyncMock(side_effect=TeamsAuthError("Unexpected jwks"))),
            pytest.raises(TeamsAuthError, match="^Unexpected jwks$"),
        ):
            await verify_bot_framework_token("Bearer tok", "app-123", SERVICE_URL)


class TestAuthenticateActivity:
    @pytest.mark.parametrize(
        "bot",
        [None, _teams_bot(is_active=False), _teams_bot(deleted_at="2026-01-01")],
        ids=["missing", "inactive", "deleted"],
    )
    async def test_unprocessable_bot_skips_verification(self, service, db, bot):
        db.get.return_value = bot
        with patch.object(mod, "verify_bot_framework_token", AsyncMock()) as verify:
            assert await service.authenticate_activity(uuid4(), None, {}) is True
        verify.assert_not_awaited()

    async def test_valid_token_is_accepted(self, service, db):
        bot = _teams_bot()
        db.get.return_value = bot
        bot_id = uuid4()
        with patch.object(mod, "verify_bot_framework_token", AsyncMock(return_value={})) as verify:
            assert await service.authenticate_activity(bot_id, "Bearer tok", {"serviceUrl": SERVICE_URL}) is True
        db.get.assert_awaited_once_with(TeamsBot, bot_id)
        verify.assert_awaited_once_with("Bearer tok", "app-123", SERVICE_URL)

    async def test_invalid_token_is_rejected(self, service, db):
        db.get.return_value = _teams_bot()
        with patch.object(mod, "verify_bot_framework_token", AsyncMock(side_effect=TeamsAuthError("bad"))):
            assert await service.authenticate_activity(uuid4(), "Bearer tok", {}) is False


class TestHandleActivity:
    @pytest.fixture(autouse=True)
    def _handlers(self, service):
        service._handle_message = AsyncMock()
        service._handle_conversation_update = AsyncMock()

    @pytest.mark.parametrize(
        "bot",
        [None, _teams_bot(is_active=False), _teams_bot(deleted_at="2026-01-01")],
        ids=["missing", "inactive", "deleted"],
    )
    async def test_ignores_unprocessable_bot(self, service, db, bot):
        db.get.return_value = bot
        await service.handle_activity(uuid4(), _activity())
        service._handle_message.assert_not_awaited()
        service._handle_conversation_update.assert_not_awaited()

    async def test_routes_message_activity(self, service, db):
        bot = _teams_bot()
        db.get.return_value = bot
        activity = _activity()
        await service.handle_activity(uuid4(), activity)
        service._handle_message.assert_awaited_once_with(bot, activity)
        service._handle_conversation_update.assert_not_awaited()

    async def test_routes_conversation_update(self, service, db):
        bot = _teams_bot()
        db.get.return_value = bot
        activity = {"type": "conversationUpdate", "membersAdded": []}
        await service.handle_activity(uuid4(), activity)
        service._handle_conversation_update.assert_awaited_once_with(bot, activity)
        service._handle_message.assert_not_awaited()

    async def test_ignores_other_activity_types(self, service, db):
        db.get.return_value = _teams_bot()
        await service.handle_activity(uuid4(), {"type": "typing"})
        service._handle_message.assert_not_awaited()
        service._handle_conversation_update.assert_not_awaited()
        db.rollback.assert_not_awaited()

    async def test_handler_error_rolls_back(self, service, db):
        db.get.return_value = _teams_bot()
        service._handle_message.side_effect = RuntimeError("boom")
        await service.handle_activity(uuid4(), _activity())
        db.rollback.assert_awaited_once()


class TestHandleMessageFeedback:
    async def test_blank_text_is_ignored(self, service, db):
        service._get_or_create_conversation = AsyncMock()
        await service._handle_message(_teams_bot(), _activity(text="   "))
        service._get_or_create_conversation.assert_not_awaited()
        db.execute.assert_not_awaited()

    @pytest.mark.parametrize(
        ("text", "rating"),
        [("👍", 1), (":thumbsup:", 1), ("+1", 1), ("👎", -1), (":thumbsdown:", -1), (" -1 ", -1)],
    )
    async def test_reaction_records_feedback_for_last_assistant_message(self, service, db, text, rating):
        bot = _teams_bot()
        last_message = MagicMock()
        last_message.id = uuid4()
        db.execute.return_value = _scalar_result(last_message)
        service._get_or_create_conversation = AsyncMock()

        with patch("src.services.eval.feedback_service.record_feedback") as record:
            await service._handle_message(bot, _activity(text=text))

        record.assert_called_once_with(
            message_id=str(last_message.id),
            agent_id=bot.agent_id,
            tenant_id=bot.tenant_id,
            channel="teams",
            rating=rating,
        )
        params = db.execute.await_args.args[0].compile().params
        assert {bot.id, "conv-1", "user-1", "assistant"} <= set(params.values())
        service._get_or_create_conversation.assert_not_awaited()
        db.add.assert_not_called()

    async def test_reaction_without_previous_message_records_nothing(self, service, db):
        db.execute.return_value = _scalar_result(None)
        service._get_or_create_conversation = AsyncMock()
        with patch("src.services.eval.feedback_service.record_feedback") as record:
            await service._handle_message(_teams_bot(), _activity(text="👍", conversation=None))
        record.assert_not_called()
        service._get_or_create_conversation.assert_not_awaited()

    async def test_reaction_lookup_failure_is_swallowed(self, service, db):
        db.execute.side_effect = RuntimeError("db down")
        service._get_or_create_conversation = AsyncMock()
        with patch("src.services.eval.feedback_service.record_feedback") as record:
            await service._handle_message(_teams_bot(), _activity(text="👎"))
        record.assert_not_called()
        service._get_or_create_conversation.assert_not_awaited()
        db.rollback.assert_not_awaited()


class TestHandleMessageFlow:
    async def test_active_handoff_blocks_agent(self, service, db):
        bot = _teams_bot()
        service._get_or_create_conversation = AsyncMock(return_value=_conversation(handoff_status="active"))
        service._send_message = AsyncMock()

        await service._handle_message(bot, _activity())

        service._get_or_create_conversation.assert_awaited_once_with(
            bot, "conv-1", "user-1", message_text="hello agent"
        )
        service._send_message.assert_awaited_once_with(
            bot,
            SERVICE_URL,
            "conv-1",
            "A human support agent is currently handling your request. They will respond shortly.",
            "act-1",
        )
        db.get.assert_not_awaited()
        db.add.assert_not_called()

    async def test_full_flow_streams_response_and_persists_messages(self, service, db):
        bot = _teams_bot()
        conversation = _conversation()
        service._get_or_create_conversation = AsyncMock(return_value=conversation)
        service._send_typing = AsyncMock()
        service._send_message = AsyncMock()
        db.get.return_value = _agent(tools_config="not-a-dict")
        events = [
            _sse({"type": "start"}),
            _sse({"type": "chunk", "content": "Hi "}),
            "event: ping",
            "data: {not json",
            _sse({"type": "chunk", "content": "there"}),
        ]

        with _chat_stack(events) as stream:
            await service._handle_message(bot, _activity())

        service._send_typing.assert_awaited_once_with(bot, SERVICE_URL, "conv-1")
        stream_kwargs = stream.call_args.kwargs
        assert stream_kwargs["agent_name"] == "test-agent"
        assert stream_kwargs["message"] == "hello agent"
        assert stream_kwargs["conversation_history"] == [{"role": "user", "content": "old"}]
        assert stream_kwargs["conversation_id"] == str(conversation.id)
        service._send_message.assert_awaited_once_with(bot, SERVICE_URL, "conv-1", "Hi there", "act-1")

        user_msg, assistant_msg = (call.args[0] for call in db.add.call_args_list)
        assert (user_msg.role, user_msg.content, user_msg.conversation_id) == (
            MessageRole.USER,
            "hello agent",
            conversation.id,
        )
        assert user_msg.message_metadata == {
            "teams_activity_id": "act-1",
            "teams_user_id": "user-1",
            "teams_user_name": "Test User",
        }
        assert (assistant_msg.role, assistant_msg.content) == (MessageRole.ASSISTANT, "Hi there")
        assert conversation.increment_message_count.call_count == 2
        assert bot.last_message_at is not None
        assert bot.last_message_at.tzinfo is None
        assert db.commit.await_count == 2
        db.rollback.assert_not_awaited()

    async def test_user_name_defaults_to_id_and_agent_name_used_without_slug(self, service, db):
        conversation = _conversation()
        service._get_or_create_conversation = AsyncMock(return_value=conversation)
        service._send_typing = AsyncMock()
        service._send_message = AsyncMock()
        db.get.return_value = _agent(slug=None)

        with _chat_stack([_sse({"type": "chunk", "content": "ok"})]) as stream:
            await service._handle_message(_teams_bot(), _activity(**{"from": {"id": "user-9"}}))

        assert stream.call_args.kwargs["agent_name"] == "Test Agent"
        assert db.add.call_args_list[0].args[0].message_metadata["teams_user_name"] == "user-9"

    async def test_missing_agent_stops_after_saving_user_message(self, service, db):
        service._get_or_create_conversation = AsyncMock(return_value=_conversation())
        service._send_typing = AsyncMock()
        service._send_message = AsyncMock()
        db.get.return_value = None

        with _chat_stack([]) as stream:
            await service._handle_message(_teams_bot(), _activity())

        stream.assert_not_called()
        service._send_typing.assert_awaited_once()
        service._send_message.assert_not_awaited()
        assert db.add.call_count == 1
        db.commit.assert_awaited_once()

    async def test_send_failure_rolls_back(self, service, db):
        bot = _teams_bot()
        service._get_or_create_conversation = AsyncMock(return_value=_conversation())
        service._send_typing = AsyncMock()
        service._send_message = AsyncMock(side_effect=RuntimeError("teams unreachable"))
        db.get.return_value = _agent()

        with _chat_stack([_sse({"type": "chunk", "content": "ok"})]):
            await service._handle_message(bot, _activity())

        db.rollback.assert_awaited_once()
        assert db.add.call_count == 1  # assistant message never staged
        assert bot.last_message_at is None


class TestHandleConversationUpdate:
    async def test_sends_welcome_message_when_bot_added(self, service):
        bot = _teams_bot(welcome_message="Welcome aboard!")
        service._send_message = AsyncMock()
        activity = {
            "membersAdded": [{"id": "29:someone"}, {"id": "28:bot-id"}],
            "conversation": {"id": "conv-7"},
            "serviceUrl": SERVICE_URL,
        }
        await service._handle_conversation_update(bot, activity)
        service._send_message.assert_awaited_once_with(bot, SERVICE_URL, "conv-7", "Welcome aboard!")

    async def test_no_welcome_message_configured(self, service):
        service._send_message = AsyncMock()
        await service._handle_conversation_update(_teams_bot(), {"membersAdded": [{"id": "28:bot-id"}]})
        service._send_message.assert_not_awaited()

    async def test_other_member_added(self, service):
        service._send_message = AsyncMock()
        bot = _teams_bot(welcome_message="Welcome aboard!")
        await service._handle_conversation_update(bot, {"membersAdded": [{"id": "29:someone"}]})
        await service._handle_conversation_update(bot, {})
        service._send_message.assert_not_awaited()


class TestGetOrCreateConversation:
    async def test_returns_existing_conversation(self, service, db):
        conversation_id = uuid4()
        db.execute.return_value = _scalar_result(MagicMock(conversation_id=conversation_id))
        existing = MagicMock()
        db.get.return_value = existing

        assert await service._get_or_create_conversation(_teams_bot(), "conv-1", "user-1") is existing

        db.get.assert_awaited_once_with(Conversation, conversation_id)
        db.add.assert_not_called()

    async def test_creates_conversation_and_mapping(self, service, db):
        bot = _teams_bot()
        db.execute.return_value = _scalar_result(None)

        conversation = await service._get_or_create_conversation(bot, "conv-1", "user-1", message_text="  " + "y" * 70)

        assert isinstance(conversation, Conversation)
        assert conversation.agent_id == bot.agent_id
        assert conversation.name == "y" * 60
        assert conversation.status == ConversationStatus.ACTIVE
        mapping = db.add.call_args_list[1].args[0]
        assert isinstance(mapping, TeamsConversation)
        assert mapping.teams_bot_id == bot.id
        assert mapping.teams_conversation_id == "conv-1"
        assert mapping.teams_user_id == "user-1"
        assert db.commit.await_count == 2
        db.refresh.assert_awaited_once_with(conversation)

    async def test_fallback_conversation_name(self, service, db):
        db.execute.return_value = _scalar_result(None)
        conversation = await service._get_or_create_conversation(_teams_bot(), "conv-1", "user-1", message_text=" ")
        assert conversation.name == "Teams conversation with user-1"


class TestSendMessage:
    @pytest.mark.parametrize("url", [None, "https://evil.trafficmanager.net/", "http://smba.trafficmanager.net/"])
    async def test_refuses_untrusted_service_url(self, service, url):
        service._get_bot_token = AsyncMock()
        with pytest.raises(ValueError, match="Untrusted Teams serviceUrl"):
            await service._send_message(_teams_bot(), url, "conv-1", "hi")
        service._get_bot_token.assert_not_awaited()

    async def test_posts_reply_to_activity(self, service):
        bot = _teams_bot()
        service._get_bot_token = AsyncMock(return_value="access-token")
        response = MagicMock()
        client_cls, client = _http_client(response)
        with patch.object(mod.httpx, "AsyncClient", client_cls):
            await service._send_message(bot, SERVICE_URL, "conv-1", "hello", "act-1")

        service._get_bot_token.assert_awaited_once_with(bot)
        client.post.assert_awaited_once_with(
            "https://smba.trafficmanager.net/amer/v3/conversations/conv-1/activities/act-1",
            headers={"Authorization": "Bearer access-token", "Content-Type": "application/json"},
            json={"type": "message", "text": "hello"},
            timeout=30.0,
        )
        response.raise_for_status.assert_called_once()

    async def test_posts_new_activity_without_reply_id(self, service):
        service._get_bot_token = AsyncMock(return_value="access-token")
        client_cls, client = _http_client(MagicMock())
        with patch.object(mod.httpx, "AsyncClient", client_cls):
            await service._send_message(_teams_bot(), SERVICE_URL, "conv-1", "hello")
        assert client.post.await_args.args[0] == (
            "https://smba.trafficmanager.net/amer/v3/conversations/conv-1/activities"
        )

    async def test_http_error_is_raised(self, service):
        service._get_bot_token = AsyncMock(return_value="access-token")
        response = MagicMock()
        response.raise_for_status.side_effect = RuntimeError("403 Forbidden")
        client_cls, _ = _http_client(response)
        with patch.object(mod.httpx, "AsyncClient", client_cls), pytest.raises(RuntimeError, match="403 Forbidden"):
            await service._send_message(_teams_bot(), SERVICE_URL, "conv-1", "hello")


class TestSendTyping:
    async def test_skips_untrusted_service_url(self, service):
        service._get_bot_token = AsyncMock()
        assert await service._send_typing(_teams_bot(), "https://evil.example.com", "conv-1") is None
        service._get_bot_token.assert_not_awaited()

    async def test_posts_typing_activity(self, service):
        service._get_bot_token = AsyncMock(return_value="access-token")
        client_cls, client = _http_client(MagicMock())
        with patch.object(mod.httpx, "AsyncClient", client_cls):
            await service._send_typing(_teams_bot(), SERVICE_URL, "conv-1")
        client.post.assert_awaited_once_with(
            "https://smba.trafficmanager.net/amer/v3/conversations/conv-1/activities",
            headers={"Authorization": "Bearer access-token", "Content-Type": "application/json"},
            json={"type": "typing"},
            timeout=10.0,
        )

    async def test_errors_are_swallowed(self, service):
        service._get_bot_token = AsyncMock(side_effect=RuntimeError("token endpoint down"))
        client_cls, client = _http_client(MagicMock())
        with patch.object(mod.httpx, "AsyncClient", client_cls):
            assert await service._send_typing(_teams_bot(), SERVICE_URL, "conv-1") is None
        client.post.assert_not_awaited()


class TestGetBotToken:
    async def test_requests_client_credentials_token(self, service):
        response = MagicMock()
        response.json.return_value = {"access_token": "abc.def", "expires_in": 3600}
        client_cls, client = _http_client(response)
        with (
            patch.object(mod, "decrypt_value", return_value="plain-password") as decrypt,
            patch.object(mod.httpx, "AsyncClient", client_cls),
        ):
            assert await service._get_bot_token(_teams_bot()) == "abc.def"

        decrypt.assert_called_once_with("enc-password")
        client.post.assert_awaited_once_with(
            "https://login.microsoftonline.com/botframework.com/oauth2/v2.0/token",
            data={
                "grant_type": "client_credentials",
                "client_id": "app-123",
                "client_secret": "plain-password",
                "scope": "https://api.botframework.com/.default",
            },
            timeout=10.0,
        )
        response.raise_for_status.assert_called_once()


class TestBotTokenIsReused:
    """A Bot Framework token lasts about an hour; a message must not fetch a new one for each call it makes."""

    def _token_response(self, expires_in=3600):
        response = MagicMock()
        response.json.return_value = {"access_token": "abc.def", "expires_in": expires_in}
        return response

    async def test_a_second_call_uses_the_token_already_fetched(self, service):
        client_cls, client = _http_client(self._token_response())
        with patch.object(mod, "decrypt_value", return_value="pw"), patch.object(mod.httpx, "AsyncClient", client_cls):
            assert await service._get_bot_token(_teams_bot()) == "abc.def"
            assert await service._get_bot_token(_teams_bot()) == "abc.def"
        client.post.assert_awaited_once()

    async def test_a_token_is_fetched_again_shortly_before_it_expires(self, service):
        client_cls, client = _http_client(self._token_response())
        with patch.object(mod, "decrypt_value", return_value="pw"), patch.object(mod.httpx, "AsyncClient", client_cls):
            await service._get_bot_token(_teams_bot())
            with patch.object(mod.time, "monotonic", return_value=mod.time.monotonic() + 3400):
                await service._get_bot_token(_teams_bot())
        assert client.post.await_count == 2

    async def test_a_changed_app_password_does_not_reuse_the_old_token(self, service):
        client_cls, client = _http_client(self._token_response())
        with patch.object(mod.httpx, "AsyncClient", client_cls):
            with patch.object(mod, "decrypt_value", return_value="old"):
                await service._get_bot_token(_teams_bot())
            with patch.object(mod, "decrypt_value", return_value="new"):
                await service._get_bot_token(_teams_bot())
        assert client.post.await_count == 2

    async def test_a_token_without_a_usable_lifetime_is_not_kept(self, service):
        client_cls, client = _http_client(self._token_response(expires_in=None))
        with patch.object(mod, "decrypt_value", return_value="pw"), patch.object(mod.httpx, "AsyncClient", client_cls):
            await service._get_bot_token(_teams_bot())
            await service._get_bot_token(_teams_bot())
        assert client.post.await_count == 2

    async def test_a_token_microsoft_rejects_is_dropped(self, service):
        mod._bot_tokens[service._bot_token_key("app-123", "pw")] = ("stale", mod.time.monotonic() + 1000)
        rejected = MagicMock(status_code=401)
        rejected.raise_for_status.side_effect = RuntimeError("401 Unauthorized")
        client_cls, _ = _http_client(rejected)
        with (
            patch.object(mod, "decrypt_value", return_value="pw"),
            patch.object(mod.httpx, "AsyncClient", client_cls),
            pytest.raises(RuntimeError),
        ):
            await service._send_message(_teams_bot(), SERVICE_URL, "conv-1", "hi")
        assert mod._bot_tokens == {}


class TestTeamsReachesTheAgent:
    """Teams starts the agent through the shared chat stream and stores messages with roles the database accepts."""

    def test_the_chat_stream_is_the_one_the_other_channels_use(self):
        from src.services.agents.chat_stream_service import ChatStreamService
        from src.services.teams import teams_webhook_service as mod

        with patch.object(mod, "_teams_chat_service", None):
            service = mod._get_teams_chat_service()
            assert isinstance(service, ChatStreamService)
            assert mod._get_teams_chat_service() is service

    def test_nothing_is_imported_from_the_chat_controller(self):
        import inspect

        from src.services.teams import teams_webhook_service as mod

        assert "controllers.agents.chat" not in inspect.getsource(mod.TeamsWebhookService)

    def test_messages_are_stored_with_enum_roles(self):
        import inspect

        from src.services.teams import teams_webhook_service as mod

        source = inspect.getsource(mod.TeamsWebhookService._handle_message)
        assert "role=MessageRole.USER" in source
        assert "role=MessageRole.ASSISTANT" in source
        assert 'role="' not in source
