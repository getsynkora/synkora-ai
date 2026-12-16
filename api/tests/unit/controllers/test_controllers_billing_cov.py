"""Additional coverage tests for the billing controller."""

import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers import billing as billing_module
from src.controllers.billing import router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id

MOD = "src.controllers.billing"


def _result(scalar=None, items=None):
    """Build a mock SQLAlchemy result."""
    res = MagicMock()
    res.scalar_one_or_none.return_value = scalar
    res.scalars.return_value.all.return_value = items or []
    return res


class Ctx:
    def __init__(self):
        self.tenant_id = uuid.uuid4()
        self.db = AsyncMock()
        self.db.add = MagicMock()
        self.account = MagicMock()
        self.account.id = uuid.uuid4()
        self.account.is_platform_admin = "false"
        self.redis = AsyncMock()
        self.redis.get.return_value = None
        self.stripe = AsyncMock()
        self.stripe.construct_webhook_event = MagicMock()
        self.paddle = AsyncMock()
        self.paddle._get_paddle_webhook_secret = MagicMock(return_value="whsec")
        self.paddle.verify_webhook_signature = MagicMock(return_value=True)
        self.subs = AsyncMock()
        self.credit = AsyncMock()
        self.client: TestClient | None = None


@pytest.fixture
def ctx():
    c = Ctx()
    app = FastAPI()
    app.include_router(router)

    async def _db():
        yield c.db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: c.tenant_id
    app.dependency_overrides[get_current_account] = lambda: c.account

    with (
        patch("src.middleware.auth_middleware.AuthService.check_permission", new=AsyncMock(return_value=True)),
        patch(f"{MOD}.get_redis_async", return_value=c.redis) as get_redis,
        patch(f"{MOD}.StripeService") as stripe_cls,
        patch(f"{MOD}.PaddleService") as paddle_cls,
        patch(f"{MOD}.SubscriptionService", return_value=c.subs),
        patch(f"{MOD}.CreditService", return_value=c.credit),
        patch(f"{MOD}.get_app_base_url", new=AsyncMock(return_value="https://app.test")),
        patch(f"{MOD}._get_tenant_owner_email", new=AsyncMock(return_value="owner@test.io")) as owner_email,
    ):
        stripe_cls.create = AsyncMock(return_value=c.stripe)
        paddle_cls.create = AsyncMock(return_value=c.paddle)
        c.stripe_cls = stripe_cls
        c.paddle_cls = paddle_cls
        c.get_redis = get_redis
        c.owner_email = owner_email
        c.client = TestClient(app)
        yield c


def _agent(tenant_id, is_public=False):
    return SimpleNamespace(id=uuid.uuid4(), tenant_id=tenant_id, is_public=is_public)


# ---------------------------------------------------------------------------
# Agent pricing
# ---------------------------------------------------------------------------


class TestAgentPricing:
    def test_get_pricing_returns_clean_dict(self, ctx):
        agent_id = uuid.uuid4()
        ctx.db.execute.return_value = _result(_agent(ctx.tenant_id))
        pricing = SimpleNamespace(credits_per_use=5, _sa_instance_state="x")
        with patch(
            "src.services.billing.agent_pricing_service.AgentPricingService.get_agent_pricing",
            new=AsyncMock(return_value=pricing),
        ):
            resp = ctx.client.get(f"/api/v1/billing/agents/{agent_id}/pricing")
        assert resp.status_code == 200
        assert resp.json() == {"pricing": {"credits_per_use": 5}}

    def test_get_pricing_none(self, ctx):
        ctx.db.execute.return_value = _result(_agent(uuid.uuid4(), is_public=True))
        with patch(
            "src.services.billing.agent_pricing_service.AgentPricingService.get_agent_pricing",
            new=AsyncMock(return_value=None),
        ):
            resp = ctx.client.get(f"/api/v1/billing/agents/{uuid.uuid4()}/pricing")
        assert resp.status_code == 200
        assert resp.json() == {"pricing": None}

    def test_get_pricing_other_tenant_private_agent_404(self, ctx):
        ctx.db.execute.return_value = _result(_agent(uuid.uuid4(), is_public=False))
        resp = ctx.client.get(f"/api/v1/billing/agents/{uuid.uuid4()}/pricing")
        assert resp.status_code == 404

    def test_upsert_agent_not_found(self, ctx):
        ctx.db.execute.return_value = _result(None)
        resp = ctx.client.put(f"/api/v1/billing/agents/{uuid.uuid4()}/pricing", json={"agent_id": str(uuid.uuid4())})
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Agent not found"

    def test_upsert_creates_pricing_and_ignores_revenue_share_for_non_admin(self, ctx):
        agent_id = uuid.uuid4()
        ctx.db.execute.side_effect = [_result(_agent(ctx.tenant_id)), _result(None)]
        resp = ctx.client.put(
            f"/api/v1/billing/agents/{agent_id}/pricing",
            json={"agent_id": str(agent_id), "credits_per_use": 3, "revenue_share_percentage": 100},
        )
        assert resp.status_code == 200
        created = ctx.db.add.call_args[0][0]
        assert created.agent_id == agent_id
        assert created.tenant_id == ctx.tenant_id
        assert created.credits_per_use == 3
        assert created.revenue_share_percentage != 100
        ctx.db.commit.assert_awaited_once()
        ctx.db.refresh.assert_awaited_once_with(created)
        assert resp.json()["pricing"]["credits_per_use"] == 3

    def test_upsert_updates_existing_and_platform_admin_sets_revenue_share(self, ctx):
        agent_id = uuid.uuid4()
        ctx.account.is_platform_admin = "true"
        existing = SimpleNamespace(credits_per_use=1, revenue_share_percentage=70.0, trial_messages=9)
        ctx.db.execute.side_effect = [_result(_agent(ctx.tenant_id)), _result(existing)]
        resp = ctx.client.put(
            f"/api/v1/billing/agents/{agent_id}/pricing",
            json={"agent_id": str(agent_id), "credits_per_use": 8, "revenue_share_percentage": 55.5},
        )
        assert resp.status_code == 200
        assert existing.credits_per_use == 8
        assert existing.revenue_share_percentage == 55.5
        assert existing.trial_messages == 9  # None values do not overwrite
        ctx.db.add.assert_not_called()

    def test_revenue_serialization(self, ctx):
        record = SimpleNamespace(
            id="r1", total_credits=100, creator_credits=70, platform_credits=30, status="PAID", _sa="x"
        )
        empty = SimpleNamespace(id="r2", total_credits=None, creator_credits=None, platform_credits=None, status=None)
        ctx.db.execute.side_effect = [_result(_agent(ctx.tenant_id)), _result(items=[record, empty])]
        resp = ctx.client.get(f"/api/v1/billing/agents/{uuid.uuid4()}/revenue")
        assert resp.status_code == 200
        first, second = resp.json()["revenue"]
        assert first == {
            "id": "r1",
            "status": "paid",
            "credits_used": 100,
            "revenue_amount": 2.0,
            "creator_earnings": 1.4,
            "platform_fee": 0.6,
            "payout_date": None,
        }
        assert second["credits_used"] == 0
        assert second["status"] == "pending"

    def test_earnings_uses_period_window(self, ctx):
        agent_id = uuid.uuid4()
        ctx.db.execute.return_value = _result(_agent(ctx.tenant_id))
        with patch(
            "src.services.billing.agent_pricing_service.AgentPricingService.get_agent_earnings",
            new=AsyncMock(return_value={"total": 12}),
        ) as earnings:
            resp = ctx.client.get(f"/api/v1/billing/agents/{agent_id}/earnings?period=weekly")
        assert resp.status_code == 200
        assert resp.json() == {"earnings": {"total": 12}}
        kwargs = earnings.await_args.kwargs
        assert (kwargs["end_date"] - kwargs["start_date"]).days == 7

    def test_earnings_invalid_period_rejected(self, ctx):
        resp = ctx.client.get(f"/api/v1/billing/agents/{uuid.uuid4()}/earnings?period=hourly")
        assert resp.status_code == 422


async def test_get_tenant_owner_email_returns_scalar():
    db = AsyncMock()
    db.execute.return_value = _result("owner@x.io")
    assert await billing_module._get_tenant_owner_email(db, uuid.uuid4()) == "owner@x.io"
    db.execute.assert_awaited_once()


# ---------------------------------------------------------------------------
# Cached reads
# ---------------------------------------------------------------------------


class TestCaching:
    def test_balance_cache_hit_skips_service(self, ctx):
        ctx.redis.get.return_value = json.dumps(
            {
                "tenant_id": str(ctx.tenant_id),
                "total_credits": 10,
                "used_credits": 4,
                "available_credits": 6,
                "last_reset_at": None,
            }
        )
        resp = ctx.client.get("/api/v1/billing/credits/balance")
        assert resp.status_code == 200
        assert resp.json()["available_credits"] == 6
        ctx.credit.get_balance.assert_not_called()

    def test_balance_survives_redis_errors(self, ctx):
        ctx.get_redis.side_effect = RuntimeError("redis down")
        ctx.credit.get_balance.return_value = None
        resp = ctx.client.get("/api/v1/billing/credits/balance")
        assert resp.status_code == 200
        assert resp.json()["total_credits"] == 0

    def test_balance_cache_write(self, ctx):
        ctx.credit.get_balance.return_value = SimpleNamespace(
            tenant_id=ctx.tenant_id, total_credits=9, used_credits=1, available_credits=8, last_reset_at=None
        )
        resp = ctx.client.get("/api/v1/billing/credits/balance")
        assert resp.status_code == 200
        key, ttl, payload = ctx.redis.setex.await_args.args
        assert key == f"billing:balance:{ctx.tenant_id}"
        assert ttl == 120
        assert json.loads(payload)["available_credits"] == 8

    def test_quota_usage(self, ctx):
        now = datetime.now(UTC)
        status = SimpleNamespace(
            key="chat", label="Chat", limit=100, used=40, remaining=60, period_start=now, period_end=now
        )
        with patch(f"{MOD}.QuotaService") as quota_cls:
            quota_cls.return_value.list_pool_statuses = AsyncMock(return_value=[status])
            resp = ctx.client.get("/api/v1/billing/quota")
        assert resp.status_code == 200
        assert resp.json()[0]["remaining"] == 60
        quota_cls.return_value.list_pool_statuses.assert_awaited_once_with(ctx.tenant_id)

    def test_transactions_filter_passed(self, ctx):
        txn = SimpleNamespace(
            id=uuid.uuid4(),
            tenant_id=ctx.tenant_id,
            transaction_type="usage",
            amount=-5,
            balance_after=95,
            reference_type="chat",
            description="d",
            created_at=datetime.now(UTC),
        )
        ctx.credit.get_transaction_history.return_value = [txn]
        resp = ctx.client.get("/api/v1/billing/credits/transactions?transaction_type=usage")
        assert resp.status_code == 200
        assert resp.json()[0]["credits_amount"] == -5
        assert resp.json()[0]["transaction_type"] == "usage"
        assert ctx.credit.get_transaction_history.await_args.kwargs["filters"] == {"transaction_type": "usage"}

    def test_subscription_cache_hit_null(self, ctx):
        ctx.redis.get.return_value = "null"
        ctx.subs.get_subscription_by_tenant.return_value = None
        resp = ctx.client.get("/api/v1/billing/subscription")
        assert resp.status_code == 200
        assert resp.json() is None

    def test_subscription_cache_hit_data(self, ctx):
        now = datetime.now(UTC).isoformat()
        ctx.redis.get.return_value = json.dumps(
            {
                "id": str(uuid.uuid4()),
                "plan_id": str(uuid.uuid4()),
                "plan_name": "Pro",
                "status": "active",
                "current_period_start": now,
                "current_period_end": now,
                "cancel_at_period_end": False,
            }
        )
        resp = ctx.client.get("/api/v1/billing/subscription")
        assert resp.status_code == 200
        assert resp.json()["plan_name"] == "Pro"
        ctx.subs.get_subscription_by_tenant.assert_not_called()

    def test_subscription_redis_errors_are_swallowed(self, ctx):
        ctx.get_redis.side_effect = RuntimeError("down")
        ctx.subs.get_subscription_by_tenant.return_value = None
        resp = ctx.client.get("/api/v1/billing/subscription")
        assert resp.status_code == 200
        assert resp.json() is None

    def test_subscription_found_redis_error_on_write(self, ctx):
        now = datetime.now(UTC)
        ctx.redis.setex.side_effect = RuntimeError("down")
        ctx.subs.get_subscription_by_tenant.return_value = SimpleNamespace(
            id=uuid.uuid4(),
            plan_id=uuid.uuid4(),
            plan=SimpleNamespace(name="Team"),
            status="active",
            current_period_start=now,
            current_period_end=now,
            cancel_at_period_end=None,
        )
        resp = ctx.client.get("/api/v1/billing/subscription")
        assert resp.status_code == 200
        assert resp.json()["plan_name"] == "Team"
        assert resp.json()["cancel_at_period_end"] is False

    def test_plans_cache_hit(self, ctx):
        ctx.redis.get.return_value = json.dumps(
            [
                {
                    "id": str(uuid.uuid4()),
                    "name": "Cached",
                    "description": None,
                    "price_monthly": 1.0,
                    "price_yearly": None,
                    "credits_monthly": 1,
                    "max_agents": None,
                    "max_team_members": None,
                    "features": {},
                    "is_active": True,
                }
            ]
        )
        resp = ctx.client.get("/api/v1/billing/plans")
        assert resp.status_code == 200
        assert resp.json()[0]["name"] == "Cached"
        ctx.subs.get_available_plans.assert_not_called()

    def test_plans_redis_errors_are_swallowed(self, ctx):
        ctx.get_redis.side_effect = RuntimeError("down")
        ctx.subs.get_available_plans.return_value = [
            SimpleNamespace(
                id=uuid.uuid4(),
                name="Pro",
                description="d",
                price_monthly=10,
                price_yearly=100,
                credits_monthly=5,
                max_agents=1,
                max_team_members=2,
                features=None,
                is_active=True,
                quota_pools=None,
            )
        ]
        resp = ctx.client.get("/api/v1/billing/plans")
        assert resp.status_code == 200
        assert resp.json()[0]["price_yearly"] == 100.0
        assert resp.json()[0]["features"] == {}
        ctx.subs.get_available_plans.assert_awaited_once_with(public_only=True)


# ---------------------------------------------------------------------------
# Top-up checkout
# ---------------------------------------------------------------------------


def _topup():
    # credits / amount are the model's columns; credits_amount / price are what the Paddle branch still reads
    return SimpleNamespace(id=uuid.uuid4(), credits=500, amount=9.99, credits_amount=500, price=9.99)


def _tenant(metadata=None):
    return SimpleNamespace(name="Acme", metadata=metadata)


class TestTopupCheckout:
    def test_topups_history(self, ctx):
        created = datetime(2025, 1, 2, tzinfo=UTC)
        topup = SimpleNamespace(id=uuid.uuid4(), amount=5, credits=100, status="completed", created_at=created)
        ctx.db.execute.return_value = _result(items=[topup])
        resp = ctx.client.get("/api/v1/billing/credits/topups")
        assert resp.status_code == 200
        assert resp.json()["topups"] == [
            {"id": str(topup.id), "amount": 5, "credits": 100, "status": "completed", "created_at": created.isoformat()}
        ]

    def test_topup_package_not_found(self, ctx):
        ctx.db.execute.return_value = _result(None)
        resp = ctx.client.post("/api/v1/billing/credits/topup", json={"topup_id": str(uuid.uuid4())})
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Credit topup package not found"

    def test_topup_tenant_not_found(self, ctx):
        ctx.db.execute.side_effect = [_result(_topup()), _result(None)]
        resp = ctx.client.post("/api/v1/billing/credits/topup", json={"topup_id": str(uuid.uuid4())})
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Tenant not found"

    def test_topup_paddle_success(self, ctx):
        topup_id = uuid.uuid4()
        ctx.db.execute.side_effect = [_result(_topup()), _result(_tenant())]
        ctx.paddle.get_or_create_customer.return_value = "ctm_1"
        ctx.paddle.create_topup_checkout.return_value = {"checkout_url": "https://pay", "transaction_id": "txn_1"}
        resp = ctx.client.post(
            "/api/v1/billing/credits/topup", json={"topup_id": str(topup_id), "payment_provider": "paddle"}
        )
        assert resp.status_code == 200
        assert resp.json() == {"checkout_url": "https://pay", "session_id": "txn_1", "provider": "paddle"}
        kwargs = ctx.paddle.create_topup_checkout.await_args.kwargs
        assert kwargs["price_cents"] == 999
        assert kwargs["credits_amount"] == 500
        assert kwargs["topup_id"] == topup_id
        assert kwargs["success_url"] == "https://app.test/billing?provider=paddle&type=topup"
        assert kwargs["cancel_url"] == "https://app.test/billing?canceled=true"
        assert ctx.paddle.get_or_create_customer.await_args.kwargs["email"] == "owner@test.io"

    def test_topup_paddle_not_configured(self, ctx):
        ctx.db.execute.side_effect = [_result(_topup()), _result(_tenant())]
        ctx.paddle_cls.create.side_effect = ValueError("Paddle not configured")
        resp = ctx.client.post(
            "/api/v1/billing/credits/topup", json={"topup_id": str(uuid.uuid4()), "payment_provider": "paddle"}
        )
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Paddle not configured"

    def test_topup_stripe_success_uses_placeholder_email(self, ctx):
        ctx.db.execute.side_effect = [_result(_topup()), _result(_tenant())]
        ctx.owner_email.return_value = None
        ctx.stripe.get_or_create_customer.return_value = "cus_1"
        ctx.stripe.create_topup_checkout_session.return_value = {"checkout_url": "https://s", "session_id": "cs_1"}
        resp = ctx.client.post("/api/v1/billing/credits/topup", json={"topup_id": str(uuid.uuid4())})
        assert resp.status_code == 200
        assert resp.json() == {"checkout_url": "https://s", "session_id": "cs_1", "provider": "stripe"}
        assert (
            ctx.stripe.get_or_create_customer.await_args.kwargs["email"]
            == f"tenant-{ctx.tenant_id}@placeholder.invalid"
        )
        kwargs = ctx.stripe.create_topup_checkout_session.await_args.kwargs
        assert kwargs["success_url"] == "https://app.test/billing?session_id={CHECKOUT_SESSION_ID}"
        assert kwargs["customer_id"] == "cus_1"
        assert (kwargs["credits_amount"], kwargs["price_cents"]) == (500, 999)

    def test_topup_stripe_not_configured(self, ctx):
        ctx.db.execute.side_effect = [_result(_topup()), _result(_tenant())]
        ctx.stripe_cls.create.side_effect = ValueError("Stripe not configured")
        resp = ctx.client.post("/api/v1/billing/credits/topup", json={"topup_id": str(uuid.uuid4())})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Stripe not configured"


# ---------------------------------------------------------------------------
# Subscription create / upgrade
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("endpoint,kind", [("create", "subscription"), ("upgrade", "subscription_upgrade")])
class TestSubscriptionCheckout:
    def _url(self, endpoint):
        return f"/api/v1/billing/subscription/{endpoint}"

    def test_plan_not_found(self, ctx, endpoint, kind):
        ctx.subs.get_plan.return_value = None
        resp = ctx.client.post(self._url(endpoint), json={"plan_id": str(uuid.uuid4())})
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Subscription plan not found"

    def test_tenant_not_found(self, ctx, endpoint, kind):
        ctx.subs.get_plan.return_value = SimpleNamespace(stripe_price_id="price_1")
        ctx.db.execute.return_value = _result(None)
        resp = ctx.client.post(self._url(endpoint), json={"plan_id": str(uuid.uuid4())})
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Tenant not found"

    def test_paddle_success(self, ctx, endpoint, kind):
        plan_id = uuid.uuid4()
        ctx.subs.get_plan.return_value = SimpleNamespace(paddle_price_id="pri_1")
        ctx.db.execute.return_value = _result(_tenant())
        ctx.paddle.get_or_create_customer.return_value = "ctm_1"
        ctx.paddle.create_subscription_checkout_session.return_value = {"checkout_url": "u", "session_id": "s"}
        resp = ctx.client.post(self._url(endpoint), json={"plan_id": str(plan_id), "payment_provider": "paddle"})
        assert resp.status_code == 200
        assert resp.json() == {"checkout_url": "u", "session_id": "s", "provider": "paddle"}
        kwargs = ctx.paddle.create_subscription_checkout_session.await_args.kwargs
        assert kwargs["price_id"] == "pri_1"
        assert kwargs["customer_id"] == "ctm_1"
        assert kwargs["success_url"] == "https://app.test/billing?provider=paddle"
        assert kwargs["metadata"] == {"tenant_id": str(ctx.tenant_id), "plan_id": str(plan_id), "type": kind}

    def test_paddle_not_configured(self, ctx, endpoint, kind):
        ctx.subs.get_plan.return_value = SimpleNamespace(paddle_price_id="pri_1")
        ctx.db.execute.return_value = _result(_tenant())
        ctx.paddle_cls.create.side_effect = ValueError("no paddle")
        resp = ctx.client.post(self._url(endpoint), json={"plan_id": str(uuid.uuid4()), "payment_provider": "paddle"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "no paddle"

    def test_paddle_missing_price_id(self, ctx, endpoint, kind):
        ctx.subs.get_plan.return_value = SimpleNamespace(paddle_price_id=None)
        ctx.db.execute.return_value = _result(_tenant())
        resp = ctx.client.post(self._url(endpoint), json={"plan_id": str(uuid.uuid4()), "payment_provider": "paddle"})
        assert resp.status_code == 400
        assert "Paddle price ID" in resp.json()["detail"]
        ctx.paddle.create_subscription_checkout_session.assert_not_called()

    def test_stripe_success(self, ctx, endpoint, kind):
        plan_id = uuid.uuid4()
        ctx.subs.get_plan.return_value = SimpleNamespace(stripe_price_id="price_1")
        ctx.db.execute.return_value = _result(_tenant())
        ctx.stripe.get_or_create_customer.return_value = "cus_1"
        ctx.stripe.create_subscription_checkout_session.return_value = {"checkout_url": "u", "session_id": "s"}
        resp = ctx.client.post(self._url(endpoint), json={"plan_id": str(plan_id), "payment_provider": "stripe"})
        assert resp.status_code == 200
        assert resp.json()["provider"] == "stripe"
        kwargs = ctx.stripe.create_subscription_checkout_session.await_args.kwargs
        assert kwargs["price_id"] == "price_1"
        assert kwargs["metadata"]["type"] == kind
        assert kwargs["success_url"].endswith("session_id={CHECKOUT_SESSION_ID}")

    def test_stripe_not_configured(self, ctx, endpoint, kind):
        ctx.subs.get_plan.return_value = SimpleNamespace(stripe_price_id="price_1")
        ctx.db.execute.return_value = _result(_tenant())
        ctx.stripe_cls.create.side_effect = ValueError("no stripe")
        resp = ctx.client.post(self._url(endpoint), json={"plan_id": str(uuid.uuid4())})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "no stripe"

    def test_stripe_missing_price_id(self, ctx, endpoint, kind):
        ctx.subs.get_plan.return_value = SimpleNamespace()
        ctx.db.execute.return_value = _result(_tenant())
        resp = ctx.client.post(self._url(endpoint), json={"plan_id": str(uuid.uuid4())})
        assert resp.status_code == 400
        assert "Stripe price ID" in resp.json()["detail"]


class TestUpgradePaddleErrors:
    @pytest.mark.parametrize(
        "message,expected_status,expected_detail",
        [
            ("Paddle API error: bad price", 400, "Paddle API error: bad price"),
            ("connection reset", 503, "Payment provider error: connection reset"),
        ],
    )
    def test_checkout_error_mapping(self, ctx, message, expected_status, expected_detail):
        ctx.subs.get_plan.return_value = SimpleNamespace(paddle_price_id="pri_1")
        ctx.db.execute.return_value = _result(_tenant())
        ctx.paddle.create_subscription_checkout_session.side_effect = RuntimeError(message)
        resp = ctx.client.post(
            "/api/v1/billing/subscription/upgrade",
            json={"plan_id": str(uuid.uuid4()), "payment_provider": "paddle"},
        )
        assert resp.status_code == expected_status
        assert resp.json()["detail"] == expected_detail


# ---------------------------------------------------------------------------
# Cancel / verify
# ---------------------------------------------------------------------------


class TestCancelAndVerify:
    def test_cancel_no_subscription(self, ctx):
        ctx.subs.get_tenant_subscription.return_value = None
        resp = ctx.client.post("/api/v1/billing/subscription/cancel")
        assert resp.status_code == 404

    def test_cancel_paddle_immediate(self, ctx):
        sub = SimpleNamespace(
            id=uuid.uuid4(), payment_provider="paddle", paddle_subscription_id="sub_p", stripe_subscription_id=None
        )
        ctx.subs.get_tenant_subscription.return_value = sub
        resp = ctx.client.post("/api/v1/billing/subscription/cancel?immediate=true")
        assert resp.status_code == 200
        assert resp.json() == {"status": "cancelled", "immediate": True}
        ctx.paddle.cancel_subscription.assert_awaited_once_with("sub_p", effective_from="immediately")
        ctx.subs.cancel_subscription.assert_awaited_once_with(subscription_id=sub.id, immediate=True)
        deleted = [c.args[0] for c in ctx.redis.delete.await_args_list]
        assert deleted == [f"billing:subscription:{ctx.tenant_id}", f"billing:balance:{ctx.tenant_id}"]

    def test_cancel_paddle_failure(self, ctx):
        ctx.subs.get_tenant_subscription.return_value = SimpleNamespace(
            id=uuid.uuid4(), payment_provider="paddle", paddle_subscription_id="sub_p", stripe_subscription_id=None
        )
        ctx.paddle.cancel_subscription.side_effect = RuntimeError("nope")
        resp = ctx.client.post("/api/v1/billing/subscription/cancel")
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Failed to cancel Paddle subscription: nope"
        ctx.subs.cancel_subscription.assert_not_called()

    def test_cancel_stripe_end_of_period(self, ctx):
        sub = SimpleNamespace(
            id=uuid.uuid4(), payment_provider="stripe", paddle_subscription_id=None, stripe_subscription_id="sub_s"
        )
        ctx.subs.get_tenant_subscription.return_value = sub
        ctx.get_redis.side_effect = RuntimeError("redis down")  # cache invalidation failure is non-fatal
        resp = ctx.client.post("/api/v1/billing/subscription/cancel")
        assert resp.status_code == 200
        assert resp.json() == {"status": "cancelled", "immediate": False}
        ctx.stripe.cancel_subscription.assert_awaited_once_with("sub_s", immediate=False)

    def test_cancel_stripe_failure(self, ctx):
        ctx.subs.get_tenant_subscription.return_value = SimpleNamespace(
            id=uuid.uuid4(), payment_provider=None, paddle_subscription_id=None, stripe_subscription_id="sub_s"
        )
        ctx.stripe.cancel_subscription.side_effect = RuntimeError("boom")
        resp = ctx.client.post("/api/v1/billing/subscription/cancel")
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Failed to cancel Stripe subscription: boom"

    def test_cancel_local_only_subscription(self, ctx):
        sub = SimpleNamespace(
            id=uuid.uuid4(), payment_provider=None, paddle_subscription_id=None, stripe_subscription_id=None
        )
        ctx.subs.get_tenant_subscription.return_value = sub
        resp = ctx.client.post("/api/v1/billing/subscription/cancel")
        assert resp.status_code == 200
        ctx.stripe_cls.create.assert_not_called()
        ctx.paddle_cls.create.assert_not_called()
        ctx.subs.cancel_subscription.assert_awaited_once_with(subscription_id=sub.id, immediate=False)

    @pytest.mark.parametrize("verified,expected", [(True, "success"), (False, "pending")])
    def test_verify_checkout(self, ctx, verified, expected):
        ctx.stripe.verify_checkout_session.return_value = verified
        resp = ctx.client.post("/api/v1/billing/subscription/verify-checkout?session_id=cs_1")
        assert resp.status_code == 200
        assert resp.json()["status"] == expected
        ctx.stripe.verify_checkout_session.assert_awaited_once_with("cs_1", ctx.tenant_id)

    def test_verify_checkout_error(self, ctx):
        ctx.stripe.verify_checkout_session.side_effect = RuntimeError("bad session")
        resp = ctx.client.post("/api/v1/billing/subscription/verify-checkout?session_id=cs_1")
        assert resp.status_code == 400
        assert resp.json()["detail"] == "bad session"


# ---------------------------------------------------------------------------
# Webhooks
# ---------------------------------------------------------------------------


class TestStripeWebhook:
    def test_missing_secret(self, ctx):
        ctx.stripe._get_stripe_webhook_secret.return_value = None
        resp = ctx.client.post("/api/v1/billing/webhook", content=b"{}")
        assert resp.status_code == 500

    def test_missing_signature(self, ctx):
        ctx.stripe._get_stripe_webhook_secret.return_value = "whsec"
        resp = ctx.client.post("/api/v1/billing/webhook", content=b"{}")
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Missing stripe-signature header"

    def test_success_invalidates_tenant_cache(self, ctx):
        ctx.stripe._get_stripe_webhook_secret.return_value = "whsec"
        event = {"data": {"object": {"metadata": {"tenant_id": "t-1"}}}}
        ctx.stripe.construct_webhook_event.return_value = event
        ctx.stripe.handle_webhook_event.return_value = True
        resp = ctx.client.post("/api/v1/billing/webhook", content=b"{}", headers={"stripe-signature": "sig"})
        assert resp.status_code == 200
        assert resp.json() == {"status": "success"}
        ctx.stripe.construct_webhook_event.assert_called_once_with(
            payload=b"{}", signature="sig", webhook_secret="whsec"
        )
        ctx.redis.delete.assert_any_await("billing:subscription:t-1")
        ctx.redis.delete.assert_any_await("billing:balance:t-1")

    def test_success_without_tenant_metadata_skips_invalidation(self, ctx):
        ctx.stripe._get_stripe_webhook_secret.return_value = "whsec"
        ctx.stripe.construct_webhook_event.return_value = {"data": {"object": {"metadata": None}}}
        ctx.stripe.handle_webhook_event.return_value = True
        resp = ctx.client.post("/api/v1/billing/webhook", content=b"{}", headers={"stripe-signature": "sig"})
        assert resp.status_code == 200
        ctx.redis.delete.assert_not_called()

    def test_invalid_signature(self, ctx):
        ctx.stripe._get_stripe_webhook_secret.return_value = "whsec"
        ctx.stripe.construct_webhook_event.side_effect = ValueError("Invalid signature")
        resp = ctx.client.post("/api/v1/billing/webhook", content=b"{}", headers={"stripe-signature": "sig"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid signature"
        ctx.stripe.handle_webhook_event.assert_not_called()

    def test_handler_failure_is_an_error(self, ctx):
        ctx.stripe._get_stripe_webhook_secret.return_value = "whsec"
        ctx.stripe.construct_webhook_event.return_value = {"data": {"object": {}}}
        ctx.stripe.handle_webhook_event.return_value = False
        resp = ctx.client.post("/api/v1/billing/webhook", content=b"{}", headers={"stripe-signature": "sig"})
        assert resp.status_code >= 400
        ctx.redis.delete.assert_not_called()


class TestPaddleWebhook:
    URL = "/api/v1/billing/webhook/paddle"

    def test_not_configured_is_acknowledged(self, ctx):
        ctx.paddle_cls.create.side_effect = ValueError("not configured")
        resp = ctx.client.post(self.URL, content=b"{}")
        assert resp.status_code == 200
        assert resp.json()["status"] == "skipped"

    def test_no_secret_fails_closed(self, ctx):
        ctx.paddle._get_paddle_webhook_secret.return_value = None
        resp = ctx.client.post(self.URL, content=b"{}", headers={"paddle-signature": "sig"})
        assert resp.status_code == 503
        ctx.paddle.handle_webhook_event.assert_not_called()

    def test_missing_signature(self, ctx):
        resp = ctx.client.post(self.URL, content=b"{}")
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Missing paddle-signature header"

    def test_invalid_signature(self, ctx):
        ctx.paddle.verify_webhook_signature.return_value = False
        resp = ctx.client.post(self.URL, content=b"{}", headers={"paddle-signature": "sig"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid webhook signature"
        ctx.paddle.handle_webhook_event.assert_not_called()

    def test_success(self, ctx):
        ctx.paddle.handle_webhook_event.return_value = True
        body = {"event_type": "subscription.created", "data": {"custom_data": {"tenant_id": "t-9"}}}
        resp = ctx.client.post(self.URL, content=json.dumps(body), headers={"paddle-signature": "sig"})
        assert resp.status_code == 200
        assert resp.json() == {"status": "success"}
        ctx.paddle.handle_webhook_event.assert_awaited_once_with("subscription.created", body["data"])
        ctx.redis.delete.assert_any_await("billing:balance:t-9")

    def test_success_without_custom_data(self, ctx):
        ctx.paddle.handle_webhook_event.return_value = True
        body = {"event_type": "x", "data": {}}
        resp = ctx.client.post(self.URL, content=json.dumps(body), headers={"paddle-signature": "sig"})
        assert resp.status_code == 200
        ctx.redis.delete.assert_not_called()

    def test_invalid_json(self, ctx):
        resp = ctx.client.post(self.URL, content=b"not-json", headers={"paddle-signature": "sig"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid JSON payload"

    def test_handler_failure_is_an_error(self, ctx):
        ctx.paddle.handle_webhook_event.return_value = False
        resp = ctx.client.post(self.URL, content=b'{"event_type": "x"}', headers={"paddle-signature": "sig"})
        assert resp.status_code >= 400


# ---------------------------------------------------------------------------
# Provider config & payment methods
# ---------------------------------------------------------------------------


class TestPaymentProviderConfig:
    URL = "/api/v1/billing/payment-provider/config"

    def _run(self, ctx, configs, decrypted):
        with patch(f"{MOD}.IntegrationConfigService") as svc_cls:
            svc = svc_cls.return_value
            svc.get_active_config = AsyncMock(side_effect=configs)
            svc._decrypt_config = MagicMock(return_value=decrypted)
            return ctx.client.get(self.URL), svc

    def test_paddle_preferred(self, ctx):
        resp, svc = self._run(
            ctx, [SimpleNamespace(config_data="enc")], {"credentials": {"client_side_token": "tok"}, "settings": {}}
        )
        assert resp.json() == {
            "provider": "paddle",
            "client_token": "tok",
            "environment": "sandbox",
            "is_configured": True,
        }
        svc.get_active_config.assert_awaited_once_with(None, "payment", "paddle")

    @pytest.mark.parametrize("key,env", [("pk_live_abc", "live"), ("pk_test_abc", "test")])
    def test_stripe_fallback(self, ctx, key, env):
        resp, _ = self._run(ctx, [None, SimpleNamespace(config_data="enc")], {"settings": {"publishable_key": key}})
        assert resp.json() == {"provider": "stripe", "client_token": key, "environment": env, "is_configured": True}

    def test_none_configured(self, ctx):
        resp, _ = self._run(ctx, [None, None], {})
        assert resp.json() == {"provider": "none", "client_token": None, "environment": None, "is_configured": False}


class TestPaymentMethods:
    def test_setup_intent_tenant_missing(self, ctx):
        ctx.db.execute.return_value = _result(None)
        resp = ctx.client.post("/api/v1/billing/payment-methods/setup-intent")
        assert resp.status_code == 404

    def test_setup_intent_success(self, ctx):
        ctx.db.execute.return_value = _result(_tenant())
        ctx.stripe.get_or_create_customer.return_value = "cus_1"
        ctx.stripe.create_setup_intent.return_value = {"client_secret": "sec", "setup_intent_id": "seti_1"}
        resp = ctx.client.post("/api/v1/billing/payment-methods/setup-intent")
        assert resp.status_code == 200
        assert resp.json() == {"client_secret": "sec", "setup_intent_id": "seti_1"}
        ctx.stripe.create_setup_intent.assert_awaited_once_with("cus_1")

    def test_list_tenant_missing(self, ctx):
        ctx.db.execute.return_value = _result(None)
        assert ctx.client.get("/api/v1/billing/payment-methods").status_code == 404

    def test_list_without_customer(self, ctx):
        ctx.db.execute.return_value = _result(_tenant(metadata={}))
        resp = ctx.client.get("/api/v1/billing/payment-methods")
        assert resp.json() == {"payment_methods": []}
        ctx.stripe.list_payment_methods.assert_not_called()

    def test_list_with_customer(self, ctx):
        ctx.db.execute.return_value = _result(_tenant(metadata={"stripe_customer_id": "cus_1"}))
        ctx.stripe.list_payment_methods.return_value = [{"id": "pm_1"}]
        resp = ctx.client.get("/api/v1/billing/payment-methods")
        assert resp.json() == {"payment_methods": [{"id": "pm_1"}]}
        ctx.stripe.list_payment_methods.assert_awaited_once_with("cus_1")

    def test_delete_tenant_missing(self, ctx):
        ctx.db.execute.return_value = _result(None)
        assert ctx.client.delete("/api/v1/billing/payment-methods/pm_1").status_code == 404

    def test_delete_no_customer(self, ctx):
        ctx.db.execute.return_value = _result(_tenant(metadata=None))
        resp = ctx.client.delete("/api/v1/billing/payment-methods/pm_1")
        assert resp.status_code == 400
        assert resp.json()["detail"] == "No Stripe customer found"

    def test_delete_foreign_payment_method(self, ctx):
        ctx.db.execute.return_value = _result(_tenant(metadata={"stripe_customer_id": "cus_1"}))
        ctx.stripe.list_payment_methods.return_value = [{"id": "pm_other"}]
        resp = ctx.client.delete("/api/v1/billing/payment-methods/pm_1")
        assert resp.status_code == 404
        ctx.stripe.detach_payment_method.assert_not_called()

    def test_delete_success(self, ctx):
        ctx.db.execute.return_value = _result(_tenant(metadata={"stripe_customer_id": "cus_1"}))
        ctx.stripe.list_payment_methods.return_value = [{"id": "pm_1"}]
        ctx.stripe.detach_payment_method.return_value = True
        resp = ctx.client.delete("/api/v1/billing/payment-methods/pm_1")
        assert resp.json() == {"success": True}
        ctx.stripe.detach_payment_method.assert_awaited_once_with("pm_1")

    def test_set_default_success(self, ctx):
        ctx.db.execute.return_value = _result(_tenant(metadata={"stripe_customer_id": "cus_1"}))
        ctx.stripe.list_payment_methods.return_value = [{"id": "pm_1"}]
        ctx.stripe.set_default_payment_method.return_value = True
        resp = ctx.client.post("/api/v1/billing/payment-methods/pm_1/set-default")
        assert resp.json() == {"success": True}
        ctx.stripe.set_default_payment_method.assert_awaited_once_with("cus_1", "pm_1")


# ---------------------------------------------------------------------------
# Usage + LLM cost
# ---------------------------------------------------------------------------


class TestUsageAndCost:
    @pytest.fixture
    def usage(self, ctx):
        with patch(f"{MOD}.UsageTrackingService") as cls:
            cls.return_value = AsyncMock()
            yield cls.return_value

    def test_peak_times(self, ctx, usage):
        usage.get_peak_usage_times.return_value = {"peak_hour": 14}
        resp = ctx.client.get("/api/v1/billing/usage/peak-times?days=3")
        assert resp.json() == {"peak_hour": 14}
        usage.get_peak_usage_times.assert_awaited_once_with(tenant_id=ctx.tenant_id, days=3)

    def test_export(self, ctx, usage):
        usage.export_usage_report.return_value = {"rows": []}
        resp = ctx.client.get("/api/v1/billing/usage/export?format=csv")
        assert resp.json() == {"rows": []}
        assert usage.export_usage_report.await_args.kwargs["format"] == "csv"

    def test_by_action(self, ctx, usage):
        usage.get_action_type_breakdown.return_value = [{"action": "chat"}]
        resp = ctx.client.get("/api/v1/billing/usage/by-action")
        assert resp.json() == {"breakdown": [{"action": "chat"}]}

    def test_by_agent_and_trends(self, ctx, usage):
        usage.get_agent_usage_breakdown.return_value = [{"agent": "a"}]
        usage.get_daily_usage_trend.return_value = [{"day": 1}]
        assert ctx.client.get("/api/v1/billing/usage/by-agent").json() == {"breakdown": [{"agent": "a"}]}
        assert ctx.client.get("/api/v1/billing/usage/trends?days=5").json() == {"trend": [{"day": 1}]}
        assert usage.get_daily_usage_trend.await_args.kwargs["days"] == 5

    def test_parse_period(self):
        start, end = billing_module._parse_period("30d")
        assert (end - start).days == 30
        start, end = billing_module._parse_period("bogus")
        assert (end - start).days == 7

    @pytest.mark.parametrize(
        "path,func",
        [
            ("summary", "get_cost_summary"),
            ("by-model", "get_cost_by_model"),
            ("savings", "get_savings_estimate"),
        ],
    )
    def test_llm_cost_endpoints(self, ctx, path, func):
        with patch(f"src.services.billing.llm_cost_service.{func}", new=AsyncMock(return_value={"ok": path})) as fn:
            resp = ctx.client.get(f"/api/v1/billing/llm-cost/{path}?period=1d")
        assert resp.status_code == 200
        assert resp.json() == {"ok": path}
        args = fn.await_args.args
        assert args[1] == ctx.tenant_id
        assert (args[3] - args[2]).days == 1
