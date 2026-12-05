"""Additional unit tests for CreditService: locking, overage/grace handling, rollover, API-call tracking."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.models.credit_balance import CreditBalance
from src.models.credit_transaction import ActionType, CreditTransaction, TransactionType
from src.services.billing import credit_service as mod
from src.services.billing.credit_service import CreditService, InsufficientCreditsError

TENANT = uuid4()


def _result(value=None, rows=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    result.scalar.return_value = value
    result.scalars.return_value.all.return_value = rows or []
    return result


def _balance(total=100, used=0):
    return SimpleNamespace(id=uuid4(), total_credits=total, used_credits=used, available_credits=total - used)


@pytest.fixture
def db():
    session = MagicMock()
    session.execute = AsyncMock(return_value=_result(None))
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    session.flush = AsyncMock()
    return session


@pytest.fixture
def service(db):
    return CreditService(db)


def _added(db, cls):
    return [call.args[0] for call in db.add.call_args_list if isinstance(call.args[0], cls)]


class TestInsufficientCreditsError:
    def test_carries_context(self):
        err = InsufficientCreditsError("nope", 1, 5, overage_allowed=True, grace_period_days=3)
        assert str(err) == "nope"
        assert (err.available_credits, err.required_credits) == (1, 5)
        assert err.overage_allowed is True
        assert err.grace_period_days == 3


class TestAvailableCreditsWithLock:
    async def test_locked_read_returns_difference(self, service, db):
        db.execute.return_value = _result(_balance(total=50, used=20))
        assert await service.get_available_credits(TENANT, with_lock=True) == 30
        assert "FOR UPDATE" in str(db.execute.await_args.args[0])

    async def test_locked_read_without_balance(self, service):
        assert await service.get_available_credits(TENANT, with_lock=True) == 0


class TestBalanceAutoCreation:
    async def test_add_credits_creates_balance(self, service, db):
        txn = await service.add_credits(TENANT, 40, TransactionType.PURCHASE, "top-up")

        (balance,) = _added(db, CreditBalance)
        assert (balance.total_credits, balance.available_credits) == (40, 40)
        db.flush.assert_awaited_once()
        assert txn.amount == 40
        assert txn.balance_after == 40

    async def test_deduct_credits_on_missing_balance_is_insufficient(self, service, db):
        with pytest.raises(ValueError, match="Insufficient credits. Available: 0, Required: 5"):
            await service.deduct_credits(TENANT, 5, TransactionType.USAGE, "use")
        assert len(_added(db, CreditBalance)) == 1
        db.commit.assert_not_awaited()

    async def test_deduct_negative_rejected(self, service, db):
        with pytest.raises(ValueError, match="must not be negative"):
            await service.deduct_credits(TENANT, -1, TransactionType.USAGE, "use")
        db.execute.assert_not_awaited()

    async def test_deduct_zero_is_noop(self, service, db):
        assert await service.deduct_credits(TENANT, 0, TransactionType.USAGE, "free") is None
        db.execute.assert_not_awaited()

    async def test_refund_creates_balance(self, service, db):
        txn = await service.refund_credits(TENANT, 10, "refund")
        (balance,) = _added(db, CreditBalance)
        assert balance.used_credits == 0
        assert txn.transaction_type == TransactionType.REFUND
        assert txn.amount == 10

    async def test_refund_negative_rejected(self, service):
        with pytest.raises(ValueError, match="Refund amount must not be negative"):
            await service.refund_credits(TENANT, -5, "refund")


class TestIdempotentDeduction:
    async def test_conversation_key_has_random_suffix(self, service, db):
        db.execute.side_effect = [_result(_balance()), _result(None)]
        txn = await service.deduct_credits_idempotent(
            TENANT, None, uuid4(), ActionType.CHAT_MESSAGE, {"conversation_id": "c1"}
        )
        assert txn.idempotency_key.startswith("conv_c1_")
        assert len(txn.idempotency_key) == len("conv_c1_") + 8
        assert txn.amount == -1

    async def test_run_id_key(self, service, db):
        db.execute.side_effect = [_result(_balance()), _result(None)]
        txn = await service.deduct_credits_idempotent(TENANT, None, uuid4(), ActionType.TOOL_USE, {"run_id": "r9"})
        assert txn.idempotency_key == "run_r9"

    async def test_no_key_skips_duplicate_lookup_and_adds_extra_credits(self, service, db):
        balance = _balance(total=10)
        db.execute.return_value = _result(balance)

        txn = await service.deduct_credits_idempotent(TENANT, None, uuid4(), ActionType.FILE_UPLOAD, {}, 3)

        assert db.execute.await_count == 1
        assert txn.idempotency_key is None
        assert txn.amount == -5
        assert balance.used_credits == 5
        assert balance.available_credits == 5

    async def test_missing_balance_is_created_and_usage_goes_unbilled(self, service, db):
        unbilled = MagicMock()
        with patch.object(mod, "UNBILLED_USAGE", unbilled):
            result = await service.deduct_credits_idempotent(TENANT, None, uuid4(), ActionType.CHAT_MESSAGE, {})

        assert result is None
        assert len(_added(db, CreditBalance)) == 1
        unbilled.labels.assert_called_once_with(reason="insufficient_credits")
        unbilled.labels.return_value.inc.assert_called_once()
        db.commit.assert_not_awaited()


class TestApiCallTracking:
    async def test_track_api_call_increments_todays_record(self, service, db):
        record = MagicMock()
        agent_id = uuid4()
        with patch.object(mod.UsageAnalytics, "get_or_create", AsyncMock(return_value=record)) as get_or_create:
            assert await service.track_api_call(TENANT, agent_id=agent_id, credits_used=2) is record

        kwargs = get_or_create.await_args.kwargs
        assert kwargs["tenant_id"] == TENANT
        assert kwargs["metric_type"] == "api_calls"
        assert kwargs["analytics_date"] == date.today()
        assert kwargs["agent_id"] == agent_id
        record.increment.assert_called_once_with(count=1, credits=2)
        db.commit.assert_awaited_once()

    async def test_get_api_call_count_defaults_dates(self, service, db):
        db.execute.return_value = _result(17)
        assert await service.get_api_call_count(TENANT) == 17

    async def test_get_api_call_count_none_is_zero(self, service, db):
        db.execute.return_value = _result(None)
        assert await service.get_api_call_count(TENANT, date(2024, 1, 1), date(2024, 1, 31)) == 0

    async def test_check_limit_unlimited(self, service):
        assert await service.check_api_call_limit(TENANT, None) == (True, 0, -1)

    @pytest.mark.parametrize(("count", "within"), [(9, True), (10, False)])
    async def test_check_limit(self, service, count, within):
        service.get_api_call_count = AsyncMock(return_value=count)
        assert await service.check_api_call_limit(TENANT, 10) == (within, count, 10)


class TestDeductWithOverage:
    async def test_negative_amount_rejected(self, service):
        with pytest.raises(ValueError, match="must not be negative"):
            await service.deduct_with_overage(TENANT, -1, TransactionType.USAGE, "x")

    async def test_sufficient_credits_no_overage(self, service, db):
        balance = _balance(total=100, used=10)
        db.execute.return_value = _result(balance)

        txn, charge = await service.deduct_with_overage(TENANT, 30, TransactionType.USAGE, "use")

        assert charge is None
        assert txn.amount == -30
        assert txn.balance_after == 60
        assert balance.used_credits == 40
        assert len(_added(db, CreditTransaction)) == 1
        db.refresh.assert_awaited_once_with(txn)

    async def test_overage_allowed_records_charge(self, service, db):
        balance = _balance(total=10, used=0)
        db.execute.return_value = _result(balance)

        txn, charge = await service.deduct_with_overage(
            TENANT, 25, TransactionType.USAGE, "use", overage_allowed=True, overage_rate=Decimal("0.02")
        )

        assert charge == Decimal("0.30")
        assert balance.available_credits == -15
        usage, overage = _added(db, CreditTransaction)
        assert usage is txn
        assert overage.amount == 0
        assert overage.transaction_type == TransactionType.ADJUSTMENT
        assert overage.description.startswith("Overage charge: 15 credits")
        assert "'overage_credits': 15" in overage.transaction_metadata

    async def test_missing_balance_without_overage_raises(self, service, db):
        with pytest.raises(InsufficientCreditsError) as exc:
            await service.deduct_with_overage(TENANT, 5, TransactionType.USAGE, "use")

        assert exc.value.available_credits == 0
        assert exc.value.required_credits == 5
        assert exc.value.overage_allowed is False
        assert len(_added(db, CreditBalance)) == 1
        db.commit.assert_not_awaited()

    async def test_within_grace_period_allows_deduction(self, service, db):
        balance = _balance(total=1)
        db.execute.return_value = _result(balance)
        service._is_within_grace_period = AsyncMock(return_value=True)

        txn, charge = await service.deduct_with_overage(TENANT, 4, TransactionType.USAGE, "use", grace_period_days=7)

        assert charge is None
        assert txn.balance_after == -3
        service._is_within_grace_period.assert_awaited_once_with(TENANT, 7)

    async def test_expired_grace_period_raises(self, service, db):
        db.execute.return_value = _result(_balance(total=1))
        service._is_within_grace_period = AsyncMock(return_value=False)

        with pytest.raises(InsufficientCreditsError, match="grace period expired") as exc:
            await service.deduct_with_overage(TENANT, 4, TransactionType.USAGE, "use", grace_period_days=7)

        assert exc.value.grace_period_days == 7
        db.commit.assert_not_awaited()


class TestGracePeriod:
    async def test_never_negative_means_within_grace(self, service, db):
        db.execute.return_value = _result(None)
        assert await service._is_within_grace_period(TENANT, 3) is True

    @pytest.mark.parametrize(("days_ago", "expected"), [(1, True), (10, False)])
    async def test_grace_window(self, service, db, days_ago, expected):
        db.execute.return_value = _result(datetime.now(UTC) - timedelta(days=days_ago))
        assert await service._is_within_grace_period(TENANT, 3) is expected


class TestMonthlyRollover:
    async def test_rollover_capped_at_max(self, service, db):
        balance = _balance(total=500, used=100)
        db.execute.return_value = _result(balance)

        assert await service.apply_monthly_rollover(TENANT, 1000, max_rollover=250, credits_rollover=True) == (
            1250,
            250,
        )

        assert (balance.used_credits, balance.total_credits, balance.available_credits) == (0, 1250, 1250)
        (txn,) = _added(db, CreditTransaction)
        assert txn.amount == 250
        assert txn.transaction_type == TransactionType.ADJUSTMENT
        db.commit.assert_awaited_once()

    async def test_rollover_disabled_resets_to_new_credits(self, service, db):
        balance = _balance(total=500, used=100)
        db.execute.return_value = _result(balance)

        assert await service.apply_monthly_rollover(TENANT, 1000, 250, credits_rollover=False) == (1000, 0)
        assert _added(db, CreditTransaction) == []

    async def test_missing_balance_is_created(self, service, db):
        assert await service.apply_monthly_rollover(TENANT, 300, 100, credits_rollover=True) == (300, 0)
        (balance,) = _added(db, CreditBalance)
        assert balance.total_credits == 300
        db.flush.assert_awaited_once()


class TestOverageSummary:
    async def test_sums_parseable_metadata_and_skips_bad_rows(self, service, db):
        rows = [
            SimpleNamespace(transaction_metadata="{'overage_credits': 5, 'overage_charge': '0.10'}"),
            SimpleNamespace(transaction_metadata="{'overage_credits': 7, 'overage_charge': '0.15'}"),
            SimpleNamespace(transaction_metadata="not a dict literal ((("),
            SimpleNamespace(transaction_metadata=None),
        ]
        db.execute.return_value = _result(rows=rows)

        assert await service.get_overage_summary(TENANT) == {
            "total_overage_credits": 12,
            "total_overage_charge": 0.25,
            "transaction_count": 4,
        }

    async def test_empty_range(self, service, db):
        db.execute.return_value = _result(rows=[])
        assert await service.get_overage_summary(TENANT, date(2024, 1, 1), date(2024, 1, 31)) == {
            "total_overage_credits": 0,
            "total_overage_charge": 0.0,
            "transaction_count": 0,
        }
