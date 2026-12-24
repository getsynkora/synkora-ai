"""Coverage tests for src/controllers/agents/chat.py (pre-flight branches, WS pipeline, WS endpoint)."""

import json
import sys
import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from src.controllers.agents import chat as ctl
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id

HITL = "src.services.human_approval_service.HumanApprovalService"
BILLING = "src.services.billing.ChatBillingService"
SUBS = "src.services.billing.agent_user_subscription_service.AgentUserSubscriptionService"
SAFE = {"is_safe": True, "risk_score": 0.0, "threat_level": "low", "layers_triggered": []}
UNSAFE = {"is_safe": False, "risk_score": 0.97, "threat_level": "critical", "layers_triggered": ["l1"]}


def _result(value=None):
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    return res


def _llm_config(model="gpt-4o", default=True, enabled=True):
    cfg = MagicMock()
    cfg.id = uuid.uuid4()
    cfg.model_name = model
    cfg.is_default = default
    cfg.enabled = enabled
    return cfg


def _agent(tenant_id=None, configs=None):
    agent = MagicMock()
    agent.id = uuid.uuid4()
    agent.tenant_id = tenant_id or uuid.uuid4()
    agent.llm_configs = [_llm_config()] if configs is None else configs
    agent.quota_pool = "default"
    return agent


def _pricing(trial_messages=0):
    pricing = MagicMock()
    pricing.id = uuid.uuid4()
    pricing.is_paid = True
    pricing.trial_messages = trial_messages
    pricing.session_credits = 1
    pricing.daily_credits = 2
    pricing.weekly_credits = 3
    pricing.monthly_subscription_credits = 4
    return pricing


def _billing_error(code="INSUFFICIENT_CREDITS", message="Out of credits"):
    error = MagicMock(message=message, details={"needed": 5})
    error.error_code.value = code
    return MagicMock(is_valid=False, error=error)


async def _fake_stream(*_args, **_kwargs):
    yield 'data: {"type": "chunk", "content": "hi"}\n\n'
    yield "data: \n\n"
    yield 'data: {"type": "done"}\n\n'


@pytest.fixture
def scanner():
    with patch.object(ctl, "advanced_prompt_scanner") as mock:
        mock.scan_comprehensive_async = AsyncMock(return_value=dict(SAFE))
        yield mock


@pytest.fixture
def hitl():
    with patch(HITL) as cls:
        cls.return_value.handle_chat_reply = AsyncMock(return_value=None)
        yield cls.return_value.handle_chat_reply


@pytest.fixture
def stream_service():
    with patch.object(ctl, "chat_stream_service") as svc:
        svc.stream_agent_response = MagicMock(side_effect=_fake_stream)
        yield svc


@pytest.fixture
def ctx(scanner, hitl, stream_service):
    app = FastAPI()
    app.include_router(ctl.agents_chat_router)
    db = AsyncMock()
    tenant_id = uuid.uuid4()
    account = MagicMock(id=uuid.uuid4())

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: tenant_id
    app.dependency_overrides[get_current_account] = lambda: account
    return TestClient(app), db, tenant_id, account


def _events(text):
    return [json.loads(line[len("data: ") :]) for line in text.splitlines() if line.startswith("data: ") and line[6:]]


# ---------------------------------------------------------------------------
# upload attachment
# ---------------------------------------------------------------------------


class TestUploadAttachment:
    def _post(self, client, conversation_id):
        return client.post(
            "/chat/upload-attachment",
            data={"conversation_id": conversation_id},
            files={"file": ("a.txt", b"hello", "text/plain")},
        )

    def test_invalid_conversation_id(self, ctx):
        client, *_ = ctx
        resp = self._post(client, "not-a-uuid")
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid conversation ID format"

    def test_conversation_without_agent_is_hidden(self, ctx):
        client, db, *_ = ctx
        db.execute = AsyncMock(return_value=_result(MagicMock(agent_id=None)))
        resp = self._post(client, str(uuid.uuid4()))
        assert resp.status_code == 404
        assert db.execute.await_count == 1

    def test_conversation_of_other_tenant_is_hidden(self, ctx):
        client, db, *_ = ctx
        db.execute = AsyncMock(side_effect=[_result(MagicMock(agent_id=uuid.uuid4())), _result(None)])
        resp = self._post(client, str(uuid.uuid4()))
        assert resp.status_code == 404
        assert "not found" in resp.json()["detail"]

    def test_unexpected_error(self, ctx):
        client, db, *_ = ctx
        db.execute = AsyncMock(side_effect=RuntimeError("db"))
        resp = self._post(client, str(uuid.uuid4()))
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to upload attachment"

    def _own_conversation(self, db):
        db.execute = AsyncMock(side_effect=[_result(MagicMock(agent_id=uuid.uuid4())), _result(MagicMock())])

    def test_a_file_that_is_not_accepted_is_refused_with_the_reason(self, ctx):
        client, db, *_ = ctx
        self._own_conversation(db)
        with patch("src.services.chat.attachment_service.S3StorageService") as storage:
            resp = client.post(
                "/chat/upload-attachment",
                data={"conversation_id": str(uuid.uuid4())},
                files={"file": ("run.exe", b"MZ", "text/plain")},
            )
        assert resp.status_code == 400
        assert resp.json()["detail"].startswith("This file type is not supported. Supported files: PDF")
        storage.return_value.upload_file.assert_not_called()

    def test_an_accepted_file_is_uploaded(self, ctx, monkeypatch):
        client, db, *_ = ctx
        self._own_conversation(db)
        # the content detector needs a system library the test machine may not have
        monkeypatch.setitem(sys.modules, "magic", MagicMock(from_buffer=MagicMock(return_value="text/plain")))
        with patch("src.services.chat.attachment_service.S3StorageService") as storage:
            storage.return_value.upload_file.return_value = {"url": "s3://bucket/key"}
            storage.return_value.generate_presigned_url.return_value = "https://storage.test/signed"
            resp = self._post(client, str(uuid.uuid4()))
        assert resp.status_code == 200
        attachment = resp.json()["data"]["attachment"]
        assert attachment["file_name"] == "a.txt"
        assert attachment["file_type"] == "text/plain"
        assert attachment["extracted_text"] == "hello"


# ---------------------------------------------------------------------------
# SSE chat_stream pre-flight
# ---------------------------------------------------------------------------


class TestChatStreamPreflight:
    BODY = {"agent_slug": "my-agent", "message": "hello"}

    @pytest.mark.parametrize(
        ("outcome", "expected"),
        [
            ("approved", "Great! Proceeding with the action now."),
            ("rejected", "Understood. Action cancelled."),
            ("feedback", "Got it! I'll revise and ask again shortly."),
            ("expired", "This approval request has expired. The next scheduled run will ask again."),
            ("something-else", "Action status updated."),
        ],
    )
    def test_hitl_reply_short_circuits(self, ctx, hitl, stream_service, outcome, expected):
        client, *_ = ctx
        hitl.return_value = outcome
        resp = client.post("/chat/stream", json=self.BODY)
        assert resp.status_code == 200
        assert _events(resp.text) == [{"type": "chunk", "content": expected}, {"type": "done"}]
        stream_service.stream_agent_response.assert_not_called()

    def test_unclear_hitl_and_agent_load_failure_fall_through(self, ctx, hitl, stream_service):
        client, db, tenant_id, account = ctx
        hitl.return_value = "unclear"
        db.execute = AsyncMock(side_effect=RuntimeError("db down"))
        resp = client.post("/chat/stream", json=self.BODY)
        assert resp.status_code == 200
        assert resp.headers["X-Security-Status"] == "validated"
        kwargs = stream_service.stream_agent_response.call_args.kwargs
        assert kwargs["billing_prechecked"] is False
        assert kwargs["user_id"] == str(account.id)
        assert kwargs["tenant_id"] == tenant_id
        db.close.assert_awaited_once()

    def test_a_failed_approval_check_does_not_break_the_checks_after_it(self, ctx, hitl):
        """A failed query aborts the session's transaction; it is cleared so the agent load still works."""
        client, db, *_ = ctx
        order = []
        hitl.side_effect = RuntimeError("approval lookup failed")
        db.rollback = AsyncMock(side_effect=lambda: order.append("rollback"))

        async def agent_load(*_args, **_kwargs):
            order.append("agent load")
            raise RuntimeError("stop here")

        db.execute = agent_load
        resp = client.post("/chat/stream", json=self.BODY)
        assert resp.status_code == 200
        assert order[:2] == ["rollback", "agent load"]

    def test_invalid_llm_config_id_gives_no_llm_config_error(self, ctx):
        client, db, tenant_id, _ = ctx
        db.execute = AsyncMock(return_value=_result(_agent(tenant_id)))
        resp = client.post("/chat/stream", json={**self.BODY, "llm_config_id": "not-a-uuid"})
        assert resp.status_code == 400
        assert resp.json()["detail"]["error_code"] == "NO_LLM_CONFIG"

    def test_explicit_llm_config_selected(self, ctx, stream_service):
        client, db, tenant_id, _ = ctx
        other = _llm_config(model="claude", default=False)
        agent = _agent(tenant_id, configs=[_llm_config(), other])
        db.execute = AsyncMock(side_effect=[_result(agent), _result(None)])
        conv_id = str(uuid.uuid4())
        with patch(BILLING) as billing_cls:
            billing_cls.return_value.validate_chat_request = AsyncMock(return_value=MagicMock(is_valid=True))
            resp = client.post(
                "/chat/stream", json={**self.BODY, "llm_config_id": str(other.id), "conversation_id": conv_id}
            )
        assert resp.status_code == 200
        kwargs = billing_cls.return_value.validate_chat_request.await_args.kwargs
        assert kwargs["model_name"] == "claude"
        assert kwargs["conversation_id"] == uuid.UUID(conv_id)
        assert kwargs["quota_pool"] == "default"
        assert stream_service.stream_agent_response.call_args.kwargs["billing_prechecked"] is True

    def test_billing_rejection_is_402(self, ctx, stream_service):
        client, db, tenant_id, _ = ctx
        db.execute = AsyncMock(return_value=_result(_agent(tenant_id)))
        with patch(BILLING) as billing_cls:
            billing_cls.return_value.validate_chat_request = AsyncMock(return_value=_billing_error())
            resp = client.post("/chat/stream", json=self.BODY)
        assert resp.status_code == 402
        assert resp.json()["detail"] == {
            "error": "INSUFFICIENT_CREDITS",
            "message": "Out of credits",
            "error_code": "INSUFFICIENT_CREDITS",
            "needed": 5,
        }
        stream_service.stream_agent_response.assert_not_called()

    def test_billing_service_crash_refuses_the_chat(self, ctx, stream_service):
        client, db, tenant_id, _ = ctx
        db.execute = AsyncMock(side_effect=[_result(_agent(tenant_id)), _result(None)])
        with patch(BILLING) as billing_cls:
            billing_cls.return_value.validate_chat_request = AsyncMock(side_effect=RuntimeError("stripe"))
            resp = client.post("/chat/stream", json=self.BODY)
        assert resp.status_code == 503
        assert resp.json()["detail"]["error_code"] == "BILLING_UNAVAILABLE"
        stream_service.stream_agent_response.assert_not_called()

    def _paywall_request(self, ctx, *, agent, pricing, has_access, trial_used, profile):
        client, db, *_ = ctx
        # The pricing row comes from the billing service, which reads it once for the credit and paywall checks
        db.execute = AsyncMock(side_effect=[_result(agent), _result(profile)])
        redis = MagicMock(incr=AsyncMock(return_value=trial_used), expire=AsyncMock())
        with (
            patch(BILLING) as billing_cls,
            patch(SUBS) as subs,
            patch.object(ctl, "get_redis_async", return_value=redis),
        ):
            billing_cls.return_value.validate_chat_request = AsyncMock(return_value=MagicMock(is_valid=True))
            billing_cls.return_value.agent_pricing = AsyncMock(return_value=pricing)
            subs.check_access = AsyncMock(return_value=has_access)
            client.cookies.set("agent_access_token", "guest-tok")
            resp = client.post("/chat/stream", json=self.BODY)
        return resp, redis, subs

    def test_creator_bypasses_paywall(self, ctx, stream_service):
        _, _, tenant_id, _ = ctx
        resp, redis, subs = self._paywall_request(
            ctx, agent=_agent(tenant_id), pricing=_pricing(), has_access=False, trial_used=99, profile=None
        )
        assert resp.status_code == 200
        subs.check_access.assert_not_awaited()
        redis.incr.assert_not_awaited()
        stream_service.stream_agent_response.assert_called_once()

    def test_subscriber_has_access(self, ctx, stream_service):
        agent = _agent()
        resp, redis, subs = self._paywall_request(
            ctx, agent=agent, pricing=_pricing(), has_access=True, trial_used=99, profile=None
        )
        assert resp.status_code == 200
        assert subs.check_access.await_args.kwargs["guest_token"] == "guest-tok"
        assert subs.check_access.await_args.kwargs["agent_id"] == agent.id
        redis.incr.assert_not_awaited()
        stream_service.stream_agent_response.assert_called_once()

    def test_trial_message_still_allowed(self, ctx, stream_service):
        _, _, tenant_id, _ = ctx
        agent = _agent()
        resp, redis, _ = self._paywall_request(
            ctx, agent=agent, pricing=_pricing(trial_messages=3), has_access=False, trial_used=3, profile=None
        )
        assert resp.status_code == 200
        redis.incr.assert_awaited_once_with(f"trial:{agent.id}:{tenant_id}")
        redis.expire.assert_awaited_once_with(f"trial:{agent.id}:{tenant_id}", 86400)
        stream_service.stream_agent_response.assert_called_once()

    def test_paywall_event_when_trial_exhausted(self, ctx, stream_service):
        agent, pricing = _agent(), _pricing(trial_messages=1)
        resp, _, _ = self._paywall_request(
            ctx, agent=agent, pricing=pricing, has_access=False, trial_used=2, profile=MagicMock(slug="cool-agent")
        )
        assert resp.status_code == 200
        assert _events(resp.text) == [
            {
                "type": "paywall",
                "data": {
                    "agent_id": str(agent.id),
                    "pricing_id": str(pricing.id),
                    "slug": "cool-agent",
                    "trial_messages": 1,
                    "session_credits": 1,
                    "daily_credits": 2,
                    "weekly_credits": 3,
                    "monthly_credits": 4,
                },
            }
        ]
        stream_service.stream_agent_response.assert_not_called()


# ---------------------------------------------------------------------------
# WebSocket pipeline (async generator)
# ---------------------------------------------------------------------------


async def _run_pipeline(db, tenant_id=None, account=None, **overrides):
    kwargs = {
        "agent_slug": "my-agent",
        "message": "hello",
        "conversation_id": None,
        "conversation_history": [],
        "attachments": None,
        "llm_config_id": None,
        "db": db,
        "tenant_id": tenant_id or uuid.uuid4(),
        "current_account": account or MagicMock(id=uuid.uuid4()),
    }
    kwargs.update(overrides)
    return [json.loads(frame) async for frame in ctl._ws_chat_pipeline(**kwargs)]


class TestWsPipeline:
    async def test_injection_blocked(self, scanner, hitl, stream_service):
        scanner.scan_comprehensive_async.return_value = dict(UNSAFE)
        frames = await _run_pipeline(AsyncMock())
        assert frames == [
            {
                "type": "error",
                "error": "Message blocked by security policy",
                "error_type": "security_violation",
                "risk_score": 0.97,
            }
        ]
        hitl.assert_not_awaited()
        stream_service.stream_agent_response.assert_not_called()

    @pytest.mark.parametrize(
        ("outcome", "expected"),
        [("approved", "Great! Proceeding with the action now."), ("weird", "Action status updated.")],
    )
    async def test_hitl_reply(self, scanner, hitl, stream_service, outcome, expected):
        hitl.return_value = outcome
        frames = await _run_pipeline(AsyncMock())
        assert frames == [{"type": "chunk", "content": expected}, {"type": "done"}]
        stream_service.stream_agent_response.assert_not_called()

    async def test_everything_fails_open_and_streams(self, scanner, hitl, stream_service):
        hitl.side_effect = RuntimeError("hitl down")
        db = AsyncMock()
        db.execute = AsyncMock(side_effect=RuntimeError("db down"))
        account = MagicMock(id=uuid.uuid4())
        frames = await _run_pipeline(db, account=account, language="de")
        # SSE framing stripped, empty frames dropped
        assert frames == [{"type": "chunk", "content": "hi"}, {"type": "done"}]
        kwargs = stream_service.stream_agent_response.call_args.kwargs
        assert kwargs["agent_name"] == "my-agent"
        assert kwargs["user_id"] == str(account.id)
        assert kwargs["language"] == "de"
        assert kwargs["billing_prechecked"] is False
        assert kwargs["db"] is db

    async def test_no_llm_config(self, scanner, hitl, stream_service):
        db = AsyncMock()
        db.execute = AsyncMock(return_value=_result(_agent(configs=[])))
        frames = await _run_pipeline(db)
        assert len(frames) == 1
        assert frames[0]["error_code"] == "NO_LLM_CONFIG"

    async def test_invalid_llm_config_id(self, scanner, hitl, stream_service):
        db = AsyncMock()
        db.execute = AsyncMock(return_value=_result(_agent()))
        frames = await _run_pipeline(db, llm_config_id="nope")
        assert frames[0]["error_code"] == "NO_LLM_CONFIG"
        stream_service.stream_agent_response.assert_not_called()

    async def test_billing_rejected(self, scanner, hitl, stream_service):
        db = AsyncMock()
        agent = _agent()
        cfg = agent.llm_configs[0]
        db.execute = AsyncMock(return_value=_result(agent))
        conv_id = str(uuid.uuid4())
        with patch(BILLING) as billing_cls:
            billing_cls.return_value.validate_chat_request = AsyncMock(return_value=_billing_error())
            frames = await _run_pipeline(db, llm_config_id=str(cfg.id), conversation_id=conv_id)
        assert frames == [{"type": "error", "error": "Out of credits", "error_code": "INSUFFICIENT_CREDITS"}]
        kwargs = billing_cls.return_value.validate_chat_request.await_args.kwargs
        assert kwargs["conversation_id"] == uuid.UUID(conv_id)
        assert kwargs["model_name"] == "gpt-4o"

    async def _paywall(self, stream_service, *, tenant_id, agent, has_access, trial_used, profile, trial_messages=0):
        db = AsyncMock()
        pricing = _pricing(trial_messages)
        db.execute = AsyncMock(side_effect=[_result(agent), _result(profile)])
        redis = MagicMock(incr=AsyncMock(return_value=trial_used), expire=AsyncMock())
        with (
            patch(BILLING) as billing_cls,
            patch(SUBS) as subs,
            patch.object(ctl, "get_redis_async", return_value=redis),
        ):
            billing_cls.return_value.validate_chat_request = AsyncMock(return_value=MagicMock(is_valid=True))
            billing_cls.return_value.agent_pricing = AsyncMock(return_value=pricing)
            subs.check_access = AsyncMock(return_value=has_access)
            frames = await _run_pipeline(db, tenant_id=tenant_id)
        return frames, redis, subs, pricing

    async def test_creator_bypasses_paywall(self, scanner, hitl, stream_service):
        tenant_id = uuid.uuid4()
        frames, redis, subs, _ = await self._paywall(
            stream_service, tenant_id=tenant_id, agent=_agent(tenant_id), has_access=False, trial_used=9, profile=None
        )
        assert frames[-1] == {"type": "done"}
        subs.check_access.assert_not_awaited()
        redis.incr.assert_not_awaited()
        assert stream_service.stream_agent_response.call_args.kwargs["billing_prechecked"] is True

    async def test_paywall_frame_when_trial_exhausted(self, scanner, hitl, stream_service):
        tenant_id, agent = uuid.uuid4(), _agent()
        frames, redis, subs, pricing = await self._paywall(
            stream_service, tenant_id=tenant_id, agent=agent, has_access=False, trial_used=1, profile=None
        )
        assert frames == [
            {
                "type": "paywall",
                "data": {
                    "agent_id": str(agent.id),
                    "pricing_id": str(pricing.id),
                    "slug": None,
                    "trial_messages": 0,
                    "session_credits": 1,
                    "daily_credits": 2,
                    "weekly_credits": 3,
                    "monthly_credits": 4,
                },
            }
        ]
        assert subs.check_access.await_args.kwargs["guest_token"] is None
        redis.incr.assert_awaited_once_with(f"trial:{agent.id}:{tenant_id}")
        redis.expire.assert_awaited_once_with(f"trial:{agent.id}:{tenant_id}", 86400)
        stream_service.stream_agent_response.assert_not_called()

    async def test_paywall_trial_remaining_streams(self, scanner, hitl, stream_service):
        frames, _, _, _ = await self._paywall(
            stream_service,
            tenant_id=uuid.uuid4(),
            agent=_agent(),
            has_access=False,
            trial_used=2,
            profile=None,
            trial_messages=5,
        )
        assert frames == [{"type": "chunk", "content": "hi"}, {"type": "done"}]


# ---------------------------------------------------------------------------
# WebSocket endpoint
# ---------------------------------------------------------------------------


@pytest.fixture
def ws_ctx():
    app = FastAPI()
    app.include_router(ctl.agents_chat_router)
    account = MagicMock(id=uuid.uuid4())
    tenant_id = uuid.uuid4()
    session = AsyncMock()

    @asynccontextmanager
    async def _session_cm():
        yield session

    auth = AsyncMock(return_value=(account, tenant_id))
    with (
        patch.object(ctl, "get_async_session_factory", return_value=_session_cm),
        patch.object(ctl, "authenticate_tenant_token", auth),
    ):
        yield TestClient(app), auth, account, tenant_id, session


class TestChatWebsocket:
    def test_first_frame_must_be_auth(self, ws_ctx):
        client, auth, *_ = ws_ctx
        with client.websocket_connect("/chat/ws") as ws:
            ws.send_json({"type": "chat"})
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_json()
        assert exc.value.code == 1008
        auth.assert_not_awaited()

    def test_malformed_auth_frame_closes(self, ws_ctx):
        client, auth, *_ = ws_ctx
        with client.websocket_connect("/chat/ws") as ws:
            ws.send_text("this is not json")
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_json()
        assert exc.value.code == 1008
        assert exc.value.reason == "Auth timeout"

    def test_bad_token_rejected(self, ws_ctx):
        client, auth, *_ = ws_ctx
        auth.side_effect = HTTPException(status_code=401, detail="nope")
        with client.websocket_connect("/chat/ws") as ws:
            ws.send_json({"type": "auth", "token": "bad"})
            assert ws.receive_json() == {"type": "auth_error", "message": "Authentication required"}
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_json()
        assert exc.value.code == 1008

    def test_chat_flow(self, ws_ctx):
        client, auth, account, tenant_id, session = ws_ctx
        captured = {}

        async def fake_pipeline(**kwargs):
            captured.update(kwargs)
            yield '{"type": "chunk", "content": "hi"}'
            yield '{"type": "done"}'

        with patch.object(ctl, "_ws_chat_pipeline", fake_pipeline), client.websocket_connect("/chat/ws") as ws:
            ws.send_json({"type": "auth", "token": "tok"})
            assert ws.receive_json() == {"type": "auth_ok"}

            # non-chat frames are ignored; validation errors are reported
            ws.send_json({"type": "ping"})
            ws.send_json({"type": "chat", "agent_slug": "", "message": "hi"})
            assert ws.receive_json() == {"type": "error", "error": "agent_slug and message are required"}
            ws.send_json({"type": "chat", "agent_slug": "a", "message": "", "attachments": []})
            assert ws.receive_json() == {"type": "error", "error": "agent_slug and message are required"}
            ws.send_json({"type": "chat", "agent_slug": "a", "message": "x" * 32001})
            assert "maximum length" in ws.receive_json()["error"]

            ws.send_json(
                {
                    "type": "chat",
                    "agent_slug": "my-agent",
                    "message": "hello",
                    "conversation_id": "c1",
                    "llm_config_id": "l1",
                    "language": 42,
                }
            )
            assert ws.receive_json() == {"type": "chunk", "content": "hi"}
            assert ws.receive_json() == {"type": "done"}

        assert captured["agent_slug"] == "my-agent"
        assert captured["message"] == "hello"
        assert captured["conversation_id"] == "c1"
        assert captured["conversation_history"] == []
        assert captured["llm_config_id"] == "l1"
        assert captured["language"] is None  # non-string language ignored
        assert captured["db"] is session
        assert captured["tenant_id"] == tenant_id
        assert captured["current_account"] is account
        # token re-validated for the chat turn in addition to the handshake
        assert auth.await_count == 2
        assert all(call.args[0] == "tok" for call in auth.await_args_list)

    def test_files_may_be_sent_without_a_message(self, ws_ctx):
        client, _auth, _account, _tenant_id, _session = ws_ctx
        captured = {}

        async def fake_pipeline(**kwargs):
            captured.update(kwargs)
            yield '{"type": "done"}'

        files = [{"file_name": "notes.md", "file_type": "text/markdown"}]
        with patch.object(ctl, "_ws_chat_pipeline", fake_pipeline), client.websocket_connect("/chat/ws") as ws:
            ws.send_json({"type": "auth", "token": "tok"})
            assert ws.receive_json() == {"type": "auth_ok"}
            ws.send_json({"type": "chat", "agent_slug": "my-agent", "message": "", "attachments": files})
            assert ws.receive_json() == {"type": "done"}

        assert captured["message"] == ""
        assert captured["attachments"] == files

    def test_token_revoked_between_turns(self, ws_ctx):
        client, auth, account, tenant_id, _ = ws_ctx
        auth.side_effect = [(account, tenant_id), HTTPException(status_code=401, detail="expired")]
        with client.websocket_connect("/chat/ws") as ws:
            ws.send_json({"type": "auth", "token": "tok"})
            assert ws.receive_json() == {"type": "auth_ok"}
            ws.send_json({"type": "chat", "agent_slug": "a", "message": "hi"})
            assert ws.receive_json() == {"type": "auth_error", "message": "Authentication required"}
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_json()
        assert exc.value.code == 1008

    def test_pipeline_failure_reports_stream_failed(self, ws_ctx):
        client, *_ = ws_ctx

        async def broken_pipeline(**_kwargs):
            yield '{"type": "start"}'
            raise RuntimeError("llm exploded")

        with patch.object(ctl, "_ws_chat_pipeline", broken_pipeline), client.websocket_connect("/chat/ws") as ws:
            ws.send_json({"type": "auth", "token": "tok"})
            assert ws.receive_json() == {"type": "auth_ok"}
            ws.send_json({"type": "chat", "agent_slug": "a", "message": "hi"})
            assert ws.receive_json() == {"type": "start"}
            assert ws.receive_json() == {"type": "error", "error": "Stream failed"}

    def test_malformed_frame_after_auth_ends_loop(self, ws_ctx):
        client, auth, *_ = ws_ctx
        pipeline = MagicMock()
        with patch.object(ctl, "_ws_chat_pipeline", pipeline), client.websocket_connect("/chat/ws") as ws:
            ws.send_json({"type": "auth", "token": "tok"})
            assert ws.receive_json() == {"type": "auth_ok"}
            ws.send_text("not json")
            # the receive loop has ended, so this turn must never be processed
            ws.send_json({"type": "chat", "agent_slug": "a", "message": "hi"})
        pipeline.assert_not_called()
        assert auth.await_count == 1
