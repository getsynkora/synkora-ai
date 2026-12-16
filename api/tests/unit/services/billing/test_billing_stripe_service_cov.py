"""Additional unit tests for StripeService: config lookups, error wrapping, webhook dedup and event handlers."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
import stripe

from src.models.credit_topup import TopupStatus
from src.models.tenant_subscription import SubscriptionStatus
from src.services.billing import stripe_service as mod
from src.services.billing.stripe_service import StripeService


def _result(value=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


@pytest.fixture
def db():
    session = MagicMock()
    session.execute = AsyncMock(return_value=_result(None))
    session.commit = AsyncMock()
    session.flush = AsyncMock()
    session.refresh = AsyncMock()
    return session


@pytest.fixture
def service(db):
    with (
        patch.object(mod, "CreditService"),
        patch.object(mod, "SubscriptionService"),
        patch.object(mod, "IntegrationConfigService"),
    ):
        svc = StripeService(db, _skip_init=True)
    svc.credit_service.add_credits = AsyncMock()
    svc.subscription_service.renew_subscription = AsyncMock()
    svc.integration_config_service.get_active_config = AsyncMock(return_value=None)
    return svc


def _configure(service, config_data):
    config = SimpleNamespace(id=uuid4(), provider="stripe", is_active=True, config_data="enc")
    service.integration_config_service.get_active_config.return_value = config
    service.integration_config_service._decrypt_config.return_value = config_data


@pytest.fixture
def stripe_down():
    """Make every Stripe SDK call (dispatched through asyncio.to_thread) fail with a StripeError."""
    with patch.object(mod.asyncio, "to_thread", AsyncMock(side_effect=stripe.error.StripeError("down"))) as to_thread:
        yield to_thread


class TestConfigLookups:
    async def test_secret_key_missing_in_config(self, service):
        _configure(service, {"credentials": {}})
        assert await service._get_stripe_secret_key() is None

    async def test_publishable_key(self, service):
        assert await service._get_stripe_publishable_key() is None
        _configure(service, {"settings": {"publishable_key": "pk_1"}})
        assert await service._get_stripe_publishable_key() == "pk_1"

    async def test_webhook_secret(self, service):
        assert await service._get_stripe_webhook_secret() is None
        _configure(service, {"credentials": {"webhook_secret": "whsec"}})
        assert await service._get_stripe_webhook_secret() == "whsec"

    async def test_agent_subscriptions_secret_prefers_dedicated_then_falls_back(self, service):
        assert await service._get_agent_subscriptions_webhook_secret() is None
        _configure(service, {"credentials": {"webhook_secret": "shared", "agent_subscriptions_webhook_secret": "own"}})
        assert await service._get_agent_subscriptions_webhook_secret() == "own"
        _configure(service, {"credentials": {"webhook_secret": "shared"}})
        assert await service._get_agent_subscriptions_webhook_secret() == "shared"

    async def test_ensure_configured(self, service):
        with pytest.raises(ValueError, match="not enabled or not properly configured"):
            await service._ensure_stripe_configured()
        _configure(service, {"credentials": {"secret_key": "sk"}})
        assert await service._ensure_stripe_configured() is None

    async def test_initialize_without_key_raises(self, service):
        with pytest.raises(ValueError, match="secret key not configured"):
            await service._initialize_stripe()


class TestStripeErrorsAreWrapped:
    @pytest.mark.parametrize(
        ("call", "message"),
        [
            (lambda s: s.create_customer(uuid4(), "a@b.co"), "Failed to create Stripe customer: down"),
            (lambda s: s.create_subscription("cus", "price"), "Failed to create subscription: down"),
            (lambda s: s.update_subscription("sub"), "Failed to update subscription: down"),
            (lambda s: s.cancel_subscription("sub"), "Failed to cancel subscription: down"),
            (lambda s: s.cancel_subscription("sub", immediate=True), "Failed to cancel subscription: down"),
            (lambda s: s.create_payment_intent(100, "cus"), "Failed to create payment intent: down"),
            (lambda s: s.create_checkout_session("cus", [], "ok", "no"), "Failed to create checkout session: down"),
            (lambda s: s.verify_checkout_session("cs_1", uuid4()), "Failed to verify checkout session: down"),
            (lambda s: s.create_payout("acct", 100), "Failed to create payout: down"),
            (lambda s: s.create_connected_account("a@b.co"), "Failed to create connected account: down"),
            (lambda s: s.create_account_link("acct", "r", "d"), "Failed to create account link: down"),
            (lambda s: s.create_setup_intent("cus"), "Failed to create setup intent: down"),
            (lambda s: s.list_payment_methods("cus"), "Failed to list payment methods: down"),
            (lambda s: s.detach_payment_method("pm"), "Failed to detach payment method: down"),
            (lambda s: s.set_default_payment_method("cus", "pm"), "Failed to set default payment method: down"),
        ],
    )
    async def test_wrapped(self, service, stripe_down, call, message):
        with pytest.raises(Exception, match=message):
            await call(service)
        stripe_down.assert_awaited_once()


class TestConstructWebhookEvent:
    def test_returns_verified_event(self, service):
        with patch.object(mod.stripe.Webhook, "construct_event", return_value={"id": "evt"}) as construct:
            assert service.construct_webhook_event(b"{}", "sig", "whsec") == {"id": "evt"}
        construct.assert_called_once_with(b"{}", "sig", "whsec")

    def test_invalid_payload(self, service):
        with (
            patch.object(mod.stripe.Webhook, "construct_event", side_effect=ValueError("bad json")),
            pytest.raises(Exception, match="Invalid payload"),
        ):
            service.construct_webhook_event(b"x", "sig", "whsec")

    def test_invalid_signature(self, service):
        error = stripe.error.SignatureVerificationError("nope", "sig")
        with (
            patch.object(mod.stripe.Webhook, "construct_event", side_effect=error),
            pytest.raises(Exception, match="Invalid signature"),
        ):
            service.construct_webhook_event(b"{}", "sig", "whsec")


class TestWebhookIdempotency:
    """The claim / done / release cycle itself is covered in tests/unit/test_sec3_pass3_stripe_ratelimit.py."""

    async def test_new_event_is_claimed_with_a_short_ttl(self, service):
        redis = MagicMock()
        redis.set = AsyncMock(return_value=True)
        with patch.object(mod, "get_redis_async", return_value=redis):
            state, claim = await service._claim_webhook_event("evt_1")
        assert state == "claimed"
        assert claim.startswith("processing:")
        redis.set.assert_awaited_once_with("stripe_webhook_event:evt_1", claim, nx=True, ex=120)

    async def test_finished_event_is_reported_done(self, service):
        redis = MagicMock()
        redis.set = AsyncMock(return_value=None)
        redis.get = AsyncMock(return_value=b"done")
        with patch.object(mod, "get_redis_async", return_value=redis):
            assert await service._claim_webhook_event("evt_1") == ("done", None)

    async def test_redis_unavailable_is_reported(self, service):
        with patch.object(mod, "get_redis_async", return_value=None):
            assert await service._claim_webhook_event("evt_1") == ("unavailable", None)

    async def test_redis_error_is_reported(self, service):
        with patch.object(mod, "get_redis_async", side_effect=RuntimeError("down")):
            assert await service._claim_webhook_event("evt_1") == ("unavailable", None)

    async def test_duplicate_event_is_acknowledged_without_handling(self, service):
        service._claim_webhook_event = AsyncMock(return_value=("done", None))
        service._handle_subscription_deleted = AsyncMock()
        event = {"id": "evt_1", "type": "customer.subscription.deleted", "data": {"object": {"id": "sub"}}}

        assert await service.handle_webhook_event(event) is True
        service._handle_subscription_deleted.assert_not_awaited()

    async def test_unhandled_event_type_is_acknowledged(self, service, db):
        service._claim_webhook_event = AsyncMock(return_value=("claimed", "processing:x"))
        assert await service.handle_webhook_event({"id": "evt_2", "type": "charge.refunded", "data": {}}) is True
        db.execute.assert_not_awaited()


class TestSubscriptionHandlers:
    async def test_created_without_matching_tenant(self, service, db):
        assert await service._handle_subscription_created({"customer": "cus", "id": "sub"}) is False
        db.commit.assert_not_awaited()

    async def test_deleted_marks_cancelled(self, service, db):
        sub = SimpleNamespace(status=SubscriptionStatus.ACTIVE)
        db.execute.return_value = _result(sub)
        assert await service._handle_subscription_deleted({"id": "sub"}) is True
        assert sub.status == SubscriptionStatus.CANCELLED
        db.commit.assert_awaited_once()

    async def test_deleted_unknown_subscription(self, service, db):
        assert await service._handle_subscription_deleted({"id": "sub"}) is True
        db.commit.assert_not_awaited()

    async def test_invoice_succeeded_without_subscription_is_noop(self, service, db):
        assert await service._handle_invoice_payment_succeeded({}) is True
        db.execute.assert_not_awaited()

    async def test_invoice_succeeded_renews_only_on_cycle(self, service, db):
        sub = SimpleNamespace(id=uuid4())
        db.execute.return_value = _result(sub)

        assert await service._handle_invoice_payment_succeeded(
            {"subscription": "sub", "billing_reason": "subscription_update"}
        )
        service.subscription_service.renew_subscription.assert_not_awaited()

        assert await service._handle_invoice_payment_succeeded(
            {"subscription": "sub", "billing_reason": "subscription_cycle"}
        )
        service.subscription_service.renew_subscription.assert_awaited_once_with(sub.id)

    async def test_invoice_succeeded_cycle_for_unknown_subscription(self, service):
        assert await service._handle_invoice_payment_succeeded(
            {"subscription": "sub", "billing_reason": "subscription_cycle"}
        )
        service.subscription_service.renew_subscription.assert_not_awaited()

    async def test_invoice_failed(self, service, db):
        assert await service._handle_invoice_payment_failed({}) is True
        db.execute.assert_not_awaited()

        db.execute.return_value = _result(SimpleNamespace(status=SubscriptionStatus.ACTIVE))
        assert await service._handle_invoice_payment_failed({"subscription": "sub"}) is True
        db.execute.assert_awaited_once()
        db.commit.assert_not_awaited()


class TestCheckoutSessionCompleted:
    async def test_duplicate_topup_delivery_adds_no_credits(self, service, db):
        topup = SimpleNamespace(status=TopupStatus.COMPLETED)
        db.execute.return_value = _result(topup)
        metadata = {
            "type": "credit_topup",
            "topup_id": str(uuid4()),
            "credits_amount": "50",
            "tenant_id": str(uuid4()),
        }

        assert await service._handle_checkout_session_completed({"metadata": metadata}) is True
        service.credit_service.add_credits.assert_not_awaited()

    async def test_agent_access_already_fulfilled(self, service):
        fulfil = AsyncMock(return_value=None)
        with (
            patch.object(mod.AgentUserSubscriptionService, "fulfill_guest_subscription", fulfil),
            patch.object(mod, "get_redis_async") as get_redis_async,
        ):
            result = await service._handle_checkout_session_completed(
                {"id": "cs_1", "metadata": {"type": "agent_access"}}
            )

        assert result is True
        fulfil.assert_awaited_once_with("cs_1", service.db)
        get_redis_async.assert_not_called()

    async def test_payment_intent_duplicate_topup_adds_no_credits(self, service, db):
        db.execute.return_value = _result(SimpleNamespace(status=TopupStatus.COMPLETED))
        metadata = {
            "type": "credit_topup",
            "topup_id": str(uuid4()),
            "credits_amount": "50",
            "tenant_id": str(uuid4()),
        }
        assert await service._handle_payment_intent_succeeded({"metadata": metadata}) is True
        service.credit_service.add_credits.assert_not_awaited()


VERIFY_TENANT = uuid4()
SESSION_METADATA = {"type": "subscription", "tenant_id": str(VERIFY_TENANT)}
SESSION_CREATED = 1_700_000_000


def _session(**overrides):
    values = {
        "id": "cs_1",
        "payment_status": "paid",
        "status": "complete",
        "subscription": "sub_1",
        "customer": "cus_1",
        "metadata": dict(SESSION_METADATA),
        "created": SESSION_CREATED,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class TestVerifyCheckoutSession:
    async def _verify(self, service, session):
        service._handle_checkout_session_completed = AsyncMock(return_value=True)
        with patch.object(mod.asyncio, "to_thread", AsyncMock(return_value=session)) as to_thread:
            result = await service.verify_checkout_session("cs_1", VERIFY_TENANT)
        assert to_thread.await_args.args == (mod.stripe.checkout.Session.retrieve, "cs_1")
        assert to_thread.await_args.kwargs == {"expand": ["subscription", "customer"]}
        return result

    async def test_paid_session_with_string_ids(self, service):
        assert await self._verify(service, _session()) is True
        service._handle_checkout_session_completed.assert_awaited_once_with(
            {
                "id": "cs_1",
                "subscription": "sub_1",
                "customer": "cus_1",
                "metadata": SESSION_METADATA,
                "payment_status": "paid",
                "status": "complete",
                "created": SESSION_CREATED,
            }
        )

    async def test_paid_session_with_expanded_objects(self, service):
        session = _session(
            subscription=stripe.Subscription.construct_from({"id": "sub_9"}, "key"),
            customer=stripe.Customer.construct_from({"id": "cus_9"}, "key"),
        )
        assert await self._verify(service, session) is True
        passed = service._handle_checkout_session_completed.await_args.args[0]
        assert (passed["subscription"], passed["customer"]) == ("sub_9", "cus_9")

    @pytest.mark.parametrize("metadata", [None, {}, {"type": "subscription", "tenant_id": str(uuid4())}])
    async def test_a_session_bought_for_another_tenant_is_refused(self, service, metadata):
        assert await self._verify(service, _session(metadata=metadata)) is False
        service._handle_checkout_session_completed.assert_not_awaited()

    async def test_one_time_payment_has_no_subscription_or_customer(self, service):
        assert await self._verify(service, _session(subscription=None, customer=None)) is True
        passed = service._handle_checkout_session_completed.await_args.args[0]
        assert passed["subscription"] is None
        assert passed["customer"] is None

    @pytest.mark.parametrize("overrides", [{"payment_status": "unpaid"}, {"status": "open"}])
    async def test_incomplete_session_is_not_processed(self, service, overrides):
        assert await self._verify(service, _session(**overrides)) is False
        service._handle_checkout_session_completed.assert_not_awaited()


class TestSubscriptionCheckoutWithUnknownPlan:
    async def test_unknown_plan_is_not_fulfilled(self, service, db):
        metadata = {"type": "subscription", "tenant_id": str(uuid4()), "plan_id": str(uuid4())}

        assert await service._handle_checkout_session_completed({"metadata": metadata}) is False

        db.add.assert_not_called()
        db.commit.assert_not_awaited()
        service.subscription_service.renew_subscription.assert_not_awaited()


class TestSubscriptionCheckoutIsAppliedOnce:
    """verify-checkout takes the session id from the client, so an old paid session must not pay out again."""

    def _checkout(self, created):
        metadata = {"type": "subscription", "tenant_id": str(uuid4()), "plan_id": str(uuid4())}
        return {"id": "cs_1", "subscription": "sub_1", "customer": "cus_1", "metadata": metadata, "created": created}

    def _subscription(self, period_start):
        return SimpleNamespace(
            id=uuid4(),
            plan_id=uuid4(),
            status="cancelled",
            current_period_start=period_start,
            cancel_at_period_end=True,
        )

    async def test_a_checkout_older_than_the_current_period_changes_nothing(self, service, db):
        period_start = datetime(2026, 12, 1, tzinfo=UTC)
        subscription = self._subscription(period_start)
        plan_id = subscription.plan_id
        db.execute = AsyncMock(side_effect=[_result(SimpleNamespace(id=uuid4())), _result(subscription)])

        replayed = self._checkout(int((period_start - timedelta(days=40)).timestamp()))
        assert await service._handle_checkout_session_completed(replayed) is True

        assert (subscription.plan_id, subscription.status, subscription.cancel_at_period_end) == (
            plan_id,
            "cancelled",
            True,
        )
        db.commit.assert_not_awaited()
        service.subscription_service.renew_subscription.assert_not_awaited()

    async def test_a_naive_period_start_is_read_as_utc(self, service, db):
        subscription = self._subscription(datetime(2026, 12, 1))
        db.execute = AsyncMock(side_effect=[_result(SimpleNamespace(id=uuid4())), _result(subscription)])

        await service._handle_checkout_session_completed(
            self._checkout(int(datetime(2026, 11, 1, tzinfo=UTC).timestamp()))
        )

        service.subscription_service.renew_subscription.assert_not_awaited()

    async def test_a_new_checkout_starts_the_period_once(self, service, db):
        period_start = datetime(2026, 11, 1, tzinfo=UTC)
        subscription = self._subscription(period_start)
        db.execute = AsyncMock(side_effect=[_result(SimpleNamespace(id=uuid4())), _result(subscription)] * 2)
        checkout = self._checkout(int((period_start + timedelta(days=20)).timestamp()))

        assert await service._handle_checkout_session_completed(checkout) is True
        assert await service._handle_checkout_session_completed(checkout) is True  # webhook after verify-checkout

        service.subscription_service.renew_subscription.assert_awaited_once_with(subscription.id)
        assert subscription.current_period_start > period_start
