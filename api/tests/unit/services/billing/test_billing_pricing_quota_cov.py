"""Additional unit tests for agent_pricing_service, agent_user_subscription_service and quota_service."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.models.agent_pricing import PricingModel
from src.models.agent_user_subscription import SubscriptionAccessStatus
from src.models.tenant_subscription import SubscriptionStatus
from src.services.billing import agent_user_subscription_service as aus_mod
from src.services.billing.agent_pricing_service import AgentPricingService
from src.services.billing.agent_user_subscription_service import AgentUserSubscriptionService, _hash_token, _origin
from src.services.billing.discount_code_service import DiscountCodeService
from src.services.billing.quota_service import ConsumeResult, QuotaService


def _result(value=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    result.scalar_one.return_value = value
    return result


@pytest.fixture
def db():
    session = MagicMock()
    session.execute = AsyncMock(return_value=_result(None))
    session.scalar = AsyncMock(return_value=None)
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    session.rollback = AsyncMock()
    return session


def _pricing(**overrides):
    values = {
        "id": uuid4(),
        "pricing_model": PricingModel.PER_USE,
        "credits_per_use": 3,
        "revenue_share_percentage": Decimal("70"),
        "monthly_subscription_credits": 400,
        "session_credits": 5,
        "daily_credits": 20,
        "weekly_credits": 90,
        "email_subscription_price_cents": None,
        "trial_messages": None,
        "is_active": True,
        "is_free": False,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class TestAgentPricingService:
    @pytest.mark.parametrize(
        "call",
        [
            lambda: AgentPricingService.create_agent_pricing(uuid4(), uuid4(), PricingModel.PER_USE),
            lambda: AgentPricingService.update_agent_pricing(uuid4()),
            lambda: AgentPricingService.get_agent_earnings(uuid4()),
            lambda: AgentPricingService.get_creator_earnings(uuid4()),
            lambda: AgentPricingService.get_top_earning_agents(),
        ],
    )
    async def test_db_session_is_required(self, call):
        with pytest.raises(ValueError, match="Database session is required"):
            await call()

    async def test_update_unknown_pricing(self, db):
        with pytest.raises(ValueError, match="Pricing configuration not found"):
            await AgentPricingService.update_agent_pricing(uuid4(), credits_per_use=1, db=db)
        db.commit.assert_not_awaited()

    async def test_update_applies_only_provided_fields(self, db):
        pricing = _pricing()
        db.execute.return_value = _result(pricing)

        updated = await AgentPricingService.update_agent_pricing(
            uuid4(),
            pricing_model=PricingModel.SUBSCRIPTION,
            revenue_share_percentage=Decimal("55"),
            monthly_subscription_credits=900,
            is_active=False,
            db=db,
        )

        assert updated is pricing
        assert pricing.pricing_model == PricingModel.SUBSCRIPTION
        assert pricing.revenue_share_percentage == Decimal("55")
        assert pricing.monthly_subscription_credits == 900
        assert pricing.is_active is False
        assert pricing.credits_per_use == 3
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(pricing)

    async def test_subscription_agents_charge_only_base_cost(self, db):
        db.execute.return_value = _result(_pricing(pricing_model=PricingModel.SUBSCRIPTION))
        assert await AgentPricingService.calculate_agent_cost(uuid4(), 2, db) == 2

    async def test_tier_cost_without_discount(self, db):
        assert await AgentPricingService.calculate_agent_cost_by_tier(_pricing(), "WEEKLY", db) == 90

    @pytest.mark.parametrize("tier", ["LIFETIME", "DAILY"])
    async def test_tier_without_configured_cost(self, db, tier):
        with pytest.raises(ValueError, match=f"No credit cost configured for tier '{tier}'"):
            await AgentPricingService.calculate_agent_cost_by_tier(_pricing(daily_credits=None), tier, db)

    async def test_tier_cost_with_valid_discount(self, db):
        pricing = _pricing()
        discount = SimpleNamespace(id=uuid4())
        with (
            patch.object(DiscountCodeService, "validate_code", AsyncMock(return_value=discount)) as validate,
            patch.object(DiscountCodeService, "apply_and_consume", AsyncMock(return_value=15)) as apply,
        ):
            assert await AgentPricingService.calculate_agent_cost_by_tier(pricing, "DAILY", db, "SAVE") == 15

        validate.assert_awaited_once_with("SAVE", pricing.id, db)
        apply.assert_awaited_once_with(discount.id, 20, db)

    async def test_tier_cost_with_invalid_discount_charges_full_price(self, db):
        with (
            patch.object(DiscountCodeService, "validate_code", AsyncMock(return_value=None)),
            patch.object(DiscountCodeService, "apply_and_consume", AsyncMock()) as apply,
        ):
            assert await AgentPricingService.calculate_agent_cost_by_tier(_pricing(), "SESSION", db, "BAD") == 5
        apply.assert_not_awaited()

    @pytest.mark.parametrize("pricing", [None, _pricing(is_free=True)])
    async def test_upsell_prompt_is_none_for_free_agents(self, db, pricing):
        db.execute.return_value = _result(pricing)
        assert await AgentPricingService.get_upsell_prompt(uuid4(), db) is None

    @pytest.mark.parametrize(("profile", "slug"), [(SimpleNamespace(slug="my-agent"), "my-agent"), (None, None)])
    async def test_upsell_prompt_for_paid_agent(self, db, profile, slug):
        pricing = _pricing()
        db.execute.side_effect = [_result(pricing), _result(profile)]

        prompt = await AgentPricingService.get_upsell_prompt(uuid4(), db)

        assert prompt["pricing_id"] == str(pricing.id)
        assert prompt["pricing_model"] == PricingModel.PER_USE
        assert (prompt["session_credits"], prompt["daily_credits"], prompt["weekly_credits"]) == (5, 20, 90)
        assert prompt["monthly_credits"] == 400
        assert prompt["trial_messages"] == 0
        assert prompt["slug"] == slug


class TestAgentUserSubscriptionService:
    def test_origin_rejects_unparseable_port(self):
        assert _origin("https://example.com:99999/path") is None

    async def test_checkout_rejects_tier_without_price(self, db):
        db.execute.return_value = _result(_pricing(weekly_credits=None))
        with (
            patch.object(aus_mod.stripe.checkout.Session, "create") as create,
            pytest.raises(ValueError, match="No price configured for tier 'WEEKLY'"),
        ):
            await AgentUserSubscriptionService.create_stripe_checkout_session(
                uuid4(), uuid4(), "WEEKLY", "g@example.com", "https://ok", "https://no", db
            )
        create.assert_not_called()

    async def test_cancel_unknown_subscription(self, db):
        with pytest.raises(ValueError, match="Subscription not found"):
            await AgentUserSubscriptionService.cancel_subscription(uuid4(), db)

    async def test_cancel_rejects_other_tenant(self, db):
        db.execute.return_value = _result(SimpleNamespace(subscriber_tenant_id=uuid4(), guest_token_hash=None))
        with pytest.raises(ValueError, match="Access denied"):
            await AgentUserSubscriptionService.cancel_subscription(uuid4(), db, subscriber_tenant_id=uuid4())
        db.commit.assert_not_awaited()

    async def test_cancel_rejects_wrong_guest_token(self, db):
        db.execute.return_value = _result(
            SimpleNamespace(subscriber_tenant_id=None, guest_token_hash=_hash_token("right"))
        )
        with pytest.raises(ValueError, match="Access denied"):
            await AgentUserSubscriptionService.cancel_subscription(uuid4(), db, guest_token="wrong")
        db.commit.assert_not_awaited()

    async def test_cancel_by_guest_token(self, db):
        sub = SimpleNamespace(
            subscriber_tenant_id=None,
            guest_token_hash=_hash_token("right"),
            status=SubscriptionAccessStatus.ACTIVE,
            cancelled_at=None,
        )
        db.execute.return_value = _result(sub)

        assert await AgentUserSubscriptionService.cancel_subscription(uuid4(), db, guest_token="right") is sub

        assert sub.status == SubscriptionAccessStatus.CANCELLED
        assert sub.cancelled_at is not None
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(sub)

    async def test_cancel_by_owning_tenant(self, db):
        tenant_id = uuid4()
        sub = SimpleNamespace(subscriber_tenant_id=tenant_id, status=SubscriptionAccessStatus.ACTIVE)
        db.execute.return_value = _result(sub)
        await AgentUserSubscriptionService.cancel_subscription(uuid4(), db, subscriber_tenant_id=tenant_id)
        assert sub.status == SubscriptionAccessStatus.CANCELLED

    async def test_expire_stale_subscriptions_returns_rowcount(self, db):
        db.execute.return_value = SimpleNamespace(rowcount=4)
        assert await AgentUserSubscriptionService.expire_stale_subscriptions(db) == 4
        assert str(db.execute.await_args.args[0]).startswith("UPDATE agent_user_subscriptions")
        db.commit.assert_awaited_once()

    async def test_convert_guest_without_active_subscription(self, db):
        with pytest.raises(ValueError, match="No active guest subscription"):
            await AgentUserSubscriptionService.convert_guest_to_account("tok", uuid4(), db)

    async def test_convert_guest_to_account_clears_guest_identity(self, db):
        sub = SimpleNamespace(subscriber_tenant_id=None, guest_token_hash="h", guest_email="g@example.com")
        db.execute.return_value = _result(sub)
        tenant_id = uuid4()

        assert await AgentUserSubscriptionService.convert_guest_to_account("tok", tenant_id, db) is sub

        assert sub.subscriber_tenant_id == tenant_id
        assert sub.guest_token_hash is None
        assert sub.guest_email is None
        db.commit.assert_awaited_once()


POOLS = [{"key": "default", "label": "Messages", "limit": 10}, {"key": "premium", "limit": 2}]
TENANT = uuid4()


def _subscription():
    start = datetime(2025, 3, 1, tzinfo=UTC)
    return SimpleNamespace(current_period_start=start, current_period_end=start + timedelta(days=30))


class TestQuotaService:
    async def test_active_and_latest_plan_unpack_rows(self, db):
        sub, plan = _subscription(), SimpleNamespace(quota_pools=POOLS)
        db.execute.return_value.first.return_value = (sub, plan)
        service = QuotaService(db)

        assert await service._active_plan(TENANT) == (sub, plan)
        assert await service._latest_plan(TENANT) == (sub, plan)

    async def test_active_and_latest_plan_without_rows(self, db):
        db.execute.return_value.first.return_value = None
        service = QuotaService(db)
        assert await service._active_plan(TENANT) is None
        assert await service._latest_plan(TENANT) is None

    @pytest.mark.parametrize(
        ("status", "expected"), [(SubscriptionStatus.SUSPENDED, SubscriptionStatus.SUSPENDED.value), (None, None)]
    )
    async def test_latest_subscription_status(self, db, status, expected):
        db.scalar.return_value = status
        assert await QuotaService(db).latest_subscription_status(TENANT) == expected

    async def test_pool_status_without_active_plan(self, db):
        service = QuotaService(db)
        service._active_plan = AsyncMock(return_value=None)
        assert await service.get_pool_status(TENANT, "default") is None

    async def test_pool_status_for_unmetered_pool(self, db):
        service = QuotaService(db)
        service._active_plan = AsyncMock(return_value=(_subscription(), SimpleNamespace(quota_pools=POOLS)))
        assert await service.get_pool_status(TENANT, "other") is None
        db.scalar.assert_not_awaited()

    async def test_pool_status_reports_usage_for_period(self, db):
        sub = _subscription()
        service = QuotaService(db)
        service._active_plan = AsyncMock(return_value=(sub, SimpleNamespace(quota_pools=POOLS)))
        db.scalar.return_value = 4

        status = await service.get_pool_status(TENANT, None)

        assert (status.key, status.label, status.limit, status.used) == ("default", "Messages", 10, 4)
        assert (status.period_start, status.period_end) == (sub.current_period_start, sub.current_period_end)

    async def test_pool_status_unused_pool_uses_key_as_label(self, db):
        service = QuotaService(db)
        service._active_plan = AsyncMock(return_value=(_subscription(), SimpleNamespace(quota_pools=POOLS)))
        status = await service.get_pool_status(TENANT, "premium")
        assert (status.label, status.used, status.limit) == ("premium", 0, 2)

    async def _consume(self, db, counter_used, amount=1):
        sub = _subscription()
        service = QuotaService(db)
        service._active_plan = AsyncMock(return_value=(sub, SimpleNamespace(quota_pools=POOLS)))
        service._notify_thresholds = AsyncMock()
        counter = SimpleNamespace(used=counter_used)
        db.execute.side_effect = [_result(uuid4()), _result(None), _result(counter)]

        outcome = await service.consume(TENANT, "premium", "msg-1", amount=amount)
        return outcome, counter, service, sub

    async def test_consume_increments_locked_counter(self, db):
        outcome, counter, service, sub = await self._consume(db, counter_used=None)

        assert outcome == ConsumeResult.CONSUMED
        assert counter.used == 1
        db.commit.assert_awaited_once()
        service._notify_thresholds.assert_awaited_once_with(TENANT, POOLS[1], sub.current_period_start, 1)
        assert "FOR UPDATE" in str(db.execute.await_args_list[2].args[0])

    async def test_consume_reports_overshoot_but_keeps_true_count(self, db):
        outcome, counter, _, _ = await self._consume(db, counter_used=2)
        assert outcome == ConsumeResult.OVER_LIMIT
        assert counter.used == 3

    async def test_consume_duplicate_key_changes_nothing(self, db):
        service = QuotaService(db)
        service._active_plan = AsyncMock(return_value=(_subscription(), SimpleNamespace(quota_pools=POOLS)))
        db.execute.return_value = _result(None)

        assert await service.consume(TENANT, "default", "msg-1") == ConsumeResult.DUPLICATE

        assert db.execute.await_count == 1
        db.commit.assert_not_awaited()
        db.rollback.assert_not_awaited()
