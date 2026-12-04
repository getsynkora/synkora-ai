"""Provisioning: only an operator-approved manager may hand out paid plans, credits or renewals."""

from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.subscription_plan import PlanTier
from src.models.tenant_subscription import SubscriptionStatus
from src.services.tenant_provisioning_service import ProvisioningError, TenantProvisioningService


def _plan(tier=PlanTier.PROFESSIONAL, monthly="99.00", active=True):
    return MagicMock(id=uuid4(), tier=tier, price_monthly=Decimal(monthly), price_yearly=None, is_active=active)


FREE = _plan(PlanTier.FREE, "0")
PAID = _plan()


def _service(external_billing=False, can_manage_tenants=False):
    db = AsyncMock(spec=AsyncSession)
    db.add = MagicMock()
    db.scalar = AsyncMock(return_value=0)
    manager = MagicMock(id=uuid4(), external_billing=external_billing, can_manage_tenants=can_manage_tenants)
    service = TenantProvisioningService(db, manager)
    service._ensure_below_workspace_limit = AsyncMock()
    service._start_subscription = AsyncMock()
    return service


class TestCreateTenant:
    async def test_a_self_serve_manager_cannot_create_a_workspace_on_a_paid_plan(self):
        service = _service()
        service._resolve_plan = AsyncMock(return_value=PAID)
        with pytest.raises(ProvisioningError) as err:
            await service.create_tenant("Acme", plan="Professional")
        assert err.value.status_code == 403
        service.db.add.assert_not_called()
        service._start_subscription.assert_not_called()

    async def test_a_self_serve_manager_gets_the_free_plan_with_no_credit_grant(self):
        service = _service()
        service._resolve_plan = AsyncMock(return_value=FREE)
        await service.create_tenant("Acme", plan="Free")
        service.db.add.assert_called_once()
        # No subscription is started, so SubscriptionService never grants the plan's monthly credits
        service._start_subscription.assert_not_called()

    async def test_a_self_serve_manager_can_still_create_a_workspace_without_a_plan(self):
        service = _service()
        await service.create_tenant("Acme")
        service.db.add.assert_called_once()

    @pytest.mark.parametrize("approval", [{"external_billing": True}, {"can_manage_tenants": True}])
    async def test_an_approved_manager_works_as_before(self, approval):
        service = _service(**approval)
        service._resolve_plan = AsyncMock(return_value=PAID)
        await service.create_tenant("Acme", plan="Professional")
        service._start_subscription.assert_awaited_once()
        assert service._start_subscription.await_args.args[1] is PAID

    async def test_a_zero_priced_plan_on_a_paid_tier_is_not_free(self):
        service = _service()
        service._resolve_plan = AsyncMock(return_value=_plan(PlanTier.ENTERPRISE, "0"))
        with pytest.raises(ProvisioningError):
            await service.create_tenant("Acme", plan="Partner")

    async def test_the_workspace_limit_applies_to_every_manager(self):
        for approval in ({}, {"external_billing": True}, {"can_manage_tenants": True}):
            service = _service(**approval)
            service._ensure_below_workspace_limit = AsyncMock(side_effect=ProvisioningError("limit", 403))
            with pytest.raises(ProvisioningError):
                await service.create_tenant("Acme")


class TestSetSubscription:
    @pytest.mark.parametrize(
        "change",
        [
            {"plan": "Professional"},
            {"renew": True},
            {"status": "ACTIVE"},
            {"status": "TRIAL"},
            {"billing_cycle": "YEARLY"},
            {"period_end": __import__("datetime").datetime(2099, 1, 1)},
            {"cancel_at_period_end": False},
        ],
    )
    async def test_a_self_serve_manager_cannot_grant_anything(self, change):
        service = _service()
        service._resolve_plan = AsyncMock(return_value=PAID)
        service._latest_subscription = AsyncMock()
        with pytest.raises(ProvisioningError) as err:
            await service.set_subscription(MagicMock(id=uuid4()), **change)
        assert err.value.status_code == 403
        service._latest_subscription.assert_not_called()
        service.db.commit.assert_not_called()

    @pytest.mark.parametrize(
        "change", [{"status": "SUSPENDED"}, {"status": "CANCELLED"}, {"cancel_at_period_end": True}]
    )
    async def test_a_self_serve_manager_can_still_restrict_a_customer(self, change):
        service = _service()
        subscription = MagicMock(status=SubscriptionStatus.ACTIVE, plan_id=uuid4())
        service._latest_subscription = AsyncMock(return_value=subscription)
        service._announce = AsyncMock()
        await service.set_subscription(MagicMock(id=uuid4()), **change)
        service.db.commit.assert_awaited()

    async def test_an_approved_manager_can_renew_and_change_plans_as_before(self):
        service = _service(external_billing=True)
        subscription = MagicMock(status=SubscriptionStatus.ACTIVE, plan_id=PAID.id)
        service._resolve_plan = AsyncMock(return_value=PAID)
        service._latest_subscription = AsyncMock(return_value=subscription)
        service._announce = AsyncMock()
        with patch.object(service.subscriptions, "renew_subscription", AsyncMock(return_value=subscription)) as renew:
            await service.set_subscription(MagicMock(id=uuid4()), plan="Professional", renew=True)
        renew.assert_awaited_once()

    async def test_inactive_plans_cannot_be_assigned_by_anyone(self):
        service = _service(external_billing=True)
        result = MagicMock()
        result.scalars.return_value.first.return_value = _plan(active=False)
        service.db.execute = AsyncMock(return_value=result)
        with pytest.raises(ProvisioningError) as err:
            await service._resolve_plan("Retired")
        assert err.value.status_code == 409
