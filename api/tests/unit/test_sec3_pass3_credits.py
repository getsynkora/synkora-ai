"""
Credits are reserved when a chat is admitted, so the last credit cannot pay for many chats.

The reservation is a Lua script in Redis. Most tests here run against ``FakeHoldStore``, an in-memory stand-in that
implements the three scripts' semantics in Python (same keys, same arguments, same return values); they prove the
Python around the scripts, not the Lua itself. ``TestRealLua`` runs the real scripts against a Redis on
localhost:6379 and is skipped when none is reachable.
"""

import asyncio
import re
import socket
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.agent_pricing import PricingModel
from src.services.agents import chat_stream_service as stream_module
from src.services.agents.chat_stream_service import ChatStreamService, _QuotaRun
from src.services.billing import credit_hold_service as holds
from src.services.billing.chat_billing_service import (
    BillingErrorCode,
    BillingValidationResult,
    ChatBillingService,
)
from src.tasks import billing_tasks

pytestmark = pytest.mark.unit

_MEMBER = re.compile(r"^(\d+):(.*)$")


class FakeHoldStore:
    """In-memory stand-in for Redis that runs the hold scripts' logic. ``now`` is the server clock."""

    def __init__(self):
        self.now = 1_000_000
        self.zsets: dict[str, dict[str, int]] = {}
        self.strings: dict[str, str] = {}
        self.before_eval = None  # hook: runs once before the next script, to simulate a concurrent actor

    # -- commands used outside the scripts
    def _get(self, key):
        return self.strings.get(key)

    def _purge(self, key):
        zset = self.zsets.setdefault(key, {})
        for member in [m for m, score in zset.items() if score <= self.now]:
            del zset[member]
        return zset

    def _eval(self, script, numkeys, *args):
        keys, argv = list(args[:numkeys]), [str(a) for a in args[numkeys:]]
        if script is holds.RESERVE:
            zset = self._purge(keys[0])
            if (self.strings.get(keys[1]) or "0") != argv[4]:
                return [-1, 0]
            held = 0
            for member in list(zset):
                amount, hold_id = _MEMBER.match(member).groups()
                if hold_id == argv[2]:
                    return [1, held]
                held += int(amount)
            if int(argv[0]) - held < int(argv[1]):
                return [0, held]
            if argv[5] == "1":
                zset[f"{argv[1]}:{argv[2]}"] = self.now + int(argv[3])
            return [1, held]
        if script is holds.TOUCH:
            zset = self._purge(keys[0])
            for member in list(zset):
                amount, hold_id = _MEMBER.match(member).groups()
                if hold_id == argv[0]:
                    del zset[member]
                    zset[f"{amount}:{argv[2] or hold_id}"] = self.now + int(argv[1])
                    return 1
            return 0
        if script is holds.RELEASE:
            zset = self.zsets.setdefault(keys[0], {})
            removed = 0
            for member in list(zset):
                if _MEMBER.match(member).group(2) == argv[0]:
                    del zset[member]
                    removed += 1
            if removed:
                self.strings[keys[1]] = str(int(self.strings.get(keys[1]) or "0") + 1)
            return removed
        raise AssertionError("unknown script")

    def live(self, tenant_id):
        return sorted(self._purge(holds._keys(tenant_id)[0]))

    # -- the two client flavours the code uses
    @property
    def async_client(self):
        store = self

        class _Async:
            async def get(self, key):
                return store._get(key)

            async def eval(self, script, numkeys, *args):
                hook, store.before_eval = store.before_eval, None
                if hook:
                    hook()
                return store._eval(script, numkeys, *args)

        return _Async()

    @property
    def sync_client(self):
        return SimpleNamespace(eval=self._eval)


@pytest.fixture
def store():
    fake = FakeHoldStore()
    with (
        patch.object(holds, "_async_client", lambda: fake.async_client),
        patch("src.config.redis.get_redis", lambda: fake.sync_client),
    ):
        yield fake


@pytest.fixture
def redis_down():
    def boom():
        raise ConnectionError("redis is down")

    with (
        patch("src.config.redis.get_redis_async", boom),
        patch("src.config.redis.get_redis", boom),
    ):
        yield


def _billing(balance: int, markup: int = 0, quota=None):
    """A ChatBillingService whose database says: this balance, this per-use markup, this quota-pool answer."""
    with patch("src.services.billing.chat_billing_service.PlanRestrictionService"):
        service = ChatBillingService(AsyncMock(spec=AsyncSession))
    state = SimpleNamespace(balance=balance)
    service.credit_service = Mock()
    service.credit_service.read_available_credits = AsyncMock(side_effect=lambda _tenant: state.balance)
    service.validate_subscription = AsyncMock(return_value=BillingValidationResult(is_valid=True))
    service.validate_quota = AsyncMock(return_value=quota)
    pricing = SimpleNamespace(pricing_model=PricingModel.PER_USE, credits_per_use=markup) if markup else None
    patcher = patch(
        "src.services.billing.agent_pricing_service.AgentPricingService.get_agent_pricing",
        AsyncMock(return_value=pricing),
    )
    patcher.start()
    return service, state, patcher


@pytest.fixture
def billing():
    patchers = []

    def make(balance, markup=0, quota=None):
        service, state, patcher = _billing(balance, markup, quota)
        patchers.append(patcher)
        return service, state

    yield make
    for patcher in patchers:
        patcher.stop()


# gpt-4o-mini is a base-cost model: one credit per chat
MODEL = "gpt-4o-mini"


class TestLastCreditPaysForOneChat:
    async def test_two_concurrent_reservations_on_one_credit_only_one_passes(self, store, billing):
        tenant = uuid4()
        service, _ = billing(balance=1)
        assert await service.chat_credit_cost(MODEL) == 1

        first, second = await asyncio.gather(
            service.validate_credits(tenant, MODEL, hold_id="hold_a"),
            service.validate_credits(tenant, MODEL, hold_id="hold_b"),
        )

        assert sorted([first.is_valid, second.is_valid]) == [False, True]
        refused = first if not first.is_valid else second
        assert refused.error.error_code == BillingErrorCode.INSUFFICIENT_CREDITS
        assert refused.error.details == {"available_credits": 0, "required_credits": 1}
        assert len(store.live(tenant)) == 1

    async def test_many_parallel_chats_cannot_all_pass(self, store, billing):
        tenant = uuid4()
        service, _ = billing(balance=3)
        results = await asyncio.gather(
            *(service.validate_credits(tenant, MODEL, hold_id=f"hold_{i}") for i in range(20))
        )
        assert sum(r.is_valid for r in results) == 3

    async def test_another_tenants_holds_do_not_count(self, store, billing):
        service, _ = billing(balance=1)
        assert (await service.validate_credits(uuid4(), MODEL, hold_id="hold_a")).is_valid
        assert (await service.validate_credits(uuid4(), MODEL, hold_id="hold_b")).is_valid

    async def test_early_check_counts_holds_but_reserves_nothing(self, store, billing):
        tenant = uuid4()
        service, _ = billing(balance=1)
        assert (await service.validate_credits(tenant, MODEL)).is_valid
        assert store.live(tenant) == []
        assert (await service.validate_credits(tenant, MODEL, hold_id="hold_a")).is_valid
        # The credit is spoken for now, so a new request is told so before it starts streaming
        assert not (await service.validate_credits(tenant, MODEL)).is_valid

    async def test_reserving_twice_under_one_id_holds_once(self, store, billing):
        tenant = uuid4()
        service, _ = billing(balance=1)
        assert (await service.validate_credits(tenant, MODEL, hold_id="hold_a")).is_valid
        assert (await service.validate_credits(tenant, MODEL, hold_id="hold_a")).is_valid
        assert store.live(tenant) == ["1:hold_a"]


class TestMarkupIsPartOfThePrice:
    async def test_marked_up_agent_with_balance_below_real_cost_is_refused(self, store, billing):
        tenant = uuid4()
        service, _ = billing(balance=30, markup=50)

        result = await service.validate_credits(tenant, MODEL, agent_id=uuid4(), hold_id="hold_a")

        assert result.is_valid is False
        assert result.error.error_code == BillingErrorCode.INSUFFICIENT_CREDITS
        assert result.error.details == {"available_credits": 30, "required_credits": 51}
        assert store.live(tenant) == []

    async def test_marked_up_agent_runs_when_the_real_cost_is_covered_and_holds_all_of_it(self, store, billing):
        tenant = uuid4()
        service, _ = billing(balance=51, markup=50)
        agent_id = uuid4()

        assert (await service.validate_credits(tenant, MODEL, agent_id=agent_id, hold_id="hold_a")).is_valid
        assert store.live(tenant) == ["51:hold_a"]
        assert not (await service.validate_credits(tenant, MODEL, agent_id=agent_id, hold_id="hold_b")).is_valid

    async def test_the_whole_pre_check_passes_the_agent_through(self, store, billing):
        service, _ = billing(balance=30, markup=50)
        result = await service.validate_chat_request(uuid4(), MODEL, agent_id=uuid4(), hold_id="hold_a")
        assert result.error.details["required_credits"] == 51

    async def test_charge_task_and_pre_check_use_the_same_markup(self):
        import inspect

        assert "per_use_markup" in inspect.getsource(billing_tasks.deduct_credits_async.run)


class TestHoldIsReleased:
    async def test_released_after_the_charge_for_a_run(self, store, billing):
        tenant = uuid4()
        service, state = billing(balance=1)
        assert (await service.validate_credits(tenant, MODEL, hold_id="hold_a")).is_valid
        assert not (await service.validate_credits(tenant, MODEL, hold_id="hold_b")).is_valid

        # The deduction task skipped the charge (say, a duplicate): balance unchanged, hold given back
        billing_tasks._release_credit_hold(str(tenant), {"run_id": "r1", "credit_hold_id": "hold_a"})

        assert store.live(tenant) == []
        assert (await service.validate_credits(tenant, MODEL, hold_id="hold_b")).is_valid

    async def test_after_an_applied_charge_the_credit_is_gone_not_free(self, store, billing):
        tenant = uuid4()
        service, state = billing(balance=1)
        assert (await service.validate_credits(tenant, MODEL, hold_id="hold_a")).is_valid

        state.balance = 0  # the charge committed
        billing_tasks._release_credit_hold(str(tenant), {"credit_hold_id": "hold_a"})

        assert not (await service.validate_credits(tenant, MODEL, hold_id="hold_b")).is_valid

    async def test_a_saved_reply_hands_its_hold_to_the_message_charge(self, store, billing):
        tenant, message_id = uuid4(), uuid4()
        service, _ = billing(balance=1)
        assert (await service.validate_credits(tenant, MODEL, hold_id="hold_a")).is_valid
        run = _QuotaRun(credit_hold_id="hold_a", credit_hold_tenant=tenant)

        await stream_module._extend_credit_hold(run, f"msg_{message_id}")

        assert run.credit_hold_id == f"msg_{message_id}"
        assert store.live(tenant) == [f"1:msg_{message_id}"]
        # ChatService.queue_credit_deduction sends only the message id; the task finds the hold from it
        billing_tasks._release_credit_hold(str(tenant), {"message_id": str(message_id), "conversation_id": "c"})
        assert store.live(tenant) == []

    def test_the_deduction_task_releases_once_the_charge_is_settled(self):
        task_self = MagicMock()
        tenant_id = str(uuid4())
        with (
            patch("asyncio.run", lambda coro: coro.close()),
            patch.object(billing_tasks, "_release_credit_hold") as release,
        ):
            billing_tasks.deduct_credits_async.run.__func__(
                task_self,
                tenant_id=tenant_id,
                user_id=None,
                agent_id=str(uuid4()),
                action_type="CHAT_MESSAGE",
                metadata={"credit_hold_id": "hold_a"},
            )
        release.assert_called_once_with(tenant_id, {"credit_hold_id": "hold_a"})

    def test_a_failed_deduction_keeps_the_hold_for_the_retry(self):
        task_self = MagicMock()
        task_self.request.retries = 0
        task_self.max_retries = 3
        task_self.retry.side_effect = lambda exc: RuntimeError("retry")

        def failing(coro):
            coro.close()
            raise RuntimeError("connection reset")

        with (
            patch("asyncio.run", failing),
            patch.object(billing_tasks, "_release_credit_hold") as release,
            pytest.raises(RuntimeError),
        ):
            billing_tasks.deduct_credits_async.run.__func__(
                task_self,
                tenant_id=str(uuid4()),
                user_id=None,
                agent_id=str(uuid4()),
                action_type="CHAT_MESSAGE",
                metadata={"credit_hold_id": "hold_a"},
            )
        release.assert_not_called()

    async def test_refused_by_a_later_check_gives_the_hold_back(self, store, billing):
        tenant = uuid4()
        service, _ = billing(balance=1)
        from src.services.billing.chat_billing_service import BillingValidationError

        too_many = BillingValidationResult(
            is_valid=False, error=BillingValidationError(BillingErrorCode.MESSAGE_LIMIT_EXCEEDED, "limit")
        )
        service.validate_message_limit = AsyncMock(return_value=too_many)

        result = await service.validate_chat_request(tenant, MODEL, conversation_id=uuid4(), hold_id="hold_a")

        assert result.error.error_code == BillingErrorCode.MESSAGE_LIMIT_EXCEEDED
        assert store.live(tenant) == []


class TestExpiry:
    async def test_expired_hold_no_longer_counts(self, store, billing):
        tenant = uuid4()
        service, _ = billing(balance=1)
        assert (await service.validate_credits(tenant, MODEL, hold_id="hold_a")).is_valid

        store.now += holds.HOLD_TTL_SECONDS - 1
        assert not (await service.validate_credits(tenant, MODEL, hold_id="hold_b")).is_valid

        store.now += 1  # the run crashed and never released
        assert (await service.validate_credits(tenant, MODEL, hold_id="hold_b")).is_valid
        assert store.live(tenant) == ["1:hold_b"]

    async def test_a_live_run_keeps_its_hold_past_the_ttl(self, store, billing):
        tenant = uuid4()
        service, _ = billing(balance=1)
        assert (await service.validate_credits(tenant, MODEL, hold_id="hold_a")).is_valid

        store.now += holds.HOLD_TTL_SECONDS - 1
        assert await holds.refresh(tenant, "hold_a") is True
        store.now += holds.HOLD_TTL_SECONDS - 1

        assert not (await service.validate_credits(tenant, MODEL, hold_id="hold_b")).is_valid

    async def test_an_expired_hold_is_not_brought_back_by_a_refresh(self, store, billing):
        tenant = uuid4()
        service, _ = billing(balance=1)
        assert (await service.validate_credits(tenant, MODEL, hold_id="hold_a")).is_valid
        store.now += holds.HOLD_TTL_SECONDS
        assert await holds.refresh(tenant, "hold_a") is False
        assert store.live(tenant) == []


class TestStaleBalance:
    async def test_a_charge_landing_during_the_balance_read_forces_a_fresh_read(self, store, billing):
        """
        Chat A holds the last credit. B reads balance=1, then A's charge commits and A's hold is released before
        B's script runs. Without the release counter B would see balance 1 and no holds, and run for free.
        """
        tenant = uuid4()
        service, state = billing(balance=1)
        assert (await service.validate_credits(tenant, MODEL, hold_id="hold_a")).is_valid

        def charge_lands():
            state.balance = 0
            billing_tasks._release_credit_hold(str(tenant), {"credit_hold_id": "hold_a"})

        store.before_eval = charge_lands
        result = await service.validate_credits(tenant, MODEL, hold_id="hold_b")

        assert result.is_valid is False
        assert service.credit_service.read_available_credits.await_count == 3  # A once, B twice
        assert store.live(tenant) == []

    async def test_gives_up_closed_when_the_balance_never_settles(self, store, billing):
        tenant = uuid4()
        service, _ = billing(balance=5)
        epoch_key = holds._keys(tenant)[1]

        class Restless:
            async def get(self, key):
                return store.strings.get(key)

            async def eval(self, script, numkeys, *args):
                store.strings[epoch_key] = str(int(store.strings.get(epoch_key) or "0") + 1)
                return store._eval(script, numkeys, *args)

        with patch.object(holds, "_async_client", lambda: Restless()):
            result = await service.validate_credits(tenant, MODEL, hold_id="hold_a")

        assert result.error.error_code == BillingErrorCode.BILLING_UNAVAILABLE
        assert store.live(tenant) == []


class TestRedisDown:
    async def test_reservation_is_refused_not_downgraded_to_an_unlocked_check(self, redis_down, billing):
        service, _ = billing(balance=1000)

        result = await service.validate_credits(uuid4(), MODEL, hold_id="hold_a")

        assert result.is_valid is False
        assert result.error.error_code == BillingErrorCode.BILLING_UNAVAILABLE
        assert result.credit_hold_id is None

    async def test_the_early_check_is_refused_too(self, redis_down, billing):
        service, _ = billing(balance=1000)
        result = await service.validate_chat_request(uuid4(), MODEL)
        assert result.error.error_code == BillingErrorCode.BILLING_UNAVAILABLE

    async def test_redis_failing_mid_script_is_refused(self, store, billing):
        service, _ = billing(balance=1000)

        class Broken:
            async def get(self, key):
                return None

            async def eval(self, *args):
                raise TimeoutError("redis timed out")

        with patch.object(holds, "_async_client", lambda: Broken()):
            result = await service.validate_credits(uuid4(), MODEL, hold_id="hold_a")
        assert result.error.error_code == BillingErrorCode.BILLING_UNAVAILABLE

    async def test_release_never_raises(self, redis_down):
        assert await holds.release(uuid4(), "hold_a") is False
        assert holds.release_sync(str(uuid4()), "hold_a") is False


class TestQuotaPoolPathsTakeNoHold:
    async def test_metered_chat_does_not_touch_credits_or_holds(self, redis_down, billing):
        """Redis is down here on purpose: a pool-metered chat must not even ask the hold store."""
        service, _ = billing(balance=0, quota=BillingValidationResult(is_valid=True))

        result = await service.validate_chat_request(uuid4(), MODEL, quota_pool="support", hold_id="hold_a")

        assert result.is_valid is True
        assert result.credit_hold_id is None
        service.credit_service.read_available_credits.assert_not_awaited()

    async def test_reserve_only_call_skips_pool_metered_chats(self, redis_down, billing):
        service, _ = billing(balance=0, quota=BillingValidationResult(is_valid=True))
        result = await service.reserve_chat_credits(uuid4(), MODEL, uuid4(), "support", "hold_a")
        assert result.is_valid is True
        assert result.credit_hold_id is None

    async def test_reserve_only_call_holds_for_credit_plans(self, store, billing):
        tenant = uuid4()
        service, _ = billing(balance=1)
        result = await service.reserve_chat_credits(tenant, MODEL, uuid4(), None, "hold_a")
        assert result.credit_hold_id == "hold_a"
        assert store.live(tenant) == ["1:hold_a"]


class TestUnchargedRuns:
    async def test_a_run_that_is_never_charged_is_not_refused_by_its_parents_hold(self, store, billing):
        """A sub-agent run saves no reply and is not charged; its parent chat is holding the last credit."""
        tenant = uuid4()
        service, _ = billing(balance=1)
        assert (await service.validate_credits(tenant, MODEL, hold_id="parent")).is_valid

        child = await service.validate_credits(tenant, MODEL, count_holds=False)

        assert child.is_valid is True
        assert child.credit_hold_id is None
        assert store.live(tenant) == ["1:parent"]

    async def test_it_still_needs_a_balance(self, store, billing):
        service, _ = billing(balance=0)
        assert not (await service.validate_credits(uuid4(), MODEL, count_holds=False)).is_valid


def _session_factory():
    @asynccontextmanager
    async def session():
        yield MagicMock()

    return lambda: session


class TestStreamGate:
    """``_billing_refusal`` is the one place every chat run reserves its credits."""

    async def _gate(self, result=None, error=None, **kwargs):
        full = AsyncMock(return_value=result, side_effect=error)
        reserve_only = AsyncMock(return_value=result, side_effect=error)
        base = "src.services.billing.chat_billing_service.ChatBillingService"
        with (
            patch.object(stream_module, "get_async_session_factory", _session_factory()),
            patch(f"{base}.validate_chat_request", full),
            patch(f"{base}.reserve_chat_credits", reserve_only),
        ):
            outcome = await stream_module._billing_refusal(uuid4(), MODEL, None, agent_id=uuid4(), **kwargs)
        return outcome, full, reserve_only

    async def test_a_charged_run_reserves_and_remembers_its_hold(self):
        run = _QuotaRun()
        full = AsyncMock(side_effect=lambda **kw: BillingValidationResult(is_valid=True, credit_hold_id=kw["hold_id"]))
        tenant, agent_id = uuid4(), uuid4()
        with (
            patch.object(stream_module, "get_async_session_factory", _session_factory()),
            patch("src.services.billing.chat_billing_service.ChatBillingService.validate_chat_request", full),
        ):
            assert await stream_module._billing_refusal(tenant, MODEL, None, agent_id=agent_id, run=run) is None

        sent = full.await_args.kwargs
        assert sent["agent_id"] == agent_id and sent["hold_id"] and sent["count_holds"] is True
        assert run.credit_hold_id == sent["hold_id"]
        assert run.credit_hold_tenant == tenant

    async def test_a_caller_that_pre_checked_still_reserves(self):
        run = _QuotaRun()
        outcome, full, reserve_only = await self._gate(
            BillingValidationResult(is_valid=True, credit_hold_id="hold_x"), run=run, prechecked=True
        )
        assert outcome is None
        full.assert_not_awaited()
        reserve_only.assert_awaited_once()
        assert run.credit_hold_id == "hold_x"

    async def test_pre_checked_callers_reserve_even_when_the_channel_switch_is_off(self):
        with patch.object(stream_module.settings, "chat_billing_precheck_all_channels", False):
            _, _, reserve_only = await self._gate(BillingValidationResult(is_valid=True), prechecked=True)
        reserve_only.assert_awaited_once()

    async def test_an_uncharged_run_takes_no_hold(self):
        run = _QuotaRun()
        outcome, full, _ = await self._gate(BillingValidationResult(is_valid=True), run=run, charged=False)
        assert outcome is None
        assert full.await_args.kwargs["hold_id"] is None
        assert full.await_args.kwargs["count_holds"] is False
        assert run.credit_hold_id is None

    async def test_a_crashing_check_refuses_the_chat(self):
        for prechecked in (False, True):
            outcome, _, _ = await self._gate(error=RuntimeError("db down"), prechecked=prechecked)
            assert outcome.error_code == BillingErrorCode.BILLING_UNAVAILABLE

    async def test_redis_down_refuses_through_the_real_service(self, redis_down):
        """Nothing mocked between the gate and Redis except the database answers."""
        session = AsyncMock(spec=AsyncSession)
        session.execute.return_value = Mock(
            first=Mock(return_value=(1000, 0)), scalar_one_or_none=Mock(return_value=None)
        )

        @asynccontextmanager
        async def ctx():
            yield session

        with (
            patch.object(stream_module, "get_async_session_factory", lambda: ctx),
            patch(
                "src.services.billing.chat_billing_service.ChatBillingService.validate_quota",
                AsyncMock(return_value=None),
            ),
        ):
            outcome = await stream_module._billing_refusal(uuid4(), MODEL, None, agent_id=uuid4(), prechecked=True)
        assert outcome.error_code == BillingErrorCode.BILLING_UNAVAILABLE


class TestStreamLifecycle:
    """The public stream releases a hold no charge will release, and hands it to the charge otherwise."""

    @staticmethod
    def _inner(events, **run_state):
        async def fake_inner(self, *args, _quota_run=None, **kwargs):
            for name, value in run_state.items():
                setattr(_quota_run, name, value)
            for event in events:
                yield event

        return fake_inner

    async def _stream(self, events, bill_runs=False, **run_state):
        with (
            patch.object(ChatStreamService, "_stream_agent_response", self._inner(events, **run_state)),
            patch.object(stream_module, "deduct_credits_async") as task,
            patch.object(stream_module.settings, "bill_runs_without_conversation", bill_runs),
        ):
            async for _ in ChatStreamService(Mock(), Mock()).stream_agent_response(agent_name="a", message="m"):
                pass
        return task

    async def _hold(self, store, billing, tenant):
        service, _ = billing(balance=1)
        assert (await service.validate_credits(tenant, MODEL, hold_id="hold_a")).is_valid
        return {"credit_hold_id": "hold_a", "credit_hold_tenant": tenant}

    async def test_nothing_delivered_releases_the_hold(self, store, billing):
        from src.helpers.streaming_helpers import generate_error_event

        tenant = uuid4()
        state = await self._hold(store, billing, tenant)
        task = await self._stream([await generate_error_event("model failed")], **state)
        task.delay.assert_not_called()
        assert store.live(tenant) == []

    async def test_a_delivered_but_uncharged_run_releases_the_hold(self, store, billing):
        from src.helpers.streaming_helpers import generate_chunk_event

        tenant = uuid4()
        state = await self._hold(store, billing, tenant)
        task = await self._stream([await generate_chunk_event("hi")], credit_metered=True, **state)
        task.delay.assert_not_called()
        assert store.live(tenant) == []

    async def test_a_queued_message_charge_keeps_the_hold_for_the_task(self, store, billing):
        from src.helpers.streaming_helpers import generate_chunk_event

        tenant = uuid4()
        state = await self._hold(store, billing, tenant)
        await self._stream([await generate_chunk_event("hi")], settled=True, deduction_queued=True, **state)
        assert store.live(tenant) == ["1:hold_a"]

    async def test_a_run_charge_carries_the_hold_id(self, store, billing):
        from src.helpers.streaming_helpers import generate_chunk_event

        tenant = uuid4()
        state = await self._hold(store, billing, tenant)
        task = await self._stream(
            [await generate_chunk_event("hi")],
            bill_runs=True,
            credit_metered=True,
            tenant_id=tenant,
            agent_id=uuid4(),
            agent_name="a",
            model_name=MODEL,
            run_ref="task_1",
            trigger_source="scheduler",
            **state,
        )
        assert task.delay.call_args.kwargs["metadata"]["credit_hold_id"] == "hold_a"
        assert store.live(tenant) == ["1:hold_a"]  # the task releases it

    async def test_a_disconnected_client_still_releases(self, store, billing):
        from src.helpers.streaming_helpers import generate_error_event

        tenant = uuid4()
        state = await self._hold(store, billing, tenant)
        with patch.object(
            ChatStreamService,
            "_stream_agent_response",
            self._inner([await generate_error_event("x"), await generate_error_event("y")], **state),
        ):
            stream = ChatStreamService(Mock(), Mock()).stream_agent_response(agent_name="a", message="m")
            await stream.__anext__()
            await stream.aclose()
        assert store.live(tenant) == []


class TestExecuteRoute:
    def _agent(self):
        llm = SimpleNamespace(enabled=True, is_default=True, model_name=MODEL)
        return SimpleNamespace(
            id=uuid4(), tenant_id=uuid4(), agent_name="bot", quota_pool=None, llm_configs=[llm], llm_config=None
        )

    async def _execute(self, agent, run_result=None, run_error=None):
        from src.controllers.agents import index

        db = AsyncMock()
        db.execute.return_value = Mock(scalar_one_or_none=Mock(return_value=agent))
        validate = AsyncMock(
            side_effect=lambda **kw: BillingValidationResult(is_valid=True, credit_hold_id=kw["hold_id"])
        )
        with (
            patch.object(index, "agent_manager") as manager,
            patch("src.services.billing.ChatBillingService") as billing_cls,
            patch("src.tasks.billing_tasks.deduct_credits_async") as deduct,
            patch("src.services.billing.credit_hold_service.release", AsyncMock()) as release,
        ):
            manager.execute_agent = AsyncMock(return_value=run_result, side_effect=run_error)
            billing_cls.return_value.validate_chat_request = validate
            try:
                await index.execute_agent(
                    request=SimpleNamespace(agent_slug="bot", input_data={}), tenant_id=agent.tenant_id, db=db
                )
            except HTTPException as exc:
                assert exc.status_code == 500
        return validate.await_args.kwargs, deduct, release

    async def test_a_successful_run_hands_its_hold_to_the_charge(self):
        agent = self._agent()
        sent, deduct, release = await self._execute(agent, run_result={"status": "success"})
        assert sent["agent_id"] == agent.id
        assert deduct.delay.call_args.kwargs["metadata"]["credit_hold_id"] == sent["hold_id"]
        release.assert_not_awaited()

    async def test_a_failed_run_gives_the_hold_back(self):
        agent = self._agent()
        sent, deduct, release = await self._execute(agent, run_result={"status": "error"})
        deduct.delay.assert_not_called()
        release.assert_awaited_once_with(agent.tenant_id, sent["hold_id"])

    async def test_a_crashed_run_gives_the_hold_back(self):
        agent = self._agent()
        sent, _, release = await self._execute(agent, run_error=RuntimeError("boom"))
        release.assert_awaited_once_with(agent.tenant_id, sent["hold_id"])


def _local_redis_reachable() -> bool:
    try:
        with socket.create_connection(("localhost", 6379), timeout=0.5):
            return True
    except OSError:
        return False


@pytest.mark.skipif(not _local_redis_reachable(), reason="no Redis on localhost:6379")
class TestRealLua:
    """The real scripts on a real Redis, in a throwaway key namespace that is deleted afterwards."""

    @pytest.fixture
    async def real(self):
        import redis.asyncio as aioredis

        client = aioredis.from_url("redis://localhost:6379/0", decode_responses=True)
        prefix = f"sec3-credit-hold-test-{uuid4().hex}"
        try:
            await client.ping()
        except Exception:
            await client.aclose()
            pytest.skip("Redis on localhost:6379 did not answer")
        with patch.object(holds, "KEY_PREFIX", prefix), patch.object(holds, "_async_client", lambda: client):
            try:
                yield client
            finally:
                leftovers = [key async for key in client.scan_iter(f"{prefix}:*")]
                if leftovers:
                    await client.delete(*leftovers)
                await client.aclose()

    @staticmethod
    def _balance(value):
        async def read():
            return value

        return read

    async def test_only_one_of_many_concurrent_reservations_takes_the_last_credit(self, real):
        tenant = uuid4()
        decisions = await asyncio.gather(
            *(holds.check_or_reserve(tenant, 1, self._balance(1), f"hold_{i}") for i in range(25))
        )
        assert sum(d.fits for d in decisions) == 1
        assert await real.zcard(holds._keys(tenant)[0]) == 1

    async def test_check_release_rename_and_expiry(self, real):
        tenant = uuid4()
        key, epoch_key = holds._keys(tenant)

        assert (await holds.check_or_reserve(tenant, 51, self._balance(30), "hold_a")).fits is False
        assert (await holds.check_or_reserve(tenant, 51, self._balance(60), "hold_a")).fits is True
        blocked = await holds.check_or_reserve(tenant, 51, self._balance(60), "hold_b")
        assert (blocked.fits, blocked.held) == (False, 51)
        # A check without an id counts the hold and adds nothing
        assert (await holds.check_or_reserve(tenant, 51, self._balance(60))).fits is False
        assert await real.zrange(key, 0, -1) == ["51:hold_a"]

        assert await holds.refresh(tenant, "hold_a", "msg_123") is True
        assert await real.zrange(key, 0, -1) == ["51:msg_123"]
        assert await holds.refresh(tenant, "hold_a") is False

        assert await holds.release(tenant, "msg_123") is True
        assert await real.get(epoch_key) == "1"
        assert await holds.release(tenant, "msg_123") is False
        assert (await holds.check_or_reserve(tenant, 51, self._balance(60), "hold_b")).fits is True

        # Expire hold_b by moving its score into the past: it stops counting and is dropped
        await real.zadd(key, {"51:hold_b": 1})
        assert (await holds.check_or_reserve(tenant, 51, self._balance(60), "hold_c")).fits is True
        assert await real.zrange(key, 0, -1) == ["51:hold_c"]
        assert 0 < await real.ttl(key) <= holds.HOLD_TTL_SECONDS + 60

    async def test_a_release_between_read_and_script_forces_a_fresh_read(self, real):
        tenant = uuid4()
        assert (await holds.check_or_reserve(tenant, 1, self._balance(1), "hold_a")).fits
        reads = []

        async def read():
            reads.append(1)
            if len(reads) == 1:
                await holds.release(tenant, "hold_a")  # the charge committed and released while we were reading
                return 1  # the stale value
            return 0

        decision = await holds.check_or_reserve(tenant, 1, read, "hold_b")
        assert decision.fits is False
        assert len(reads) == 2
