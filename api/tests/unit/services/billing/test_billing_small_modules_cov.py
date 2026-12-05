"""Unit tests for small billing modules: credit_utils, discount_code_service, seed_plans."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.models.agent_discount_code import AgentDiscountCode, DiscountType
from src.models.credit_transaction import ActionType
from src.models.subscription_plan import PlanTier, SubscriptionPlan
from src.services.billing import credit_utils
from src.services.billing.discount_code_service import DiscountCodeService
from src.services.billing.seed_plans import seed_subscription_plans


def _result(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    result.scalar.return_value = value
    return result


@pytest.fixture
def db():
    session = MagicMock()
    session.execute = AsyncMock()
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    session.flush = AsyncMock()
    return session


class TestCreditUtils:
    @pytest.mark.parametrize(
        ("model", "expected"),
        [
            ("GPT-4o", ActionType.CHAT_MESSAGE_GPT4),
            ("gpt-3.5-turbo", ActionType.CHAT_MESSAGE_GPT35),
            ("azure/gpt-35-turbo", ActionType.CHAT_MESSAGE_GPT35),
            ("Claude-3-Opus", ActionType.CHAT_MESSAGE_CLAUDE),
            ("gemini-1.5-pro", ActionType.CHAT_MESSAGE_GEMINI),
            ("llama3", ActionType.CHAT_MESSAGE_GPT35),
        ],
    )
    def test_get_chat_action_type(self, model, expected):
        assert credit_utils.get_chat_action_type(model) == expected

    @pytest.mark.parametrize(("available", "sufficient"), [(5, True), (2, True), (1, False)])
    async def test_check_sufficient_credits(self, db, available, sufficient):
        tenant_id = uuid4()
        with patch.object(credit_utils, "CreditService") as service_cls:
            service_cls.return_value.get_available_credits = AsyncMock(return_value=available)
            result = await credit_utils.check_sufficient_credits(db, tenant_id, ActionType.FILE_UPLOAD)

        assert result == (sufficient, available, 2)
        service_cls.assert_called_once_with(db)
        service_cls.return_value.get_available_credits.assert_awaited_once_with(tenant_id)


def _discount(**overrides):
    values = {
        "is_active": True,
        "valid_from": None,
        "valid_until": None,
        "max_uses": None,
        "used_count": 0,
        "discount_type": DiscountType.PERCENTAGE,
        "discount_value": Decimal("25"),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class TestDiscountCreate:
    async def test_creates_normalised_code(self, db):
        db.execute.return_value = _result(None)
        pricing_id, tenant_id = uuid4(), uuid4()

        created = await DiscountCodeService.create_code(
            pricing_id, tenant_id, "  save10 ", DiscountType.PERCENTAGE, Decimal("10"), db, max_uses=3
        )

        assert isinstance(created, AgentDiscountCode)
        assert created.code == "SAVE10"
        assert created.agent_pricing_id == pricing_id
        assert created.tenant_id == tenant_id
        assert created.max_uses == 3
        assert created.is_active is True
        db.add.assert_called_once_with(created)
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(created)

    async def test_duplicate_code_rejected(self, db):
        db.execute.return_value = _result(_discount())
        with pytest.raises(ValueError, match="Code 'SAVE10' already exists"):
            await DiscountCodeService.create_code(
                uuid4(), uuid4(), "save10", DiscountType.FLAT_CREDITS, Decimal("5"), db
            )
        db.add.assert_not_called()
        db.commit.assert_not_awaited()


class TestDiscountValidate:
    async def test_unknown_code(self, db):
        db.execute.return_value = _result(None)
        assert await DiscountCodeService.validate_code("nope", uuid4(), db) is None

    async def test_valid_code_returned(self, db):
        now = datetime.now(UTC)
        discount = _discount(
            valid_from=now - timedelta(days=1), valid_until=now + timedelta(days=1), max_uses=2, used_count=1
        )
        db.execute.return_value = _result(discount)
        assert await DiscountCodeService.validate_code("ok", uuid4(), db) is discount

    @pytest.mark.parametrize(
        "overrides",
        [
            {"valid_from": datetime.now(UTC) + timedelta(days=1)},
            {"valid_until": datetime.now(UTC) - timedelta(days=1)},
            {"max_uses": 2, "used_count": 2},
        ],
        ids=["not-yet-valid", "expired", "used-up"],
    )
    async def test_invalid_codes_return_none(self, db, overrides):
        db.execute.return_value = _result(_discount(**overrides))
        assert await DiscountCodeService.validate_code("x", uuid4(), db) is None


class TestDiscountApplyAndConsume:
    async def test_not_found(self, db):
        db.execute.return_value = _result(None)
        with pytest.raises(ValueError, match="not found"):
            await DiscountCodeService.apply_and_consume(uuid4(), 100, db)

    @pytest.mark.parametrize(
        ("overrides", "message"),
        [
            ({"is_active": False}, "no longer active"),
            ({"valid_from": datetime.now(UTC) + timedelta(days=1)}, "not valid yet"),
            ({"valid_until": datetime.now(UTC) - timedelta(days=1)}, "expired"),
            ({"max_uses": 1, "used_count": 1}, "usage limit reached"),
        ],
    )
    async def test_revalidation_failures_do_not_consume(self, db, overrides, message):
        discount = _discount(**overrides)
        used_before = discount.used_count
        db.execute.return_value = _result(discount)

        with pytest.raises(ValueError, match=message):
            await DiscountCodeService.apply_and_consume(uuid4(), 100, db)

        assert discount.used_count == used_before
        db.flush.assert_not_awaited()

    @pytest.mark.parametrize(
        ("discount_type", "value", "base", "expected"),
        [
            (DiscountType.PERCENTAGE, "25", 200, 150),
            (DiscountType.PERCENTAGE, "150", 200, 0),
            (DiscountType.PERCENTAGE, "-10", 200, 200),
            (DiscountType.FLAT_CREDITS, "30", 200, 170),
            (DiscountType.FLAT_CREDITS, "500", 200, 0),
        ],
    )
    async def test_discount_math_and_usage_count(self, db, discount_type, value, base, expected):
        discount = _discount(discount_type=discount_type, discount_value=Decimal(value), used_count=4)
        db.execute.return_value = _result(discount)

        assert await DiscountCodeService.apply_and_consume(uuid4(), base, db) == expected

        assert discount.used_count == 5
        db.flush.assert_awaited_once()
        db.commit.assert_not_awaited()


ALL_TIERS = {PlanTier.FREE, PlanTier.HOBBY, PlanTier.STARTER, PlanTier.PROFESSIONAL, PlanTier.ENTERPRISE}


class TestSeedPlans:
    async def test_skips_when_plans_exist_and_not_updating(self, db):
        db.execute.return_value = _result(3)
        await seed_subscription_plans(db)
        db.add.assert_not_called()
        db.commit.assert_not_awaited()

    async def test_seeds_all_tiers_into_empty_table(self, db):
        db.execute.return_value = _result(None)
        await seed_subscription_plans(db)

        added = [call.args[0] for call in db.add.call_args_list]
        assert all(isinstance(plan, SubscriptionPlan) for plan in added)
        assert {plan.tier for plan in added} == ALL_TIERS
        assert len(added) == len(ALL_TIERS)
        free = next(plan for plan in added if plan.tier == PlanTier.FREE)
        assert free.price_monthly == Decimal("0.00")
        db.commit.assert_awaited_once()

    async def test_update_on_empty_table_creates_all(self, db):
        db.execute.return_value = _result(0)
        await seed_subscription_plans(db, update=True)
        assert db.add.call_count == len(ALL_TIERS)
        db.commit.assert_awaited_once()

    async def test_update_modifies_existing_and_creates_missing(self, db):
        existing_free = SimpleNamespace(tier=PlanTier.FREE, name="Old Free", credits_monthly=1)

        # First execute is the count; then one lookup per tier (FREE exists, the rest don't).
        db.execute.side_effect = [_result(1), _result(existing_free), *[_result(None)] * (len(ALL_TIERS) - 1)]

        await seed_subscription_plans(db, update=True)

        assert existing_free.name == "Free"
        assert existing_free.credits_monthly == 3000
        assert existing_free.tier == PlanTier.FREE
        created = [call.args[0] for call in db.add.call_args_list]
        assert {plan.tier for plan in created} == ALL_TIERS - {PlanTier.FREE}
        db.commit.assert_awaited_once()
