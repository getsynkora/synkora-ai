"""Coverage tests for src/tasks/payout_tasks.py."""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

from src.tasks import payout_tasks as pt


def _session():
    db = AsyncMock()
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=db)
    cm.__aexit__ = AsyncMock(return_value=False)
    return db, MagicMock(return_value=MagicMock(return_value=cm))


def _scalars(*, all_=None, first=None):
    result = MagicMock()
    result.scalars.return_value.all.return_value = all_ or []
    result.scalars.return_value.first.return_value = first
    return result


class TestExpireAgentSubscriptions:
    def test_returns_expired_count(self):
        db, factory = _session()
        with (
            patch("src.core.database.create_celery_async_session", factory),
            patch(
                "src.services.billing.agent_user_subscription_service.AgentUserSubscriptionService"
                ".expire_stale_subscriptions",
                new=AsyncMock(return_value=4),
            ) as expire,
        ):
            assert pt.expire_agent_subscriptions.run() == {"expired_count": 4}
        expire.assert_awaited_once_with(db)


class TestProcessMonthlyPayouts:
    def test_disabled_pays_nothing(self):
        db, factory = _session()
        db.execute.return_value = _scalars(all_=[uuid.uuid4(), None, uuid.uuid4()])
        with (
            patch("src.core.database.create_celery_async_session", factory),
            patch("src.tasks.payout_tasks._payouts_enabled", return_value=False),
            patch("src.services.billing.revenue_service.RevenueService") as revenue_cls,
        ):
            result = pt.process_monthly_payouts.run()
        assert result == {"enabled": False, "processed": 0, "failed": 0, "skipped": 2}
        revenue_cls.assert_not_called()

    def test_enabled_counts_each_outcome(self):
        tenants = [uuid.uuid4() for _ in range(6)]
        db, factory = _session()
        db.execute.side_effect = [
            _scalars(all_=tenants),
            _scalars(first=None),  # no connected account -> skipped
            _scalars(first="acct_1"),  # success
            _scalars(first="acct_2"),  # stripe failure
            _scalars(first="acct_3"),  # processing failure
            _scalars(first="acct_4"),  # below minimum -> skipped
            _scalars(first="acct_5"),  # raises
        ]
        revenue = MagicMock()
        revenue.process_payout = AsyncMock(
            side_effect=[
                {"success": True},
                {"success": False, "message": "Stripe payout failed: card"},
                {"success": False, "message": "Payout processing failed"},
                {"success": False, "message": "Below minimum payout amount"},
                RuntimeError("boom"),
            ]
        )
        with (
            patch("src.core.database.create_celery_async_session", factory),
            patch("src.tasks.payout_tasks._payouts_enabled", return_value=True),
            patch("src.services.billing.revenue_service.RevenueService", return_value=revenue),
        ):
            result = pt.process_monthly_payouts.run()
        assert result == {"enabled": True, "processed": 1, "failed": 3, "skipped": 2}
        assert revenue.process_payout.await_count == 5
        first_call = revenue.process_payout.await_args_list[0]
        assert first_call.args == (tenants[1],)
        assert first_call.kwargs == {"stripe_account_id": "acct_1"}
        db.rollback.assert_awaited_once()


class TestPayoutsEnabled:
    def test_reads_setting(self):
        with patch("src.config.settings.settings", MagicMock(creator_payouts_enabled=True)):
            assert pt._payouts_enabled() is True
        with patch("src.config.settings.settings", MagicMock(creator_payouts_enabled=False)):
            assert pt._payouts_enabled() is False

    def test_falls_back_to_env_when_setting_absent(self, monkeypatch):
        monkeypatch.setenv("CREATOR_PAYOUTS_ENABLED", " Yes ")
        with patch("src.config.settings.settings", MagicMock(creator_payouts_enabled=None)):
            assert pt._payouts_enabled() is True
        monkeypatch.delenv("CREATOR_PAYOUTS_ENABLED")
        with patch("src.config.settings.settings", MagicMock(creator_payouts_enabled=None)):
            assert pt._payouts_enabled() is False
