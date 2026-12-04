"""Unit tests for WorkerRegistry (worker health/capacity view over BotRedisState)."""

from unittest.mock import MagicMock, patch

import pytest

import src.services.bot_worker.worker_registry as mod
from src.bot_worker.redis_state import BotType, WorkerInfo
from src.services.bot_worker.worker_registry import WorkerRegistry, WorkerStatus

NOW = 1_000_000.0


def _info(worker_id, capacity, active, age, host=None):
    return WorkerInfo(
        worker_id=worker_id,
        capacity=capacity,
        active_bots=active,
        started_at=NOW - 500,
        last_heartbeat=NOW - age,
        host=host,
    )


@pytest.fixture
def state():
    with patch.object(mod, "BotRedisState") as cls, patch.object(mod.time, "time", return_value=NOW):
        yield cls.return_value


@pytest.fixture
def registry(state):
    return WorkerRegistry(MagicMock(), heartbeat_timeout=30)


def test_worker_status_to_dict_rounds_utilization():
    status = WorkerStatus("w1", 3, 1, 1.0, 2.0, True, 33.333333, host="h")
    assert status.to_dict() == {
        "worker_id": "w1",
        "capacity": 3,
        "active_bots": 1,
        "started_at": 1.0,
        "last_heartbeat": 2.0,
        "is_healthy": True,
        "utilization_percent": 33.33,
        "host": "h",
    }


def test_get_all_workers_computes_health_and_utilization(registry, state):
    state.get_all_workers.return_value = [
        _info("w1", 100, 25, age=5, host="h1"),
        _info("w2", 100, 50, age=30),
        _info("w3", 0, 0, age=1),
    ]

    workers = registry.get_all_workers()

    assert [(w.worker_id, w.is_healthy, w.utilization_percent, w.host) for w in workers] == [
        ("w1", True, 25.0, "h1"),
        ("w2", False, 50.0, None),
        ("w3", True, 0, None),
    ]


def test_get_worker(registry, state):
    state.get_worker_info.return_value = _info("w1", 10, 4, age=29, host="h1")
    status = registry.get_worker("w1")
    state.get_worker_info.assert_called_once_with("w1")
    assert status == WorkerStatus("w1", 10, 4, NOW - 500, NOW - 29, True, 40.0, host="h1")


def test_get_worker_zero_capacity_and_stale(registry, state):
    state.get_worker_info.return_value = _info("w1", 0, 0, age=99)
    status = registry.get_worker("w1")
    assert status.is_healthy is False
    assert status.utilization_percent == 0


def test_get_worker_missing(registry, state):
    state.get_worker_info.return_value = None
    assert registry.get_worker("nope") is None


def test_get_healthy_worker_count(registry, state):
    state.get_healthy_workers.return_value = ["w1", "w2"]
    assert registry.get_healthy_worker_count() == 2
    state.get_healthy_workers.assert_called_once_with(30)


def test_get_total_capacity_counts_only_healthy(registry, state):
    state.get_all_workers.return_value = [
        _info("w1", 100, 25, age=5),
        _info("w2", 50, 10, age=1),
        _info("dead", 1000, 900, age=300),
    ]
    assert registry.get_total_capacity() == {
        "total_capacity": 150,
        "active_bots": 35,
        "available_capacity": 115,
        "healthy_workers": 2,
        "total_workers": 3,
    }


def test_get_bots_for_worker(registry, state):
    state.get_bots_for_worker.return_value = [("b1", BotType.SLACK), ("b2", BotType.TELEGRAM)]
    assert registry.get_bots_for_worker("w1") == [
        {"bot_id": "b1", "bot_type": "slack"},
        {"bot_id": "b2", "bot_type": "telegram"},
    ]
    state.get_bots_for_worker.assert_called_once_with("w1")


def test_cleanup_dead_workers(registry, state):
    state.get_dead_workers.return_value = ["w8", "w9"]
    assert registry.cleanup_dead_workers() == ["w8", "w9"]
    state.get_dead_workers.assert_called_once_with(30)
    assert [c.args[0] for c in state.unregister_worker.call_args_list] == ["w8", "w9"]
