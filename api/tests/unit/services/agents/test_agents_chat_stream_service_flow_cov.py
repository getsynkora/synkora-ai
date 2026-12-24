"""Unit tests for the main ChatStreamService.stream_agent_response flow (every collaborator mocked)."""

import asyncio
import json
import uuid
from contextlib import ExitStack, contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents import chat_stream_service as mod
from src.services.agents.chat_stream_service import ChatStreamService
from src.services.agents.llm_client import LLMProviderError
from src.services.billing.quota_service import ReserveResult
from src.services.performance.circuit_breaker import CircuitState

TENANT_ID = uuid.uuid4()
AGENT_ID = uuid.uuid4()
CONV_ID = uuid.uuid4()
USER_ID = uuid.uuid4()
DENIED = "Conversation not found or access denied"


def _payload(event: str) -> dict:
    return json.loads(event[len("data: ") :])


def _chunk(text: str) -> str:
    return f"data: {json.dumps({'type': 'chunk', 'content': text})}\n\n"


def _session():
    session = MagicMock()
    session.close = AsyncMock()
    session.execute = AsyncMock()
    return session


def _factory(session):
    """A session factory usable both as ``factory()`` and ``async with factory() as s``."""
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=session)


def _db_agent(**kw):
    defaults = {
        "id": AGENT_ID,
        "tenant_id": TENANT_ID,
        "agent_name": "Helper",
        "slug": "helper",
        "agent_type": "llm",
        "agent_metadata": {},
        "tools_config": None,
        "quota_pool": "chat",
        "observability_config": None,
        "routing_mode": "fixed",
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


def _agent(model="gpt-4o", provider="openai"):
    llm_client = MagicMock()
    llm_client.provider = provider
    llm_client.config = SimpleNamespace(model_name=model, max_tokens=1000, temperature=0.1)
    return SimpleNamespace(llm_client=llm_client, current_trace_id="trace-1")


def _load_result(**kw):
    defaults = {
        "error": None,
        "db_agent": _db_agent(),
        "agent": _agent(),
        "is_workflow": False,
        "cache_hit": True,
        "loading_time": 0.01,
        "fallback_config_ids": [],
        "allowed_tool_names": None,
        "jev_client": None,
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


def _stream_of(*events, error=None):
    """Build a replacement for _stream_with_tools/_stream_without_tools that records text into state."""

    def factory(**kwargs):
        async def gen():
            for event in events:
                kwargs["state"].assistant_chunks.append(_payload(event).get("content", ""))
                yield event
            if error:
                raise error

        return gen()

    return MagicMock(side_effect=factory)


class Harness:
    def __init__(self, load_result=None, reserve=ReserveResult.RESERVED, tools=("tool1",)):
        self.load_result = load_result or _load_result()
        self.registry = MagicMock()
        self.registry.fork.return_value = self.registry
        self.registry.register_platform_tools_for_agent.return_value = []
        self.loader = MagicMock()
        self.loader.load_agent = AsyncMock(return_value=self.load_result)
        self.chat = MagicMock()
        self.user_message = SimpleNamespace(id=uuid.uuid4())
        self.assistant_message = SimpleNamespace(id=uuid.uuid4())
        self.chat.save_user_message = AsyncMock(return_value=self.user_message)
        self.chat.save_assistant_message = AsyncMock(return_value=self.assistant_message)
        self.chat.mark_message_failed = AsyncMock()
        self.chat.update_agent_stats = AsyncMock()
        self.service = ChatStreamService(self.loader, self.chat, tool_registry=self.registry)
        self.service._load_agent_resources = AsyncMock(return_value=([], [], []))
        self.service._queue_url_crawl_tasks = AsyncMock(return_value="")
        self.service._retrieve_rag_context = AsyncMock(return_value=("", []))
        self.service._build_prompt = AsyncMock(return_value=("SYSTEM", [{"role": "user", "content": "hello there"}]))
        self.service._select_tools = MagicMock(return_value=(list(tools), list(tools)))
        self.service._create_trace = MagicMock(return_value="trace-1")
        self.service._stream_with_tools = _stream_of(_chunk("Hi"), _chunk(" there"))
        self.service._stream_without_tools = _stream_of(_chunk("Plain"))
        self.db = _session()
        self.managed_session = _session()
        self.quota = MagicMock()
        self.quota.reserve = AsyncMock(return_value=reserve)
        self.quota.release = AsyncMock()
        self.lease = MagicMock()
        self.lease.release = AsyncMock()
        self.registry_exec = MagicMock()
        self.registry_exec.register = AsyncMock(return_value="exec-1")
        self.registry_exec.append_event = AsyncMock()
        self.registry_exec.update_status = AsyncMock()
        self.guard = SimpleNamespace(
            should_block=False, should_warn=False, message="", remaining_tokens=10, remaining_percentage=0.5
        )
        self.paused = AsyncMock(return_value=False)
        self.billing = AsyncMock(return_value=None)
        self.outputs = MagicMock()
        self.outputs.send_outputs = AsyncMock()
        self.fire_user = MagicMock()
        self.fire_assistant = MagicMock()
        self.history_loader = AsyncMock(return_value=None)
        self.secret_scan = MagicMock(
            side_effect=lambda message, agent_id=None: SimpleNamespace(
                blocked=False, has_findings=False, content=message
            )
        )
        self.circuit = SimpleNamespace(state=CircuitState.CLOSED)

    @contextmanager
    def patched(self):
        with ExitStack() as stack:
            p = stack.enter_context
            p(patch.object(mod, "_chat_paused", self.paused))
            p(patch.object(mod, "_billing_refusal", self.billing))
            p(patch.object(mod, "QuotaService", return_value=self.quota))
            self.session_factory = _factory(self.managed_session)
            p(patch.object(mod, "get_async_session_factory", return_value=self.session_factory))
            p(patch.object(mod, "_scan_secrets", self.secret_scan))
            p(
                patch.object(
                    mod, "get_context_guard", return_value=MagicMock(evaluate=MagicMock(return_value=self.guard))
                )
            )
            p(patch("src.services.agents.run_admission.acquire_run_lease", AsyncMock(return_value=self.lease)))
            p(patch("src.services.agents.execution_registry.execution_registry", self.registry_exec))
            p(patch("src.services.performance.circuit_breaker.get_circuit_breaker", return_value=self.circuit))
            p(patch("src.services.agents.agent_trace_service.fire_user_message", self.fire_user))
            p(patch("src.services.agents.agent_trace_service.fire_assistant_message", self.fire_assistant))
            p(patch("src.services.eval.outcome_service.infer_outcome", AsyncMock(return_value=None)))
            p(patch("src.services.agent_output_service.AgentOutputService", return_value=self.outputs))
            p(
                patch(
                    "src.services.conversation_service.ConversationService.get_conversation_history_cached",
                    self.history_loader,
                )
            )
            yield self

    async def run(self, message="hello there", conversation_id=None, managed=False, **kw):
        kw.setdefault("tenant_id", TENANT_ID)
        with self.patched():
            events = [
                _payload(e)
                async for e in self.service.stream_agent_response(
                    "helper", message, None, conversation_id, None, None, db=None if managed else self.db, **kw
                )
            ]
            # let fire-and-forget tasks (outcome inference) finish inside the patched context
            await asyncio.sleep(0)
        return events

    def conversation(self, account_id=None, agent_id=AGENT_ID):
        """A conversation of the agent being run; the same result also answers the agent lookup (``first``)."""
        conv = SimpleNamespace(account_id=account_id, agent_id=agent_id, name="Chat", status="ACTIVE")
        self.db.execute.return_value = MagicMock(
            scalar_one_or_none=MagicMock(return_value=conv),
            first=MagicMock(return_value=SimpleNamespace(id=AGENT_ID, created_by=None)),
        )
        return conv


def _types(events):
    return [e["type"] for e in events]


class TestHappyPath:
    async def test_chat_without_conversation(self):
        h = Harness()
        events = await h.run()
        assert _types(events) == ["start", "chunk", "chunk", "done"]
        assert events[-1]["metadata"]["tool_count"] == 1
        assert events[-1]["metadata"]["routed_model"] == "gpt-4o"
        assert events[-1]["metadata"]["jev_filtered"] is False
        assert events[-1]["metadata"]["conversation_id"] is None
        h.chat.save_user_message.assert_not_awaited()
        h.chat.save_assistant_message.assert_not_awaited()
        assert h.loader.load_agent.await_args.kwargs["tenant_id"] == str(TENANT_ID)
        assert h.loader.load_agent.await_args.kwargs["query"] == "hello there"
        h.quota.reserve.assert_awaited_once()
        assert h.quota.reserve.await_args.kwargs["pool_key"] == "chat"
        # the reserved unit was used, so it is not handed back
        h.quota.release.assert_not_awaited()
        h.lease.release.assert_awaited_once()
        h.registry_exec.register.assert_awaited_once()
        assert h.registry_exec.update_status.await_args.kwargs["status"] == "complete"
        tracked = [c.args[1]["type"] for c in h.registry_exec.append_event.await_args_list]
        assert tracked == ["start", "done"]
        stream_kwargs = h.service._stream_with_tools.call_args.kwargs
        assert stream_kwargs["tool_names"] == ["tool1"]
        assert stream_kwargs["prompt"] == "SYSTEM"
        assert stream_kwargs["caller_tenant_id"] == TENANT_ID
        assert stream_kwargs["shared_state"]["session_type"] == "chat"
        h.registry.fork.assert_called_once_with()

    async def test_conversation_reply_is_saved_and_billed(self):
        h = Harness()
        h.load_result.db_agent.observability_config = {"show_satisfaction_prompt": True}
        conv = h.conversation()
        h.history_loader.return_value = [{"role": "user", "content": "earlier"}]
        events = await h.run(
            conversation_id=str(CONV_ID),
            user_message_metadata={"channel": "C1"},
            page_context={"url": "/pricing"},
        )
        assert _types(events) == ["start", "chunk", "chunk", "done", "satisfaction_prompt"]
        assert events[-1]["conversation_id"] == str(CONV_ID)
        assert conv.name == "Chat"
        save_user = h.chat.save_user_message.await_args.kwargs
        assert save_user["conversation_id"] == CONV_ID
        assert save_user["metadata"] == {"channel": "C1", "page_context": {"url": "/pricing"}}
        assert h.loader.load_agent.await_args.kwargs["conversation_history"] == [{"role": "user", "content": "earlier"}]
        assert h.quota.reserve.await_args.kwargs["idempotency_key"] == f"msg_{h.user_message.id}"
        save_assistant = h.chat.save_assistant_message.await_args.kwargs
        assert save_assistant["content"] == "Hi there"
        assert save_assistant["conversation_id"] == CONV_ID
        assert save_assistant["db"] is h.db
        deduction = h.chat.queue_credit_deduction.call_args.kwargs
        assert deduction["message_id"] == h.assistant_message.id
        assert deduction["quota_key"] == f"msg_{h.user_message.id}"
        assert deduction["model"] == "gpt-4o"
        assert deduction["content"] == "Hi there"
        h.chat.update_agent_stats.assert_awaited_once_with(agent=h.load_result.db_agent, success=True, db=h.db)
        outputs = h.outputs.send_outputs.await_args.kwargs
        assert outputs["agent_response"] == "Hi there"
        assert outputs["trigger_type"] == "chat"
        h.fire_user.assert_called_once()
        assert h.fire_user.call_args.kwargs["conversation_name"] == "Chat"
        assert h.fire_assistant.call_args.kwargs["content_preview"] == "Hi there"
        assert h.fire_assistant.call_args.kwargs["message_id"] == h.assistant_message.id
        assert h.service._stream_with_tools.call_args.kwargs["user_message_id"] == h.user_message.id
        assert h.service._stream_with_tools.call_args.kwargs["shared_state"]["conversation_id"] == str(CONV_ID)

    async def test_scheduler_runs_skip_output_delivery(self):
        h = Harness()
        h.conversation()
        h.history_loader.side_effect = RuntimeError("cache down")
        events = await h.run(conversation_id=str(CONV_ID), trigger_source="scheduler", trust_provided_history=False)
        assert _types(events)[-1] == "done"
        h.outputs.send_outputs.assert_not_awaited()
        h.chat.update_agent_stats.assert_awaited_once()

    async def test_output_delivery_failure_does_not_break_the_reply(self):
        h = Harness()
        h.conversation()
        h.outputs.send_outputs.side_effect = RuntimeError("smtp down")
        events = await h.run(conversation_id=str(CONV_ID), trust_provided_history=True)
        assert _types(events) == ["start", "chunk", "chunk", "done"]
        h.history_loader.assert_not_awaited()

    async def test_managed_session_is_closed_and_fresh_sessions_used_afterwards(self):
        h = Harness()
        h.managed_session.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=None))
        events = await h.run(conversation_id=str(CONV_ID), managed=True)
        assert _types(events) == ["start", "chunk", "chunk", "done"]
        assert h.service._stream_with_tools.call_args.kwargs["db"] is None
        assert h.chat.save_assistant_message.await_args.kwargs["db"] is h.managed_session
        assert h.managed_session.close.await_count >= 3

    async def test_without_tools_uses_plain_stream(self):
        h = Harness(tools=())
        events = await h.run()
        assert _types(events) == ["start", "chunk", "done"]
        assert events[1]["content"] == "Plain"
        h.service._stream_with_tools.assert_not_called()
        kwargs = h.service._stream_without_tools.call_args.kwargs
        assert kwargs["system_prompt"] == "SYSTEM"
        assert kwargs["agent_name"] == "helper"

    async def test_urls_in_a_message_are_not_crawled_into_the_knowledge_base_by_default(self):
        """SECURITY: a widget visitor, public link, channel bot or API caller must not be able to add pages to a
        workspace's knowledge base by naming a URL."""
        h = Harness()
        kb = SimpleNamespace(knowledge_base_id=1)
        h.service._load_agent_resources.return_value = ([kb], [], [])
        await h.run(message="see https://example.com/page")
        h.service._queue_url_crawl_tasks.assert_awaited_once()
        assert h.service._queue_url_crawl_tasks.await_args.args[2] == []

    async def test_urls_are_crawled_when_the_caller_vouches_for_a_workspace_member(self):
        h = Harness()
        kb = SimpleNamespace(knowledge_base_id=1)
        h.service._load_agent_resources.return_value = ([kb], [], [])
        await h.run(message="see https://example.com/page", crawl_message_urls=True)
        assert h.service._queue_url_crawl_tasks.await_args.args[2] == [kb]

    async def test_attachments_rag_and_url_notice_feed_the_prompt(self):
        h = Harness()
        kb = SimpleNamespace(knowledge_base_id=1)
        h.service._load_agent_resources.return_value = ([kb], [], ["mcp_tool"])
        h.service._queue_url_crawl_tasks.return_value = "[System: crawl queued]"
        h.service._retrieve_rag_context.return_value = ("CONTEXT", [{"title": "Doc"}])
        h.registry.register_platform_tools_for_agent.return_value = ["platform_list_agents"]
        attachments = [{"filename": "a.txt", "content": "file body"}]
        with h.patched(), patch.object(mod, "format_attachment_context", return_value="[Attachment a.txt]"):
            events = [
                _payload(e)
                async for e in h.service.stream_agent_response(
                    "helper", "what does the doc say?", None, None, attachments, None, db=h.db, tenant_id=TENANT_ID
                )
            ]
        assert _types(events) == ["start", "status", "status", "chunk", "chunk", "done"]
        assert "1 attachment" in events[1]["content"]
        assert "Searching knowledge bases" in events[2]["content"]
        assert events[-1]["sources"] == [{"title": "Doc"}]
        assert h.service._retrieve_rag_context.await_args.kwargs["should_perform_rag"]
        prompt_kwargs = h.service._build_prompt.await_args.kwargs
        assert prompt_kwargs["attachment_context"] == "[Attachment a.txt]\n\n[System: crawl queued]"
        assert prompt_kwargs["context_text"] == "CONTEXT"
        assert sorted(h.service._select_tools.call_args.args[3]) == ["mcp_tool", "platform_list_agents"]

    async def test_pictures_among_the_attachments_ride_on_the_message(self):
        h = Harness()
        h.conversation()
        attachments = [{"file_name": "p.jpg", "file_type": "image/jpeg", "s3_key": "k"}]
        picture = {"mime_type": "image/jpeg", "data": "QQ=="}
        with h.patched(), patch.object(mod, "load_pictures", new=AsyncMock(return_value=[picture])) as load:
            events = [
                _payload(e)
                async for e in h.service.stream_agent_response(
                    "helper", "what is this?", None, str(CONV_ID), attachments, None, db=h.db, tenant_id=TENANT_ID
                )
            ]
        assert _types(events)[-1] == "done"
        # read only from the agent's workspace and this conversation's own folder
        load.assert_awaited_once_with(attachments, TENANT_ID, CONV_ID)
        assert h.service._build_prompt.await_args.kwargs["pictures"] == [picture]

    async def test_a_message_without_attachments_reads_no_pictures(self):
        h = Harness()
        with patch.object(mod, "load_pictures", new=AsyncMock()) as load:
            await h.run()
        load.assert_not_awaited()
        assert h.service._build_prompt.await_args.kwargs["pictures"] == []

    async def test_hitl_config_handoff_and_pending_approval(self):
        db_agent = _db_agent(tools_config={"chat_hitl": {"enabled": True, "mode": "explicit", "tools": ["send"]}})
        h = Harness(load_result=_load_result(db_agent=db_agent))
        shared_state = {
            "handoff_initiated": {"reason": "needs a human", "conversation_id": "c-9"},
            "chat_approval_pending": {"approval_id": "ap-1", "tool_name": "send"},
            "billing_run_id": "run-77",
        }
        events = await h.run(shared_state=shared_state)
        assert _types(events) == ["start", "chunk", "chunk", "handoff_initiated", "approval_required", "done"]
        # the internal note for the support agent never reaches the end user's chat
        assert events[3]["summary"] == ""
        assert "needs a human" not in str(events)
        assert events[4]["approval_id"] == "ap-1"
        approval = shared_state["approval_config"]
        assert approval["require_approval"] is True
        assert approval["approval_mode"] == "explicit"
        assert approval["require_approval_tools"] == ["send"]
        assert approval["agent_id"] == str(AGENT_ID)
        assert approval["task_id"] is None
        assert approval["approval_timeout_minutes"] == 60

    async def test_context_warning_is_surfaced(self):
        h = Harness()
        h.guard.should_warn = True
        events = await h.run()
        assert _types(events) == ["start", "status", "chunk", "chunk", "done"]
        assert events[1]["content"] == "Context usage: 50% remaining"

    async def test_jev_tool_filter_is_applied(self):
        jev_client = object()
        h = Harness(load_result=_load_result(allowed_tool_names={"tool1"}, jev_client=jev_client))
        h.service._load_agent_resources.return_value = ([], [], ["mcp_tool"])
        events = await h.run()
        assert events[-1]["metadata"]["jev_filtered"] is True
        allowed = h.service._select_tools.call_args.kwargs["allowed_names"]
        assert {"tool1", "mcp_tool"} <= allowed
        assert h.service._stream_with_tools.call_args.kwargs["shared_state"]["_jev_client"] is jev_client

    async def test_secret_findings_are_redacted_before_processing(self):
        h = Harness()
        h.secret_scan.side_effect = lambda message, agent_id=None: SimpleNamespace(
            blocked=False, has_findings=True, content="my key is [REDACTED]"
        )
        await h.run(message="my key is sk-123")
        assert h.loader.load_agent.await_args.kwargs["query"] == "my key is [REDACTED]"

    async def test_quota_service_failure_does_not_block_chat(self):
        h = Harness()
        h.quota.reserve.side_effect = RuntimeError("redis down")
        h.registry_exec.register.side_effect = RuntimeError("registry down")
        events = await h.run()
        assert _types(events) == ["start", "chunk", "chunk", "done"]
        h.registry_exec.append_event.assert_not_awaited()

    async def test_runs_without_conversation_are_charged_credits(self):
        h = Harness(reserve=ReserveResult.NOT_METERED)
        with (
            patch.object(mod.settings, "bill_runs_without_conversation", True, create=True),
            patch.object(mod, "_queue_run_credit_deduction") as deduct,
        ):
            events = await h.run(trigger_source="webhook")
        assert _types(events)[-1] == "done"
        run = deduct.call_args.args[0]
        assert run.credit_metered is True
        assert run.agent_id == AGENT_ID
        assert run.trigger_source == "webhook"
        assert run.model_name == "gpt-4o"
        assert run.reserved_key is None
        h.quota.release.assert_not_awaited()

    async def test_request_scoped_mcp_connections_are_closed(self):
        h = Harness()
        connections = MagicMock()
        connections.close = AsyncMock()
        with patch("src.services.mcp.mcp_client.RequestMCPClients", return_value=connections):
            await h.run(shared_state={"mcp_user_token": "tok"})
        connections.close.assert_awaited_once()


class TestRefusals:
    async def test_user_owned_conversation_requires_user(self):
        h = Harness()
        h.conversation(account_id=USER_ID)
        events = await h.run(conversation_id=str(CONV_ID))
        assert events == [{"type": "error", "error": DENIED}]
        h.loader.load_agent.assert_not_awaited()

    async def test_other_users_conversation_is_denied(self):
        h = Harness()
        h.conversation(account_id=USER_ID)
        events = await h.run(conversation_id=str(CONV_ID), user_id=str(uuid.uuid4()))
        assert events == [{"type": "error", "error": DENIED}]

    async def test_malformed_user_id_is_denied(self):
        h = Harness()
        h.conversation(account_id=USER_ID)
        events = await h.run(conversation_id=str(CONV_ID), user_id="not-a-uuid")
        assert events == [{"type": "error", "error": DENIED}]

    async def test_conversation_of_foreign_agent_is_denied(self):
        h = Harness()
        conv = SimpleNamespace(account_id=USER_ID, agent_id=uuid.uuid4(), name="Chat", status="ACTIVE")
        h.db.execute.side_effect = [
            MagicMock(scalar_one_or_none=MagicMock(return_value=conv)),
            # the agent being run is not the conversation's agent
            MagicMock(first=MagicMock(return_value=SimpleNamespace(id=AGENT_ID, created_by=None))),
        ]
        events = await h.run(conversation_id=str(CONV_ID), user_id=str(USER_ID))
        assert events == [{"type": "error", "error": DENIED}]
        assert h.db.execute.await_count == 2

    async def test_blocked_secret_scan(self):
        h = Harness()
        h.secret_scan.side_effect = lambda message, agent_id=None: SimpleNamespace(
            blocked=True, has_findings=True, content=message
        )
        events = await h.run()
        assert events == [{"type": "error", "error": "Message content failed security validation"}]
        h.loader.load_agent.assert_not_awaited()

    async def test_channel_prompt_injection_is_blocked(self):
        h = Harness()
        scan = AsyncMock(return_value={"is_safe": False, "risk_score": 0.9, "threat_level": "high"})
        target = "src.services.security.advanced_prompt_scanner.advanced_prompt_scanner.scan_comprehensive_async"
        with patch(target, scan):
            events = await h.run(trigger_source="slack")
        assert _types(events) == ["error"]
        assert "security filter" in events[0]["error"]
        scan.assert_awaited_once_with(text="hello there", context="slack_channel")
        h.loader.load_agent.assert_not_awaited()

    async def test_safe_channel_message_proceeds(self):
        h = Harness()
        scan = AsyncMock(return_value={"is_safe": True})
        target = "src.services.security.advanced_prompt_scanner.advanced_prompt_scanner.scan_comprehensive_async"
        with patch(target, scan):
            events = await h.run(trigger_source="telegram")
        assert _types(events)[-1] == "done"

    async def test_billing_refusal_fails_the_saved_message(self):
        h = Harness()
        h.conversation()
        h.billing.return_value = SimpleNamespace(
            error_code=SimpleNamespace(value="INSUFFICIENT_CREDITS"), message="Add credits", details=None
        )
        events = await h.run(conversation_id=str(CONV_ID))
        assert events == [
            {"type": "error", "error": "Add credits", "error_code": "INSUFFICIENT_CREDITS", "details": {}}
        ]
        h.chat.mark_message_failed.assert_awaited_once_with(
            message=h.user_message, error="insufficient_credits", db=h.db
        )
        h.quota.reserve.assert_not_awaited()

    async def test_caller_prechecked_run_only_reserves_credits(self):
        h = Harness()
        await h.run(billing_prechecked=True)
        # The gate is still called (it reserves the run's credits) but told the other checks already ran
        h.billing.assert_awaited_once()
        assert h.billing.await_args.kwargs["prechecked"] is True

    async def test_exhausted_quota_uses_billing_message(self):
        h = Harness(reserve=ReserveResult.EXHAUSTED)
        h.conversation()
        error = SimpleNamespace(
            message="Plan limit reached", error_code=SimpleNamespace(value="QUOTA_EXCEEDED"), details={"limit": 100}
        )
        billing = MagicMock()
        billing.validate_quota = AsyncMock(return_value=SimpleNamespace(error=error))
        with patch("src.services.billing.chat_billing_service.ChatBillingService", return_value=billing):
            events = await h.run(conversation_id=str(CONV_ID))
        assert events == [
            {"type": "error", "error": "Plan limit reached", "error_code": "QUOTA_EXCEEDED", "details": {"limit": 100}}
        ]
        billing.validate_quota.assert_awaited_once_with(TENANT_ID, "chat")
        h.chat.mark_message_failed.assert_awaited_once_with(message=h.user_message, error="quota_exceeded", db=h.db)
        h.service._stream_with_tools.assert_not_called()

    async def test_exhausted_quota_default_message(self):
        h = Harness(reserve=ReserveResult.UNASSIGNED)
        billing = MagicMock()
        billing.validate_quota = AsyncMock(return_value=None)
        with patch("src.services.billing.chat_billing_service.ChatBillingService", return_value=billing):
            events = await h.run()
        assert events[0]["error"] == "You've used all the messages included in your plan this month."
        assert events[0]["error_code"] == "QUOTA_EXCEEDED"

    async def test_inactive_subscription(self):
        h = Harness(reserve=ReserveResult.INACTIVE)
        events = await h.run()
        assert _types(events) == ["error"]
        assert "subscription is not active" in events[0]["error"]
        assert events[0]["error_code"] == "SUBSCRIPTION_INACTIVE"

    async def test_context_window_exhausted(self):
        h = Harness()
        h.guard.should_block = True
        events = await h.run()
        assert _types(events) == ["start", "error"]
        assert events[1]["error"].startswith("Context limit reached: 10 tokens remaining.")
        h.service._stream_with_tools.assert_not_called()
        # nothing was delivered, so the reserved plan unit is handed back
        h.quota.release.assert_awaited_once()

    async def test_quota_release_and_lease_failures_are_tolerated(self):
        h = Harness()
        h.guard.should_block = True
        h.quota.release.side_effect = RuntimeError("redis down")
        h.lease.release.side_effect = RuntimeError("redis down")
        events = await h.run()
        assert _types(events) == ["start", "error"]
        h.lease.release.assert_awaited_once()


class TestSpecialAgents:
    async def test_workflow_agents_are_delegated(self):
        h = Harness(load_result=_load_result(is_workflow=True, agent=None))

        async def workflow(**kwargs):
            await kwargs["track"]({"type": "workflow"})
            yield _chunk("workflow output")

        h.service._stream_workflow_agent = MagicMock(side_effect=workflow)
        events = await h.run(trigger_source="api")
        assert events == [{"type": "chunk", "content": "workflow output"}]
        kwargs = h.service._stream_workflow_agent.call_args.kwargs
        assert kwargs["agent_name"] == "helper"
        assert kwargs["trigger_source"] == "api"
        h.registry_exec.append_event.assert_awaited_once_with("exec-1", {"type": "workflow"})
        h.service._stream_with_tools.assert_not_called()

    async def test_claude_code_agents_are_delegated(self):
        h = Harness(load_result=_load_result(db_agent=_db_agent(agent_type="Claude_Code")))

        async def claude(**kwargs):
            yield _chunk("claude output")

        h.service._stream_claude_code_agent = MagicMock(side_effect=claude)
        events = await h.run(user_id=str(USER_ID))
        assert events == [{"type": "chunk", "content": "claude output"}]
        assert h.service._stream_claude_code_agent.call_args.kwargs["user_id"] == str(USER_ID)

    async def test_tracking_failures_never_break_the_stream(self):
        h = Harness()
        h.registry_exec.append_event.side_effect = RuntimeError("registry down")
        h.registry_exec.update_status.side_effect = RuntimeError("registry down")
        events = await h.run()
        assert _types(events) == ["start", "chunk", "chunk", "done"]


class TestFallbackAndErrors:
    def _provider_error(self):
        return LLMProviderError("provider failed", provider="openai", original_error=RuntimeError("503"))

    async def test_falls_back_to_next_config_before_any_content(self):
        fallback_agent = _agent(model="claude-haiku", provider="anthropic")
        h = Harness(load_result=_load_result(fallback_config_ids=["cfg-missing", "cfg-2"]))
        h.loader.load_agent.side_effect = [
            h.load_result,
            SimpleNamespace(error="config disabled", agent=None),
            SimpleNamespace(error=None, agent=fallback_agent),
        ]
        calls = []

        def stream(**kwargs):
            calls.append(kwargs["agent"])

            async def gen():
                if len(calls) == 1:
                    raise self._provider_error()
                kwargs["state"].assistant_chunks.append("Recovered")
                yield _chunk("Recovered")

            return gen()

        h.service._stream_with_tools = MagicMock(side_effect=stream)
        events = await h.run()
        assert _types(events) == ["start", "chunk", "done"]
        assert events[-1]["metadata"]["routed_model"] == "claude-haiku"
        assert calls == [h.load_result.agent, fallback_agent]
        assert [c.kwargs["llm_config_id"] for c in h.loader.load_agent.await_args_list] == [
            None,
            "cfg-missing",
            "cfg-2",
        ]

    async def test_fallback_with_managed_session(self):
        fallback_agent = _agent(model="claude-haiku", provider="anthropic")
        h = Harness(load_result=_load_result(fallback_config_ids=["cfg-2"]))
        h.loader.load_agent.side_effect = [h.load_result, SimpleNamespace(error=None, agent=fallback_agent)]
        h.circuit.state = CircuitState.OPEN
        events = await h.run(managed=True)
        assert _types(events) == ["start", "chunk", "chunk", "done"]
        # the open circuit skipped the primary model entirely
        assert h.service._stream_with_tools.call_count == 1
        assert h.service._stream_with_tools.call_args.kwargs["agent"] is fallback_agent
        assert h.loader.load_agent.await_args_list[1].kwargs["db"] is h.managed_session

    async def test_all_configs_exhausted(self):
        h = Harness()
        h.conversation()
        h.service._stream_with_tools = _stream_of(error=self._provider_error())
        events = await h.run(conversation_id=str(CONV_ID))
        assert _types(events) == ["start", "error"]
        assert h.registry_exec.update_status.await_args.kwargs["status"] == "error"
        assert h.chat.mark_message_failed.await_args.kwargs["message"] is h.user_message
        h.chat.update_agent_stats.assert_awaited_once_with(agent=h.load_result.db_agent, success=False, db=h.db)
        h.chat.save_assistant_message.assert_not_awaited()
        h.quota.release.assert_awaited_once()

    async def test_provider_failure_after_content_is_not_retried(self):
        h = Harness(load_result=_load_result(fallback_config_ids=["cfg-2"]))
        h.service._stream_with_tools = _stream_of(_chunk("partial"), error=self._provider_error())
        events = await h.run()
        assert _types(events) == ["start", "chunk", "error"]
        assert h.loader.load_agent.await_count == 1
        # content already reached the client, so the plan unit stays used
        h.quota.release.assert_not_awaited()

    async def test_unexpected_error_with_managed_session(self):
        h = Harness()
        h.service._build_prompt.side_effect = RuntimeError("prompt builder crashed")
        h.registry_exec.update_status.side_effect = RuntimeError("registry down")
        events = await h.run(managed=True)
        assert _types(events) == ["start", "error"]
        h.chat.update_agent_stats.assert_awaited_once_with(
            agent=h.load_result.db_agent, success=False, db=h.managed_session
        )
        h.managed_session.close.assert_awaited()

    async def test_unsaved_answer_is_reported_as_error(self):
        h = Harness()
        h.conversation()
        h.chat.save_assistant_message.return_value = None
        events = await h.run(conversation_id=str(CONV_ID))
        assert _types(events) == ["start", "chunk", "chunk", "error"]
        h.chat.queue_credit_deduction.assert_not_called()

    async def test_post_completion_failure_keeps_the_answer(self):
        h = Harness()
        h.conversation()
        h.chat.update_agent_stats.side_effect = RuntimeError("stats table locked")
        events = await h.run(conversation_id=str(CONV_ID))
        assert _types(events) == ["start", "chunk", "chunk", "done"]
        h.chat.mark_message_failed.assert_not_awaited()
        h.chat.queue_credit_deduction.assert_called_once()

    async def test_session_close_failure_during_cleanup_is_tolerated(self):
        h = Harness(load_result=_load_result(error="Agent helper not found in database"))
        h.managed_session.close.side_effect = RuntimeError("already closed")
        events = await h.run(managed=True)
        assert events == [{"type": "error", "error": "Agent helper not found in database"}]
        h.managed_session.close.assert_awaited_once()


class _Executor:
    def __init__(self, events, result=None, error=None):
        self.events = events
        self.result = result if result is not None else {"state": {}, "execution_log": [], "status": "completed"}
        self.error = error
        self.kwargs = None

    async def execute(self, **kwargs):
        self.kwargs = kwargs
        for event_type, data in self.events:
            await kwargs["event_callback"](event_type, data)
        if self.error:
            raise self.error
        return self.result


class TestWorkflowAgent:
    def _service(self):
        chat = MagicMock()
        chat.save_assistant_message = AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4()))
        chat.update_agent_stats = AsyncMock()
        sanitizer = MagicMock()
        sanitizer.sanitize.side_effect = lambda text, context=None: SimpleNamespace(
            sanitized_content=text.replace("sk-secret", "[REDACTED]"),
            detections=["key"] if "sk-secret" in text else [],
            action_taken="redacted",
        )
        return ChatStreamService(MagicMock(), chat, tool_registry=MagicMock(), output_sanitizer=sanitizer), chat

    def _db(self, sub_agents):
        db = MagicMock()
        result = MagicMock()
        result.scalars.return_value.all.return_value = sub_agents
        db.execute = AsyncMock(return_value=result)
        return db

    async def _run(self, service, db, executor, conversation_uuid=None, track=None, trigger_source="chat"):
        db_agent = _db_agent(workflow_type="sequential")
        state = mod.StreamState(assistant_chunks=[], chart_data=[])
        outputs = MagicMock()
        outputs.send_outputs = AsyncMock()
        with (
            patch("src.services.agents.workflows.WorkflowFactory.create_executor", return_value=executor) as create,
            patch("src.services.agent_output_service.AgentOutputService", return_value=outputs),
        ):
            events = [
                _payload(e)
                async for e in service._stream_workflow_agent(
                    agent_name="flow",
                    message="summarise the report",
                    conversation_id=str(conversation_uuid) if conversation_uuid else None,
                    conversation_uuid=conversation_uuid,
                    db_agent=db_agent,
                    db=db,
                    state=state,
                    track=track,
                    trigger_source=trigger_source,
                )
            ]
        self.create = create
        self.outputs = outputs
        self.db_agent = db_agent
        return events, state

    async def test_no_sub_agents(self):
        service, _ = self._service()
        events, _ = await self._run(service, self._db([]), _Executor([]))
        assert events == [{"type": "error", "error": "Workflow agent 'flow' has no sub-agents configured"}]
        self.create.assert_not_called()

    async def test_executor_cannot_be_created(self):
        service, _ = self._service()
        events, _ = await self._run(service, self._db([object()]), None)
        assert events == [{"type": "error", "error": "Failed to create workflow executor for agent 'flow'"}]

    async def test_sub_agent_events_are_streamed_and_saved(self):
        service, chat = self._service()
        sub_agents = [object(), object()]
        db = self._db(sub_agents)
        executor = _Executor(
            [
                ("start", {"agent_name": "Researcher", "sub_agent_id": "s1", "input_preview": "summarise"}),
                ("first_token", {"agent_name": "Researcher"}),
                ("first_token", {"agent_name": "Researcher"}),
                ("chunk", {"agent_name": "Researcher", "content": "Key is sk-secret. "}),
                ("chunk", {"agent_name": "Researcher", "content": ""}),
                ("status", {"content": "Handing over"}),
                ("error", {"agent_name": "Critic", "sub_agent_id": "s2", "error": "rate limited"}),
                ("done", {"agent_name": "Researcher", "sub_agent_id": "s1", "output_preview": "Key is"}),
                ("ignored", {}),
            ],
            result={
                "state": {"final_response": "unused because chunks were streamed", "run_id": uuid.uuid4()},
                "execution_log": [{"agent": "Researcher"}],
                "status": "completed",
            },
        )
        track = AsyncMock()
        events, state = await self._run(service, db, executor, conversation_uuid=CONV_ID, track=track)

        assert _types(events) == [
            "start",
            "status",
            "status",
            "workflow_event",
            "first_token",
            "chunk",
            "status",
            "status",
            "workflow_event",
            "status",
            "workflow_event",
            "done",
        ]
        assert events[1]["content"].endswith("Starting sequential workflow with 2 agents...")
        assert events[3]["event_type"] == "sub_agent_start"
        assert events[3]["sub_agent_id"] == "s1"
        assert events[5]["content"] == "Key is [REDACTED]. "
        assert events[5]["agent_name"] == "Researcher"
        assert events[6]["content"] == "Handing over"
        assert "rate limited" in events[7]["content"]
        assert events[8] == {
            "type": "workflow_event",
            "event_type": "sub_agent_error",
            "agent_name": "Critic",
            "sub_agent_id": "s2",
            "error": "rate limited",
        }
        assert events[10]["event_type"] == "sub_agent_complete"
        done = events[-1]
        assert done["workflow_metadata"]["workflow_type"] == "sequential"
        assert done["workflow_metadata"]["total_agents"] == 2
        assert done["workflow_metadata"]["execution_log"] == [{"agent": "Researcher"}]
        assert state.assistant_chunks == ["Key is [REDACTED]. "]
        assert [c.args[0]["content"] for c in track.await_args_list] == [
            "Starting: Researcher",
            "Completed: Researcher",
        ]
        assert executor.kwargs["initial_input"] == "summarise the report"
        assert executor.kwargs["user_id"] == str(TENANT_ID)
        assert executor.kwargs["conversation_id"] == str(CONV_ID)
        self.create.assert_called_once_with(self.db_agent, sub_agents)
        saved = chat.save_assistant_message.await_args.kwargs
        assert saved["content"] == "Key is [REDACTED]. "
        assert saved["workflow_type"] == "sequential"
        assert saved["execution_log"] == [{"agent": "Researcher"}]
        assert isinstance(saved["workflow_state"]["run_id"], str)
        assert saved["usage"]["total_tokens"] == saved["usage"]["input_tokens"] + saved["usage"]["output_tokens"]
        chat.update_agent_stats.assert_awaited_once_with(agent=self.db_agent, success=True, db=db)
        assert self.outputs.send_outputs.await_args.kwargs["agent_response"] == "Key is [REDACTED]. "

    async def test_final_response_is_chunked_when_nothing_was_streamed(self):
        service, chat = self._service()
        executor = _Executor(
            [], result={"state": {"writer_output": "The sk-secret report is ready.", "empty_output": ""}}
        )
        events, state = await self._run(
            service, self._db([object()]), executor, conversation_uuid=CONV_ID, trigger_source="scheduler"
        )
        assert _types(events) == ["start", "status", "first_token", "chunk", "done"]
        assert events[3]["content"] == "The [REDACTED] report is ready."
        assert state.assistant_chunks == ["The [REDACTED] report is ready."]
        assert events[-1]["workflow_metadata"]["status"] == "completed"
        chat.save_assistant_message.assert_awaited_once()
        # scheduled runs deliver their outputs elsewhere
        self.outputs.send_outputs.assert_not_awaited()

    async def test_without_conversation_nothing_is_saved(self):
        service, chat = self._service()
        executor = _Executor([], result={"state": {"final_response": "All done."}})
        events, _ = await self._run(service, self._db([object()]), executor)
        assert _types(events) == ["start", "status", "first_token", "chunk", "done"]
        chat.save_assistant_message.assert_not_awaited()
        chat.update_agent_stats.assert_not_awaited()

    async def test_output_delivery_failure_is_tolerated(self):
        service, chat = self._service()
        executor = _Executor([], result={"state": {"final_response": "All done."}})
        db = self._db([object()])
        db_agent = _db_agent(workflow_type="parallel")
        outputs = MagicMock()
        outputs.send_outputs = AsyncMock(side_effect=RuntimeError("smtp down"))
        with (
            patch("src.services.agents.workflows.WorkflowFactory.create_executor", return_value=executor),
            patch("src.services.agent_output_service.AgentOutputService", return_value=outputs),
        ):
            events = [
                _payload(e)
                async for e in service._stream_workflow_agent(
                    agent_name="flow",
                    message="go",
                    conversation_id=str(CONV_ID),
                    conversation_uuid=CONV_ID,
                    db_agent=db_agent,
                    db=db,
                    state=mod.StreamState(assistant_chunks=[], chart_data=[]),
                )
            ]
        assert _types(events) == ["start", "status", "first_token", "chunk", "done"]
        outputs.send_outputs.assert_awaited_once()
        chat.update_agent_stats.assert_awaited_once_with(agent=db_agent, success=True, db=db)

    async def test_unsaved_message_is_reported(self):
        service, chat = self._service()
        chat.save_assistant_message.return_value = None
        executor = _Executor([], result={"state": {"final_response": "All done."}})
        events, _ = await self._run(service, self._db([object()]), executor, conversation_uuid=CONV_ID)
        assert _types(events) == ["start", "status", "first_token", "chunk", "error"]
        chat.update_agent_stats.assert_not_awaited()

    async def test_workflow_failure_is_reported(self):
        service, chat = self._service()
        executor = _Executor([("status", {"content": "working"})], error=RuntimeError("sub-agent crashed"))
        events, _ = await self._run(service, self._db([object()]), executor, conversation_uuid=CONV_ID)
        assert _types(events) == ["start", "status", "status", "error"]
        chat.save_assistant_message.assert_not_awaited()
