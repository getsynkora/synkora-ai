"""Unit tests for src/services/performance/circuit_breaker.py."""

from types import SimpleNamespace

import pytest

from src.services.performance import circuit_breaker as cb_mod
from src.services.performance.circuit_breaker import (
    CircuitBreaker,
    CircuitBreakerOpen,
    CircuitState,
    circuit_breaker,
    get_all_circuit_breaker_stats,
    get_circuit_breaker,
)


@pytest.fixture
def clock(monkeypatch):
    """Controllable clock replacing the module's time."""
    now = {"t": 1000.0}
    monkeypatch.setattr(cb_mod, "time", SimpleNamespace(time=lambda: now["t"]))
    return now


def _boom():
    raise RuntimeError("boom")


def test_circuit_breaker_open_exception_carries_details():
    exc = CircuitBreakerOpen("svc", 12.34)
    assert exc.circuit_name == "svc"
    assert exc.retry_after == 12.34
    assert "svc" in str(exc)
    assert "12.3" in str(exc)


def test_opens_after_threshold_and_rejects(clock):
    breaker = CircuitBreaker("t", failure_threshold=2, recovery_timeout=30)
    for _ in range(2):
        with pytest.raises(RuntimeError):
            breaker.call(_boom)
    assert breaker.state is CircuitState.OPEN

    clock["t"] += 10
    with pytest.raises(CircuitBreakerOpen) as info:
        breaker.call(lambda: "never")
    assert info.value.retry_after == pytest.approx(20.0)
    assert breaker.get_retry_after() == pytest.approx(20.0)
    stats = breaker.get_stats()
    assert stats["state"] == "open"
    assert stats["failed_requests"] == 2
    assert stats["rejected_requests"] == 1
    assert stats["consecutive_failures"] == 2
    assert stats["last_failure_time"] == 1000.0


def test_half_open_recovers_to_closed_after_enough_successes(clock):
    breaker = CircuitBreaker("t", failure_threshold=1, recovery_timeout=5, half_open_max_requests=2)
    breaker.record_failure()
    assert breaker.state is CircuitState.OPEN

    clock["t"] += 5
    assert breaker.state is CircuitState.HALF_OPEN
    assert breaker.get_retry_after() == 0
    assert breaker.allow_request() is True
    assert breaker.call(lambda: "ok") == "ok"
    assert breaker.state is CircuitState.HALF_OPEN
    breaker.record_success()
    assert breaker.state is CircuitState.CLOSED
    assert breaker.get_stats()["consecutive_successes"] == 2


def test_half_open_failure_reopens(clock):
    breaker = CircuitBreaker("t", failure_threshold=1, recovery_timeout=5)
    breaker.record_failure(ValueError("x"))
    clock["t"] += 6
    assert breaker.allow_request() is True
    breaker.record_failure()
    assert breaker.state is CircuitState.OPEN
    assert breaker.allow_request() is False


def test_half_open_limits_requests(clock):
    breaker = CircuitBreaker("t", failure_threshold=1, recovery_timeout=1, half_open_max_requests=1)
    breaker.record_failure()
    clock["t"] += 2
    assert breaker.allow_request() is True
    breaker._half_open_requests = 1
    assert breaker.allow_request() is False


def test_excluded_exceptions_count_as_success():
    breaker = CircuitBreaker("t", failure_threshold=1, excluded_exceptions=(KeyError,))

    def raise_key():
        raise KeyError("k")

    with pytest.raises(KeyError):
        breaker.call(raise_key)
    assert breaker.state is CircuitState.CLOSED
    stats = breaker.get_stats()
    assert stats["successful_requests"] == 1
    assert stats["failed_requests"] == 0


async def test_call_async_success_failure_excluded_and_open(clock):
    breaker = CircuitBreaker("t", failure_threshold=2, recovery_timeout=10, excluded_exceptions=(KeyError,))

    async def ok(value):
        return value * 2

    async def bad():
        raise RuntimeError("bad")

    async def excluded():
        raise KeyError("k")

    assert await breaker.call_async(ok, 4) == 8
    with pytest.raises(KeyError):
        await breaker.call_async(excluded)
    assert breaker.get_stats()["successful_requests"] == 2

    for _ in range(2):
        with pytest.raises(RuntimeError):
            await breaker.call_async(bad)
    with pytest.raises(CircuitBreakerOpen) as info:
        await breaker.call_async(ok, 1)
    assert info.value.circuit_name == "t"
    assert info.value.retry_after == pytest.approx(10.0)


def test_reset_restores_closed_state(clock):
    breaker = CircuitBreaker("t", failure_threshold=1)
    breaker.record_failure()
    assert breaker.state is CircuitState.OPEN
    breaker.reset()
    assert breaker.state is CircuitState.CLOSED
    stats = breaker.get_stats()
    assert stats["total_requests"] == 0
    assert stats["last_failure_time"] is None


def test_decorator_wraps_sync_function():
    @circuit_breaker("deco-sync", failure_threshold=1, recovery_timeout=60)
    def flaky(fail):
        if fail:
            raise RuntimeError("fail")
        return "fine"

    assert flaky.__name__ == "flaky"
    assert flaky(False) == "fine"
    with pytest.raises(RuntimeError):
        flaky(True)
    assert flaky._circuit_breaker.state is CircuitState.OPEN
    with pytest.raises(CircuitBreakerOpen):
        flaky(False)


async def test_decorator_wraps_async_function():
    @circuit_breaker("deco-async", excluded_exceptions=(KeyError,))
    async def work(x):
        return x + 1

    assert await work(1) == 2
    assert work._circuit_breaker.name == "deco-async"
    assert work._circuit_breaker.excluded_exceptions == (KeyError,)
    assert work._circuit_breaker.get_stats()["successful_requests"] == 1


def test_registry_get_or_create_and_stats(monkeypatch):
    monkeypatch.setattr(cb_mod, "_circuit_breakers", {})
    first = get_circuit_breaker("reg", failure_threshold=3, recovery_timeout=7)
    second = get_circuit_breaker("reg", failure_threshold=99)
    assert first is second
    assert first.failure_threshold == 3
    assert first.recovery_timeout == 7

    first.record_success()
    all_stats = get_all_circuit_breaker_stats()
    assert set(all_stats) == {"reg"}
    assert all_stats["reg"]["successful_requests"] == 1
