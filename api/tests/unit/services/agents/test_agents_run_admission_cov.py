"""Unit tests for distributed run admission (Redis is mocked)."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.run_admission import ACQUIRE, RELEASE, RunAdmissionError, RunLease, acquire_run_lease

GLOBAL_KEY = "harness:{runs}:global"
TENANT_KEY = "harness:{runs}:tenant:t-1"


@pytest.mark.unit
class TestRunLease:
    def test_keys_share_a_hash_slot_and_token_is_unique(self):
        first = RunLease(MagicMock(), "t-1", 2, 10)
        second = RunLease(MagicMock(), "t-1", 2, 10)
        assert first.keys == [GLOBAL_KEY, TENANT_KEY]
        assert first.limits == [10, 2]
        assert len(first.token) == 32
        assert first.token != second.token

    async def test_acquire_success_returns_lease(self):
        redis = MagicMock()
        redis.eval = AsyncMock(return_value=1)
        lease = RunLease(redis, "t-1", 2, 10)

        assert await lease.acquire() is lease
        redis.eval.assert_awaited_once_with(ACQUIRE, 2, GLOBAL_KEY, TENANT_KEY, 10, 2, 3630, lease.token)

    async def test_acquire_rejected_when_at_capacity(self):
        redis = MagicMock()
        redis.eval = AsyncMock(return_value=0)
        with pytest.raises(RunAdmissionError, match="Too many active runs"):
            await RunLease(redis, "t-1", 2, 10).acquire()

    async def test_acquire_wraps_redis_errors(self):
        redis = MagicMock()
        redis.eval = AsyncMock(side_effect=ConnectionError("redis down"))
        with pytest.raises(RunAdmissionError, match="temporarily unavailable") as exc_info:
            await RunLease(redis, "t-1", 2, 10).acquire()
        assert isinstance(exc_info.value.__cause__, ConnectionError)

    async def test_release_removes_token_from_both_sets(self):
        redis = MagicMock()
        redis.eval = AsyncMock(return_value=1)
        lease = RunLease(redis, "t-1", 2, 10)

        await lease.release()

        redis.eval.assert_awaited_once_with(RELEASE, 2, GLOBAL_KEY, TENANT_KEY, lease.token)


@pytest.mark.unit
class TestAcquireRunLease:
    async def test_disabled_when_tenant_limit_unset(self, monkeypatch):
        monkeypatch.delenv("HARNESS_MAX_ACTIVE_RUNS_PER_TENANT", raising=False)
        with patch("src.config.redis.get_redis_async") as get_redis:
            assert await acquire_run_lease("t-1") is None
        get_redis.assert_not_called()

    async def test_disabled_when_tenant_limit_not_positive(self, monkeypatch):
        monkeypatch.setenv("HARNESS_MAX_ACTIVE_RUNS_PER_TENANT", "-3")
        assert await acquire_run_lease("t-1") is None

    async def test_global_limit_below_tenant_limit_is_rejected(self, monkeypatch):
        monkeypatch.setenv("HARNESS_MAX_ACTIVE_RUNS_PER_TENANT", "5")
        monkeypatch.setenv("HARNESS_MAX_ACTIVE_RUNS", "4")
        with (
            patch("src.config.redis.get_redis_async") as get_redis,
            pytest.raises(RunAdmissionError, match="Global run capacity"),
        ):
            await acquire_run_lease("t-1")
        get_redis.assert_not_called()

    async def test_acquires_lease_with_configured_limits(self, monkeypatch):
        monkeypatch.setenv("HARNESS_MAX_ACTIVE_RUNS_PER_TENANT", "3")
        monkeypatch.delenv("HARNESS_MAX_ACTIVE_RUNS", raising=False)
        redis = MagicMock()
        redis.eval = AsyncMock(return_value=1)

        with patch("src.config.redis.get_redis_async", return_value=redis):
            lease = await acquire_run_lease("t-1")

        assert isinstance(lease, RunLease)
        assert lease.redis is redis
        assert lease.keys == [GLOBAL_KEY, TENANT_KEY]
        assert lease.limits == [128, 3]
        redis.eval.assert_awaited_once()
