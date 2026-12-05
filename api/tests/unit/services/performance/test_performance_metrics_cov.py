"""Unit tests for src/services/performance/metrics.py."""

import pytest

from src.services.performance import metrics as m
from src.services.performance.metrics import (
    MetricsCollector,
    PrometheusMiddleware,
    get_metrics_collector,
    track_llm_request,
    track_request_duration,
)


def _sample(name, labels=None):
    return m._registry.get_sample_value(name, labels or {}) or 0.0


def test_normalize_path_replaces_uuid_and_numeric_ids():
    path = "/api/v1/agents/123e4567-e89b-12d3-a456-426614174000/runs/42"
    assert m._normalize_path(path) == "/api/v1/agents/{uuid}/runs/{id}"
    assert m._normalize_path("/health") == "/health"


def test_register_helpers_return_existing_or_default_metrics():
    collector = MetricsCollector()
    assert collector.register_counter("cache_hits_total", "d") is m._CACHE_HITS
    assert collector.register_counter("unknown", "d") is m._DB_QUERIES
    assert collector.register_gauge("db_pool_checked_out", "d") is m._DB_POOL_CHECKED_OUT
    assert collector.register_gauge("unknown", "d") is m._DB_POOL_SIZE
    assert collector.register_histogram("unknown", "d", buckets=[1.0]) is m._LLM_DURATION


def test_inc_counter_and_set_gauge_update_registry():
    collector = MetricsCollector()
    before = _sample("cache_hits_total")
    collector.inc_counter("cache_hits_total", 3)
    collector.inc_counter("does_not_exist")
    assert _sample("cache_hits_total") == before + 3

    collector.set_gauge("db_pool_size", 17)
    collector.set_gauge("does_not_exist", 1)
    assert _sample("db_pool_size") == 17


def test_observe_histogram_uses_registered_histogram(monkeypatch):
    collector = MetricsCollector()
    collector.observe_histogram("not_registered", 1.0)  # silently ignored

    observed = []

    class FakeHistogram:
        def observe(self, value):
            observed.append(value)

    monkeypatch.setitem(m._HISTOGRAMS, "fake_hist", FakeHistogram())
    collector.observe_histogram("fake_hist", 2.5)
    assert observed == [2.5]
    assert collector.get_metric("fake_hist") is m._HISTOGRAMS["fake_hist"]


def test_get_metric_lookup():
    collector = MetricsCollector()
    assert collector.get_metric("llm_tokens_total") is m._LLM_TOKENS
    assert collector.get_metric("circuit_breaker_state") is m._CIRCUIT_BREAKER_STATE
    assert collector.get_metric("nope") is None


def test_collect_all_and_prometheus_format():
    collector = MetricsCollector()
    collector.inc_counter("db_queries_total", 2)
    collector.set_gauge("db_pool_checked_out", 4)
    m._LLM_DURATION.labels(provider="p-collect", model="m-collect").observe(1.5)

    summary = collector.collect_all()
    assert summary["db_queries"]["type"] == "counter"
    assert summary["db_queries"]["value"] >= 2
    assert summary["db_pool_checked_out"] == {"type": "gauge", "value": 4}
    hist = summary["llm_request_duration_seconds"]
    assert hist["type"] == "histogram"
    assert hist["count"] >= 1
    assert hist["sum"] >= 1.5

    text = collector.to_prometheus_format()
    assert "# TYPE db_queries_total counter" in text
    assert "db_pool_checked_out 4.0" in text


def test_get_metrics_collector_is_lazy_singleton(monkeypatch):
    monkeypatch.setattr(m, "_metrics_collector", None)
    first = get_metrics_collector()
    assert isinstance(first, MetricsCollector)
    assert get_metrics_collector() is first


async def test_middleware_records_labeled_http_metrics():
    sent = []

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 201})
        await send({"type": "http.response.body", "body": b""})

    async def send(message):
        sent.append(message)

    labels = {"method": "POST", "endpoint": "/cov-items/{id}", "status_code": "201"}
    before = _sample("http_requests_total", labels)
    await PrometheusMiddleware(app)({"type": "http", "method": "POST", "path": "/cov-items/77"}, None, send)

    assert [msg["type"] for msg in sent] == ["http.response.start", "http.response.body"]
    assert _sample("http_requests_total", labels) == before + 1
    assert _sample("http_request_duration_seconds_count", labels) >= 1


async def test_middleware_records_500_when_app_raises():
    async def app(scope, receive, send):
        raise RuntimeError("handler crashed")

    async def send(message):
        raise AssertionError("send should not be called")

    labels = {"method": "GET", "endpoint": "/cov-crash", "status_code": "500"}
    before = _sample("http_requests_total", labels)
    with pytest.raises(RuntimeError, match="handler crashed"):
        await PrometheusMiddleware(app)({"type": "http", "method": "GET", "path": "/cov-crash"}, None, send)
    assert _sample("http_requests_total", labels) == before + 1


async def test_middleware_passes_through_non_http_scopes():
    seen = []

    async def app(scope, receive, send):
        seen.append(scope["type"])

    labels = {"method": "unknown", "endpoint": "unknown", "status_code": "500"}
    before = _sample("http_requests_total", labels)
    await PrometheusMiddleware(app)({"type": "lifespan"}, None, None)
    assert seen == ["lifespan"]
    assert _sample("http_requests_total", labels) == before


async def test_track_request_duration_preserves_behaviour():
    @track_request_duration
    async def async_handler(x):
        return x * 2

    @track_request_duration
    def sync_handler(x):
        return x + 1

    assert async_handler.__name__ == "async_handler"
    assert await async_handler(2) == 4
    assert sync_handler.__name__ == "sync_handler"
    assert sync_handler(2) == 3


async def test_track_llm_request_counts_async_and_sync_calls():
    labels = {"provider": "cov-provider", "model": "cov-model"}

    @track_llm_request("cov-provider", "cov-model")
    async def async_call():
        return "async"

    @track_llm_request("cov-provider", "cov-model")
    def sync_call(fail=False):
        if fail:
            raise ValueError("llm down")
        return "sync"

    before = _sample("llm_requests_total", labels)
    before_obs = _sample("llm_request_duration_seconds_count", labels)
    assert await async_call() == "async"
    assert sync_call() == "sync"
    with pytest.raises(ValueError, match="llm down"):
        sync_call(fail=True)

    assert _sample("llm_requests_total", labels) == before + 3
    # duration is observed even when the call fails
    assert _sample("llm_request_duration_seconds_count", labels) == before_obs + 3
