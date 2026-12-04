"""Security regression tests for billing, credits, payments and integration secrets."""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, status
from fastapi.testclient import TestClient
from pydantic import ValidationError

from src.controllers.billing import AgentPricingUpsertRequest
from src.controllers.billing import router as billing_router
from src.controllers.integration_configs import router as integration_router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.services.billing.agent_user_subscription_service import (
    AgentUserSubscriptionService,
    PricingNotFoundError,
)
from src.services.billing.credit_service import CreditService
from src.services.integrations.integration_config_service import (
    MASK_PREFIX,
    mask_config_data,
    merge_masked_config_data,
)


def _result(value):
    r = MagicMock()
    r.scalar_one_or_none.return_value = value
    return r


def _app(router, db, tenant_id):
    app = FastAPI()
    app.include_router(router)

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: tenant_id
    app.dependency_overrides[get_current_account] = lambda: MagicMock(id=uuid.uuid4(), email="a@example.com")
    return TestClient(app)


# ---------------------------------------------------------------------------
# Finding 1: integration config secrets
# ---------------------------------------------------------------------------


class TestConfigMasking:
    def test_masks_credentials_and_secret_keys(self):
        data = {
            "provider": "stripe",
            "credentials": {"secret_key": "sk_live_abcdefghijkl1234", "publishable_key": "pk_live_x"},
            "settings": {"currency": "usd", "from_email": "a@b.c"},
            "api_key": "short",
        }
        masked = mask_config_data(data)
        assert masked["credentials"]["secret_key"] == MASK_PREFIX + "1234"
        # everything under credentials is masked, even public-looking values
        assert masked["credentials"]["publishable_key"].startswith(MASK_PREFIX)
        assert masked["api_key"] == MASK_PREFIX  # short secrets reveal nothing
        assert masked["settings"] == data["settings"]
        assert "sk_live" not in str(masked)

    def test_unchanged_masked_values_keep_existing_and_new_values_win(self):
        existing = {"credentials": {"secret_key": "sk_live_abcdefghijkl1234", "webhook_secret": "whsec_old"}}
        incoming = mask_config_data(existing)
        incoming["credentials"]["webhook_secret"] = "whsec_new"
        merged = merge_masked_config_data(incoming, existing)
        assert merged == {"credentials": {"secret_key": "sk_live_abcdefghijkl1234", "webhook_secret": "whsec_new"}}


@pytest.fixture
def integration_client():
    tenant_id = uuid.uuid4()
    with (
        patch("src.controllers.integration_configs.IntegrationConfigService") as svc,
        patch("src.controllers.integration_configs.PermissionService") as perm,
        patch("src.controllers.integration_configs.EmailService") as email,
    ):
        svc.return_value = AsyncMock()
        perm.return_value = AsyncMock()
        email.return_value = AsyncMock()
        yield _app(integration_router, AsyncMock(), tenant_id), tenant_id, svc.return_value, perm.return_value, email


def _config(tenant_id, is_platform):
    c = MagicMock()
    c.id = uuid.uuid4()
    c.tenant_id = None if is_platform else tenant_id
    c.is_platform_config = is_platform
    c.integration_type = "email"
    c.provider = "smtp"
    c.is_active = True
    c.is_default = True
    return c


class TestIntegrationConfigEndpoints:
    def test_active_platform_fallback_hidden_from_tenant_users(self, integration_client):
        client, tenant_id, svc, perm, _ = integration_client
        svc.get_active_config.return_value = _config(tenant_id, is_platform=True)
        svc.get_active_config_data.return_value = {"credentials": {"password": "platform-secret"}}

        # tenant-level read allowed, platform read denied
        async def check(account_id, tenant_id, resource, action):
            return resource != "platform"

        perm.check_permission.side_effect = check

        resp = client.get("/console/api/integration-configs/active?integration_type=email")
        assert resp.status_code == status.HTTP_404_NOT_FOUND
        assert "platform-secret" not in resp.text

    def test_active_tenant_config_is_masked(self, integration_client):
        client, tenant_id, svc, perm, _ = integration_client
        svc.get_active_config.return_value = _config(tenant_id, is_platform=False)
        svc.get_active_config_data.return_value = {"credentials": {"password": "tenant-secret-12345"}}
        perm.check_permission.return_value = True

        resp = client.get("/console/api/integration-configs/active?integration_type=email")
        assert resp.status_code == status.HTTP_200_OK
        assert "tenant-secret" not in resp.text
        assert resp.json()["config_data"]["credentials"]["password"].startswith(MASK_PREFIX)

    def test_get_config_is_masked(self, integration_client):
        client, tenant_id, svc, perm, _ = integration_client
        cfg = _config(tenant_id, is_platform=False)
        cfg.created_at = cfg.updated_at = None
        svc.get_config.return_value = cfg
        svc.get_config_data.return_value = {"credentials": {"api_key": "SG.verysecretvalue"}}
        perm.check_permission.return_value = True

        resp = client.get(f"/console/api/integration-configs/{cfg.id}")
        assert resp.status_code == status.HTTP_200_OK
        assert "verysecret" not in resp.text

    def test_testing_platform_config_requires_platform_owner(self, integration_client):
        client, tenant_id, svc, perm, email = integration_client
        svc.get_config.return_value = _config(tenant_id, is_platform=True)

        async def check(account_id, tenant_id, resource, action):
            return resource != "platform"

        perm.check_permission.side_effect = check

        resp = client.post(f"/console/api/integration-configs/{uuid.uuid4()}/test", json={})
        assert resp.status_code == status.HTTP_403_FORBIDDEN
        email.return_value.test_connection.assert_not_called()


# ---------------------------------------------------------------------------
# Finding 2: pricing bounds + credit amount validation + admin gate
# ---------------------------------------------------------------------------


class TestPricingBounds:
    @pytest.mark.parametrize(
        "field,value",
        [
            ("monthly_subscription_credits", -100),
            ("credits_per_use", -1),
            ("session_credits", -1),
            ("daily_credits", -1),
            ("weekly_credits", -1),
            ("trial_messages", -1),
            ("email_subscription_price_cents", -1),
            ("email_subscription_trial_emails", -1),
            ("revenue_share_percentage", -0.1),
            ("revenue_share_percentage", 100.1),
        ],
    )
    def test_rejects_out_of_range(self, field, value):
        with pytest.raises(ValidationError):
            AgentPricingUpsertRequest(agent_id=uuid.uuid4(), **{field: value})

    def test_accepts_zero_and_valid_share(self):
        AgentPricingUpsertRequest(agent_id=uuid.uuid4(), monthly_subscription_credits=0, revenue_share_percentage=100)


class TestCreditAmounts:
    @pytest.mark.asyncio
    async def test_deduct_negative_raises(self):
        db = AsyncMock()
        with pytest.raises(ValueError):
            await CreditService(db).deduct_credits(uuid.uuid4(), -50, MagicMock(), "x")
        db.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_deduct_zero_is_noop(self):
        db = AsyncMock()
        assert await CreditService(db).deduct_credits(uuid.uuid4(), 0, MagicMock(), "x") is None
        db.execute.assert_not_called()
        db.commit.assert_not_called()

    @pytest.mark.asyncio
    async def test_refund_and_overage_reject_negative(self):
        service = CreditService(AsyncMock())
        with pytest.raises(ValueError):
            await service.refund_credits(uuid.uuid4(), -1, "x")
        with pytest.raises(ValueError):
            await service.deduct_with_overage(uuid.uuid4(), -1, MagicMock(), "x")


@pytest.fixture
def billing_client():
    tenant_id = uuid.uuid4()
    db = AsyncMock()
    db.add = MagicMock()
    with (
        patch("src.middleware.auth_middleware.AuthService.check_permission", new=AsyncMock(return_value=False)) as role,
        patch("src.controllers.billing.SubscriptionService") as sub_svc,
        patch("src.controllers.billing.StripeService") as stripe_svc,
        patch("src.controllers.billing.PaddleService") as paddle_svc,
    ):
        sub_svc.return_value = AsyncMock()
        stripe_svc.create = AsyncMock(return_value=AsyncMock())
        paddle_svc.create = AsyncMock()
        yield _app(billing_router, db, tenant_id), tenant_id, db, role, stripe_svc, paddle_svc


class TestBillingRoleGates:
    @pytest.mark.parametrize(
        "method,path,body",
        [
            ("put", "/api/v1/billing/agents/{agent}/pricing", {"agent_id": "{agent}"}),
            ("post", "/api/v1/billing/subscription/create", {"plan_id": "{agent}"}),
            ("post", "/api/v1/billing/subscription/upgrade", {"plan_id": "{agent}"}),
            ("post", "/api/v1/billing/subscription/cancel", None),
            ("delete", "/api/v1/billing/payment-methods/pm_1", None),
            ("post", "/api/v1/billing/payment-methods/pm_1/set-default", None),
        ],
    )
    def test_non_admin_gets_403(self, billing_client, method, path, body):
        client, _, db, role, _, _ = billing_client
        agent = str(uuid.uuid4())
        path = path.replace("{agent}", agent)
        if body:
            body = {k: v.replace("{agent}", agent) for k, v in body.items()}
        resp = client.request(method.upper(), path, json=body)
        assert resp.status_code == status.HTTP_403_FORBIDDEN
        db.commit.assert_not_called()

    def test_delete_payment_method_of_other_customer_is_404(self, billing_client):
        client, _, db, role, stripe_svc, _ = billing_client
        role.return_value = True
        stripe = stripe_svc.create.return_value
        stripe.list_payment_methods = AsyncMock(return_value=[{"id": "pm_mine"}])
        db.execute = AsyncMock(return_value=_result(MagicMock(metadata={"stripe_customer_id": "cus_1"})))

        resp = client.delete("/api/v1/billing/payment-methods/pm_someone_else")
        assert resp.status_code == status.HTTP_404_NOT_FOUND
        stripe.detach_payment_method.assert_not_called()


# ---------------------------------------------------------------------------
# Finding 6: pricing/revenue/earnings require ownership
# ---------------------------------------------------------------------------


class TestAgentBillingReads:
    @pytest.mark.parametrize("suffix", ["revenue", "earnings"])
    def test_other_tenants_agent_is_404(self, billing_client, suffix):
        client, _, db, _, _, _ = billing_client
        db.execute = AsyncMock(return_value=_result(MagicMock(tenant_id=uuid.uuid4(), is_public=True)))
        resp = client.get(f"/api/v1/billing/agents/{uuid.uuid4()}/{suffix}")
        assert resp.status_code == status.HTTP_404_NOT_FOUND

    def test_pricing_of_other_tenants_private_agent_is_404(self, billing_client):
        client, _, db, _, _, _ = billing_client
        db.execute = AsyncMock(return_value=_result(MagicMock(tenant_id=uuid.uuid4(), is_public=False)))
        resp = client.get(f"/api/v1/billing/agents/{uuid.uuid4()}/pricing")
        assert resp.status_code == status.HTTP_404_NOT_FOUND

    def test_pricing_of_public_agent_is_readable(self, billing_client):
        client, _, db, _, _, _ = billing_client
        db.execute = AsyncMock(return_value=_result(MagicMock(tenant_id=uuid.uuid4(), is_public=True)))
        with patch(
            "src.services.billing.agent_pricing_service.AgentPricingService.get_agent_pricing",
            new=AsyncMock(return_value=None),
        ):
            resp = client.get(f"/api/v1/billing/agents/{uuid.uuid4()}/pricing")
        assert resp.status_code == status.HTTP_200_OK


# ---------------------------------------------------------------------------
# Finding 4: Paddle webhook fails closed
# ---------------------------------------------------------------------------


class TestPaddleWebhook:
    def _paddle(self, paddle_svc, secret):
        paddle = MagicMock()
        paddle._get_paddle_webhook_secret.return_value = secret
        paddle.handle_webhook_event = AsyncMock(return_value=True)
        paddle_svc.create.return_value = paddle
        return paddle

    def test_no_secret_configured_is_503(self, billing_client):
        client, _, _, _, _, paddle_svc = billing_client
        paddle = self._paddle(paddle_svc, None)
        resp = client.post("/api/v1/billing/webhook/paddle", content=b'{"event_type":"x"}')
        assert resp.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        paddle.handle_webhook_event.assert_not_called()

    def test_missing_signature_is_400(self, billing_client):
        client, _, _, _, _, paddle_svc = billing_client
        paddle = self._paddle(paddle_svc, "pdl_secret")
        resp = client.post("/api/v1/billing/webhook/paddle", content=b'{"event_type":"x"}')
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        paddle.handle_webhook_event.assert_not_called()

    def test_valid_signature_is_processed(self, billing_client):
        client, _, _, _, _, paddle_svc = billing_client
        paddle = self._paddle(paddle_svc, "pdl_secret")
        paddle.verify_webhook_signature.return_value = True
        resp = client.post(
            "/api/v1/billing/webhook/paddle", content=b'{"event_type":"x"}', headers={"paddle-signature": "ts=1;h1=a"}
        )
        assert resp.status_code == status.HTTP_200_OK
        paddle.handle_webhook_event.assert_awaited_once()


# ---------------------------------------------------------------------------
# Finding 3 + 5: pricing must belong to the agent; guest fulfilment paid + idempotent
# ---------------------------------------------------------------------------


class TestAgentSubscriptionPricing:
    @pytest.mark.asyncio
    async def test_pricing_lookup_is_scoped_to_agent_and_active(self):
        db = AsyncMock()
        db.execute.return_value = _result(None)
        with pytest.raises(PricingNotFoundError):
            await AgentUserSubscriptionService.subscribe_account_user(
                agent_id=uuid.uuid4(), pricing_id=uuid.uuid4(), subscriber_tenant_id=uuid.uuid4(), tier="SESSION", db=db
            )
        sql = str(db.execute.call_args.args[0])
        assert "agent_pricing.agent_id" in sql and "agent_pricing.is_active" in sql

    @pytest.mark.asyncio
    async def test_checkout_rejects_other_agents_pricing(self):
        db = AsyncMock()
        db.execute.return_value = _result(None)
        with (
            patch("src.services.billing.agent_user_subscription_service.stripe") as stripe,
            pytest.raises(PricingNotFoundError),
        ):
            await AgentUserSubscriptionService.create_stripe_checkout_session(
                agent_id=uuid.uuid4(),
                pricing_id=uuid.uuid4(),
                tier="SESSION",
                guest_email="g@example.com",
                success_url="https://x",
                cancel_url="https://y",
                db=db,
            )
        stripe.checkout.Session.create.assert_not_called()


class TestFulfillGuestSubscription:
    def _session(self, payment_status="paid"):
        return {
            "payment_status": payment_status,
            "metadata": {
                "agent_id": str(uuid.uuid4()),
                "pricing_id": str(uuid.uuid4()),
                "tier": "DAILY",
                "guest_email": "guest@example.com",
                "amount_cents": "50",
            },
            "customer": "cus_1",
        }

    @pytest.mark.asyncio
    async def test_unpaid_session_rejected(self):
        db = AsyncMock()
        with (
            patch("src.services.billing.agent_user_subscription_service.stripe") as stripe,
            pytest.raises(ValueError, match="not paid"),
        ):
            stripe.checkout.Session.retrieve.return_value = self._session("unpaid")
            await AgentUserSubscriptionService.fulfill_guest_subscription("cs_1", db)
        db.add.assert_not_called()

    @pytest.mark.asyncio
    async def test_already_fulfilled_session_is_noop(self):
        db = AsyncMock()
        db.add = MagicMock()
        db.execute.return_value = _result(uuid.uuid4())
        with patch("src.services.billing.agent_user_subscription_service.stripe") as stripe:
            stripe.checkout.Session.retrieve.return_value = self._session()
            assert await AgentUserSubscriptionService.fulfill_guest_subscription("cs_1", db) is None
        db.add.assert_not_called()

    @pytest.mark.asyncio
    async def test_first_fulfilment_records_session_id(self):
        db = AsyncMock()
        db.add = MagicMock()
        db.execute.return_value = _result(None)
        with patch("src.services.billing.agent_user_subscription_service.stripe") as stripe:
            stripe.checkout.Session.retrieve.return_value = self._session()
            token, email = await AgentUserSubscriptionService.fulfill_guest_subscription("cs_1", db)
        assert email == "guest@example.com" and token
        assert db.add.call_args.args[0].stripe_subscription_id == "cs_1"


class TestAgentSubscriptionsWebhookSecret:
    @pytest.mark.asyncio
    async def test_prefers_dedicated_secret_then_falls_back(self):
        from src.services.billing.stripe_service import StripeService

        service = StripeService(AsyncMock(), _skip_init=True)
        service.integration_config_service = MagicMock()
        service.integration_config_service.get_active_config = AsyncMock(return_value=MagicMock())

        service.integration_config_service._decrypt_config.return_value = {
            "credentials": {"webhook_secret": "whsec_main", "agent_subscriptions_webhook_secret": "whsec_agent"}
        }
        assert await service._get_agent_subscriptions_webhook_secret() == "whsec_agent"

        service.integration_config_service._decrypt_config.return_value = {
            "credentials": {"webhook_secret": "whsec_main"}
        }
        assert await service._get_agent_subscriptions_webhook_secret() == "whsec_main"

        service.integration_config_service.get_active_config = AsyncMock(return_value=None)
        assert await service._get_agent_subscriptions_webhook_secret() is None
