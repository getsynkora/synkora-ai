"""Additional unit tests for HumanApprovalService: creation, reply handling, routing and channel senders."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.models.agent_approval import ApprovalStatus
from src.services.human_approval_service import HumanApprovalService

REDIS = "src.config.redis.get_redis_async"
CELERY_TASK = "src.tasks.scheduled_tasks.execute_scheduled_task"
DECRYPT = "src.services.agents.security.decrypt_value"
SLACK_CLIENT = "slack_sdk.web.async_client.AsyncWebClient"


@pytest.fixture
def db():
    session = AsyncMock()
    session.add = MagicMock()
    return session


@pytest.fixture
def service(db):
    return HumanApprovalService(db)


BOT_ID = str(uuid4())


def _result(value):
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    return res


def make_approval(**overrides):
    values = {
        "id": uuid4(),
        "agent_id": uuid4(),
        "tenant_id": uuid4(),
        "agent_name": "TestAgent",
        "tool_name": "send_email",
        "tool_args": {"to": "a@example.com"},
        "tool_args_hash": "hash123",
        "task_id": uuid4(),
        "conversation_id": None,
        "status": ApprovalStatus.PENDING,
        "notification_channel": "slack",
        "notification_ref": {"slack_bot_id": str(uuid4()), "channel_id": "C1", "message_ts": "123.456"},
        "expires_at": datetime.now(UTC) + timedelta(minutes=30),
        "responded_at": None,
        "responded_by": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _http_client_patch():
    """Patch httpx.AsyncClient so `async with` yields a mock client."""
    patcher = patch("httpx.AsyncClient")
    cls = patcher.start()
    client = AsyncMock()
    cls.return_value.__aenter__.return_value = client
    return patcher, cls, client


class TestCreateAndNotify:
    @pytest.fixture
    def redis(self):
        client = AsyncMock()
        with patch(REDIS, return_value=client):
            yield client

    @pytest.fixture
    def prepared(self, service, db):
        approval_id = uuid4()

        async def refresh(obj):
            obj.id = approval_id

        db.refresh.side_effect = refresh
        service._push_ws_event = AsyncMock()
        return approval_id

    async def _create(self, service, channel, channel_config, **kwargs):
        return await service.create_and_notify(
            task_id=uuid4(),
            agent_id=kwargs.pop("agent_id", uuid4()),
            tenant_id=uuid4(),
            agent_name="Agent",
            tool_name="send_email",
            tool_args={"b": 2, "a": 1},
            channel=channel,
            channel_config=channel_config,
            **kwargs,
        )

    async def test_slack_channel_persists_notification_ref(self, service, db, redis, prepared):
        agent_id = uuid4()
        service._send_slack = AsyncMock(return_value={"message_ts": "1.2"})

        result = await self._create(service, "slack", {"channel_id": "C9"}, agent_id=agent_id, timeout_minutes=5)

        approval = db.add.call_args.args[0]
        assert approval.status == ApprovalStatus.PENDING
        assert approval.tool_args == {"b": 2, "a": 1}
        assert len(approval.tool_args_hash) == 64
        assert approval.notification_channel == "slack"
        assert approval.notification_ref == {"message_ts": "1.2"}
        assert db.commit.await_count == 2
        redis.set.assert_awaited_once_with(f"hitl:slack:{agent_id}:C9", str(prepared), ex=300)
        service._send_slack.assert_awaited_once_with(approval, {"channel_id": "C9"})
        service._push_ws_event.assert_awaited_once_with(approval)
        assert result["approval_required"] is True
        assert result["approval_id"] == str(prepared)
        assert result["status"] == "awaiting_approval"
        assert result["expires_at"] == approval.expires_at.isoformat()
        assert "send_email" in result["message"]
        assert "5 minutes" in result["message"]

    @pytest.mark.parametrize(
        ("channel", "sender"),
        [
            ("whatsapp", "_send_whatsapp_business"),
            ("whatsapp_web", "_send_whatsapp_web"),
            ("chat", "_send_chat"),
        ],
    )
    async def test_other_channels_dispatch_to_their_sender(self, service, db, redis, prepared, channel, sender):
        mock_sender = AsyncMock()
        setattr(service, sender, mock_sender)
        config = {"to_phone": "+1", "bot_id": "b", "session_id": "s", "conversation_id": "c"}

        result = await self._create(service, channel, config)

        mock_sender.assert_awaited_once_with(db.add.call_args.args[0], config)
        assert db.commit.await_count == 1  # no notification_ref to persist
        assert result["approval_required"] is True
        assert f"via {channel}" in result["message"]

    async def test_unknown_channel_still_returns_pending_result(self, service, redis, prepared):
        agent_id = uuid4()
        result = await self._create(service, "pager", {}, agent_id=agent_id)
        redis.set.assert_awaited_once_with(f"hitl:pager:{agent_id}", str(prepared), ex=3600)
        assert result["status"] == "awaiting_approval"

    async def test_notification_and_websocket_failures_are_non_fatal(self, service, redis, prepared):
        service._send_slack = AsyncMock(side_effect=RuntimeError("slack down"))
        service._push_ws_event = AsyncMock(side_effect=RuntimeError("ws down"))

        result = await self._create(service, "slack", {"channel_id": "C9"})

        assert result["approval_required"] is True
        assert result["approval_id"] == str(prepared)

    async def test_args_hash_is_independent_of_key_order(self, service, db, redis, prepared):
        service._send_chat = AsyncMock()
        await self._create(service, "chat", {})
        first_hash = db.add.call_args.args[0].tool_args_hash

        await service.create_and_notify(
            task_id=None,
            agent_id=uuid4(),
            tenant_id=uuid4(),
            agent_name="Agent",
            tool_name="send_email",
            tool_args={"a": 1, "b": 2},
            channel="chat",
            channel_config={},
        )
        assert db.add.call_args.args[0].tool_args_hash == first_hash


class TestParseReply:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("Yes please", "approve"),
            ("LGTM", "approve"),
            ("no thanks", "reject"),
            ("don't", "reject"),
            ("maybe later", "unclear"),
            ("", "unclear"),
        ],
    )
    def test_classification(self, service, text, expected):
        assert service.parse_reply(text) == expected


class TestHandleChatReply:
    async def test_missing_conversation_id(self, service, db):
        assert await service.handle_chat_reply("slug", None, "yes", uuid4(), uuid4(), db) is None
        db.execute.assert_not_awaited()

    async def test_invalid_conversation_id(self, service, db):
        assert await service.handle_chat_reply("slug", "not-a-uuid", "yes", uuid4(), uuid4(), db) is None
        db.execute.assert_not_awaited()

    async def test_no_pending_approval(self, service, db):
        db.execute.return_value = _result(None)
        assert await service.handle_chat_reply("slug", str(uuid4()), "yes", uuid4(), uuid4(), db) is None

    async def test_delegates_to_handle_reply(self, service, db):
        approval = make_approval(notification_channel="chat")
        db.execute.return_value = _result(approval)
        service.handle_reply = AsyncMock(return_value="approved")
        conversation_id, account_id, tenant_id = uuid4(), uuid4(), uuid4()

        status = await service.handle_chat_reply("slug", str(conversation_id), "yes", account_id, tenant_id, db)

        assert status == "approved"
        service.handle_reply.assert_awaited_once_with(
            approval.id,
            "yes",
            db,
            tenant_id=tenant_id,
            agent_id=approval.agent_id,
            account_id=account_id,
            conversation_id=conversation_id,
        )


class TestHandleReply:
    @pytest.fixture
    def stubbed(self, service):
        service._store_execution_token = AsyncMock()
        service._fire_approved_run = AsyncMock()
        service._fire_feedback_run = AsyncMock()
        service._update_slack_message_if_applicable = AsyncMock()
        return service

    async def _reply(self, service, db, approval, text, **kwargs):
        db.execute.return_value = _result(approval)
        return await service.handle_reply(uuid4(), text, db, tenant_id=uuid4(), agent_id=uuid4(), **kwargs)

    async def test_not_found(self, stubbed, db):
        assert await self._reply(stubbed, db, None, "yes") == "not_found"

    async def test_chat_requires_account(self, stubbed, db):
        approval = make_approval(notification_channel="chat", conversation_id=uuid4())
        status = await self._reply(stubbed, db, approval, "yes", conversation_id=approval.conversation_id)
        assert status == "not_found"

    async def test_chat_requires_matching_conversation(self, stubbed, db):
        approval = make_approval(notification_channel="chat", conversation_id=uuid4())
        status = await self._reply(stubbed, db, approval, "yes", account_id=uuid4(), conversation_id=uuid4())
        assert status == "not_found"

    async def test_chat_unauthorized_account(self, stubbed, db):
        approval = make_approval(notification_channel="chat", conversation_id=uuid4())
        db.scalar.return_value = None
        status = await self._reply(
            stubbed, db, approval, "yes", account_id=uuid4(), conversation_id=approval.conversation_id
        )
        assert status == "not_found"
        assert approval.status == ApprovalStatus.PENDING

    async def test_chat_authorized_account_approves_and_records_responder(self, stubbed, db):
        approval = make_approval(notification_channel="chat", conversation_id=uuid4())
        db.scalar.return_value = approval.conversation_id
        account_id = uuid4()

        status = await self._reply(
            stubbed, db, approval, "go ahead yes", account_id=account_id, conversation_id=approval.conversation_id
        )

        assert status == "approved"
        assert approval.responded_by == str(account_id)
        assert approval.status == ApprovalStatus.APPROVED
        assert approval.responded_at is not None
        stubbed._store_execution_token.assert_awaited_once_with(approval)
        stubbed._fire_approved_run.assert_awaited_once_with(approval)

    async def test_expired_pending_is_marked_expired(self, stubbed, db):
        approval = make_approval(expires_at=datetime.now(UTC) - timedelta(minutes=1))
        assert await self._reply(stubbed, db, approval, "yes") == "expired"
        assert approval.status == ApprovalStatus.EXPIRED
        db.commit.assert_awaited_once()

    async def test_expired_already_resolved_keeps_status(self, stubbed, db):
        approval = make_approval(expires_at=datetime.now(UTC) - timedelta(minutes=1), status=ApprovalStatus.APPROVED)
        assert await self._reply(stubbed, db, approval, "yes") == "expired"
        assert approval.status == ApprovalStatus.APPROVED
        db.commit.assert_not_awaited()

    async def test_already_handled_returns_current_status(self, stubbed, db):
        approval = make_approval(status=ApprovalStatus.REJECTED)
        assert await self._reply(stubbed, db, approval, "yes") == ApprovalStatus.REJECTED.value
        stubbed._fire_approved_run.assert_not_awaited()

    async def test_reject(self, stubbed, db):
        approval = make_approval()
        assert await self._reply(stubbed, db, approval, "no") == "rejected"
        assert approval.status == ApprovalStatus.REJECTED
        assert approval.responded_at is not None
        stubbed._update_slack_message_if_applicable.assert_awaited_once_with(approval)
        stubbed._fire_approved_run.assert_not_awaited()
        stubbed._fire_feedback_run.assert_not_awaited()

    async def test_substantive_unclear_reply_is_feedback(self, stubbed, db):
        approval = make_approval()
        text = "please change the subject line"
        assert await self._reply(stubbed, db, approval, text) == "feedback"
        assert approval.status == ApprovalStatus.REJECTED
        stubbed._fire_feedback_run.assert_awaited_once_with(approval, text)
        stubbed._update_slack_message_if_applicable.assert_awaited_once_with(approval)

    async def test_short_unclear_reply_leaves_approval_pending(self, stubbed, db):
        approval = make_approval()
        assert await self._reply(stubbed, db, approval, " hmm ") == "unclear"
        assert approval.status == ApprovalStatus.PENDING
        db.commit.assert_not_awaited()


class TestRespondToApproval:
    @pytest.fixture
    def stubbed(self, service):
        service._store_execution_token = AsyncMock()
        service._fire_approved_run = AsyncMock()
        service._fire_feedback_run = AsyncMock()
        service._update_slack_message_if_applicable = AsyncMock()
        return service

    async def test_not_found_with_tenant_scope(self, stubbed, db):
        db.execute.return_value = _result(None)
        approval_id = uuid4()
        with pytest.raises(ValueError, match=str(approval_id)):
            await stubbed.respond_to_approval(approval_id, "approved", None, db, tenant_id=uuid4())

    async def test_rejected(self, stubbed, db):
        approval = make_approval()
        db.execute.return_value = _result(approval)

        result = await stubbed.respond_to_approval(
            approval.id, "rejected", None, db, responded_by="U1", tenant_id=approval.tenant_id
        )

        assert result == {"status": "rejected", "approval_id": str(approval.id)}
        assert approval.status == ApprovalStatus.REJECTED
        assert approval.responded_by == "U1"
        stubbed._fire_approved_run.assert_not_awaited()
        stubbed._update_slack_message_if_applicable.assert_awaited_once_with(approval)

    async def test_feedback_fires_feedback_run(self, stubbed, db):
        approval = make_approval()
        db.execute.return_value = _result(approval)

        result = await stubbed.respond_to_approval(
            approval.id, "feedback", "make it shorter", db, responded_by="U1", tenant_id=approval.tenant_id
        )

        assert result["status"] == "rejected"
        assert approval.responded_by == "U1"
        stubbed._fire_feedback_run.assert_awaited_once_with(approval, "make it shorter")


class TestPostSlackEphemeral:
    async def test_posts_text_to_response_url(self):
        patcher, _cls, client = _http_client_patch()
        try:
            await HumanApprovalService.post_slack_ephemeral("https://hooks.slack.com/actions/T1/2/abc", "Done")
        finally:
            patcher.stop()
        client.post.assert_awaited_once_with(
            "https://hooks.slack.com/actions/T1/2/abc", json={"text": "Done", "replace_original": False}
        )

    async def test_swallows_http_errors(self):
        patcher, _cls, client = _http_client_patch()
        client.post.side_effect = RuntimeError("network down")
        try:
            with patch("src.services.human_approval_service.logger.warning") as warn:
                await HumanApprovalService.post_slack_ephemeral("https://hooks.slack.com/actions/T1/2/abc", "Done")
        finally:
            patcher.stop()
        warn.assert_called_once()


class TestRoutingKey:
    def test_keys_per_channel(self):
        agent_id = uuid4()
        key = HumanApprovalService._routing_key
        assert key("slack", agent_id, {"channel_id": "C1"}) == f"hitl:slack:{agent_id}:C1"
        assert key("whatsapp", agent_id, {"bot_id": "b1", "to_phone": "+15550001"}) == "hitl:whatsapp:b1:+15550001"
        assert key("whatsapp_web", agent_id, {"session_id": "s1", "to_phone": "+1"}) == "hitl:whatsapp_web:s1:+1"
        assert key("chat", agent_id, {"conversation_id": "conv"}) == f"hitl:chat:{agent_id}:conv"
        assert key("email", agent_id, {}) == f"hitl:email:{agent_id}"

    def test_missing_config_values_default_to_empty(self):
        agent_id = uuid4()
        assert HumanApprovalService._routing_key("slack", agent_id, {}) == f"hitl:slack:{agent_id}:"


class TestExecutionTokenAndRuns:
    async def test_token_keyed_by_task(self, service):
        approval = make_approval()
        redis = AsyncMock()
        with patch(REDIS, return_value=redis):
            await service._store_execution_token(approval)
        redis.set.assert_awaited_once_with(f"approval_token:{approval.task_id}:send_email:hash123", "1", ex=600)

    async def test_token_keyed_by_conversation_for_chat_sessions(self, service):
        approval = make_approval(task_id=None, conversation_id=uuid4())
        redis = AsyncMock()
        with patch(REDIS, return_value=redis):
            await service._store_execution_token(approval)
        redis.set.assert_awaited_once_with(
            f"approval_token:chat:{approval.conversation_id}:send_email:hash123", "1", ex=600
        )

    async def test_fire_approved_run_enqueues_task(self, service):
        approval = make_approval()
        with patch(CELERY_TASK) as task:
            await service._fire_approved_run(approval)
        task.delay.assert_called_once_with(str(approval.task_id), approval_id=str(approval.id))

    async def test_fire_feedback_run_enqueues_task_with_feedback(self, service):
        approval = make_approval()
        with patch(CELERY_TASK) as task:
            await service._fire_feedback_run(approval, "shorter please")
        task.delay.assert_called_once_with(str(approval.task_id), approval_id=None, feedback_text="shorter please")


class TestSendSlack:
    async def test_no_bot_for_agent(self, service, db):
        db.execute.return_value = _result(None)
        assert await service._send_slack(make_approval(), {"channel_id": "C1"}) == {}

    async def test_missing_channel_id(self, service, db):
        db.execute.return_value = _result(SimpleNamespace(id=uuid4(), slack_bot_token="enc"))
        with patch(DECRYPT, return_value="xoxb"), patch(SLACK_CLIENT) as client_cls:
            assert await service._send_slack(make_approval(), {}) == {}
        client_cls.return_value.chat_postMessage.assert_not_called()

    async def test_posts_message_and_returns_reference(self, service, db):
        bot = SimpleNamespace(id=uuid4(), slack_bot_token="enc")
        db.execute.return_value = _result(bot)
        approval = make_approval(tool_args={"body": "x" * 400})
        client = AsyncMock()
        client.chat_postMessage.return_value = {"ts": "111.222"}

        with patch(DECRYPT, return_value="xoxb-plain"), patch(SLACK_CLIENT, return_value=client) as client_cls:
            ref = await service._send_slack(approval, {"channel_id": "C1"})

        client_cls.assert_called_once_with(token="xoxb-plain")
        assert ref == {"slack_bot_id": str(bot.id), "channel_id": "C1", "message_ts": "111.222"}
        kwargs = client.chat_postMessage.call_args.kwargs
        assert kwargs["channel"] == "C1"
        assert "TestAgent" in kwargs["text"]
        assert "Sending email" in kwargs["text"]
        assert "send_email" not in kwargs["text"]
        assert "..." in kwargs["text"]  # long args are truncated
        assert len(kwargs["text"]) < 500
        assert kwargs["blocks"][0]["type"] == "card"

    async def test_falls_back_to_raw_token_when_decrypt_fails(self, service, db):
        db.execute.return_value = _result(SimpleNamespace(id=uuid4(), slack_bot_token="raw-token"))
        client = AsyncMock()
        client.chat_postMessage.return_value = {}

        with patch(DECRYPT, side_effect=ValueError("bad key")), patch(SLACK_CLIENT, return_value=client) as cls:
            ref = await service._send_slack(make_approval(), {"channel_id": "C1"})

        cls.assert_called_once_with(token="raw-token")
        assert ref["message_ts"] == ""


class TestUpdateSlackMessage:
    async def test_skipped_for_non_slack_channel(self, service):
        service._update_slack_message = AsyncMock()
        await service._update_slack_message_if_applicable(
            make_approval(notification_channel="chat", status=ApprovalStatus.APPROVED)
        )
        service._update_slack_message.assert_not_awaited()

    async def test_skipped_for_unresolved_status(self, service):
        service._update_slack_message = AsyncMock()
        await service._update_slack_message_if_applicable(make_approval(status=ApprovalStatus.PENDING))
        service._update_slack_message.assert_not_awaited()

    async def test_bot_not_found_is_noop(self, service, db):
        db.execute.return_value = _result(None)
        with patch(SLACK_CLIENT) as client_cls:
            await service._update_slack_message(make_approval(status=ApprovalStatus.APPROVED))
        client_cls.assert_not_called()

    @pytest.mark.parametrize(
        ("status", "responded_by", "expected"),
        [
            (ApprovalStatus.APPROVED, None, "✅ Approved"),
            (ApprovalStatus.REJECTED, "U7", "❌ Rejected by <@U7>"),
            (ApprovalStatus.REJECTED, None, "❌ Rejected"),
        ],
    )
    async def test_outcome_text(self, service, db, status, responded_by, expected):
        db.execute.return_value = _result(SimpleNamespace(slack_bot_token="raw-token"))
        approval = make_approval(status=status, responded_by=responded_by, tool_args={"body": "y" * 400})
        client = AsyncMock()

        with patch(DECRYPT, side_effect=ValueError("bad key")), patch(SLACK_CLIENT, return_value=client) as cls:
            await service._update_slack_message(approval)

        cls.assert_called_once_with(token="raw-token")
        kwargs = client.chat_update.call_args.kwargs
        assert kwargs["text"] == expected
        assert kwargs["channel"] == "C1"
        assert kwargs["ts"] == "123.456"
        assert kwargs["blocks"][1]["text"]["text"] == expected
        assert kwargs["blocks"][0]["text"]["text"].endswith("...```")


class TestSendWhatsappBusiness:
    async def test_missing_config_is_noop(self, service, db):
        await service._send_whatsapp_business(make_approval(), {"bot_id": "b1"})
        db.execute.assert_not_awaited()

    async def test_bot_not_found_is_noop(self, service, db):
        db.execute.return_value = _result(None)
        patcher, cls, _client = _http_client_patch()
        try:
            await service._send_whatsapp_business(make_approval(), {"bot_id": BOT_ID, "to_phone": "+1555"})
        finally:
            patcher.stop()
        cls.assert_not_called()

    async def test_sends_graph_api_message(self, service, db):
        db.execute.return_value = _result(SimpleNamespace(access_token="enc", phone_number_id="PN1"))
        approval = make_approval(tool_args={"body": "z" * 300})
        patcher, _cls, client = _http_client_patch()
        try:
            with patch(DECRYPT, return_value="plain-token"):
                await service._send_whatsapp_business(approval, {"bot_id": BOT_ID, "to_phone": "+1555"})
        finally:
            patcher.stop()

        args, kwargs = client.post.call_args
        assert args[0] == "https://graph.facebook.com/v21.0/PN1/messages"
        assert kwargs["headers"] == {"Authorization": "Bearer plain-token"}
        assert kwargs["json"]["to"] == "+1555"
        assert kwargs["json"]["messaging_product"] == "whatsapp"
        body = kwargs["json"]["text"]["body"]
        assert "TestAgent" in body
        assert "Reply YES to proceed or NO to cancel." in body
        assert "z" * 300 not in body  # preview truncated

    async def test_falls_back_to_raw_token_when_decrypt_fails(self, service, db):
        db.execute.return_value = _result(SimpleNamespace(access_token="raw-token", phone_number_id="PN1"))
        patcher, _cls, client = _http_client_patch()
        try:
            with patch(DECRYPT, side_effect=ValueError("bad key")):
                await service._send_whatsapp_business(make_approval(), {"bot_id": BOT_ID, "to_phone": "+1555"})
        finally:
            patcher.stop()
        assert client.post.call_args.kwargs["headers"] == {"Authorization": "Bearer raw-token"}


class TestSendWhatsappWeb:
    WEB_SERVICE = "src.services.whatsapp.whatsapp_web_service.WhatsAppWebService"

    async def test_missing_config_is_noop(self, service):
        with patch(self.WEB_SERVICE) as svc_cls:
            await service._send_whatsapp_web(make_approval(), {"session_id": "s1"})
        svc_cls.assert_not_called()

    async def test_sends_text_message(self, service):
        approval = make_approval(tool_args={"body": "w" * 300})
        with patch(self.WEB_SERVICE) as svc_cls:
            await service._send_whatsapp_web(approval, {"session_id": "s1", "to_phone": "+1555"})

        args = svc_cls.return_value.send_text_message.call_args.args
        assert args[:2] == ("s1", "+1555")
        assert "Agent TestAgent wants approval for: Sending email" in args[2]
        assert "..." in args[2]
        assert "w" * 300 not in args[2]


class TestSendChat:
    async def test_missing_conversation_is_noop(self, service, db):
        await service._send_chat(make_approval(), {})
        db.add.assert_not_called()

    async def test_persists_assistant_prompt(self, service, db):
        from src.models.message import MessageRole

        approval = make_approval(tool_args={"body": "v" * 400})
        conversation_id = uuid4()

        await service._send_chat(approval, {"conversation_id": str(conversation_id)})

        message = db.add.call_args.args[0]
        assert message.conversation_id == conversation_id
        assert message.role == MessageRole.ASSISTANT
        assert "Sending email" in message.content
        assert "send_email" not in message.content
        assert "Should I proceed?" in message.content
        assert "v" * 400 not in message.content
        assert message.message_metadata == {"approval_id": str(approval.id), "source": "hitl"}
        db.commit.assert_awaited_once()


class TestPushWsEvent:
    async def test_broadcasts_pending_approval_to_tenant(self, service):
        approval = make_approval()
        with patch("src.core.websocket.connection_manager") as manager:
            manager.broadcast = AsyncMock()
            await service._push_ws_event(approval)

        manager.broadcast.assert_awaited_once_with(
            {
                "type": "pending_approval",
                "data": {
                    "approval_id": str(approval.id),
                    "agent_name": "TestAgent",
                    "tool_name": "send_email",
                    "channel": "slack",
                },
            },
            tenant_id=approval.tenant_id,
        )
