"""Billing on every chat channel: the dashboard's pre-check runs centrally, and runs without a conversation are charged."""

import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.credit_balance import CreditBalance
from src.models.credit_transaction import ActionType
from src.services.agents import chat_stream_service as module
from src.services.agents.chat_stream_service import ChatStreamService
from src.services.billing.chat_billing_service import (
    BillingErrorCode,
    BillingValidationError,
    BillingValidationResult,
)
from src.services.billing.credit_service import UNBILLED_USAGE, CreditService
from src.services.billing.quota_service import ReserveResult

OUT_OF_CREDITS = BillingValidationError(
    error_code=BillingErrorCode.INSUFFICIENT_CREDITS,
    message="You need 1 credits for this chat but only have 0 available. Please add more credits to continue.",
    details={"available_credits": 0, "required_credits": 1},
)


def _session_factory():
    @asynccontextmanager
    async def session():
        yield MagicMock()

    return lambda: session


def _payloads(events):
    return [json.loads(e[len("data: ") :]) for e in events if e.startswith("data: ")]


@pytest.fixture
def db_agent():
    agent = Mock()
    agent.id = uuid4()
    agent.tenant_id = uuid4()
    agent.quota_pool = None
    agent.agent_type = None
    return agent


@pytest.fixture
def service(db_agent):
    loader = Mock()
    runtime_agent = Mock()
    runtime_agent.llm_client.config.model_name = "gpt-4o"
    loader.load_agent = AsyncMock(
        return_value=Mock(error=None, db_agent=db_agent, agent=runtime_agent, is_workflow=False)
    )
    chat_service = Mock()
    chat_service.mark_message_failed = AsyncMock()
    chat_service.update_agent_stats = AsyncMock()
    return ChatStreamService(loader, chat_service)


async def _run(service, **kwargs):
    return [
        event
        async for event in service.stream_agent_response(
            agent_name="support",
            message="Hello",
            conversation_history=None,
            conversation_id=None,
            attachments=None,
            llm_config_id=None,
            db=AsyncMock(spec=AsyncSession),
            **kwargs,
        )
    ]


class TestPreCheckRunsForChannelsThatSkippedIt:
    async def test_out_of_credits_stops_the_run_with_the_dashboards_error(self, service, db_agent):
        """Widget, Slack, scheduler ... : no reply, no quota unit, the same error code the dashboard returns."""
        refusal = AsyncMock(return_value=OUT_OF_CREDITS)
        with (
            patch.object(module, "_chat_paused", AsyncMock(return_value=False)),
            patch.object(module, "_billing_refusal", refusal),
            patch.object(module, "QuotaService") as quota,
        ):
            events = await _run(service, trigger_source="slack")

        last = _payloads(events)[-1]
        assert last["type"] == "error"
        assert last["error_code"] == "INSUFFICIENT_CREDITS"
        assert last["error"] == OUT_OF_CREDITS.message
        assert last["details"] == OUT_OF_CREDITS.details
        assert not any(p.get("type") == "chunk" for p in _payloads(events))
        quota.return_value.reserve.assert_not_called()
        # Checked for the agent's tenant, with the agent's model and pool
        refusal.assert_awaited_once()
        assert refusal.await_args.args == (db_agent.tenant_id, "gpt-4o", None)
        assert refusal.await_args.kwargs["prechecked"] is False

    async def test_the_callers_tenant_is_used_when_given(self, service):
        tenant_id = uuid4()
        refusal = AsyncMock(return_value=OUT_OF_CREDITS)
        with (
            patch.object(module, "_chat_paused", AsyncMock(return_value=False)),
            patch.object(module, "_billing_refusal", refusal),
        ):
            await _run(service, tenant_id=tenant_id)
        assert refusal.await_args.args[0] == tenant_id

    async def test_a_caller_that_already_checked_is_not_checked_twice(self, service):
        # The gate is still entered for a pre-checked caller, but only to reserve the run's credits
        refusal = AsyncMock(return_value=None)
        with (
            patch.object(module, "_chat_paused", AsyncMock(return_value=False)),
            patch.object(module, "_billing_refusal", refusal),
            patch.object(module, "QuotaService") as quota,
            patch.object(module, "get_async_session_factory", _session_factory()),
        ):
            quota.return_value.reserve = AsyncMock(return_value=ReserveResult.INACTIVE)
            events = await _run(service, billing_prechecked=True)
        refusal.assert_awaited_once()
        assert refusal.await_args.kwargs["prechecked"] is True
        quota.return_value.reserve.assert_awaited_once()  # the run went on past the pre-check
        assert _payloads(events)[-1]["error_code"] == "SUBSCRIPTION_INACTIVE"


class TestBillingRefusal:
    """``_billing_refusal`` is a thin wrapper over the same function the dashboard chat calls."""

    async def _refusal(self, result=None, error=None, **kwargs):
        validate = AsyncMock(return_value=result, side_effect=error)
        with (
            patch.object(module, "get_async_session_factory", _session_factory()),
            patch("src.services.billing.chat_billing_service.ChatBillingService.validate_chat_request", validate),
        ):
            outcome = await module._billing_refusal(kwargs.pop("tenant_id", uuid4()), "gpt-4o", kwargs.pop("pool", "p"))
        return outcome, validate

    async def test_uses_validate_chat_request_so_rules_match_the_dashboard(self):
        tenant_id = uuid4()
        outcome, validate = await self._refusal(BillingValidationResult(is_valid=True), tenant_id=tenant_id)
        assert outcome is None
        validate.assert_awaited_once()
        kwargs = validate.await_args.kwargs
        assert (kwargs["tenant_id"], kwargs["model_name"], kwargs["conversation_id"], kwargs["quota_pool"]) == (
            tenant_id,
            "gpt-4o",
            None,
            "p",
        )

    async def test_returns_the_error_when_the_tenant_may_not_chat(self):
        outcome, _ = await self._refusal(BillingValidationResult(is_valid=False, error=OUT_OF_CREDITS))
        assert outcome is OUT_OF_CREDITS

    async def test_a_failing_check_refuses_the_chat(self):
        outcome, _ = await self._refusal(error=RuntimeError("db down"))
        assert outcome.error_code.value == "BILLING_UNAVAILABLE"

    async def test_can_be_switched_off_by_the_operator(self):
        with patch.object(module.settings, "chat_billing_precheck_all_channels", False):
            outcome, validate = await self._refusal(BillingValidationResult(is_valid=False, error=OUT_OF_CREDITS))
        assert outcome is None
        validate.assert_not_awaited()


class TestRunsWithoutAConversationAreCharged:
    @staticmethod
    def _inner(events, **run_state):
        async def fake_inner(self, *args, _quota_run=None, **kwargs):
            for name, value in run_state.items():
                setattr(_quota_run, name, value)
            for event in events:
                yield event

        return fake_inner

    async def _stream(self, events, **run_state):
        enabled = run_state.pop("_bill", True)  # the setting is off by default; these tests exercise it switched on
        state = {
            "credit_metered": True,
            "tenant_id": uuid4(),
            "agent_id": uuid4(),
            "agent_name": "support",
            "model_name": "gpt-4o",
            "run_ref": "task_123",
            "trigger_source": "scheduler",
            **run_state,
        }
        with (
            patch.object(ChatStreamService, "_stream_agent_response", self._inner(events, **state)),
            patch.object(module, "deduct_credits_async") as task,
            patch.object(module.settings, "bill_runs_without_conversation", enabled),
        ):
            async for _ in ChatStreamService(Mock(), Mock()).stream_agent_response(agent_name="a", message="m"):
                pass
        return task, state

    async def test_a_delivered_run_is_charged_once_under_its_run_id(self):
        from src.helpers.streaming_helpers import generate_chunk_event

        task, state = await self._stream([await generate_chunk_event("Report ready")])
        task.delay.assert_called_once()
        sent = task.delay.call_args.kwargs
        assert sent["tenant_id"] == str(state["tenant_id"])
        assert sent["agent_id"] == str(state["agent_id"])
        assert sent["action_type"] == "CHAT_MESSAGE_GPT4"
        assert sent["metadata"]["run_id"] == "task_123"
        assert "message_id" not in sent["metadata"]  # the task must not treat it as a per-message quota unit

    async def test_nothing_delivered_means_nothing_charged(self):
        from src.helpers.streaming_helpers import generate_error_event, generate_status_event

        task, _ = await self._stream([await generate_status_event("thinking"), await generate_error_event("boom")])
        task.delay.assert_not_called()

    async def test_a_saved_reply_is_not_charged_a_second_time(self):
        from src.helpers.streaming_helpers import generate_chunk_event

        task, _ = await self._stream([await generate_chunk_event("Hi")], deduction_queued=True)
        task.delay.assert_not_called()

    async def test_a_run_metered_by_a_plan_pool_is_not_also_charged_credits(self):
        from src.helpers.streaming_helpers import generate_chunk_event

        task, _ = await self._stream([await generate_chunk_event("Hi")], credit_metered=False)
        task.delay.assert_not_called()

    async def test_can_be_switched_off_by_the_operator(self):
        from src.helpers.streaming_helpers import generate_chunk_event

        task, _ = await self._stream([await generate_chunk_event("Hi")], _bill=False)
        task.delay.assert_not_called()


class TestCreditDeduction:
    @pytest.fixture
    def db(self):
        session = AsyncMock(spec=AsyncSession)
        session.add = MagicMock()
        return session

    @staticmethod
    def _balance(available):
        balance = CreditBalance(tenant_id=uuid4(), total_credits=available, used_credits=0, available_credits=available)
        balance.id = uuid4()
        return balance

    async def test_a_run_id_gives_a_stable_idempotency_key(self, db):
        result = MagicMock()
        result.scalar_one_or_none.side_effect = [self._balance(100), None]
        db.execute.return_value = result
        with patch("src.models.credit_transaction.ActionType.get_credit_cost", return_value=1):
            transaction = await CreditService(db).deduct_credits_idempotent(
                tenant_id=uuid4(),
                user_id=None,
                agent_id=uuid4(),
                action_type=ActionType.CHAT_MESSAGE_GPT4,
                metadata={"run_id": "task_123"},
            )
        assert transaction.idempotency_key == "run_task_123"

    async def test_the_same_run_is_not_charged_twice(self, db):
        result = MagicMock()
        result.scalar_one_or_none.side_effect = [self._balance(100), MagicMock()]  # a transaction already exists
        db.execute.return_value = result
        outcome = await CreditService(db).deduct_credits_idempotent(
            tenant_id=uuid4(),
            user_id=None,
            agent_id=uuid4(),
            action_type=ActionType.CHAT_MESSAGE_GPT4,
            metadata={"run_id": "task_123"},
        )
        assert outcome is None
        db.commit.assert_not_called()

    async def test_a_deduction_that_cannot_be_taken_is_recorded(self, db, caplog):
        result = MagicMock()
        result.scalar_one_or_none.side_effect = [self._balance(0), None]
        db.execute.return_value = result
        before = UNBILLED_USAGE.labels(reason="insufficient_credits")._value.get()
        with (
            patch("src.models.credit_transaction.ActionType.get_credit_cost", return_value=1),
            caplog.at_level("WARNING", logger="src.services.billing.credit_service"),
        ):
            outcome = await CreditService(db).deduct_credits_idempotent(
                tenant_id=uuid4(),
                user_id=None,
                agent_id=uuid4(),
                action_type=ActionType.CHAT_MESSAGE_GPT4,
                metadata={"message_id": "m1"},
            )
        assert outcome is None
        assert UNBILLED_USAGE.labels(reason="insufficient_credits")._value.get() == before + 1
        assert "Unbilled usage" in caplog.text
