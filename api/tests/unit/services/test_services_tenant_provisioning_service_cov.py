"""Additional unit tests for TenantProvisioningService (DB session and collaborating services mocked)."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.models.tenant_subscription import BillingCycle, SubscriptionStatus
from src.services import tenant_provisioning_service as svc
from src.services.tenant_provisioning_service import ProvisioningError, TenantProvisioningService, describe_tenant

MANAGER_ID = uuid4()
START = datetime(2026, 1, 1, tzinfo=UTC)
CYCLE = next(iter(BillingCycle))


def _result(value=None, items=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    result.scalars.return_value.all.return_value = items or []
    result.scalars.return_value.first.return_value = value
    return result


@pytest.fixture
def db():
    session = MagicMock()
    session.execute = AsyncMock(return_value=_result())
    session.scalar = AsyncMock(return_value=None)
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    session.flush = AsyncMock()
    session.rollback = AsyncMock()
    return session


@pytest.fixture
def service(db):
    manager = SimpleNamespace(id=MANAGER_ID, external_billing=True, can_manage_tenants=False)
    return TenantProvisioningService(db, manager)


def _subscription(**overrides):
    values = {
        "id": uuid4(),
        "plan_id": uuid4(),
        "status": SubscriptionStatus.ACTIVE,
        "billing_cycle": None,
        "current_period_start": None,
        "current_period_end": None,
        "cancel_at_period_end": False,
        "cancelled_at": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class TestListTenants:
    async def test_returns_rows_and_total_scoped_to_manager(self, service, db):
        tenants = [SimpleNamespace(id=uuid4()), SimpleNamespace(id=uuid4())]
        db.execute.return_value = _result(items=tenants)
        db.scalar.return_value = 7

        rows, total = await service.list_tenants(limit=2, offset=4)

        assert rows == tenants
        assert total == 7
        params = db.execute.await_args.args[0].compile().params
        assert MANAGER_ID in params.values()
        assert "external_ref" not in str(db.execute.await_args.args[0].compile()).split("WHERE", 1)[1]

    async def test_external_ref_filter_and_missing_count(self, service, db):
        rows, total = await service.list_tenants(external_ref="cust-42")

        assert rows == []
        assert total == 0
        for statement in (db.execute.await_args.args[0], db.scalar.await_args.args[0]):
            assert "cust-42" in statement.compile().params.values()


class TestUpdateTenant:
    async def test_renames_and_changes_free_external_ref(self, service, db):
        tenant = SimpleNamespace(name="Old", external_ref="old-ref")

        updated = await service.update_tenant(tenant, name="New", external_ref="new-ref")

        assert updated is tenant
        assert tenant.name == "New"
        assert tenant.external_ref == "new-ref"
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(tenant)

    async def test_unchanged_external_ref_is_not_checked(self, service, db):
        tenant = SimpleNamespace(name="Old", external_ref="same")

        await service.update_tenant(tenant, external_ref="same")

        assert tenant.name == "Old"
        db.scalar.assert_not_awaited()
        db.commit.assert_awaited_once()

    async def test_taken_external_ref_is_a_conflict(self, service, db):
        db.scalar.return_value = uuid4()
        tenant = SimpleNamespace(name="Old", external_ref="old-ref")

        with pytest.raises(ProvisioningError, match="already exists") as err:
            await service.update_tenant(tenant, external_ref="taken")

        assert err.value.status_code == 409
        assert tenant.external_ref == "old-ref"
        db.commit.assert_not_awaited()


class TestResolvePlan:
    async def test_unknown_plan_is_not_found(self, service):
        with pytest.raises(ProvisioningError, match="'gold' not found") as err:
            await service._resolve_plan("gold")

        assert err.value.status_code == 404

    async def test_inactive_plan_cannot_be_assigned(self, service, db):
        db.execute.return_value = _result(SimpleNamespace(is_active=False))

        with pytest.raises(ProvisioningError, match="is not available") as err:
            await service._resolve_plan(str(uuid4()))

        assert err.value.status_code == 409

    async def test_active_plan_is_returned(self, service, db):
        plan = SimpleNamespace(is_active=True)
        db.execute.return_value = _result(plan)

        assert await service._resolve_plan("pro") is plan


class TestApplyPeriod:
    def test_start_without_end_defaults_to_thirty_days(self):
        subscription = _subscription()

        TenantProvisioningService._apply_period(subscription, START, None)

        assert subscription.current_period_start == START
        assert subscription.current_period_end == START + timedelta(days=30)

    def test_start_replaces_a_stale_end(self):
        subscription = _subscription(current_period_end=START - timedelta(days=1))

        TenantProvisioningService._apply_period(subscription, START, None)

        assert subscription.current_period_end == START + timedelta(days=30)

    def test_later_existing_end_is_kept(self):
        end = START + timedelta(days=90)
        subscription = _subscription(current_period_end=end)

        TenantProvisioningService._apply_period(subscription, START, None)

        assert subscription.current_period_end == end


class TestLatestSubscription:
    async def test_returns_most_recent_subscription_of_the_tenant(self, service, db):
        subscription = _subscription()
        db.execute.return_value = _result(subscription)
        tenant_id = uuid4()

        assert await service._latest_subscription(tenant_id) is subscription
        assert tenant_id in db.execute.await_args.args[0].compile().params.values()


class TestStartSubscription:
    async def test_first_plan_creates_external_subscription_and_announces_it(self, service, db):
        tenant = SimpleNamespace(id=uuid4())
        plan = SimpleNamespace(id=uuid4(), is_active=True)
        subscription = _subscription(plan_id=plan.id)
        service.subscriptions.create_subscription = AsyncMock(return_value=subscription)
        with (
            patch.object(service, "_resolve_plan", AsyncMock(return_value=plan)),
            patch.object(service, "_latest_subscription", AsyncMock(return_value=None)),
            patch.object(service, "_announce", AsyncMock()) as announce,
        ):
            result = await service.set_subscription(
                tenant, plan="pro", billing_cycle=CYCLE.value.lower(), period_start=START
            )

        assert result is subscription
        service.subscriptions.create_subscription.assert_awaited_once_with(
            tenant.id, plan.id, payment_provider="external"
        )
        assert subscription.billing_cycle == CYCLE
        assert subscription.current_period_start == START
        assert subscription.current_period_end == START + timedelta(days=30)
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(subscription)
        announce.assert_awaited_once_with(tenant, subscription)

    async def test_without_cycle_the_plan_default_is_kept(self, service):
        tenant = SimpleNamespace(id=uuid4())
        subscription = _subscription(billing_cycle="plan-default")
        service.subscriptions.create_subscription = AsyncMock(return_value=subscription)
        with patch.object(service, "_announce", AsyncMock()):
            result = await service._start_subscription(tenant, SimpleNamespace(id=uuid4()), None, None, None)

        assert result.billing_cycle == "plan-default"
        assert result.current_period_start is None


class TestSetSubscriptionCycle:
    async def test_billing_cycle_of_existing_subscription_is_changed(self, service, db):
        tenant = SimpleNamespace(id=uuid4())
        subscription = _subscription()
        with (
            patch.object(service, "_latest_subscription", AsyncMock(return_value=subscription)),
            patch.object(service, "_announce", AsyncMock()) as announce,
        ):
            result = await service.set_subscription(tenant, billing_cycle=CYCLE.value)

        assert result is subscription
        assert subscription.billing_cycle == CYCLE
        db.commit.assert_awaited_once()
        announce.assert_awaited_once_with(tenant, subscription)


class TestAgents:
    async def test_list_agents_of_tenant(self, service, db):
        agents = [SimpleNamespace(agent_name="a"), SimpleNamespace(agent_name="b")]
        db.execute.return_value = _result(items=agents)
        tenant = SimpleNamespace(id=uuid4())

        assert await service.list_agents(tenant) == agents
        assert tenant.id in db.execute.await_args.args[0].compile().params.values()

    async def test_agent_of_another_tenant_is_not_found(self, service):
        with pytest.raises(ProvisioningError, match="Agent not found") as err:
            await service._agent_of(SimpleNamespace(id=uuid4()), uuid4())

        assert err.value.status_code == 404

    async def test_agent_of_tenant_is_returned(self, service, db):
        agent = SimpleNamespace(id=uuid4())
        db.execute.return_value = _result(agent)

        assert await service._agent_of(SimpleNamespace(id=uuid4()), agent.id) is agent

    async def test_duplicate_agent_name_is_a_conflict(self, service, db):
        template = SimpleNamespace(id=uuid4(), quota_pool="assistant")
        db.scalar.side_effect = [template, uuid4()]
        with patch.object(svc, "PlanRestrictionService") as restrictions, patch.object(svc, "QuotaService") as quota:
            quota.return_value.unassigned_pool_keys = AsyncMock(return_value=None)
            restrictions.return_value.enforce_agent_limit = AsyncMock()
            with pytest.raises(ProvisioningError, match="'Helper' already exists") as err:
                await service.create_agent_from_template(SimpleNamespace(id=uuid4()), template.id, "Helper")

        assert err.value.status_code == 409
        db.add.assert_not_called()


class TestSetLlmKey:
    async def test_key_is_encrypted_and_default_model_enabled(self, service, db):
        agent = SimpleNamespace(id=uuid4(), llm_config={"provider": "openai"})
        default = SimpleNamespace(is_default=True, api_key="", enabled=False)
        other = SimpleNamespace(is_default=False, api_key="", enabled=False)
        db.execute.return_value = _result(items=[default, other])
        tenant = SimpleNamespace(id=uuid4())
        with (
            patch.object(service, "_agent_of", AsyncMock(return_value=agent)) as agent_of,
            patch.object(svc, "encrypt_value", side_effect=lambda value: f"enc({value})"),
        ):
            await service.set_llm_key(tenant, agent.id, "sk-customer")

        agent_of.assert_awaited_once_with(tenant, agent.id)
        assert agent.llm_config == {"provider": "openai", "api_key": "enc(sk-customer)"}
        assert default.api_key == "enc(sk-customer)" and default.enabled is True
        assert other.api_key == "" and other.enabled is False
        db.commit.assert_awaited_once()

    async def test_agent_without_llm_config_gets_one(self, service, db):
        agent = SimpleNamespace(id=uuid4(), llm_config=None)
        with (
            patch.object(service, "_agent_of", AsyncMock(return_value=agent)),
            patch.object(svc, "encrypt_value", return_value="enc"),
        ):
            await service.set_llm_key(SimpleNamespace(id=uuid4()), agent.id, "sk-customer")

        assert agent.llm_config == {"api_key": "enc"}


class TestCreateApiKeyLimit:
    async def test_plan_api_key_limit_is_reported_as_forbidden(self, service):
        with (
            patch.object(service, "_agent_of", AsyncMock()),
            patch.object(svc, "PlanRestrictionService") as restrictions,
            patch.object(svc.AgentApiKeyService, "create_api_key", AsyncMock()) as create,
        ):
            restrictions.return_value.enforce_api_key_limit = AsyncMock(
                side_effect=svc.PlanRestrictionError("API key limit reached")
            )
            with pytest.raises(ProvisioningError, match="API key limit reached") as err:
                await service.create_api_key(SimpleNamespace(id=uuid4()), uuid4(), "server key")

        assert err.value.status_code == 403
        create.assert_not_awaited()


class TestDescribeTenant:
    def test_public_fields_only(self):
        tenant = SimpleNamespace(
            id=uuid4(), name="Acme", external_ref="cust-1", status="ACTIVE", created_at=START, secret="never shown"
        )

        assert describe_tenant(tenant) == {
            "id": str(tenant.id),
            "name": "Acme",
            "external_ref": "cust-1",
            "status": "ACTIVE",
            "created_at": START,
        }
