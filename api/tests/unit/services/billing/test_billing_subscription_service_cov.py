"""Additional unit tests for SubscriptionService error paths and alias helpers."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from src.services.billing.subscription_service import SubscriptionService


@pytest.fixture
def db():
    session = MagicMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    session.execute = AsyncMock(return_value=result)
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    return session


@pytest.fixture
def service(db):
    return SubscriptionService(db)


class TestErrorPaths:
    async def test_renew_with_missing_plan(self, service, db):
        subscription = SimpleNamespace(id=uuid4(), plan_id=uuid4())
        db.execute.return_value.scalar_one_or_none.return_value = subscription
        service.get_plan = AsyncMock(return_value=None)

        with pytest.raises(ValueError, match=f"Plan {subscription.plan_id} not found"):
            await service.renew_subscription(subscription.id)
        db.commit.assert_not_awaited()

    async def test_cancel_unknown_subscription(self, service, db):
        subscription_id = uuid4()
        with pytest.raises(ValueError, match=f"Subscription {subscription_id} not found"):
            await service.cancel_subscription(subscription_id)
        db.commit.assert_not_awaited()

    async def test_upgrade_to_unknown_plan(self, service):
        new_plan_id = uuid4()
        service.get_tenant_subscription = AsyncMock(return_value=SimpleNamespace(plan_id=uuid4()))
        service.get_plan = AsyncMock(return_value=None)

        with pytest.raises(ValueError, match=f"Plan {new_plan_id} not found"):
            await service.upgrade_subscription(uuid4(), new_plan_id)

    async def test_upgrade_when_current_plan_is_gone(self, service):
        current = SimpleNamespace(plan_id=uuid4())
        service.get_tenant_subscription = AsyncMock(return_value=current)
        service.get_plan = AsyncMock(side_effect=[SimpleNamespace(id=uuid4()), None])

        with pytest.raises(ValueError, match=f"Current plan {current.plan_id} not found"):
            await service.upgrade_subscription(uuid4(), uuid4())


class TestAliases:
    async def test_active_subscription_aliases_delegate(self, service):
        tenant_id = uuid4()
        subscription = SimpleNamespace(payment_provider="paddle")
        service.get_tenant_subscription = AsyncMock(return_value=subscription)

        assert await service.get_active_subscription(tenant_id) is subscription
        assert await service.get_subscription_by_tenant(tenant_id) is subscription
        assert service.get_tenant_subscription.await_args_list[0].args == (tenant_id,)

    async def test_available_plans_delegates_public_flag(self, service):
        plans = [SimpleNamespace(name="Free")]
        service.list_active_plans = AsyncMock(return_value=plans)
        assert await service.get_available_plans(public_only=True) is plans
        service.list_active_plans.assert_awaited_once_with(public_only=True)

    @pytest.mark.parametrize(
        ("subscription", "expected"),
        [
            (SimpleNamespace(payment_provider="paddle"), "paddle"),
            (SimpleNamespace(), "stripe"),
            (None, None),
        ],
    )
    async def test_payment_provider(self, service, subscription, expected):
        service.get_tenant_subscription = AsyncMock(return_value=subscription)
        assert await service.get_subscription_payment_provider(uuid4()) == expected
