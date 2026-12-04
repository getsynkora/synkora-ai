"""Billing hardening: discount bounds/roles, atomic discount use, revenue share, self-purchase, payouts, checkout."""

import inspect
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from src.controllers.agents import discount_codes as dc
from src.models.agent_discount_code import DiscountType
from src.services.billing import agent_user_subscription_service as sub_svc
from src.services.billing.discount_code_service import DiscountCodeService

FUTURE = (datetime.now(UTC) + timedelta(days=30)).isoformat()
PAST = (datetime.now(UTC) - timedelta(days=1)).isoformat()


def _result(value=None, values=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    result.scalars.return_value.all.return_value = values if values is not None else []
    result.scalars.return_value.first.return_value = (values or [None])[0]
    return result


# --- 1. discount codes -----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"discount_type": "PERCENTAGE", "discount_value": -5},
        {"discount_type": "FLAT_CREDITS", "discount_value": -1},
        {"discount_type": "PERCENTAGE", "discount_value": 100.01},
        {"discount_type": "PERCENTAGE", "discount_value": 10, "max_uses": 0},
        {"discount_type": "PERCENTAGE", "discount_value": 10, "valid_until": PAST},
        {"discount_type": "PERCENTAGE", "discount_value": 10, "valid_from": FUTURE, "valid_until": FUTURE},
        {"discount_type": "PERCENTAGE", "discount_value": 10, "valid_until": "not-a-date"},
        {"discount_type": "PERCENTAGE", "discount_value": 10, "valid_until": "2999-01-01T00:00:00+00:00"},
        {"discount_type": "PERCENTAGE", "discount_value": 10, "code": "   "},
    ],
)
def test_discount_request_bounds_rejected(kwargs):
    with pytest.raises(ValidationError):
        dc.CreateDiscountCodeRequest(**{"code": "SAVE", **kwargs})


def test_discount_request_valid_values_accepted():
    dc.CreateDiscountCodeRequest(code="A", discount_type="PERCENTAGE", discount_value=100, max_uses=1)
    dc.CreateDiscountCodeRequest(code="B", discount_type="FLAT_CREDITS", discount_value=500, valid_until=FUTURE)
    dc.CreateDiscountCodeRequest(code="C", discount_type="PERCENTAGE", discount_value=0)


@pytest.mark.parametrize("endpoint", [dc.create_discount_code, dc.delete_discount_code])
def test_discount_create_and_delete_require_admin_role(endpoint):
    role_dep = inspect.signature(endpoint).parameters["_"].default.dependency
    assert role_dep.__qualname__.startswith("require_role")
    assert role_dep.__closure__[0].cell_contents.value.upper() == "ADMIN"


@pytest.mark.asyncio
async def test_delete_discount_code_is_scoped_to_the_tenants_agent():
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result(None))
    with pytest.raises(HTTPException) as exc:
        await dc.delete_discount_code("agent", uuid.uuid4(), db=db, account=MagicMock(), tenant_id=uuid.uuid4(), _=None)
    assert exc.value.status_code == 404
    sql = str(db.execute.await_args.args[0])
    assert "agents.slug" in sql and "agents.tenant_id" in sql
    db.commit.assert_not_awaited()


def _code(**kw):
    defaults = {
        "is_active": True,
        "valid_from": None,
        "valid_until": None,
        "max_uses": None,
        "used_count": 0,
        "discount_type": DiscountType.PERCENTAGE,
        "discount_value": Decimal("20"),
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


@pytest.mark.asyncio
async def test_apply_and_consume_locks_and_does_not_commit():
    code = _code()
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result(code))

    assert await DiscountCodeService.apply_and_consume(uuid.uuid4(), 10, db) == 8
    assert code.used_count == 1
    assert "FOR UPDATE" in str(db.execute.await_args.args[0])
    db.commit.assert_not_awaited()  # the use is saved (or rolled back) with the purchase


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kw",
    [
        {"is_active": False},
        {"valid_until": datetime.now(UTC) - timedelta(seconds=1)},
        {"valid_from": datetime.now(UTC) + timedelta(hours=1)},
        {"max_uses": 3, "used_count": 3},
    ],
)
async def test_apply_and_consume_rechecks_under_the_lock(kw):
    code = _code(**kw)
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result(code))
    with pytest.raises(ValueError):
        await DiscountCodeService.apply_and_consume(uuid.uuid4(), 10, db)
    assert code.used_count == kw.get("used_count", 0)


@pytest.mark.asyncio
async def test_apply_and_consume_never_raises_the_price():
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result(_code(discount_value=Decimal("-50"))))
    assert await DiscountCodeService.apply_and_consume(uuid.uuid4(), 10, db) == 10
    db.execute = AsyncMock(return_value=_result(_code(discount_value=Decimal("500"))))
    assert await DiscountCodeService.apply_and_consume(uuid.uuid4(), 10, db) == 0


def _pricing(tenant_id=None):
    pricing = MagicMock()
    pricing.id = uuid.uuid4()
    pricing.tenant_id = tenant_id or uuid.uuid4()
    pricing.session_credits = 10
    pricing.revenue_share_percentage = Decimal("70.00")
    pricing.calculate_creator_revenue.return_value = 7
    pricing.calculate_platform_revenue.return_value = 3
    return pricing


@pytest.mark.asyncio
async def test_failed_purchase_rolls_back_the_discount_use():
    pricing = _pricing()
    db = AsyncMock()
    db.add = MagicMock()
    db.execute = AsyncMock(return_value=_result(pricing))
    credit = MagicMock()
    credit.deduct_credits = AsyncMock(side_effect=ValueError("Insufficient credits"))
    with (
        patch.object(sub_svc, "CreditService", return_value=credit),
        patch.object(sub_svc.DiscountCodeService, "validate_code", AsyncMock(return_value=MagicMock())),
        patch.object(sub_svc.DiscountCodeService, "apply_and_consume", AsyncMock(return_value=8)),
        pytest.raises(ValueError, match="Insufficient"),
    ):
        await sub_svc.AgentUserSubscriptionService.subscribe_account_user(
            agent_id=uuid.uuid4(),
            pricing_id=pricing.id,
            subscriber_tenant_id=uuid.uuid4(),
            tier="SESSION",
            db=db,
            discount_code="SAVE20",
        )
    db.rollback.assert_awaited_once()
    db.commit.assert_not_awaited()


# --- 3. self-purchase ------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_service_refuses_self_purchase_before_any_charge():
    tenant_id = uuid.uuid4()
    pricing = _pricing(tenant_id)
    db = AsyncMock()
    db.add = MagicMock()
    db.execute = AsyncMock(return_value=_result(pricing))
    with patch.object(sub_svc, "CreditService") as credit, pytest.raises(ValueError, match="own agent"):
        await sub_svc.AgentUserSubscriptionService.subscribe_account_user(
            agent_id=uuid.uuid4(), pricing_id=pricing.id, subscriber_tenant_id=tenant_id, tier="SESSION", db=db
        )
    credit.assert_not_called()
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_controller_refuses_self_purchase():
    from src.controllers.agents import monetization

    tenant_id = uuid.uuid4()
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result(SimpleNamespace(id=uuid.uuid4(), tenant_id=tenant_id)))
    body = monetization.SubscribeRequest(pricing_id=uuid.uuid4(), tier="SESSION")
    with (
        patch.object(monetization.AgentUserSubscriptionService, "subscribe_account_user", AsyncMock()) as subscribe,
        pytest.raises(HTTPException) as exc,
    ):
        await monetization.subscribe_with_credits("slug", body, db=db, account=MagicMock(), tenant_id=tenant_id)
    assert exc.value.status_code == 400
    subscribe.assert_not_awaited()


# --- 2. revenue share ------------------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("platform_admin,expected", [("false", Decimal("70.00")), ("true", 100.0)])
async def test_revenue_share_only_settable_by_platform_admin(platform_admin, expected):
    from src.controllers import billing

    agent_id, tenant_id = uuid.uuid4(), uuid.uuid4()
    pricing = SimpleNamespace(revenue_share_percentage=Decimal("70.00"), session_credits=1)
    db = AsyncMock()
    db.add = MagicMock()
    db.execute = AsyncMock(side_effect=[_result(MagicMock()), _result(pricing)])
    body = billing.AgentPricingUpsertRequest(agent_id=agent_id, session_credits=5, revenue_share_percentage=100)

    await billing.upsert_billing_agent_pricing(
        agent_id, body, tenant_id=tenant_id, db=db, current_account=SimpleNamespace(is_platform_admin=platform_admin)
    )

    assert pricing.revenue_share_percentage == expected
    assert pricing.session_credits == 5  # the rest of the update still applies


@pytest.mark.asyncio
async def test_new_pricing_from_tenant_gets_the_default_share():
    from src.controllers import billing

    agent_id = uuid.uuid4()
    db = AsyncMock()
    db.add = MagicMock()
    db.execute = AsyncMock(side_effect=[_result(MagicMock()), _result(None)])
    body = billing.AgentPricingUpsertRequest(agent_id=agent_id, revenue_share_percentage=100)
    await billing.upsert_billing_agent_pricing(
        agent_id, body, tenant_id=uuid.uuid4(), db=db, current_account=SimpleNamespace(is_platform_admin="false")
    )
    created = db.add.call_args.args[0]
    assert created.revenue_share_percentage is None  # not set from the request: the column default (70) applies


# --- 4. payouts ------------------------------------------------------------------------------------------------


def _run_payout_task(enabled, tenant_ids, outcomes, stripe_accounts):
    from src.tasks import payout_tasks

    db = AsyncMock()
    account_results = [_result(values=[acct]) for acct in stripe_accounts]
    db.execute = AsyncMock(side_effect=[_result(values=tenant_ids), *account_results])
    session_cm = MagicMock()
    session_cm.__aenter__ = AsyncMock(return_value=db)
    session_cm.__aexit__ = AsyncMock(return_value=False)
    revenue = MagicMock()
    revenue.process_payout = AsyncMock(side_effect=outcomes)
    with (
        patch("src.core.database.create_celery_async_session", return_value=lambda: session_cm),
        patch("src.services.billing.revenue_service.RevenueService", return_value=revenue),
        patch.object(payout_tasks, "_payouts_enabled", return_value=enabled),
    ):
        return payout_tasks.process_monthly_payouts(), revenue


def test_payouts_are_a_noop_unless_enabled():
    result, revenue = _run_payout_task(False, [uuid.uuid4(), uuid.uuid4()], [], [])
    assert result == {"enabled": False, "processed": 0, "failed": 0, "skipped": 2}
    revenue.process_payout.assert_not_awaited()


def test_payouts_default_to_disabled(monkeypatch):
    from src.tasks import payout_tasks

    monkeypatch.delenv("CREATOR_PAYOUTS_ENABLED", raising=False)
    with patch("src.config.settings.settings", SimpleNamespace()):
        assert payout_tasks._payouts_enabled() is False
    with patch("src.config.settings.settings", SimpleNamespace(creator_payouts_enabled=True)):
        assert payout_tasks._payouts_enabled() is True


def test_payouts_call_the_service_per_tenant_and_count_real_outcomes():
    paid, failing, unconnected, small = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    outcomes = [
        {"success": True},
        {"success": False, "message": "Stripe payout failed: boom"},
        {"success": False, "message": "Minimum payout amount is $50.00. Current balance: $1"},
    ]
    result, revenue = _run_payout_task(
        True, [paid, failing, unconnected, small], outcomes, ["acct_1", "acct_2", None, "acct_4"]
    )
    assert result == {"enabled": True, "processed": 1, "failed": 1, "skipped": 2}
    calls = revenue.process_payout.await_args_list
    assert [c.args[0] for c in calls] == [paid, failing, small]  # tenant ids, never revenue-record ids
    assert [c.kwargs["stripe_account_id"] for c in calls] == ["acct_1", "acct_2", "acct_4"]


# --- 5. guest checkout -----------------------------------------------------------------------------------------


def _session(payment_status, amount_total):
    return {
        "payment_status": payment_status,
        "amount_total": amount_total,
        "metadata": {
            "agent_id": str(uuid.uuid4()),
            "pricing_id": str(uuid.uuid4()),
            "tier": "DAILY",
            "guest_email": "guest@example.com",
            "amount_cents": str(amount_total),
        },
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,total,fulfilled",
    [("paid", 500, True), ("no_payment_required", 0, True), ("no_payment_required", 500, False), ("unpaid", 0, False)],
)
async def test_guest_fulfilment_accepts_paid_and_free_sessions_only(status, total, fulfilled):
    db = AsyncMock()
    db.add = MagicMock()
    db.execute = AsyncMock(return_value=_result(None))
    with patch.object(sub_svc, "stripe") as stripe:
        stripe.checkout.Session.retrieve.return_value = _session(status, total)
        if fulfilled:
            token, email = await sub_svc.AgentUserSubscriptionService.fulfill_guest_subscription("cs_1", db)
            assert token and email == "guest@example.com"
            db.add.assert_called_once()
        else:
            with pytest.raises(ValueError, match="not paid"):
                await sub_svc.AgentUserSubscriptionService.fulfill_guest_subscription("cs_1", db)
            db.add.assert_not_called()


async def _resolve(success, cancel, domains=("pay.customer.com",), slug="my-agent", base="https://app.example.com"):
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[_result(values=list(domains)), _result(values=[slug])])
    with patch("src.utils.config_helper.get_app_base_url", AsyncMock(return_value=base)):
        return await sub_svc.resolve_checkout_urls(uuid.uuid4(), success, cancel, db)


DEFAULT_CANCEL = "https://app.example.com/a/my-agent"
DEFAULT_SUCCESS = DEFAULT_CANCEL + "?access_token={CHECKOUT_SESSION_ID}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "https://app.example.com/a/my-agent?access_token={CHECKOUT_SESSION_ID}",
        "https://pay.customer.com/thanks",
        "https://PAY.customer.com:443/thanks",
    ],
)
async def test_checkout_urls_on_own_hosts_are_kept(url):
    assert await _resolve(url, url) == (url, url)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example/steal",
        "https://app.example.com.evil.example/",
        "https://app.example.com@evil.example/",
        "https://evil.example\\@app.example.com/",
        "http://app.example.com/a/my-agent",
        "http://pay.customer.com/thanks",
        "https://unverified.customer.com/",
        "//evil.example",
        "javascript:alert(1)",
        "https://app.example.com:8443/",
        "https://app.example.com/\nx",
        None,
        "",
    ],
)
async def test_checkout_urls_elsewhere_fall_back_to_the_landing_page(url):
    assert await _resolve(url, url) == (DEFAULT_SUCCESS, DEFAULT_CANCEL)


@pytest.mark.asyncio
async def test_checkout_without_a_base_url_refuses_foreign_urls():
    with pytest.raises(ValueError):
        await _resolve("https://evil.example/", "https://evil.example/", domains=(), base="/")


@pytest.mark.asyncio
@pytest.mark.parametrize("module_name", ["monetization", "landing_page"])
async def test_guest_checkout_endpoints_pass_resolved_urls_to_stripe(module_name):
    import importlib

    module = importlib.import_module(f"src.controllers.agents.{module_name}")
    request_model = module.GuestCheckoutRequest if module_name == "monetization" else module.CheckoutRequest
    body = request_model(
        pricing_id=uuid.uuid4(), tier="DAILY", guest_email="g@example.com", success_url="https://evil.example/"
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result(SimpleNamespace(id=uuid.uuid4(), agent_id=uuid.uuid4())))
    with (
        patch.object(module, "resolve_checkout_urls", AsyncMock(return_value=("S", "C"))) as resolve,
        patch.object(
            module.AgentUserSubscriptionService, "create_stripe_checkout_session", AsyncMock(return_value="U")
        ) as create,
    ):
        assert await module.create_guest_checkout("slug", body, db=db) == {"checkout_url": "U"}
    assert resolve.await_args.args[1:3] == ("https://evil.example/", None)
    assert create.await_args.kwargs["success_url"] == "S" and create.await_args.kwargs["cancel_url"] == "C"
