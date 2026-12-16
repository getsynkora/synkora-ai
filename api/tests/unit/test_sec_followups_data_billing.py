"""Security follow-ups: data-analysis read-only guard and billing top-up/credit fixes."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.credit_topup import TopupStatus
from src.services.billing.paddle_service import PaddleService
from src.services.billing.stripe_service import StripeService
from src.services.data_analysis_service import DataAnalysisService


def _scalar_result(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


# ---------------------------------------------------------------------------
# 5. DataAnalysisService.query_database_connection uses the shared read-only guard
# ---------------------------------------------------------------------------


class TestDataAnalysisWriteGuard:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "query",
        [
            "WITH x AS (DELETE FROM users RETURNING *) SELECT * FROM x",
            "SELECT 1; DROP TABLE users",
            "SELECT * INTO backup FROM users",
            "  delete from users",
        ],
    )
    async def test_sql_writes_rejected_before_connecting(self, query):
        connection = SimpleNamespace(database_type="POSTGRESQL")
        db = AsyncMock()
        db.execute = AsyncMock(return_value=_scalar_result(connection))
        svc = DataAnalysisService(db, uuid.uuid4())

        with patch("src.services.data_analysis_service.PostgreSQLConnector") as connector:
            result = await svc.query_database_connection(uuid.uuid4(), query)

        assert result["success"] is False
        connector.assert_not_called()

    @pytest.mark.asyncio
    async def test_plain_select_still_runs(self):
        connection = SimpleNamespace(database_type="POSTGRESQL", host="db.example.com", port=5432)
        db = AsyncMock()
        db.execute = AsyncMock(return_value=_scalar_result(connection))
        svc = DataAnalysisService(db, uuid.uuid4())

        connector = MagicMock()
        connector.connect = AsyncMock()
        connector.disconnect = AsyncMock()
        connector.execute_query = AsyncMock(return_value={"success": True, "data": []})
        with (
            patch("src.services.data_analysis_service.PostgreSQLConnector", return_value=connector) as cls,
            patch("src.services.security.url_validator.check_database_target", return_value=None),
        ):
            await svc.query_database_connection(uuid.uuid4(), "SELECT id FROM users")

        connector.execute_query.assert_awaited_once()
        assert cls.call_args.kwargs["read_only"] is True


# ---------------------------------------------------------------------------
# 6b. Top-up webhooks credit each purchase once
# ---------------------------------------------------------------------------


def _topup(status):
    return SimpleNamespace(
        status=status, completed_at=None, paddle_transaction_id=None, tenant_id=uuid.uuid4(), credits=1000, amount=10
    )


def _stripe(db):
    svc = StripeService(db, _skip_init=True)
    svc.credit_service = MagicMock()
    svc.credit_service.add_credits = AsyncMock()
    return svc


def _paddle(db):
    svc = PaddleService(db, _skip_init=True)
    svc.credit_service = MagicMock()
    svc.credit_service.add_credits = AsyncMock()
    return svc


def _topup_metadata():
    return {
        "type": "credit_topup",
        "topup_id": str(uuid.uuid4()),
        "credits_amount": "500",
        "tenant_id": str(uuid.uuid4()),
    }


class TestTopupIdempotency:
    @pytest.mark.asyncio
    async def test_stripe_checkout_then_payment_intent_credits_once(self):
        topup = _topup(TopupStatus.PENDING)
        db = AsyncMock()
        db.execute = AsyncMock(return_value=_scalar_result(topup))
        svc = _stripe(db)
        metadata = _topup_metadata()

        await svc._handle_checkout_session_completed({"metadata": metadata})
        assert topup.status == TopupStatus.COMPLETED
        await svc._handle_payment_intent_succeeded({"metadata": metadata})
        await svc._handle_checkout_session_completed({"metadata": metadata})

        svc.credit_service.add_credits.assert_awaited_once()
        # the top-up row's credits, not the amount the event's metadata claims
        assert svc.credit_service.add_credits.await_args.kwargs["amount"] == 1000

    @pytest.mark.asyncio
    async def test_stripe_skips_already_completed(self):
        db = AsyncMock()
        db.execute = AsyncMock(return_value=_scalar_result(_topup(TopupStatus.COMPLETED)))
        svc = _stripe(db)
        await svc._handle_payment_intent_succeeded({"metadata": _topup_metadata()})
        svc.credit_service.add_credits.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_stripe_status_set_before_credits_committed(self):
        """COMPLETED is set before add_credits (which commits), with no separate commit in between."""
        topup = _topup(TopupStatus.PENDING)
        db = AsyncMock()
        db.execute = AsyncMock(return_value=_scalar_result(topup))
        svc = _stripe(db)
        seen = {}

        async def _add_credits(**_kwargs):
            seen["status"] = topup.status
            seen["commits_before"] = db.commit.await_count

        svc.credit_service.add_credits = AsyncMock(side_effect=_add_credits)
        await svc._handle_checkout_session_completed({"metadata": _topup_metadata()})

        assert seen == {"status": TopupStatus.COMPLETED, "commits_before": 0}

    @pytest.mark.asyncio
    async def test_paddle_duplicate_transaction_completed_credits_once(self):
        topup = _topup(TopupStatus.PENDING)
        db = AsyncMock()
        db.execute = AsyncMock(return_value=_scalar_result(topup))
        svc = _paddle(db)
        totals = {"subtotal": "100000", "currency_code": "USD"}
        data = {"id": "txn_1", "custom_data": _topup_metadata(), "details": {"totals": totals}}

        await svc._handle_transaction_completed(data)
        await svc._handle_transaction_completed(data)

        svc.credit_service.add_credits.assert_awaited_once()
        assert topup.status == TopupStatus.COMPLETED
        assert topup.paddle_transaction_id == "txn_1"
