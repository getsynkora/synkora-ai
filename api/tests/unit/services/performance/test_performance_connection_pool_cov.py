"""Unit tests for src/services/performance/connection_pool.py."""

from queue import Empty
from unittest.mock import MagicMock, patch

import pytest

from src.models.knowledge_base import VectorDBProvider
from src.services.performance import connection_pool as pool_mod
from src.services.performance.connection_pool import (
    CircuitOpenError,
    PooledConnection,
    PoolStats,
    VectorDBConnectionPool,
    close_vector_db_pool,
    get_vector_db_pool,
)

FACTORY = "src.services.knowledge_base.providers.vector_db_factory.VectorDBProviderFactory.create"
CONFIG = {"url": "http://qdrant", "api_key": "secret"}


def _provider(healthy=True):
    provider = MagicMock()
    provider.health_check.return_value = healthy
    return provider


@pytest.fixture
def pool():
    return VectorDBConnectionPool(pool_size=1, circuit_failure_threshold=2, circuit_recovery_timeout=30.0)


def _key(pool):
    return pool._get_config_key(VectorDBProvider.QDRANT, CONFIG)


def test_pooled_connection_mark_used():
    conn = PooledConnection(provider=object(), last_used=0.0)
    conn.mark_used()
    conn.mark_used()
    assert conn.use_count == 2
    assert conn.last_used > 0.0


def test_config_key_hides_secrets_and_separates_credentials(pool):
    key = _key(pool)
    assert key.startswith("QDRANT:")
    assert "secret" not in key
    assert key == pool._get_config_key(VectorDBProvider.QDRANT, dict(CONFIG))
    assert key != pool._get_config_key(VectorDBProvider.QDRANT, {**CONFIG, "api_key": "other"})
    assert key != pool._get_config_key(VectorDBProvider.PINECONE, CONFIG)


def test_is_connection_valid_checks_age_idle_and_health(pool):
    assert pool._is_connection_valid(PooledConnection(provider=_provider())) is True
    assert pool._is_connection_valid(PooledConnection(provider=_provider(), created_at=0.0)) is False
    assert pool._is_connection_valid(PooledConnection(provider=_provider(), last_used=0.0)) is False
    assert pool._is_connection_valid(PooledConnection(provider=_provider(healthy=False))) is False
    broken = _provider()
    broken.health_check.side_effect = RuntimeError("down")
    assert pool._is_connection_valid(PooledConnection(provider=broken)) is False


def test_get_connection_creates_then_reuses(pool):
    provider = _provider()
    with patch(FACTORY, return_value=provider) as create:
        with pool.get_connection(VectorDBProvider.QDRANT, CONFIG) as conn:
            assert conn is provider
            assert pool._active[_key(pool)] == 1
        with pool.get_connection(VectorDBProvider.QDRANT, CONFIG) as conn:
            assert conn is provider

    create.assert_called_once_with(VectorDBProvider.QDRANT, CONFIG)
    provider.connect.assert_called_once_with()
    stats = pool.get_stats()[_key(pool)]
    assert stats.total_requests == 2
    assert stats.cache_misses == 1
    assert stats.cache_hits == 1
    assert stats.total_connections == 1
    assert pool._active[_key(pool)] == 0
    assert pool.get_circuit_breaker_stats()[_key(pool)]["successful_requests"] == 2


def test_invalid_pooled_connection_is_discarded(pool):
    stale = _provider()
    stale.disconnect.side_effect = RuntimeError("already closed")
    pool._pools[_key(pool)].put_nowait(PooledConnection(provider=stale, created_at=0.0))
    fresh = _provider()

    with patch(FACTORY, return_value=fresh), pool.get_connection(VectorDBProvider.QDRANT, CONFIG) as conn:
        assert conn is fresh

    stale.disconnect.assert_called_once_with()
    assert pool.get_stats(_key(pool))[_key(pool)].cache_misses == 1


def test_error_inside_block_disconnects_and_records_failure(pool):
    provider = _provider()
    provider.disconnect.side_effect = RuntimeError("disconnect failed")
    with (
        patch(FACTORY, return_value=provider),
        pytest.raises(ValueError, match="query failed"),
        pool.get_connection(VectorDBProvider.QDRANT, CONFIG),
    ):
        raise ValueError("query failed")

    provider.disconnect.assert_called_once_with()
    key = _key(pool)
    assert pool._pools[key].empty()
    assert pool.get_stats()[key].errors == 1
    assert pool.get_circuit_breaker_stats(key)[key]["failed_requests"] == 1
    assert pool._active[key] == 0


def test_circuit_opens_after_repeated_failures(pool):
    with patch(FACTORY, side_effect=ConnectionError("nope")):
        for _ in range(2):
            with pytest.raises(ConnectionError), pool.get_connection(VectorDBProvider.QDRANT, CONFIG):
                pass

        with pytest.raises(CircuitOpenError) as info, pool.get_connection(VectorDBProvider.QDRANT, CONFIG):
            pass

    assert info.value.circuit_name == "vectordb:QDRANT"
    assert 0 < info.value.retry_after <= 30
    assert pool.get_stats()[_key(pool)].errors == 3


def test_circuit_open_error_raised_by_caller_is_not_counted_as_failure(pool):
    provider = _provider()
    with (
        patch(FACTORY, return_value=provider),
        pytest.raises(CircuitOpenError),
        pool.get_connection(VectorDBProvider.QDRANT, CONFIG),
    ):
        raise CircuitOpenError("nested", 1.0)

    key = _key(pool)
    assert pool.get_circuit_breaker_stats(key)[key]["failed_requests"] == 0
    assert pool.get_stats()[key].errors == 0
    # connection is still healthy, so it goes back to the pool
    assert pool._pools[key].qsize() == 1


def test_full_pool_closes_extra_connection(pool):
    first, second = _provider(), _provider()
    with patch(FACTORY, side_effect=[first, second]):
        with pool.get_connection(VectorDBProvider.QDRANT, CONFIG) as outer:
            with pool.get_connection(VectorDBProvider.QDRANT, CONFIG) as inner:
                assert outer is first
                assert inner is second
            assert pool._pools[_key(pool)].qsize() == 1

    first.disconnect.assert_called_once_with()
    second.disconnect.assert_not_called()


def test_error_returning_connection_closes_it(pool):
    provider = _provider()
    provider.disconnect.side_effect = RuntimeError("close failed")
    fake_queue = MagicMock()
    fake_queue.get_nowait.side_effect = Empty
    fake_queue.full.return_value = False
    fake_queue.put_nowait.side_effect = RuntimeError("queue broken")
    pool._pools[_key(pool)] = fake_queue

    with patch(FACTORY, return_value=provider), pool.get_connection(VectorDBProvider.QDRANT, CONFIG) as conn:
        assert conn is provider

    fake_queue.put_nowait.assert_called_once()
    provider.disconnect.assert_called_once_with()


def test_stats_accessors_for_unknown_key(pool):
    assert pool.get_stats("missing") == {"missing": PoolStats()}
    assert pool.get_stats() == {}
    assert pool.get_circuit_breaker_stats("missing") == {"missing": {"state": "none"}}
    assert pool.get_circuit_breaker_stats() == {}


def test_clear_pool_and_close_disconnect_everything():
    pool = VectorDBConnectionPool(pool_size=2)
    good, bad = _provider(), _provider()
    bad.disconnect.side_effect = RuntimeError("fail")
    pool._pools["a"].put_nowait(PooledConnection(provider=good))
    pool._pools["b"].put_nowait(PooledConnection(provider=bad))

    pool.clear_pool("a")
    good.disconnect.assert_called_once_with()
    bad.disconnect.assert_not_called()
    assert pool._pools["a"].empty()

    pool.clear_pool("unknown-key")
    pool.close()
    bad.disconnect.assert_called_once_with()
    assert pool._pools["b"].empty()


def test_global_pool_singleton_lifecycle(monkeypatch):
    monkeypatch.setattr(pool_mod, "_vector_db_pool", None)
    close_vector_db_pool()  # nothing to close
    assert pool_mod._vector_db_pool is None

    first = get_vector_db_pool()
    assert isinstance(first, VectorDBConnectionPool)
    assert get_vector_db_pool() is first

    provider = _provider()
    first._pools["k"].put_nowait(PooledConnection(provider=provider))
    close_vector_db_pool()
    provider.disconnect.assert_called_once_with()
    assert pool_mod._vector_db_pool is None
