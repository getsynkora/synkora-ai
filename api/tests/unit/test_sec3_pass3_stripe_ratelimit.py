"""
Stripe webhook events are handled once and never lost; the per-client rate limit cannot be reset through a path
parameter.
"""

import asyncio
import hashlib
import hmac
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy.dialects import postgresql
from starlette.testclient import TestClient

from src.controllers import billing as billing_controller
from src.middleware.rate_limit_middleware import RateLimitMiddleware
from src.models.credit_topup import TopupStatus
from src.services.billing import stripe_service as stripe_mod
from src.services.billing.stripe_service import StripeService, WebhookDedupeUnavailable, WebhookEventInProgress
from src.services.performance.rate_limiter import RateLimiter, RateLimitResult

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Stripe webhook: handled once, never lost
# ---------------------------------------------------------------------------


class FakeRedis:
    """The few Redis commands the dedupe uses, in memory."""

    def __init__(self):
        self.store: dict[str, str] = {}
        self.ttl: dict[str, int] = {}

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.store:
            return None
        self.store[key] = value
        self.ttl[key] = ex
        return True

    async def get(self, key):
        return self.store.get(key)

    async def eval(self, script, numkeys, key, expected):
        assert "redis.call('get', KEYS[1]) == ARGV[1]" in script
        if self.store.get(key) == expected:
            del self.store[key]
            return 1
        return 0


def _result(value=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


def _db(value=None):
    db = MagicMock()
    db.execute = AsyncMock(return_value=_result(value))
    db.commit = AsyncMock()
    db.flush = AsyncMock()
    db.refresh = AsyncMock()
    return db


def _service(db=None):
    with (
        patch.object(stripe_mod, "CreditService"),
        patch.object(stripe_mod, "SubscriptionService"),
        patch.object(stripe_mod, "IntegrationConfigService"),
    ):
        svc = StripeService(db or _db(), _skip_init=True)
    svc.credit_service.add_credits = AsyncMock()
    svc.subscription_service.renew_subscription = AsyncMock()
    return svc


def _event(event_type="invoice.payment_succeeded", event_id="evt_1"):
    return {"id": event_id, "type": event_type, "data": {"object": {"id": "obj_1"}}}


HANDLER_FOR = {
    "invoice.payment_succeeded": "_handle_invoice_payment_succeeded",
    "checkout.session.completed": "_handle_checkout_session_completed",
}


@pytest.fixture
def redis():
    fake = FakeRedis()
    with patch.object(stripe_mod, "get_redis_async", return_value=fake):
        yield fake


@pytest.fixture
def no_redis():
    with patch.object(stripe_mod, "get_redis_async", side_effect=ConnectionError("redis down")):
        yield


class TestStripeEventIsHandledOnceAndNeverLost:
    async def test_a_handler_that_raises_does_not_swallow_the_retry(self, redis):
        svc = _service()
        svc._handle_invoice_payment_succeeded = AsyncMock(side_effect=[RuntimeError("db down"), True])

        with pytest.raises(RuntimeError):
            await svc.handle_webhook_event(_event())
        assert redis.store == {}  # the claim is given back, the event is not remembered as seen

        assert await svc.handle_webhook_event(_event()) is True  # Stripe's retry
        assert svc._handle_invoice_payment_succeeded.await_count == 2
        assert redis.store == {"stripe_webhook_event:evt_1": "done"}

    async def test_a_handler_that_reports_failure_does_not_swallow_the_retry(self, redis):
        svc = _service()
        svc._handle_checkout_session_completed = AsyncMock(side_effect=[False, True])
        event = _event("checkout.session.completed")

        assert await svc.handle_webhook_event(event) is False
        assert redis.store == {}

        assert await svc.handle_webhook_event(event) is True
        assert svc._handle_checkout_session_completed.await_count == 2

    async def test_a_finished_event_redelivered_is_acknowledged_and_not_handled_again(self, redis):
        svc = _service()
        svc._handle_invoice_payment_succeeded = AsyncMock(return_value=True)

        assert await svc.handle_webhook_event(_event()) is True
        assert await svc.handle_webhook_event(_event()) is True
        assert await svc.handle_webhook_event(_event()) is True

        svc._handle_invoice_payment_succeeded.assert_awaited_once()
        assert redis.ttl["stripe_webhook_event:evt_1"] == 3 * 86400  # remembered for Stripe's whole retry window

    async def test_the_event_is_marked_done_only_after_the_handler_returned(self, redis):
        svc = _service()
        seen = {}

        async def handler(_obj):
            seen["during"] = redis.store["stripe_webhook_event:evt_1"]
            seen["ttl"] = redis.ttl["stripe_webhook_event:evt_1"]
            return True

        svc._handle_invoice_payment_succeeded = handler
        await svc.handle_webhook_event(_event())

        assert seen["during"].startswith("processing:") and seen["ttl"] == StripeService.WEBHOOK_CLAIM_TTL
        assert redis.store["stripe_webhook_event:evt_1"] == "done"

    async def test_a_concurrent_duplicate_is_refused_while_the_first_is_running_then_acknowledged(self, redis):
        svc = _service()
        started, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def handler(_obj):
            calls.append(1)
            started.set()
            await release.wait()
            return True

        svc._handle_invoice_payment_succeeded = handler
        first = asyncio.create_task(svc.handle_webhook_event(_event()))
        await started.wait()

        with pytest.raises(WebhookEventInProgress):
            await svc.handle_webhook_event(_event())
        assert redis.store["stripe_webhook_event:evt_1"].startswith("processing:")  # the first claim is untouched

        release.set()
        assert await first is True
        assert await svc.handle_webhook_event(_event()) is True  # Stripe's retry of the refused delivery
        assert calls == [1]

    async def test_a_claim_taken_over_after_expiry_is_not_released_by_the_slow_first_delivery(self, redis):
        svc = _service()

        async def handler(_obj):
            redis.store["stripe_webhook_event:evt_1"] = "processing:someone-else"  # ours expired, another took it
            return False

        svc._handle_invoice_payment_succeeded = handler
        assert await svc.handle_webhook_event(_event()) is False
        assert redis.store["stripe_webhook_event:evt_1"] == "processing:someone-else"

    async def test_a_marker_left_by_the_old_scheme_counts_as_done(self, redis):
        redis.store["stripe_webhook_event:evt_1"] = "1"
        svc = _service()
        svc._handle_invoice_payment_succeeded = AsyncMock(return_value=True)
        assert await svc.handle_webhook_event(_event()) is True
        svc._handle_invoice_payment_succeeded.assert_not_awaited()

    async def test_without_redis_a_renewal_is_refused_instead_of_run_blind(self, no_redis):
        svc = _service()
        svc._handle_invoice_payment_succeeded = AsyncMock(return_value=True)
        with pytest.raises(WebhookDedupeUnavailable):
            await svc.handle_webhook_event(_event("invoice.payment_succeeded"))
        svc._handle_invoice_payment_succeeded.assert_not_awaited()

    @pytest.mark.parametrize("unavailable", [None, "error"])
    async def test_without_redis_a_self_guarded_event_is_still_processed(self, unavailable):
        svc = _service()
        svc._handle_checkout_session_completed = AsyncMock(return_value=True)
        target = (
            patch.object(stripe_mod, "get_redis_async", return_value=None)
            if unavailable is None
            else patch.object(stripe_mod, "get_redis_async", side_effect=ConnectionError("down"))
        )
        with target:
            assert await svc.handle_webhook_event(_event("checkout.session.completed")) is True
        svc._handle_checkout_session_completed.assert_awaited_once()

    def test_only_the_renewal_event_needs_redis(self):
        """Every event type with a handler is either safe to repeat or refused without Redis: none is forgotten."""
        handled = set(_service()._webhook_handlers())
        assert len(handled) == 8
        assert handled - StripeService._SELF_IDEMPOTENT_EVENTS == {"invoice.payment_succeeded"}

    async def test_unhandled_event_types_are_acknowledged_without_redis(self, no_redis):
        assert await _service().handle_webhook_event(_event("charge.refunded")) is True


class TestSelfGuardedHandlers:
    """What makes the events above safe to repeat."""

    def _topup(self, status=TopupStatus.PENDING):
        return SimpleNamespace(id=uuid4(), tenant_id=uuid4(), credits=1000, amount=10, status=status, completed_at=None)

    @pytest.mark.parametrize("handler", ["_handle_checkout_session_completed", "_handle_payment_intent_succeeded"])
    async def test_topup_credits_and_tenant_come_from_our_row_not_from_the_event(self, handler):
        topup = self._topup()
        svc = _service(_db(topup))
        metadata = {
            "type": "credit_topup",
            "topup_id": str(topup.id),
            "credits_amount": "999999",
            "tenant_id": str(uuid4()),
        }

        assert await getattr(svc, handler)({"metadata": metadata}) is True
        assert await getattr(svc, handler)({"metadata": metadata}) is True  # repeat: row is COMPLETED

        svc.credit_service.add_credits.assert_awaited_once()
        kwargs = svc.credit_service.add_credits.await_args.kwargs
        assert (kwargs["tenant_id"], kwargs["amount"]) == (topup.tenant_id, 1000)

    @pytest.mark.parametrize("topup_id", [None, "not-a-uuid"])
    async def test_topup_event_without_a_usable_id_grants_nothing(self, topup_id):
        svc = _service()
        metadata = {"type": "credit_topup", "topup_id": topup_id, "credits_amount": "500", "tenant_id": str(uuid4())}
        assert await svc._handle_payment_intent_succeeded({"metadata": metadata}) is True
        svc.credit_service.add_credits.assert_not_awaited()

    async def test_a_late_failure_event_does_not_reopen_a_completed_topup(self):
        topup = self._topup(TopupStatus.COMPLETED)
        svc = _service(_db(topup))
        metadata = {"type": "credit_topup", "topup_id": str(topup.id)}

        await svc._handle_payment_intent_failed({"metadata": metadata})
        assert topup.status == TopupStatus.COMPLETED
        await svc._handle_payment_intent_succeeded({"metadata": metadata})
        svc.credit_service.add_credits.assert_not_awaited()

    async def test_a_failure_event_still_fails_a_pending_topup(self):
        topup = self._topup()
        svc = _service(_db(topup))
        await svc._handle_payment_intent_failed({"metadata": {"type": "credit_topup", "topup_id": str(topup.id)}})
        assert topup.status == TopupStatus.FAILED

    async def test_a_failed_renewal_leaves_the_checkout_unapplied_so_the_retry_can_apply_it(self):
        """The new period is not committed ahead of the credits: otherwise the retry would be skipped as applied."""
        subscription = SimpleNamespace(
            id=uuid4(), plan_id=uuid4(), status="active", current_period_start=None, cancel_at_period_end=False
        )
        db = _db()
        db.execute = AsyncMock(side_effect=[_result(SimpleNamespace(id=uuid4())), _result(subscription)])
        svc = _service(db)
        svc.subscription_service.renew_subscription = AsyncMock(side_effect=RuntimeError("db down"))
        checkout = {
            "id": "cs_1",
            "created": int(time.time()),
            "subscription": "sub_1",
            "customer": "cus_1",
            "metadata": {"type": "subscription", "tenant_id": str(uuid4()), "plan_id": str(uuid4())},
        }

        with pytest.raises(RuntimeError):
            await svc._handle_checkout_session_completed(checkout)
        db.commit.assert_not_awaited()


class TestCurrentSubscriptionLookup:
    async def test_a_tenant_with_several_rows_gets_one_row_in_a_fixed_order(self):
        db = _db()
        svc = _service(db)
        await svc._current_tenant_subscription(uuid4(), for_update=True)

        sql = str(db.execute.await_args.args[0].compile(dialect=postgresql.dialect()))
        assert "ORDER BY" in sql and "LIMIT" in sql and "FOR UPDATE" in sql
        assert sql.index("status") < sql.index("created_at DESC")

    @pytest.mark.parametrize("caller", ["checkout", "customer"])
    async def test_callers_use_the_single_row_lookup(self, caller):
        svc = _service()
        svc._current_tenant_subscription = AsyncMock(return_value=SimpleNamespace(stripe_customer_id="cus_9"))
        if caller == "customer":
            assert await svc.get_or_create_customer(uuid4(), "a@example.com") == "cus_9"
        else:
            svc.db.execute = AsyncMock(return_value=_result(None))  # plan lookup
            assert await svc._handle_checkout_session_completed(
                {"metadata": {"type": "subscription", "tenant_id": str(uuid4()), "plan_id": str(uuid4())}}
            ) in (True, False)
            return
        svc._current_tenant_subscription.assert_awaited_once()


def _signed(payload: bytes, secret: str, timestamp: int) -> str:
    signature = hmac.new(secret.encode(), f"{timestamp}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={signature}"


class TestSignatureAge:
    PAYLOAD = json.dumps({"id": "evt_1", "object": "event", "type": "charge.refunded", "data": {"object": {}}}).encode()

    def test_a_fresh_signed_delivery_is_accepted(self):
        header = _signed(self.PAYLOAD, "whsec_test", int(time.time()))
        assert _service().construct_webhook_event(self.PAYLOAD, header, "whsec_test")["id"] == "evt_1"

    def test_a_correctly_signed_but_old_delivery_is_refused(self):
        header = _signed(self.PAYLOAD, "whsec_test", int(time.time()) - 301)
        with pytest.raises(Exception, match="Invalid signature"):
            _service().construct_webhook_event(self.PAYLOAD, header, "whsec_test")


class TestStripeWebhookRoute:
    async def _post(self, handle):
        service = MagicMock()
        service._get_stripe_webhook_secret = AsyncMock(return_value="whsec")
        service.construct_webhook_event = MagicMock(return_value={"id": "evt_1", "data": {"object": {}}})
        service.handle_webhook_event = handle
        request = MagicMock()
        request.body = AsyncMock(return_value=b"{}")
        request.headers = {"stripe-signature": "sig"}
        with (
            patch.object(billing_controller.StripeService, "create", AsyncMock(return_value=service)),
            patch.object(billing_controller, "_invalidate_billing_cache_from_event", AsyncMock()),
        ):
            return await billing_controller.stripe_webhook(request, MagicMock())

    @pytest.mark.parametrize(
        "outcome,status",
        [
            (WebhookEventInProgress("busy"), 409),
            (WebhookDedupeUnavailable("no redis"), 503),
            (RuntimeError("db down"), 500),
        ],
    )
    async def test_stripe_is_told_to_retry(self, outcome, status):
        with pytest.raises(HTTPException) as refused:
            await self._post(AsyncMock(side_effect=outcome))
        assert refused.value.status_code == status
        assert "db down" not in str(refused.value.detail)

    async def test_a_handler_that_reports_failure_is_a_5xx(self):
        with pytest.raises(HTTPException) as refused:
            await self._post(AsyncMock(return_value=False))
        assert refused.value.status_code == 500

    async def test_a_handled_or_already_handled_event_is_acknowledged(self):
        assert await self._post(AsyncMock(return_value=True)) == {"status": "success"}


class TestTopupPurchaseRoute:
    async def test_only_the_callers_own_unpaid_topup_is_looked_up(self):
        db = _db(None)
        tenant_id = uuid4()
        request = billing_controller.TopUpRequest(topup_id=str(uuid4()))

        with pytest.raises(HTTPException) as refused:
            await billing_controller.purchase_credit_topup(request, tenant_id=tenant_id, db=db, _=None)
        assert refused.value.status_code == 404

        statement = db.execute.await_args.args[0]
        sql = str(statement.compile(dialect=postgresql.dialect()))
        assert "credit_topups.tenant_id =" in sql and "credit_topups.status =" in sql
        assert tenant_id in statement.compile(dialect=postgresql.dialect()).params.values()

    async def test_a_malformed_id_is_not_found(self):
        request = billing_controller.TopUpRequest(topup_id="nope")
        with pytest.raises(HTTPException) as refused:
            await billing_controller.purchase_credit_topup(request, tenant_id=uuid4(), db=_db(), _=None)
        assert refused.value.status_code == 404


# ---------------------------------------------------------------------------
# Rate limit: one bucket per client and route
# ---------------------------------------------------------------------------


class CountingLimiter:
    """Counts per key in memory, like Redis would."""

    def __init__(self):
        self.counts: dict[str, int] = {}
        self.calls: list[tuple[str, int, bool]] = []

    async def check(self, key, max_requests=None, window=None, fail_closed=False):
        self.calls.append((key, max_requests, fail_closed))
        self.counts[key] = self.counts.get(key, 0) + 1
        allowed = self.counts[key] <= max_requests
        return RateLimitResult(
            allowed=allowed,
            remaining=max(0, max_requests - self.counts[key]),
            reset_time=0.0,
            retry_after=None if allowed else 1.0,
        )


ROUTES = [
    ("GET", "/api/v1/public/share/{token}"),
    ("GET", "/api/v1/war-room/{share_token}/public"),
    ("POST", "/api/v1/agents/{agent_id}/subscribe"),
    ("POST", "/api/public/agents/{slug}/email-subscribe"),
    ("GET", "/api/v1/whatsapp-bots/qr/{session_id}/stream"),
    ("GET", "/api/v1/things"),
    ("POST", "/api/webhooks/{webhook_token}"),
    ("POST", "/api/webhooks/slack/{bot_id}/events"),
    ("POST", "/api/webhooks/telegram/{bot_id}"),
    ("POST", "/api/v1/whatsapp-bots/{bot_id}/webhook"),
    ("POST", "/api/v1/billing/webhook"),
    ("POST", "/api/webhooks/recall"),
    ("POST", "/console/api/auth/confirm-email-change"),
    ("POST", "/api/v1/teams/invitations/accept"),
    ("GET", "/api/v1/agent-subscriptions/confirm"),
    ("POST", "/api/v1/agent-subscriptions/confirm"),
    ("GET", "/unsubscribe"),
    ("GET", "/api/v1/sso/okta/login"),
    ("GET", "/api/v1/sso/okta/callback"),
    ("GET", "/api/v1/sso/oidc/login"),
    ("GET", "/api/v1/sso/oidc/callback"),
    ("GET", "/console/api/auth/saml/{tenant_id}/login"),
    ("POST", "/console/api/auth/saml/{tenant_id}/acs"),
    ("POST", "/console/api/auth/saml/{tenant_id}/slo"),
    ("POST", "/console/api/auth/signin"),
]


def _client(limiter, ip="203.0.113.9"):
    app = FastAPI()

    async def endpoint():
        return {"ok": True}

    for method, path in ROUTES:
        app.add_api_route(path, endpoint, methods=[method])
    app.add_middleware(RateLimitMiddleware)
    with patch("src.middleware.rate_limit_middleware.get_rate_limiter", return_value=limiter):
        client = TestClient(app, client=(ip, 5000))
        client.get("/api/v1/things")  # builds the middleware stack while the limiter is patched in
    if isinstance(limiter, CountingLimiter):
        limiter.counts.clear()
        limiter.calls.clear()
    return client


def _statuses(client, method, paths, **kwargs):
    return [client.request(method, path, **kwargs).status_code for path in paths]


class TestOneBucketPerClientAndRoute:
    def test_different_share_tokens_from_one_ip_hit_the_limit_together(self):
        limiter = CountingLimiter()
        client = _client(limiter)
        statuses = _statuses(client, "GET", [f"/api/v1/public/share/{uuid4().hex}" for _ in range(101)])
        assert statuses[:100] == [200] * 100 and statuses[100] == 429
        assert set(limiter.counts) == {"ip:203.0.113.9:/api/v1/public/share/{token}"}

    def test_subscribing_to_many_agents_from_one_ip_hits_the_limit_together(self):
        limiter = CountingLimiter()
        client = _client(limiter)
        # /api/v1/agents/ is limited to 60 a minute
        statuses = _statuses(client, "POST", [f"/api/v1/agents/{uuid4()}/subscribe" for _ in range(61)])
        assert statuses[:60] == [200] * 60 and statuses[60] == 429

    @pytest.mark.parametrize(
        "paths",
        [
            ["/api/v1/war-room/aaa/public", "/api/v1/war-room/bbb/public"],
            ["/api/v1/whatsapp-bots/qr/s1/stream", "/api/v1/whatsapp-bots/qr/s2/stream"],
            ["/api/public/agents/first-agent/email-subscribe", "/api/public/agents/second-agent/email-subscribe"],
        ],
    )
    def test_short_or_readable_path_values_share_a_bucket_too(self, paths):
        limiter = CountingLimiter()
        client = _client(limiter)
        method = "POST" if "subscribe" in paths[0] else "GET"
        assert _statuses(client, method, paths) == [200, 200]
        assert len(limiter.counts) == 1 and set(limiter.counts.values()) == {2}

    def test_another_client_has_its_own_bucket(self):
        limiter = CountingLimiter()
        first, second = _client(limiter), _client(limiter, ip="198.51.100.7")
        first.get("/api/v1/public/share/aaa")
        second.get("/api/v1/public/share/bbb")
        assert set(limiter.counts.values()) == {1} and len(limiter.counts) == 2

    def test_paths_that_match_no_route_share_one_bucket_per_ip(self):
        limiter = CountingLimiter()
        client = _client(limiter)
        statuses = _statuses(client, "GET", [f"/.env{i}" for i in range(50)] + [f"/wp/{i}.php" for i in range(51)])
        assert statuses[:100] == [404] * 100 and statuses[100] == 429
        assert set(limiter.counts) == {"ip:203.0.113.9:unmatched"}

    def test_a_made_up_credential_per_request_is_still_counted_per_route(self):
        limiter = CountingLimiter()
        client = _client(limiter)
        for i in range(3):
            client.get(f"/api/v1/public/share/token-{i}", headers={"X-API-Key": f"made-up-key-number-{i}"})
        assert limiter.counts["ip:203.0.113.9:shared:/api/v1/public/share/{token}"] == 3

    def test_without_a_route_table_id_like_segments_are_collapsed(self):
        with patch("src.middleware.rate_limit_middleware.get_rate_limiter", return_value=CountingLimiter()):
            middleware = RateLimitMiddleware(MagicMock())
        keys = {
            middleware._route_key({"type": "http"}, path)
            for path in (
                f"/api/v1/public/share/{uuid4()}",
                f"/api/v1/public/share/{uuid4().hex}",
                "/api/v1/public/share/12345",
                "/api/v1/public/share/dGhpcy1pcy1hLXNoYXJlLXRva2Vu",
            )
        }
        assert keys == {"/api/v1/public/share/{id}"}
        assert middleware._route_key({"type": "http"}, "/api/v1/some/resource") == "/api/v1/some/resource"

    def test_the_sensitive_rules_match_what_they_matched(self):
        limiter = CountingLimiter()
        client = _client(limiter)
        statuses = _statuses(client, "POST", ["/console/api/auth/signin"] * 11)
        assert statuses == [200] * 10 + [429]
        assert limiter.calls[0] == ("ip:203.0.113.9:auth:signin", 10, True)


class TestProviderWebhooksAreNotLimitedMoreThanBefore:
    @pytest.mark.parametrize(
        "template",
        [
            "/api/webhooks/slack/{}/events",
            "/api/webhooks/telegram/{}",
            "/api/v1/whatsapp-bots/{}/webhook",
            "/api/webhooks/{}",
        ],
    )
    def test_each_bot_keeps_its_own_bucket_for_a_provider_address(self, template):
        limiter = CountingLimiter()
        client = _client(limiter)
        bot_a, bot_b = template.format(uuid4()), template.format(uuid4())

        # 100 deliveries for each of two bots from one provider address: all pass, as before
        assert _statuses(client, "POST", [bot_a] * 100 + [bot_b] * 100) == [200] * 200
        assert limiter.counts == {f"ip:203.0.113.9:{bot_a}": 100, f"ip:203.0.113.9:{bot_b}": 100}
        assert {limit for _, limit, _ in limiter.calls} == {100}

    @pytest.mark.parametrize("path", ["/api/v1/billing/webhook", "/api/webhooks/recall"])
    def test_webhooks_without_a_path_value_keep_their_key_and_limit(self, path):
        limiter = CountingLimiter()
        client = _client(limiter)
        assert _statuses(client, "POST", [path] * 100) == [200] * 100
        assert limiter.calls[0] == (f"ip:203.0.113.9:{path}", 100, False)


REDIS_DOWN_CASES = [
    ("POST", "/console/api/auth/confirm-email-change", 10),
    ("POST", "/api/v1/teams/invitations/accept", 10),
    ("GET", "/api/v1/agent-subscriptions/confirm", 30),
    ("POST", "/api/v1/agent-subscriptions/confirm", 30),
    ("GET", "/unsubscribe", 30),
    ("GET", "/api/v1/sso/okta/login", 300),
    ("GET", "/api/v1/sso/okta/callback", 300),
    ("GET", "/api/v1/sso/oidc/login", 300),
    ("GET", "/api/v1/sso/oidc/callback", 300),
    ("GET", "/console/api/auth/saml/{}/login", 300),
    ("POST", "/console/api/auth/saml/{}/acs", 300),
    ("POST", "/console/api/auth/saml/{}/slo", 300),
]


class TestListedRoutesStayLimitedWithoutRedis:
    @pytest.mark.parametrize("method,path,limit", REDIS_DOWN_CASES)
    def test_limited_in_process_when_redis_is_down(self, method, path, limit):
        limiter = RateLimiter()
        with patch.object(limiter, "_get_redis", return_value=None):
            client = _client(limiter)
            # a different tenant id per request must not open a fresh bucket
            statuses = [client.request(method, path.format(uuid4())).status_code for _ in range(limit + 1)]
        assert statuses[:limit] == [200] * limit
        assert statuses[limit] == 429

    def test_an_ordinary_route_still_fails_open_without_redis(self):
        limiter = RateLimiter()
        with patch.object(limiter, "_get_redis", return_value=None):
            client = _client(limiter)
            assert _statuses(client, "GET", ["/api/v1/things"] * 150) == [200] * 150

    def test_a_company_behind_one_address_can_sign_in(self):
        """SSO callbacks arrive from users' browsers: an office sharing one address must not be locked out."""
        limiter = CountingLimiter()
        client = _client(limiter)
        tenant = uuid4()
        assert _statuses(client, "POST", [f"/console/api/auth/saml/{tenant}/acs"] * 250) == [200] * 250
        assert _statuses(client, "GET", ["/api/v1/sso/oidc/callback"] * 250) == [200] * 250


class TestAgainstTheRealRouteTable:
    @pytest.fixture(scope="class")
    def routes(self):
        from src.app import register_routers

        app = FastAPI()
        register_routers(app)
        return app.router.routes

    @pytest.fixture(scope="class")
    def middleware(self):
        with patch("src.middleware.rate_limit_middleware.get_rate_limiter", return_value=CountingLimiter()):
            return RateLimitMiddleware(MagicMock())

    def _key(self, middleware, routes, method, path):
        scope = {"type": "http", "method": method, "path": path, "root_path": "", "app": SimpleNamespace()}
        scope["app"].router = SimpleNamespace(routes=routes)
        return middleware._route_key(scope, path)

    @pytest.mark.parametrize("method,path,limit", REDIS_DOWN_CASES)
    def test_every_listed_path_is_a_real_route_with_a_rule_that_survives_redis(
        self, middleware, routes, method, path, limit
    ):
        concrete = path.format(uuid4())
        assert self._key(middleware, routes, method, concrete) != RateLimitMiddleware.UNMATCHED_ROUTE_KEY
        assert middleware._sensitive_rule(concrete)[1:] == (limit, 60)

    def test_path_values_of_real_public_routes_collapse(self, middleware, routes):
        assert self._key(middleware, routes, "GET", "/api/v1/public/share/abc") == "/api/v1/public/share/{token}"
        assert (
            self._key(middleware, routes, "POST", f"/api/v1/agents/{uuid4()}/subscribe")
            == "/api/v1/agents/{agent_id}/subscribe"
        )
        assert self._key(middleware, routes, "GET", "/definitely/not/a/route") == "unmatched"

    def test_every_inbound_webhook_route_with_a_path_value_keeps_its_per_path_bucket(self, middleware, routes):
        inbound = [
            r.path
            for r in routes
            if "{" in getattr(r, "path", "")
            and (r.path.startswith("/api/webhooks/") or r.path.endswith("/webhook"))
            and "POST" in (getattr(r, "methods", None) or ())
        ]
        assert len(inbound) >= 5
        for template in inbound:
            concrete = template.replace("{", "").replace("}", "")
            assert self._key(middleware, routes, "POST", concrete) == concrete
