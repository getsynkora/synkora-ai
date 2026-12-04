"""Coverage tests for src/tasks/billing_tasks.py."""

import json
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from celery.exceptions import MaxRetriesExceededError

from src.models.agent_pricing import PricingModel
from src.models.credit_transaction import ActionType
from src.services.billing.quota_service import ConsumeResult
from src.tasks import billing_tasks as bt

MOD = "src.tasks.billing_tasks"


def _fn(task):
    """Unbound function behind a bind=True task."""
    return task.run.__func__


def _self(retries=0, max_retries=3):
    s = MagicMock()
    s.request.id = "task-1"
    s.request.retries = retries
    s.max_retries = max_retries
    return s


def _async_db():
    db = AsyncMock()
    db.add = MagicMock()
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=db)
    cm.__aexit__ = AsyncMock(return_value=False)
    return db, MagicMock(return_value=MagicMock(return_value=cm))


class TestDeductCreditsAsync:
    def _call(self, task_self, action_type="CHAT_MESSAGE", metadata=None, user_id=None):
        tenant_id, agent_id = str(uuid4()), str(uuid4())
        _fn(bt.deduct_credits_async)(
            task_self,
            tenant_id=tenant_id,
            user_id=user_id,
            agent_id=agent_id,
            action_type=action_type,
            metadata=metadata if metadata is not None else {},
        )
        return tenant_id, agent_id

    def test_invalid_action_type_is_stored_not_retried(self):
        task_self = _self()
        with patch(f"{MOD}._store_failed_deduction") as store:
            self._call(task_self, action_type="NOT_A_REAL_ACTION")
        store.assert_called_once()
        assert store.call_args.kwargs["error"] == "Invalid action type: NOT_A_REAL_ACTION"
        assert store.call_args.kwargs["task_id"] == "task-1"
        task_self.retry.assert_not_called()

    def test_metered_message_skips_credit_deduction(self):
        db, factory = _async_db()
        db.get.return_value = MagicMock(quota_pool="support")
        quota = MagicMock()
        quota.consume = AsyncMock(return_value=ConsumeResult.CONSUMED)
        with (
            patch(f"{MOD}.create_celery_async_session", factory),
            patch("src.services.billing.quota_service.QuotaService", return_value=quota),
            patch(f"{MOD}.CreditService") as credit_cls,
            patch(f"{MOD}._store_failed_deduction") as store,
        ):
            self._call(_self(), metadata={"message_id": "m1", "quota_key": "qk"})
        assert quota.consume.await_args.kwargs["pool_key"] == "support"
        assert quota.consume.await_args.kwargs["idempotency_key"] == "qk"
        credit_cls.assert_not_called()
        store.assert_not_called()

    def test_not_metered_deducts_with_per_use_markup_and_records_revenue(self):
        db, factory = _async_db()
        db.get.return_value = None
        quota = MagicMock()
        quota.consume = AsyncMock(return_value=ConsumeResult.NOT_METERED)
        txn = MagicMock(amount=-7)
        credit = MagicMock()
        credit.deduct_credits_idempotent = AsyncMock(return_value=txn)
        pricing = MagicMock(pricing_model=PricingModel.PER_USE, credits_per_use=5)
        user_id = str(uuid4())
        with (
            patch(f"{MOD}.create_celery_async_session", factory),
            patch("src.services.billing.quota_service.QuotaService", return_value=quota),
            patch(f"{MOD}.CreditService", return_value=credit),
            patch(f"{MOD}.AgentPricingService.get_agent_pricing", new=AsyncMock(return_value=pricing)),
            patch(f"{MOD}.AgentPricingService.record_agent_usage", new=AsyncMock()) as record,
            patch(f"{MOD}._store_failed_deduction") as store,
        ):
            self._call(_self(), metadata={"message_id": "m1"}, user_id=user_id)
        assert quota.consume.await_args.kwargs["pool_key"] is None
        assert quota.consume.await_args.kwargs["idempotency_key"] == "msg_m1"
        kwargs = credit.deduct_credits_idempotent.await_args.kwargs
        assert kwargs["extra_credits"] == 5
        assert kwargs["action_type"] == ActionType.CHAT_MESSAGE
        assert str(kwargs["user_id"]) == user_id
        assert record.await_args.kwargs["credits_used"] == 7
        assert record.await_args.kwargs["transaction_id"] == txn.id
        store.assert_not_called()

    def test_pricing_and_revenue_failures_are_non_fatal(self):
        db, factory = _async_db()
        credit = MagicMock()
        credit.deduct_credits_idempotent = AsyncMock(return_value=MagicMock(amount=-1))
        with (
            patch(f"{MOD}.create_celery_async_session", factory),
            patch(f"{MOD}.CreditService", return_value=credit),
            patch(f"{MOD}.AgentPricingService.get_agent_pricing", new=AsyncMock(side_effect=RuntimeError("x"))),
            patch(f"{MOD}.AgentPricingService.record_agent_usage", new=AsyncMock(side_effect=RuntimeError("y"))),
            patch(f"{MOD}._store_failed_deduction") as store,
        ):
            self._call(_self())
        assert credit.deduct_credits_idempotent.await_args.kwargs["extra_credits"] == 0
        db.rollback.assert_not_awaited()
        store.assert_not_called()

    def test_already_processed_skips_revenue(self):
        _, factory = _async_db()
        credit = MagicMock()
        credit.deduct_credits_idempotent = AsyncMock(return_value=None)
        with (
            patch(f"{MOD}.create_celery_async_session", factory),
            patch(f"{MOD}.CreditService", return_value=credit),
            patch(f"{MOD}.AgentPricingService.get_agent_pricing", new=AsyncMock(return_value=None)),
            patch(f"{MOD}.AgentPricingService.record_agent_usage", new=AsyncMock()) as record,
        ):
            self._call(_self())
        credit.deduct_credits_idempotent.assert_awaited_once()
        record.assert_not_awaited()

    def _failing(self, message):
        db, factory = _async_db()
        credit = MagicMock()
        credit.deduct_credits_idempotent = AsyncMock(side_effect=RuntimeError(message))
        return db, factory, credit

    def test_retryable_error_triggers_retry(self):
        db, factory, credit = self._failing("connection reset by peer")
        task_self = _self()
        task_self.retry.return_value = RuntimeError("retry-sentinel")
        with (
            patch(f"{MOD}.create_celery_async_session", factory),
            patch(f"{MOD}.CreditService", return_value=credit),
            patch(f"{MOD}.AgentPricingService.get_agent_pricing", new=AsyncMock(return_value=None)),
            patch(f"{MOD}._store_failed_deduction") as store,
            pytest.raises(RuntimeError, match="retry-sentinel"),
        ):
            self._call(task_self)
        db.rollback.assert_awaited_once()
        store.assert_not_called()

    def test_max_retries_exceeded_stores_failed_deduction(self):
        _, factory, credit = self._failing("connection reset by peer")
        task_self = _self()
        task_self.retry.side_effect = MaxRetriesExceededError()
        with (
            patch(f"{MOD}.create_celery_async_session", factory),
            patch(f"{MOD}.CreditService", return_value=credit),
            patch(f"{MOD}.AgentPricingService.get_agent_pricing", new=AsyncMock(return_value=None)),
            patch(f"{MOD}._store_failed_deduction") as store,
        ):
            self._call(task_self)
        assert store.call_args.kwargs["error"] == "Max retries exceeded: connection reset by peer"

    @pytest.mark.parametrize(
        ("message", "retries"),
        [("insufficient credits", 0), ("connection reset", 3)],
    )
    def test_permanent_or_exhausted_error_stored_without_retry(self, message, retries):
        _, factory, credit = self._failing(message)
        task_self = _self(retries=retries)
        with (
            patch(f"{MOD}.create_celery_async_session", factory),
            patch(f"{MOD}.CreditService", return_value=credit),
            patch(f"{MOD}.AgentPricingService.get_agent_pricing", new=AsyncMock(return_value=None)),
            patch(f"{MOD}._store_failed_deduction") as store,
        ):
            self._call(task_self)
        task_self.retry.assert_not_called()
        assert store.call_args.kwargs["error"] == message


class TestIsRetryable:
    @pytest.mark.parametrize(
        ("message", "expected"),
        [
            ("Invalid connection string", False),
            ("row not found", False),
            ("Deadlock detected", True),
            ("could not connect to server", True),
            ("something strange", True),
        ],
    )
    def test_classification(self, message, expected):
        assert bt._is_retryable_error(Exception(message)) is expected


class TestStoreFailedDeduction:
    def _store(self, error="boom"):
        bt._store_failed_deduction("t", "u", "a", "CHAT_MESSAGE", {"k": "v"}, error, "task-9")

    def test_writes_truncated_entry_to_sorted_set(self):
        redis = MagicMock()
        with patch("src.config.redis.get_redis", return_value=redis):
            self._store(error="e" * 900)
        key, mapping = redis.zadd.call_args.args
        assert key == "billing:failed_deductions"
        payload = json.loads(next(iter(mapping)))
        assert payload["task_id"] == "task-9"
        assert payload["metadata"] == {"k": "v"}
        assert len(payload["error"]) == 500

    def test_no_redis_is_noop(self):
        with patch("src.config.redis.get_redis", return_value=None) as get_redis:
            self._store()
        get_redis.assert_called_once()

    def test_redis_error_is_swallowed(self):
        redis = MagicMock()
        redis.zadd.side_effect = RuntimeError("down")
        with patch("src.config.redis.get_redis", return_value=redis):
            self._store()
        redis.zadd.assert_called_once()


class TestReconcileCreditsDaily:
    def test_success_requeues_discrepancies_and_stores_report(self):
        db = MagicMock()
        discrepancies = [
            {
                "tenant_id": "t1",
                "user_id": "u1",
                "agent_id": "a1",
                "action_type": "CHAT_MESSAGE",
                "message_id": "m1",
                "conversation_id": "c1",
                "created_at": "2026-01-01T00:00:00",
            },
            {
                "tenant_id": "t2",
                "user_id": None,
                "agent_id": "a2",
                "action_type": "CHAT_MESSAGE",
                "message_id": "m2",
                "conversation_id": "c2",
                "created_at": None,
            },
        ]
        with (
            patch(f"{MOD}.get_db", return_value=iter([db])),
            patch(f"{MOD}._process_failed_deductions", return_value={"processed": 3, "retried": 2, "expired": 1}),
            patch(f"{MOD}._find_missing_deductions", return_value=discrepancies),
            patch(f"{MOD}.deduct_credits_async") as deduct,
            patch(f"{MOD}._store_reconciliation_report") as store,
        ):
            deduct.delay.side_effect = [None, RuntimeError("broker down")]
            _fn(bt.reconcile_credits_daily)(_self())
        report = store.call_args.args[0]
        assert report["status"] == "success"
        assert report["failed_deductions_processed"] == 3
        assert report["failed_deductions_retried"] == 2
        assert report["failed_deductions_expired"] == 1
        assert report["discrepancies_found"] == 2
        assert report["errors"] == ["Failed to retry deduction: broker down"]
        first = deduct.delay.call_args_list[0].kwargs
        assert first["user_id"] == "u1"
        assert first["metadata"]["reconciliation"] is True
        assert deduct.delay.call_args_list[1].kwargs["user_id"] is None
        db.close.assert_called_once()

    def test_failure_stores_report_and_retries(self):
        db = MagicMock()
        task_self = _self()
        task_self.retry.return_value = RuntimeError("retry-sentinel")
        with (
            patch(f"{MOD}.get_db", return_value=iter([db])),
            patch(f"{MOD}._process_failed_deductions", side_effect=RuntimeError("db gone")),
            patch(f"{MOD}._store_reconciliation_report") as store,
            pytest.raises(RuntimeError, match="retry-sentinel"),
        ):
            _fn(bt.reconcile_credits_daily)(task_self)
        report = store.call_args.args[0]
        assert report["status"] == "failed"
        assert report["errors"] == ["db gone"]
        db.close.assert_called_once()


class TestProcessFailedDeductions:
    def test_no_redis(self):
        with patch("src.config.redis.get_redis", return_value=None):
            assert bt._process_failed_deductions(MagicMock()) == {"processed": 0, "retried": 0, "expired": 0}

    def test_retries_expires_and_skips_bad_items(self):
        now = datetime.now(UTC)
        fresh = json.dumps(
            {
                "tenant_id": "t",
                "user_id": "u",
                "agent_id": "a",
                "action_type": "CHAT_MESSAGE",
                "metadata": {"message_id": "m"},
                "failed_at": (now - timedelta(hours=2)).isoformat(),
            }
        )
        expired = json.dumps({"failed_at": (now - timedelta(days=8)).isoformat()})
        redis = MagicMock()
        redis.zrangebyscore.return_value = [fresh, expired, "not-json"]
        with (
            patch("src.config.redis.get_redis", return_value=redis),
            patch(f"{MOD}.deduct_credits_async") as deduct,
        ):
            result = bt._process_failed_deductions(MagicMock())
        assert result == {"processed": 3, "retried": 1, "expired": 1}
        assert deduct.delay.call_args.kwargs["metadata"] == {"message_id": "m", "reconciliation_retry": True}
        assert [c.args[1] for c in redis.zrem.call_args_list] == [fresh, expired]

    def test_redis_failure_returns_zeroes(self):
        with patch("src.config.redis.get_redis", side_effect=RuntimeError("down")):
            assert bt._process_failed_deductions(MagicMock()) == {"processed": 0, "retried": 0, "expired": 0}


class TestFindMissingDeductions:
    def test_maps_rows(self):
        created = datetime(2026, 1, 2, tzinfo=UTC)
        rows = [
            MagicMock(
                message_id="m1", conversation_id="c1", agent_id="a1", user_id="u1", tenant_id="t1", created_at=created
            ),
            MagicMock(
                message_id="m2", conversation_id="c2", agent_id="a2", user_id=None, tenant_id="t2", created_at=None
            ),
        ]
        db = MagicMock()
        db.execute.return_value = rows
        result = bt._find_missing_deductions(db)
        assert result[0] == {
            "message_id": "m1",
            "conversation_id": "c1",
            "agent_id": "a1",
            "user_id": "u1",
            "tenant_id": "t1",
            "created_at": created.isoformat(),
            "action_type": "CHAT_MESSAGE",
        }
        assert result[1]["created_at"] is None

    def test_db_error_returns_empty(self):
        db = MagicMock()
        db.execute.side_effect = RuntimeError("boom")
        assert bt._find_missing_deductions(db) == []


class TestFlushUsageAnalytics:
    def _redis(self, keys, results, acquired=True):
        redis = MagicMock()
        lock = redis.lock.return_value
        lock.acquire.return_value = acquired
        redis.scan_iter.return_value = keys
        redis.pipeline.return_value.execute.return_value = results
        return redis, lock

    def test_no_redis_returns_zero(self):
        with patch("src.config.redis.get_redis", return_value=None):
            assert _fn(bt.flush_usage_analytics)(_self()) == 0

    def test_lock_held_returns_zero(self):
        redis, lock = self._redis([], [], acquired=False)
        with patch("src.config.redis.get_redis", return_value=redis):
            assert _fn(bt.flush_usage_analytics)(_self()) == 0
        redis.scan_iter.assert_not_called()
        lock.release.assert_not_called()

    def test_no_keys_returns_zero_and_releases_lock(self):
        redis, lock = self._redis([], [])
        lock.release.side_effect = RuntimeError("lock expired")
        with patch("src.config.redis.get_redis", return_value=redis):
            assert _fn(bt.flush_usage_analytics)(_self()) == 0
        lock.release.assert_called_once()

    def test_only_empty_entries_returns_zero(self):
        tenant = uuid4()
        keys = [f"usage:{tenant}:none:chat:2026-01-01", "usage:a:b:c:d", "usage:bad"]
        results = [{}, 1, {"count": "0", "credits": "0"}, 1, {"count": "2"}, 1]
        redis, lock = self._redis(keys, results)
        with patch("src.config.redis.get_redis", return_value=redis):
            assert _fn(bt.flush_usage_analytics)(_self()) == 0
        lock.release.assert_called_once()

    def test_flushes_parsed_entries(self):
        tenant, agent = uuid4(), uuid4()
        keys = [f"usage:{tenant}:{agent}:chat:2026-01-01".encode(), f"usage:{tenant}:none:tool:2026-01-02"]
        results = [{b"count": b"3", b"credits": b"9"}, 1, {"count": "1"}, 1]
        redis, lock = self._redis(keys, results)
        db, factory = _async_db()
        with (
            patch("src.config.redis.get_redis", return_value=redis),
            patch("src.core.database.create_celery_async_session", factory),
            patch(f"{MOD}._upsert_usage_entries", new=AsyncMock()) as upsert,
        ):
            assert _fn(bt.flush_usage_analytics)(_self()) == 2
        entries = upsert.await_args.args[1]
        assert entries[0] == {
            "tenant_id": tenant,
            "agent_id": agent,
            "metric_type": "chat",
            "date": date(2026, 1, 1),
            "count": 3,
            "credits": 9,
        }
        assert entries[1]["agent_id"] is None
        assert entries[1]["credits"] == 0
        db.commit.assert_awaited_once()
        assert redis.pipeline.return_value.delete.call_count == 2
        lock.release.assert_called_once()

    def test_db_failure_rolls_back_and_retries(self):
        tenant = uuid4()
        redis, lock = self._redis([f"usage:{tenant}:none:chat:2026-01-01"], [{"count": "1"}, 1])
        db, factory = _async_db()
        task_self = _self()
        task_self.retry.return_value = RuntimeError("retry-sentinel")
        with (
            patch("src.config.redis.get_redis", return_value=redis),
            patch("src.core.database.create_celery_async_session", factory),
            patch(f"{MOD}._upsert_usage_entries", new=AsyncMock(side_effect=RuntimeError("db down"))),
            pytest.raises(RuntimeError, match="retry-sentinel"),
        ):
            _fn(bt.flush_usage_analytics)(task_self)
        db.rollback.assert_awaited_once()
        db.commit.assert_not_awaited()
        lock.release.assert_called_once()


class TestUpsertUsageEntries:
    async def test_inserts_only_when_no_row_updated(self):
        db = AsyncMock()
        db.add = MagicMock()
        db.execute.side_effect = [MagicMock(rowcount=1), MagicMock(rowcount=0)]
        tenant = uuid4()
        entries = [
            {
                "tenant_id": tenant,
                "agent_id": None,
                "metric_type": "chat",
                "date": date(2026, 1, 1),
                "count": 1,
                "credits": 2,
            },
            {
                "tenant_id": tenant,
                "agent_id": None,
                "metric_type": "tool",
                "date": date(2026, 1, 2),
                "count": 4,
                "credits": 5,
            },
        ]
        await bt._upsert_usage_entries(db, entries)
        assert db.execute.await_count == 2
        db.add.assert_called_once()
        row = db.add.call_args.args[0]
        assert row.metric_type == "tool"
        assert row.total_count == 4
        assert row.credits_consumed == 5


class TestStoreReconciliationReport:
    def test_stores_with_thirty_day_ttl(self):
        redis = MagicMock()
        with patch("src.config.redis.get_redis", return_value=redis):
            bt._store_reconciliation_report({"status": "success"})
        key, value = redis.set.call_args.args
        assert key.startswith("billing:reconciliation:")
        assert json.loads(value) == {"status": "success"}
        assert redis.set.call_args.kwargs["ex"] == 86400 * 30

    def test_redis_error_swallowed(self):
        with patch("src.config.redis.get_redis", side_effect=RuntimeError("down")) as get_redis:
            bt._store_reconciliation_report({"status": "x"})
        get_redis.assert_called_once()
