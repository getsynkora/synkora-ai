"""Unit tests for src/services/performance/rate_limiter.py."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.performance import rate_limiter as rl_mod
from src.services.performance.rate_limiter import (
    RateLimiter,
    RateLimitResult,
    configure_rate_limiter,
    get_rate_limiter,
)


def _redis(count, oldest=None):
    redis = MagicMock()
    pipe = MagicMock()
    pipe.execute = AsyncMock(return_value=[0, 1, count, True])
    redis.pipeline.return_value = pipe
    redis.zrange = AsyncMock(return_value=oldest if oldest is not None else [])
    redis.delete = AsyncMock()
    return redis, pipe


@pytest.fixture
def clock(monkeypatch):
    now = {"t": 5000.0}
    monkeypatch.setattr(rl_mod, "time", SimpleNamespace(time=lambda: now["t"]))
    return now


def test_result_headers_include_retry_after_only_when_limited():
    assert RateLimitResult(True, 4, 100.9).to_headers() == {"X-RateLimit-Remaining": "4", "X-RateLimit-Reset": "100"}
    limited = RateLimitResult(False, 0, 100.0, retry_after=12.7).to_headers()
    assert limited["Retry-After"] == "12"


def test_get_redis_prefers_injected_client():
    redis = object()
    assert RateLimiter(redis_client=redis)._get_redis() is redis


def test_get_redis_falls_back_to_global_and_handles_failure():
    limiter = RateLimiter()
    sentinel = object()
    with patch("src.config.redis.get_redis_async", return_value=sentinel):
        assert limiter._get_redis() is sentinel
    with patch("src.config.redis.get_redis_async", side_effect=RuntimeError("no redis")):
        assert limiter._get_redis() is None


def test_custom_limits_match_by_prefix():
    limiter = RateLimiter(default_requests=10, default_window=20)
    limiter.set_limit("chat:*", 3, 5)
    assert limiter._get_limit("chat:user-1") == (3, 5)
    assert limiter._get_limit("api:user-1") == (10, 20)


async def test_check_allows_when_under_limit(clock):
    redis, pipe = _redis(count=2)
    limiter = RateLimiter(redis_client=redis)
    limiter.set_limit("chat:*", 5, 30)

    result = await limiter.check("chat:u1")

    assert result.allowed is True
    assert result.remaining == 3
    assert result.reset_time == 5030.0
    pipe.zremrangebyscore.assert_called_once_with("ratelimit:chat:u1", 0, 4970.0)
    pipe.zadd.assert_called_once_with("ratelimit:chat:u1", {"5000.0": 5000.0})
    pipe.expire.assert_called_once_with("ratelimit:chat:u1", 30)


async def test_check_denies_with_retry_after_from_oldest_entry(clock):
    redis, _ = _redis(count=4, oldest=[("x", 4990.0)])
    limiter = RateLimiter(redis_client=redis)

    result = await limiter.check("ip:1.2.3.4", max_requests=3, window=60)

    assert result.allowed is False
    assert result.remaining == 0
    assert result.retry_after == 50.0
    redis.zrange.assert_awaited_once_with("ratelimit:ip:1.2.3.4", 0, 0, withscores=True)


async def test_check_denied_without_oldest_uses_window(clock):
    redis, _ = _redis(count=9, oldest=[])
    result = await RateLimiter(redis_client=redis).check("k", max_requests=1, window=15)
    assert result.allowed is False
    assert result.retry_after == 15


async def test_redis_errors_fail_open_or_closed(clock):
    redis, pipe = _redis(count=0)
    pipe.execute.side_effect = ConnectionError("redis down")
    limiter = RateLimiter(redis_client=redis)

    opened = await limiter.check("k", max_requests=1, window=10)
    assert opened.allowed is True
    assert opened.remaining == 1

    first = await limiter.check("k", max_requests=1, window=10, fail_closed=True)
    second = await limiter.check("k", max_requests=1, window=10, fail_closed=True)
    assert first.allowed is True
    assert first.remaining == 0
    assert second.allowed is False
    assert second.retry_after == 10.0


async def test_no_redis_fail_open_and_fail_closed(clock):
    limiter = RateLimiter()
    with patch.object(limiter, "_get_redis", return_value=None):
        assert (await limiter.check("k", max_requests=1, window=10)).remaining == 1
        assert (await limiter.check("k", max_requests=1, window=10, fail_closed=True)).allowed is True
        assert (await limiter.check("k", max_requests=1, window=10, fail_closed=True)).allowed is False


def test_local_window_expires_old_hits_and_evicts_oldest_keys(clock, monkeypatch):
    limiter = RateLimiter()
    assert limiter._check_local("a", 1, 10).allowed is True
    assert limiter._check_local("a", 1, 10).allowed is False
    clock["t"] += 10
    again = limiter._check_local("a", 1, 10)
    assert again.allowed is True
    assert again.remaining == 0

    monkeypatch.setattr(RateLimiter, "LOCAL_MAX_KEYS", 2)
    limiter._check_local("b", 1, 10)
    limiter._check_local("c", 1, 10)
    assert list(limiter._local) == ["b", "c"]


async def test_is_allowed_returns_boolean():
    redis, _ = _redis(count=1)
    assert await RateLimiter(redis_client=redis).is_allowed("k", 5, 10) is True
    redis, _ = _redis(count=6)
    assert await RateLimiter(redis_client=redis).is_allowed("k", 5, 10) is False


async def test_reset_deletes_key_and_tolerates_errors():
    redis, _ = _redis(count=0)
    limiter = RateLimiter(redis_client=redis)
    await limiter.reset("user:1")
    redis.delete.assert_awaited_once_with("ratelimit:user:1")

    redis.delete.side_effect = ConnectionError("down")
    await limiter.reset("user:2")
    assert redis.delete.await_count == 2

    with patch.object(limiter, "_get_redis", return_value=None):
        await limiter.reset("user:3")
    assert redis.delete.await_count == 2


async def test_get_status_reports_limits(clock):
    redis, _ = _redis(count=4)
    limiter = RateLimiter(redis_client=redis, default_requests=10, default_window=60)

    status = await limiter.get_status("user:9")

    assert status == {
        "key": "user:9",
        "max_requests": 10,
        "window_seconds": 60,
        "remaining": 7,
        "reset_time": 5060.0,
    }


def test_global_limiter_and_configure(monkeypatch):
    monkeypatch.setattr(rl_mod, "_rate_limiter", None)
    first = get_rate_limiter()
    assert get_rate_limiter() is first
    assert first.default_requests == RateLimiter.DEFAULT_REQUESTS

    configure_rate_limiter(default_requests=7, default_window=9, custom_limits={"auth:*": (2, 30)})
    configured = get_rate_limiter()
    assert configured is not first
    assert configured.default_requests == 7
    assert configured.default_window == 9
    assert configured._get_limit("auth:login") == (2, 30)

    configure_rate_limiter()
    assert get_rate_limiter()._custom_limits == {}
