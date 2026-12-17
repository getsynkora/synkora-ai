from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.tenant_subscription import SubscriptionStatus
from src.services.billing.chat_billing_service import BillingErrorCode, ChatBillingService
from src.services.billing.quota_service import (
    DEFAULT_POOL_KEY,
    ConsumeResult,
    PlanFacts,
    PoolStatus,
    QuotaService,
    ReserveResult,
    SubscriptionFacts,
    TenantPlans,
)

POOLS = [
    {"key": "support", "label": "Support messages", "limit": 5},
    {"key": DEFAULT_POOL_KEY, "label": "Messages", "limit": 100},
]


def _status(used: int, limit: int = 5) -> PoolStatus:
    start = datetime(2026, 11, 1, tzinfo=UTC)
    return PoolStatus("support", "Support messages", limit, used, start, start + timedelta(days=30))


@pytest.fixture
def db():
    session = AsyncMock(spec=AsyncSession)
    session.execute = AsyncMock()
    session.scalar = AsyncMock()
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    session.savepoint = AsyncMock()
    session.begin_nested = AsyncMock(return_value=session.savepoint)
    return session


class TestFindPool:
    def test_matches_key(self):
        assert QuotaService._find_pool(POOLS, "support")["limit"] == 5

    def test_no_key_uses_default_pool(self):
        assert QuotaService._find_pool(POOLS, None)["key"] == DEFAULT_POOL_KEY

    def test_unknown_key_is_not_metered(self):
        assert QuotaService._find_pool(POOLS, "other") is None

    def test_plan_without_pools_is_not_metered(self):
        assert QuotaService._find_pool(None, "support") is None
        assert QuotaService._find_pool([], "support") is None


class TestPoolStatus:
    def test_remaining_never_negative(self):
        assert _status(used=7).remaining == 0
        assert _status(used=2).remaining == 3

    def test_exhausted_at_limit(self):
        assert not _status(used=4).exhausted
        assert _status(used=5).exhausted


class TestPeriod:
    def test_uses_subscription_period(self):
        start = datetime(2026, 11, 3, tzinfo=UTC)
        end = datetime(2026, 12, 3, tzinfo=UTC)
        sub = MagicMock(current_period_start=start, current_period_end=end)
        assert QuotaService._period(sub) == (start, end)

    def test_falls_back_to_calendar_month(self):
        sub = MagicMock(current_period_start=None, current_period_end=None)
        start, end = QuotaService._period(sub)
        assert start.day == 1 and start.hour == 0
        assert end > start


class TestConsume:
    async def test_no_subscription_is_not_metered(self, db):
        service = QuotaService(db)
        with patch.object(service, "_active_plan", AsyncMock(return_value=None)):
            assert await service.consume(uuid4(), "support", "msg_1") == ConsumeResult.NOT_METERED

    async def test_plan_without_pools_is_not_metered(self, db):
        service = QuotaService(db)
        sub = MagicMock(current_period_start=None, current_period_end=None)
        plan = MagicMock(quota_pools=None)
        with patch.object(service, "_active_plan", AsyncMock(return_value=(sub, plan))):
            assert await service.consume(uuid4(), "support", "msg_1") == ConsumeResult.NOT_METERED
        db.execute.assert_not_called()

    async def test_repeated_key_is_duplicate_and_not_counted(self, db):
        service = QuotaService(db)
        sub = MagicMock(current_period_start=None, current_period_end=None)
        plan = MagicMock(quota_pools=POOLS)
        already_counted = MagicMock()
        already_counted.scalar_one_or_none.return_value = None
        db.execute.return_value = already_counted
        with patch.object(service, "_active_plan", AsyncMock(return_value=(sub, plan))):
            result = await service.consume(uuid4(), "support", "msg_1")
        assert result == ConsumeResult.DUPLICATE
        assert db.execute.call_count == 1  # only the event insert, no counter update
        db.commit.assert_not_called()


class TestValidateQuota:
    def _quota(self, quota, status=None, unassigned=None):
        quota.return_value.precheck = AsyncMock(return_value=(unassigned, None if unassigned else status))
        quota.return_value.load_plans = AsyncMock(return_value=TenantPlans())

    async def test_not_metered_returns_none_so_credits_apply(self, db):
        service = ChatBillingService(db)
        with patch("src.services.billing.chat_billing_service.QuotaService") as quota:
            self._quota(quota)
            assert await service.validate_quota(uuid4(), "support") is None

    async def test_available_pool_is_valid(self, db):
        service = ChatBillingService(db)
        with patch("src.services.billing.chat_billing_service.QuotaService") as quota:
            self._quota(quota, status=_status(used=1))
            result = await service.validate_quota(uuid4(), "support")
        assert result.is_valid

    async def test_exhausted_pool_blocks_with_reset_date(self, db):
        service = ChatBillingService(db)
        with patch("src.services.billing.chat_billing_service.QuotaService") as quota:
            self._quota(quota, status=_status(used=5))
            result = await service.validate_quota(uuid4(), "support")
        assert not result.is_valid
        assert result.error.error_code == BillingErrorCode.QUOTA_EXCEEDED
        assert "Support messages" in result.error.message
        assert result.error.details["limit"] == 5

    async def test_agent_outside_the_plans_pools_gets_a_clear_error_not_a_credit_error(self, db):
        """Reproduces a misleading INSUFFICIENT_CREDITS for an agent whose pool the plan does not include."""
        service = ChatBillingService(db)
        with patch("src.services.billing.chat_billing_service.QuotaService") as quota:
            self._quota(quota, unassigned=["assistant", "operations"])
            result = await service.validate_quota(uuid4(), None)
        assert not result.is_valid
        assert result.error.error_code == BillingErrorCode.QUOTA_NOT_ASSIGNED
        assert "assistant, operations" in result.error.message
        assert result.error.details == {"pool": "default", "available_pools": ["assistant", "operations"]}


def _result(value):
    r = MagicMock()
    r.scalar_one_or_none.return_value = value
    r.first.return_value = value
    return r


class TestReserve:
    @pytest.fixture
    def metered(self):
        sub = MagicMock(current_period_start=None, current_period_end=None)
        return sub, MagicMock(quota_pools=POOLS)

    async def test_not_metered_without_pools(self, db):
        service = QuotaService(db)
        sub = MagicMock(current_period_start=None, current_period_end=None)
        with patch.object(service, "_active_plan", AsyncMock(return_value=(sub, MagicMock(quota_pools=None)))):
            assert await service.reserve(uuid4(), "support", "msg_1") == ReserveResult.NOT_METERED
        db.execute.assert_not_called()

    async def test_reserved_commits(self, db, metered):
        service = QuotaService(db)
        # event insert -> new id, counter upsert, conditional update -> new used value
        db.execute.side_effect = [_result(uuid4()), _result(None), _result(1)]
        with patch.object(service, "_active_plan", AsyncMock(return_value=metered)):
            assert await service.reserve(uuid4(), "support", "msg_1") == ReserveResult.RESERVED
        db.commit.assert_awaited_once()
        db.rollback.assert_not_called()

    async def test_full_pool_is_exhausted_and_rolls_back_the_event(self, db, metered):
        service = QuotaService(db)
        db.execute.side_effect = [_result(uuid4()), _result(None), _result(None)]  # update matched no row
        with patch.object(service, "_active_plan", AsyncMock(return_value=metered)):
            assert await service.reserve(uuid4(), "support", "msg_1") == ReserveResult.EXHAUSTED
        # only the savepoint is undone: a session rollback would expire the caller's loaded objects
        db.savepoint.rollback.assert_awaited_once()
        db.rollback.assert_not_called()
        db.commit.assert_not_called()

    async def test_same_key_twice_is_duplicate(self, db, metered):
        service = QuotaService(db)
        db.execute.side_effect = [_result(None)]
        with patch.object(service, "_active_plan", AsyncMock(return_value=metered)):
            assert await service.reserve(uuid4(), "support", "msg_1") == ReserveResult.DUPLICATE
        assert db.execute.call_count == 1
        db.rollback.assert_not_called()


class TestRelease:
    async def test_unknown_key_returns_false(self, db):
        db.execute.return_value = _result(None)
        assert await QuotaService(db).release(uuid4(), "msg_missing") is False
        db.commit.assert_not_called()

    async def test_known_key_gives_the_unit_back(self, db):
        db.execute.side_effect = [_result(("support", datetime(2026, 11, 1, tzinfo=UTC), 1)), _result(None)]
        assert await QuotaService(db).release(uuid4(), "msg_1") is True
        assert db.execute.call_count == 2
        db.commit.assert_awaited_once()


class TestUnassignedPool:
    POOLS_NO_DEFAULT = [{"key": "assistant", "label": "A", "limit": 10}]

    def _plan(self, pools):
        return MagicMock(quota_pools=pools)

    def test_plan_with_pools_but_none_matching_is_unassigned(self, db):
        service = QuotaService(db)
        assert service.unassigned_pools(self._plan(self.POOLS_NO_DEFAULT), None) == ["assistant"]
        assert service.unassigned_pools(self._plan(self.POOLS_NO_DEFAULT), "other") == ["assistant"]

    def test_matching_pool_or_a_plan_without_pools_is_not_unassigned(self, db):
        service = QuotaService(db)
        assert service.unassigned_pools(self._plan(self.POOLS_NO_DEFAULT), "assistant") is None
        assert service.unassigned_pools(self._plan(None), "anything") is None
        assert service.unassigned_pools(self._plan([]), None) is None

    async def test_reserve_and_consume_report_unassigned_instead_of_not_metered(self, db):
        service = QuotaService(db)
        sub = MagicMock(current_period_start=None, current_period_end=None)
        with patch.object(service, "_active_plan", AsyncMock(return_value=(sub, self._plan(self.POOLS_NO_DEFAULT)))):
            assert await service.reserve(uuid4(), None, "msg_1") == ReserveResult.UNASSIGNED
            assert await service.consume(uuid4(), None, "msg_1") == ConsumeResult.UNASSIGNED
        db.execute.assert_not_called()  # nothing is counted

    async def test_no_subscription_still_means_not_metered(self, db):
        service = QuotaService(db)
        with patch.object(service, "_active_plan", AsyncMock(return_value=None)):
            assert await service.reserve(uuid4(), None, "msg_1") == ReserveResult.NOT_METERED
            assert await service.unassigned_pool_keys(uuid4(), None) is None


class TestListPoolStatuses:
    async def test_one_plan_lookup_and_one_usage_query_however_many_pools(self, db):
        """Reproduces the plan being re-queried once per pool on every usage and billing call."""
        service = QuotaService(db)
        pools = [{"key": f"p{i}", "label": f"P{i}", "limit": 10} for i in range(5)]
        sub = MagicMock(current_period_start=datetime(2026, 11, 1, tzinfo=UTC), current_period_end=None)
        usage = MagicMock()
        usage.all.return_value = [("p1", 3), ("p4", 10)]
        db.execute.return_value = usage
        with patch.object(service, "_active_plan", AsyncMock(return_value=(sub, MagicMock(quota_pools=pools)))) as plan:
            statuses = await service.list_pool_statuses(uuid4())

        plan.assert_awaited_once()
        assert db.execute.await_count == 1
        assert [(s.key, s.used) for s in statuses] == [("p0", 0), ("p1", 3), ("p2", 0), ("p3", 0), ("p4", 10)]
        assert statuses[4].exhausted

    async def test_a_suspended_subscription_still_reports_its_usage(self, db):
        """Suspending used to drop the pools, so the usage read as 0 (and readers fell back to credits)."""
        service = QuotaService(db)
        pools = [{"key": "default", "label": "Messages", "limit": 50}]
        sub = MagicMock(current_period_start=datetime(2026, 11, 28, tzinfo=UTC), current_period_end=None)
        usage = MagicMock()
        usage.all.return_value = [("default", 50)]
        db.execute.return_value = usage
        with (
            patch.object(service, "_active_plan", AsyncMock(return_value=None)),
            patch.object(service, "_latest_plan", AsyncMock(return_value=(sub, MagicMock(quota_pools=pools)))),
        ):
            statuses = await service.list_pool_statuses(uuid4())

        assert [(s.key, s.used, s.limit) for s in statuses] == [("default", 50, 50)]

    async def test_no_subscription_at_all_reports_no_pools(self, db):
        service = QuotaService(db)
        with (
            patch.object(service, "_active_plan", AsyncMock(return_value=None)),
            patch.object(service, "_latest_plan", AsyncMock(return_value=None)),
        ):
            assert await service.list_pool_statuses(uuid4()) == []

    async def test_a_plan_without_pools_runs_no_usage_query(self, db):
        service = QuotaService(db)
        sub = MagicMock(current_period_start=None, current_period_end=None)
        with patch.object(service, "_active_plan", AsyncMock(return_value=(sub, MagicMock(quota_pools=None)))):
            assert await service.list_pool_statuses(uuid4()) == []
        db.execute.assert_not_called()


class TestInactiveSubscription:
    """Bots, widgets and the scheduler run no pre-check, so the reservation itself refuses inactive accounts."""

    @pytest.mark.parametrize(
        "status", [SubscriptionStatus.SUSPENDED, SubscriptionStatus.CANCELLED, SubscriptionStatus.EXPIRED]
    )
    async def test_a_suspended_cancelled_or_expired_subscription_is_refused(self, db, status):
        service = QuotaService(db)
        db.scalar.return_value = status
        with patch.object(service, "_active_plan", AsyncMock(return_value=None)):
            assert await service.reserve(uuid4(), "support", "msg_1") == ReserveResult.INACTIVE
        db.execute.assert_not_called()

    async def test_a_tenant_that_never_subscribed_is_not_metered(self, db):
        service = QuotaService(db)
        db.scalar.return_value = None
        with patch.object(service, "_active_plan", AsyncMock(return_value=None)):
            assert await service.reserve(uuid4(), "support", "msg_1") == ReserveResult.NOT_METERED

    async def test_the_most_recent_subscription_decides(self, db):
        service = QuotaService(db)
        db.scalar.return_value = SubscriptionStatus.CANCELLED
        await service._has_inactive_subscription(uuid4())
        sql = str(db.scalar.call_args[0][0])
        assert "ORDER BY tenant_subscriptions.created_at DESC" in sql and "LIMIT" in sql


class TestPrecheckReadsThePlanOnce:
    async def test_one_plan_read_gives_the_same_answers_as_the_two_separate_lookups(self, db):
        start = datetime(2026, 11, 1, tzinfo=UTC)
        sub = MagicMock(current_period_start=start, current_period_end=start + timedelta(days=30))
        plan = MagicMock(quota_pools=[{"key": "support", "label": "Support messages", "limit": 5}])
        db.scalar.return_value = 2
        tenant = uuid4()
        service = QuotaService(db)
        with patch.object(service, "_active_plan", AsyncMock(return_value=(sub, plan))) as active:
            available, status = await service.precheck(tenant, "support")
            assert active.await_count == 1
            assert available is None and status == await service.get_pool_status(tenant, "support")
            assert await service.precheck(tenant, "sales") == (["support"], None)
            assert await service.unassigned_pool_keys(tenant, "sales") == ["support"]

    async def test_without_an_active_plan_nothing_is_metered(self, db):
        service = QuotaService(db)
        with patch.object(service, "_active_plan", AsyncMock(return_value=None)):
            assert await service.precheck(uuid4(), "support") == (None, None)


class TestAgentPricingReadOnce:
    async def test_the_credit_check_and_the_paywall_share_one_read_of_the_agents_price(self, db):
        from src.models.agent_pricing import PricingModel

        pricing = MagicMock(pricing_model=PricingModel.PER_USE, credits_per_use=4)
        agent_id = uuid4()
        service = ChatBillingService(db)
        with patch(
            "src.services.billing.agent_pricing_service.AgentPricingService.get_agent_pricing",
            AsyncMock(return_value=pricing),
        ) as read:
            base = await service.chat_credit_cost("claude-sonnet-4", None)
            assert await service.chat_credit_cost("claude-sonnet-4", agent_id) == base + 4
            assert await service.agent_pricing(agent_id) is pricing
        read.assert_awaited_once()

    async def test_an_agent_without_a_price_is_also_read_only_once(self, db):
        service = ChatBillingService(db)
        with patch(
            "src.services.billing.agent_pricing_service.AgentPricingService.get_agent_pricing",
            AsyncMock(return_value=None),
        ) as read:
            agent_id = uuid4()
            assert await service.agent_pricing(agent_id) is None
            assert await service.agent_pricing(agent_id) is None
        read.assert_awaited_once()


def _row(status, plan=True, pools=None):
    return SubscriptionFacts(status, None, None), (PlanFacts(pools) if plan else None)


class TestTenantPlansPicks:
    """One read of the tenant's subscriptions answers what four separate queries used to."""

    def test_no_rows(self):
        plans = TenantPlans()
        assert plans.active is None and plans.current is None and plans.has_inactive is False

    def test_active_is_the_newest_active_or_trial_row_with_a_plan(self):
        cancelled, trial, active = (
            _row(SubscriptionStatus.CANCELLED),
            _row(SubscriptionStatus.TRIAL),
            _row(SubscriptionStatus.ACTIVE),
        )
        assert TenantPlans(rows=(cancelled, trial, active)).active == trial
        assert TenantPlans(rows=(_row(SubscriptionStatus.ACTIVE, plan=False), active)).active == active

    def test_current_is_the_newest_active_row_otherwise_the_newest(self):
        cancelled, active = _row(SubscriptionStatus.CANCELLED), _row(SubscriptionStatus.ACTIVE)
        assert TenantPlans(rows=(cancelled, active)).current is active[0]
        assert TenantPlans(rows=(cancelled, _row(SubscriptionStatus.EXPIRED))).current is cancelled[0]

    @pytest.mark.parametrize(
        "status", [SubscriptionStatus.SUSPENDED, SubscriptionStatus.CANCELLED, SubscriptionStatus.EXPIRED]
    )
    def test_the_newest_row_decides_whether_the_tenant_is_inactive(self, status):
        assert TenantPlans(rows=(_row(status), _row(SubscriptionStatus.ACTIVE))).has_inactive is True
        assert TenantPlans(rows=(_row(SubscriptionStatus.ACTIVE), _row(status))).has_inactive is False


class TestSubscriptionsAreReadOncePerChat:
    async def test_the_validity_check_and_the_quota_check_share_one_read(self, db):
        tenant = uuid4()
        service = ChatBillingService(db)
        with patch("src.services.billing.chat_billing_service.QuotaService") as quota:
            quota.return_value.load_plans = AsyncMock(return_value=TenantPlans())
            quota.return_value.precheck = AsyncMock(return_value=(None, None))
            assert (await service.validate_subscription(tenant)).is_valid
            assert await service.validate_quota(tenant, "support") is None
        quota.return_value.load_plans.assert_awaited_once_with(tenant)
        assert quota.return_value.precheck.await_args.kwargs["plans"] == TenantPlans()

    async def test_a_reservation_given_the_subscriptions_reads_none_itself(self, db):
        service = QuotaService(db)
        with patch.object(service, "_active_plan", AsyncMock()) as active:
            result = await service.reserve(uuid4(), "support", "msg_1", plans=TenantPlans())
        assert result == ReserveResult.NOT_METERED
        active.assert_not_awaited()
        db.execute.assert_not_awaited()
        db.scalar.assert_not_awaited()

    async def test_a_reservation_given_an_inactive_tenant_is_refused(self, db):
        plans = TenantPlans(rows=(_row(SubscriptionStatus.SUSPENDED),))
        assert await QuotaService(db).reserve(uuid4(), "support", "msg_1", plans=plans) == ReserveResult.INACTIVE


class TestLoadPlans:
    async def test_one_query_returns_plain_values_newest_first(self, db):
        from sqlalchemy.dialects import postgresql

        start = datetime(2026, 12, 1, tzinfo=UTC)
        db.execute.return_value.all = MagicMock(
            return_value=[
                (SubscriptionStatus.CANCELLED, None, None, None, None, None),
                (
                    SubscriptionStatus.ACTIVE,
                    start,
                    None,
                    uuid4(),
                    [{"key": "support", "limit": 5}],
                    {"max_messages_per_conversation": 50},
                ),
            ]
        )
        plans = await QuotaService(db).load_plans(uuid4())

        db.execute.assert_awaited_once()
        sql = str(db.execute.await_args.args[0].compile(dialect=postgresql.dialect()))
        assert "LEFT OUTER JOIN" in sql and "ORDER BY tenant_subscriptions.created_at DESC" in sql
        assert plans.rows[0] == (SubscriptionFacts(SubscriptionStatus.CANCELLED, None, None), None)
        assert plans.active == (
            SubscriptionFacts(SubscriptionStatus.ACTIVE, start, None),
            PlanFacts([{"key": "support", "limit": 5}], {"max_messages_per_conversation": 50}),
        )
        assert plans.has_inactive is True
