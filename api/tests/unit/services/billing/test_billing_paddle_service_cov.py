"""Additional unit tests for PaddleService: customers, checkouts, subscription changes and webhook handlers."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.models.credit_topup import TopupStatus
from src.models.tenant_subscription import SubscriptionStatus, TenantSubscription
from src.services.billing import paddle_service as mod
from src.services.billing.paddle_service import PaddleService


def _result(value=None, rows=()):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    result.scalars.return_value.all.return_value = list(rows)
    return result


@pytest.fixture
def db():
    session = MagicMock()
    session.execute = AsyncMock(return_value=_result(None))
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    return session


@pytest.fixture
def service(db):
    with (
        patch.object(mod, "CreditService"),
        patch.object(mod, "SubscriptionService"),
        patch.object(mod, "IntegrationConfigService"),
    ):
        svc = PaddleService(db)
    svc.api_key = "key"
    svc.credit_service.add_credits = AsyncMock()
    svc.subscription_service.renew_subscription = AsyncMock()
    svc.integration_config_service.get_active_config = AsyncMock(return_value=None)
    svc._make_request = AsyncMock(return_value={"data": {"id": "txn_1", "status": "ready"}})
    return svc


class TestConfig:
    async def test_initialize_without_config_keeps_defaults(self, service):
        await service._initialize_paddle()
        assert service.environment == "sandbox"
        assert service.base_url == "https://sandbox-api.paddle.com"
        assert service.webhook_secret is None

    async def test_initialize_production_switches_base_url(self, service):
        service._get_paddle_config = AsyncMock(
            return_value={"api_key": "live", "client_side_token": "tok", "webhook_secret": "s", "environment": "live"}
        )
        await service._initialize_paddle()
        assert service.base_url == "https://api.paddle.com"
        assert service._get_paddle_client_side_token() == "tok"
        assert service._get_paddle_webhook_secret() == "s"

    async def test_get_config_returns_none_when_not_configured(self, service):
        assert await service._get_paddle_config() is None
        service.integration_config_service.get_active_config.assert_awaited_once_with(None, "payment", "paddle")

    def test_ensure_configured_raises_without_api_key(self, service):
        service.api_key = None
        with pytest.raises(ValueError, match="not enabled or not properly configured"):
            service._ensure_paddle_configured()

    async def test_credits_product_id_from_settings(self, service):
        service._get_paddle_config = AsyncMock(return_value={"api_key": "k"})
        service.integration_config_service.get_active_config.return_value = SimpleNamespace(config_data="enc")
        service.integration_config_service._decrypt_config.return_value = {"settings": {"credits_product_id": "pro_1"}}
        assert await service._get_or_create_credits_product_id() == "pro_1"

    async def test_credits_product_id_empty_without_config(self, service):
        service._get_paddle_config = AsyncMock(return_value=None)
        assert await service._get_or_create_credits_product_id() == ""

    async def test_credits_product_id_empty_when_settings_row_missing(self, service):
        service._get_paddle_config = AsyncMock(return_value={"api_key": "k"})
        assert await service._get_or_create_credits_product_id() == ""


class TestCustomers:
    async def test_create_customer_wraps_api_errors(self, service):
        service._make_request.side_effect = RuntimeError("503")
        with pytest.raises(Exception, match="Failed to create Paddle customer: 503"):
            await service.create_customer(uuid4(), "a@b.co")

    async def test_get_or_create_returns_stored_customer(self, service, db):
        db.execute.return_value = _result(SimpleNamespace(paddle_customer_id="ctm_1"))
        assert await service.get_or_create_customer(uuid4(), "a@b.co") == "ctm_1"
        service._make_request.assert_not_awaited()

    async def test_get_or_create_finds_by_email_and_stores_it(self, service, db):
        subscription = SimpleNamespace(paddle_customer_id=None)
        db.execute.return_value = _result(subscription)
        service._make_request.return_value = {"data": [{"id": "ctm_2"}]}

        assert await service.get_or_create_customer(uuid4(), "a@b.co") == "ctm_2"

        service._make_request.assert_awaited_once_with("GET", "/customers", params={"email": "a@b.co"})
        assert subscription.paddle_customer_id == "ctm_2"
        db.commit.assert_awaited_once()

    async def test_get_or_create_finds_by_email_without_subscription_row(self, service, db):
        service._make_request.return_value = {"data": [{"id": "ctm_2"}]}
        assert await service.get_or_create_customer(uuid4(), "a@b.co") == "ctm_2"
        db.commit.assert_not_awaited()

    @pytest.mark.parametrize("lookup", [{"data": []}, RuntimeError("lookup failed")])
    async def test_get_or_create_falls_back_to_create(self, service, lookup):
        if isinstance(lookup, Exception):
            service._make_request.side_effect = lookup
        else:
            service._make_request.return_value = lookup
        service.create_customer = AsyncMock(return_value="ctm_new")
        tenant_id = uuid4()

        assert await service.get_or_create_customer(tenant_id, "a@b.co", "Ann") == "ctm_new"
        service.create_customer.assert_awaited_once_with(tenant_id, "a@b.co", "Ann")


class TestSubscriptionApi:
    async def test_create_subscription_transaction_sandbox_url(self, service):
        result = await service.create_subscription_transaction("ctm", "pri_1", "https://ok", {"plan": "pro"})

        assert result == {
            "transaction_id": "txn_1",
            "checkout_url": "https://sandbox-buy.paddle.com?_ptxn=txn_1",
            "status": "ready",
        }
        method, endpoint = service._make_request.await_args.args
        body = service._make_request.await_args.kwargs["data"]
        assert (method, endpoint) == ("POST", "/transactions")
        assert body["items"] == [{"price_id": "pri_1", "quantity": 1}]
        assert body["checkout"] == {"url": "https://ok"}
        assert body["custom_data"] == {"plan": "pro"}

    async def test_create_subscription_transaction_live_url(self, service):
        service.environment = "production"
        result = await service.create_subscription_transaction("ctm", "pri_1", "https://ok")
        assert result["checkout_url"] == "https://buy.paddle.com?_ptxn=txn_1"

    async def test_create_subscription_transaction_wraps_errors(self, service):
        service._make_request.side_effect = RuntimeError("boom")
        with pytest.raises(Exception, match="Failed to create subscription transaction: boom"):
            await service.create_subscription_transaction("ctm", "pri_1", "https://ok")

    async def test_update_subscription_swaps_price_on_first_item(self, service):
        service.get_subscription = AsyncMock(return_value={"items": [{"id": "itm_1"}]})
        service._make_request.return_value = {
            "data": {"id": "sub_1", "status": "active", "current_billing_period": {"ends_at": "x"}}
        }

        result = await service.update_subscription("sub_1", price_id="pri_2")

        assert result == {
            "subscription_id": "sub_1",
            "status": "active",
            "current_billing_period": {"ends_at": "x"},
        }
        service._make_request.assert_awaited_once_with(
            "PATCH",
            "/subscriptions/sub_1",
            data={"proration_billing_mode": "prorated_immediately", "items": [{"id": "itm_1", "price_id": "pri_2"}]},
        )

    async def test_update_subscription_without_price_sends_only_proration(self, service):
        await service.update_subscription("sub_1", proration_billing_mode="do_not_bill")
        assert service._make_request.await_args.kwargs["data"] == {"proration_billing_mode": "do_not_bill"}

    async def test_update_subscription_wraps_errors(self, service):
        service._make_request.side_effect = RuntimeError("boom")
        with pytest.raises(Exception, match="Failed to update subscription: boom"):
            await service.update_subscription("sub_1")

    @pytest.mark.parametrize(
        ("method", "label"),
        [
            ("cancel_subscription", "cancel"),
            ("pause_subscription", "pause"),
            ("resume_subscription", "resume"),
        ],
    )
    async def test_lifecycle_calls_wrap_errors(self, service, method, label):
        service._make_request.side_effect = RuntimeError("boom")
        with pytest.raises(Exception, match=f"Failed to {label} subscription: boom"):
            await getattr(service, method)("sub_1")

    async def test_pause_schedules_change(self, service):
        assert await service.pause_subscription("sub_1") is True
        service._make_request.assert_awaited_once_with(
            "PATCH",
            "/subscriptions/sub_1",
            data={"scheduled_change": {"action": "pause", "effective_at": "next_billing_period"}},
        )

    async def test_resume_clears_scheduled_change(self, service):
        assert await service.resume_subscription("sub_1") is True
        service._make_request.assert_awaited_once_with("PATCH", "/subscriptions/sub_1", data={"scheduled_change": None})


class TestCheckouts:
    async def test_one_time_charge_builds_inline_price(self, service):
        service._get_or_create_credits_product_id = AsyncMock(return_value="pro_1")
        tenant_id, topup_id = uuid4(), uuid4()

        result = await service.create_one_time_charge(
            tenant_id, topup_id, 500, 999, "ctm", "https://ok", "https://cancel"
        )

        assert result == {
            "transaction_id": "txn_1",
            "checkout_url": "https://sandbox-buy.paddle.com?_ptxn=txn_1",
            "status": "ready",
        }
        body = service._make_request.await_args.kwargs["data"]
        price = body["items"][0]["price"]
        assert price["unit_price"] == {"amount": "999", "currency_code": "USD"}
        assert price["product_id"] == "pro_1"
        assert price["billing_cycle"] is None
        assert body["custom_data"] == {
            "tenant_id": str(tenant_id),
            "topup_id": str(topup_id),
            "credits_amount": 500,
            "type": "credit_topup",
            "cancel_url": "https://cancel",
        }

    async def test_one_time_charge_live_url(self, service):
        service.environment = "production"
        service._get_or_create_credits_product_id = AsyncMock(return_value="pro_1")
        result = await service.create_one_time_charge(uuid4(), uuid4(), 1, 1, "ctm", "https://ok", "https://no")
        assert result["checkout_url"].startswith("https://buy.paddle.com?")

    async def test_one_time_charge_wraps_errors(self, service):
        service._get_or_create_credits_product_id = AsyncMock(side_effect=RuntimeError("no product"))
        with pytest.raises(Exception, match="Failed to create one-time charge: no product"):
            await service.create_one_time_charge(uuid4(), uuid4(), 1, 1, "ctm", "https://ok", "https://no")

    async def test_topup_checkout_delegates(self, service):
        service.create_one_time_charge = AsyncMock(return_value={"transaction_id": "t"})
        tenant_id, topup_id = uuid4(), uuid4()

        assert await service.create_topup_checkout(tenant_id, topup_id, 10, 100, "ctm", "s", "c") == {
            "transaction_id": "t"
        }
        service.create_one_time_charge.assert_awaited_once_with(
            tenant_id=tenant_id,
            topup_id=topup_id,
            credits_amount=10,
            price_cents=100,
            customer_id="ctm",
            success_url="s",
            cancel_url="c",
        )

    async def test_subscription_checkout_session(self, service):
        result = await service.create_subscription_checkout_session(
            "ctm", "pri_1", "https://ok", "https://cancel", {"tenant_id": "t"}
        )

        assert result == {
            "session_id": "txn_1",
            "checkout_url": "https://sandbox-buy.paddle.com?_ptxn=txn_1",
            "status": "ready",
        }
        assert service._make_request.await_args.kwargs["data"]["custom_data"] == {
            "tenant_id": "t",
            "cancel_url": "https://cancel",
        }

    async def test_subscription_checkout_session_live_url_without_metadata(self, service):
        service.environment = "production"
        result = await service.create_subscription_checkout_session("ctm", "pri_1", "https://ok", "https://no")
        assert result["checkout_url"] == "https://buy.paddle.com?_ptxn=txn_1"
        assert service._make_request.await_args.kwargs["data"]["custom_data"] == {"cancel_url": "https://no"}

    async def test_subscription_checkout_session_wraps_errors(self, service):
        service._make_request.side_effect = RuntimeError("boom")
        with pytest.raises(Exception, match="Failed to create subscription checkout session: boom"):
            await service.create_subscription_checkout_session("ctm", "pri_1", "https://ok", "https://no")


class TestSubscriptionUpdatedWebhook:
    @pytest.mark.parametrize(
        ("paddle_status", "expected"),
        [
            ("active", SubscriptionStatus.ACTIVE),
            ("canceled", SubscriptionStatus.CANCELLED),
            ("past_due", SubscriptionStatus.ACTIVE),
            ("paused", SubscriptionStatus.SUSPENDED),
            ("trialing", SubscriptionStatus.TRIAL),
            ("something_new", SubscriptionStatus.ACTIVE),
        ],
    )
    async def test_status_mapping(self, service, db, paddle_status, expected):
        sub = SimpleNamespace(status=None, current_period_start=None, current_period_end=None)
        db.execute.return_value = _result(sub)

        assert await service.handle_webhook_event("subscription.updated", {"id": "s", "status": paddle_status})

        assert sub.status == expected
        assert sub.current_period_end is None
        db.commit.assert_awaited_once()

    async def test_billing_period_is_parsed(self, service, db):
        sub = SimpleNamespace(status=None, current_period_start=None, current_period_end=None)
        db.execute.return_value = _result(sub)

        await service._handle_subscription_updated(
            {
                "id": "s",
                "status": "active",
                "current_billing_period": {"starts_at": "2025-01-01T00:00:00Z", "ends_at": "2025-02-01T00:00:00Z"},
            }
        )

        assert sub.current_period_start == datetime(2025, 1, 1, tzinfo=UTC)
        assert sub.current_period_end == datetime(2025, 2, 1, tzinfo=UTC)

    async def test_unknown_subscription_is_acknowledged(self, service, db):
        assert await service._handle_subscription_updated({"id": "missing", "status": "active"}) is True
        db.commit.assert_not_awaited()


class TestTransactionWebhooks:
    async def test_subscription_transaction_with_unknown_plan_fails(self, service, db):
        data = {
            "id": "txn",
            "items": [{"price": {"id": "pri_unknown"}}],
            "custom_data": {"type": "subscription", "tenant_id": str(uuid4()), "plan_id": str(uuid4())},
        }
        assert await service._handle_transaction_completed(data) is False
        db.commit.assert_not_awaited()
        service.subscription_service.renew_subscription.assert_not_awaited()

    async def test_subscription_transaction_creates_new_tenant_subscription(self, service, db):
        tenant_id, plan_id = uuid4(), uuid4()
        # plan, then no row by subscription id, by customer id or by tenant: the tenant has no subscription yet
        db.execute.side_effect = [_result(SimpleNamespace(id=plan_id)), _result(None), _result(None), _result(None)]
        data = {
            "id": "txn",
            "subscription_id": "sub_9",
            "customer_id": "ctm_9",
            "items": [{"price": {"id": "pri_pro"}}],
            "custom_data": {"type": "subscription", "tenant_id": str(tenant_id), "plan_id": str(plan_id)},
        }

        assert await service._handle_transaction_completed(data) is True

        created = db.add.call_args.args[0]
        assert isinstance(created, TenantSubscription)
        assert (created.tenant_id, created.plan_id) == (tenant_id, plan_id)
        assert created.paddle_subscription_id == "sub_9"
        assert created.payment_provider == "paddle"
        assert created.status == SubscriptionStatus.ACTIVE
        assert (created.current_period_end - created.current_period_start).days == 30
        service.subscription_service.renew_subscription.assert_awaited_once_with(created.id)

    async def test_proration_charge_does_not_start_new_period(self, service, db):
        plan_id = uuid4()
        existing = SimpleNamespace(
            id=uuid4(),
            tenant_id=uuid4(),
            cancel_at_period_end=True,
            cancelled_at="then",
            current_period_start="start",
            status=None,
        )
        db.execute.side_effect = [_result(SimpleNamespace(id=plan_id)), _result(existing)]
        data = {
            "id": "txn",
            "origin": "subscription_update",
            "subscription_id": "sub_9",
            "customer_id": "ctm_9",
            "items": [{"price_id": "pri_pro"}],
            "custom_data": {"type": "subscription_upgrade", "tenant_id": str(uuid4()), "plan_id": str(plan_id)},
        }

        assert await service._handle_transaction_completed(data) is True

        assert existing.plan_id == plan_id
        assert existing.status == SubscriptionStatus.ACTIVE
        assert existing.cancel_at_period_end is True
        assert existing.current_period_start == "start"
        service.subscription_service.renew_subscription.assert_not_awaited()

    async def test_the_plan_is_the_one_whose_price_was_paid_not_the_one_the_buyer_named(self, service, db):
        """A checkout opened with the public client token can pay the cheapest price and name the dearest plan."""
        cheap_plan, dear_plan_id = SimpleNamespace(id=uuid4()), uuid4()
        db.execute.side_effect = [_result(cheap_plan), _result(None)]
        data = {
            "id": "txn",
            "items": [{"price": {"id": "pri_cheap"}}],
            "custom_data": {"type": "subscription", "tenant_id": str(uuid4()), "plan_id": str(dear_plan_id)},
        }

        assert await service._handle_transaction_completed(data) is True

        assert db.add.call_args.args[0].plan_id == cheap_plan.id
        assert "pri_cheap" in str(db.execute.await_args_list[0].args[0].compile(compile_kwargs={"literal_binds": True}))

    async def test_a_subscription_transaction_without_a_paid_price_grants_nothing(self, service, db):
        data = {
            "id": "txn",
            "custom_data": {"type": "subscription", "tenant_id": str(uuid4()), "plan_id": str(uuid4())},
        }

        assert await service._handle_transaction_completed(data) is False

        db.execute.assert_not_awaited()
        service.subscription_service.renew_subscription.assert_not_awaited()

    def _topup_row(self, tenant_id):
        return SimpleNamespace(tenant_id=tenant_id, credits=500, amount=5, status=TopupStatus.PENDING)

    def _topup_data(self, subtotal, currency="USD", credits_amount=10**9):
        custom = {"type": "credit_topup", "topup_id": str(uuid4()), "tenant_id": str(uuid4())}
        custom["credits_amount"] = credits_amount
        totals = {"subtotal": subtotal, "currency_code": currency}
        return {"id": "txn", "custom_data": custom, "details": {"totals": totals}}

    async def test_topup_credits_and_tenant_come_from_our_row_not_from_custom_data(self, service, db):
        tenant_id = uuid4()
        topup = self._topup_row(tenant_id)
        db.execute.side_effect = [_result(topup)]

        assert await service._handle_transaction_completed(self._topup_data("500")) is True

        granted = service.credit_service.add_credits.await_args.kwargs
        assert (granted["tenant_id"], granted["amount"]) == (tenant_id, 500)

    @pytest.mark.parametrize("data_kwargs", [{"subtotal": "499"}, {"subtotal": "500", "currency": "IDR"}])
    async def test_topup_that_was_not_paid_in_full_grants_nothing(self, service, db, data_kwargs):
        topup = self._topup_row(uuid4())
        db.execute.side_effect = [_result(topup)]

        assert await service._handle_transaction_completed(self._topup_data(**data_kwargs)) is False

        assert topup.status == TopupStatus.PENDING
        service.credit_service.add_credits.assert_not_awaited()

    async def test_topup_without_payment_totals_grants_nothing(self, service, db):
        db.execute.side_effect = [_result(self._topup_row(uuid4()))]
        data = self._topup_data("500")
        del data["details"]

        assert await service._handle_transaction_completed(data) is False
        service.credit_service.add_credits.assert_not_awaited()

    async def test_payment_failed_marks_topup_failed(self, service, db):
        topup = SimpleNamespace(status=TopupStatus.PENDING)
        db.execute.return_value = _result(topup)
        data = {"custom_data": {"type": "credit_topup", "topup_id": str(uuid4())}}

        assert await service.handle_webhook_event("transaction.payment_failed", data) is True

        assert topup.status == TopupStatus.FAILED
        db.commit.assert_awaited_once()

    async def test_payment_failed_for_missing_topup(self, service, db):
        data = {"custom_data": {"type": "credit_topup", "topup_id": str(uuid4())}}
        assert await service._handle_transaction_payment_failed(data) is True
        db.commit.assert_not_awaited()

    async def test_payment_failed_for_non_topup_is_ignored(self, service, db):
        assert await service._handle_transaction_payment_failed({"custom_data": {"type": "subscription"}}) is True
        db.execute.assert_not_awaited()
