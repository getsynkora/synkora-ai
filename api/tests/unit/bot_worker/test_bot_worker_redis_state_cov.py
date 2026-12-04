"""Coverage tests for src/bot_worker/redis_state.py."""

import json
from unittest.mock import MagicMock, patch

import pytest

from src.bot_worker.redis_state import BotEvent, BotEventType, BotRedisState, BotType, WorkerInfo

NOW = 1_700_000_000.0


@pytest.fixture
def redis_client():
    return MagicMock()


@pytest.fixture
def state(redis_client):
    return BotRedisState(redis_client)


@pytest.fixture
def frozen_time():
    with patch("src.bot_worker.redis_state.time.time", return_value=NOW):
        yield NOW


class TestBotEvent:
    def test_to_dict(self):
        event = BotEvent(BotEventType.ACTIVATE, "b1", BotType.SLACK, 1.5, {"k": "v"})

        assert event.to_dict() == {
            "type": "activate",
            "bot_id": "b1",
            "bot_type": "slack",
            "timestamp": 1.5,
            "metadata": '{"k": "v"}',
        }

    def test_to_dict_without_metadata(self):
        assert BotEvent(BotEventType.RESTART, "b1", BotType.TELEGRAM, 1.0).to_dict()["metadata"] == "{}"

    def test_from_dict_str_values(self):
        event = BotEvent.from_dict(
            {"type": "deactivate", "bot_id": "b2", "bot_type": "telegram", "timestamp": "2.5", "metadata": '{"a": 1}'}
        )

        assert event == BotEvent(BotEventType.DEACTIVATE, "b2", BotType.TELEGRAM, 2.5, {"a": 1})

    def test_from_dict_bytes_values(self):
        event = BotEvent.from_dict(
            {"type": b"activate", "bot_id": b"b3", "bot_type": b"whatsapp", "timestamp": b"3", "metadata": b'{"x": 2}'}
        )

        assert event == BotEvent(BotEventType.ACTIVATE, "b3", BotType.WHATSAPP, 3.0, {"x": 2})

    def test_from_dict_dict_metadata_and_default(self):
        base = {"type": "activate", "bot_id": "b", "bot_type": "slack", "timestamp": 1}

        assert BotEvent.from_dict({**base, "metadata": {"already": "dict"}}).metadata == {"already": "dict"}
        assert BotEvent.from_dict(base).metadata == {}


class TestWorkerInfo:
    def test_to_dict(self):
        info = WorkerInfo("w1", 10, 2, 1.0, 2.0, "host")

        assert info.to_dict() == {
            "worker_id": "w1",
            "capacity": 10,
            "active_bots": 2,
            "started_at": 1.0,
            "last_heartbeat": 2.0,
            "host": "host",
        }

    def test_from_dict_missing_fields_returns_none(self):
        assert WorkerInfo.from_dict({"worker_id": "w1"}) is None

    def test_from_dict_converts_types(self):
        info = WorkerInfo.from_dict(
            {"worker_id": "w1", "capacity": "5", "active_bots": "1", "started_at": "1.5", "last_heartbeat": "2.5"}
        )

        assert info == WorkerInfo("w1", 5, 1, 1.5, 2.5, None)


class TestWorkerManagement:
    def test_register_worker(self, state, redis_client, frozen_time):
        state.register_worker("w1", 50, host="h1")

        redis_client.hset.assert_called_once_with(
            "bot_worker:info:w1",
            mapping={
                "worker_id": "w1",
                "capacity": "50",
                "active_bots": "0",
                "started_at": str(NOW),
                "last_heartbeat": str(NOW),
                "host": "h1",
            },
        )
        redis_client.zadd.assert_called_once_with("bot_worker:heartbeats", {"w1": NOW})

    def test_register_worker_without_host_stores_empty(self, state, redis_client, frozen_time):
        state.register_worker("w1", 1)

        assert redis_client.hset.call_args.kwargs["mapping"]["host"] == ""

    def test_unregister_worker(self, state, redis_client):
        state.unregister_worker("w1")

        redis_client.delete.assert_called_once_with("bot_worker:info:w1")
        redis_client.zrem.assert_called_once_with("bot_worker:heartbeats", "w1")

    def test_send_heartbeat(self, state, redis_client, frozen_time):
        state.send_heartbeat("w1", 7)

        redis_client.zadd.assert_called_once_with("bot_worker:heartbeats", {"w1": NOW})
        redis_client.hset.assert_called_once_with(
            "bot_worker:info:w1", mapping={"last_heartbeat": str(NOW), "active_bots": "7"}
        )

    def test_get_worker_info_missing(self, state, redis_client):
        redis_client.hgetall.return_value = {}

        assert state.get_worker_info("w1") is None
        redis_client.hgetall.assert_called_once_with("bot_worker:info:w1")

    def test_get_worker_info_found(self, state, redis_client):
        redis_client.hgetall.return_value = {
            "capacity": "10",
            "active_bots": "3",
            "started_at": "1",
            "last_heartbeat": "2",
            "host": "h",
        }

        assert state.get_worker_info("w9") == WorkerInfo("w9", 10, 3, 1.0, 2.0, "h")

    def test_get_all_workers_skips_missing(self, state, redis_client):
        redis_client.zrange.return_value = ["w1", "gone"]
        full = {"capacity": "10", "active_bots": "0", "started_at": "1", "last_heartbeat": "2"}
        redis_client.hgetall.side_effect = lambda key: dict(full) if key.endswith("w1") else {}

        workers = state.get_all_workers()

        redis_client.zrange.assert_called_once_with("bot_worker:heartbeats", 0, -1)
        assert [w.worker_id for w in workers] == ["w1"]

    def test_get_healthy_workers(self, state, redis_client, frozen_time):
        redis_client.zrangebyscore.return_value = ["w1"]

        assert state.get_healthy_workers(timeout=20) == ["w1"]
        redis_client.zrangebyscore.assert_called_once_with("bot_worker:heartbeats", NOW - 20, "+inf")

    def test_get_dead_workers(self, state, redis_client, frozen_time):
        redis_client.zrangebyscore.return_value = ["w2"]

        assert state.get_dead_workers() == ["w2"]
        redis_client.zrangebyscore.assert_called_once_with("bot_worker:heartbeats", "-inf", NOW - 30)


class TestAssignments:
    def test_try_claim_bot_lock(self, state, redis_client):
        redis_client.set.return_value = True
        assert state.try_claim_bot_lock("b1", "w1", ttl_seconds=15) is True
        redis_client.set.assert_called_once_with("bot_worker:claim_lock:b1", "w1", nx=True, ex=15)

        redis_client.set.return_value = None
        assert state.try_claim_bot_lock("b1", "w2") is False

    def test_release_bot_lock(self, state, redis_client):
        state.release_bot_lock("b1")

        redis_client.delete.assert_called_once_with("bot_worker:claim_lock:b1")

    def test_assign_bot(self, state, redis_client):
        state.assign_bot("b1", "w1", BotType.SLACK)

        key, bot_id, payload = redis_client.hset.call_args.args
        assert (key, bot_id) == ("bot_worker:assignments", "b1")
        assert json.loads(payload) == {"worker_id": "w1", "bot_type": "slack"}

    def test_unassign_bot(self, state, redis_client):
        state.unassign_bot("b1")

        redis_client.hdel.assert_called_once_with("bot_worker:assignments", "b1")

    def test_get_bot_assignment(self, state, redis_client):
        redis_client.hget.return_value = None
        assert state.get_bot_assignment("b1") is None

        redis_client.hget.return_value = json.dumps({"worker_id": "w1", "bot_type": "telegram"})
        assert state.get_bot_assignment("b1") == ("w1", BotType.TELEGRAM)

    def test_get_bots_for_worker(self, state, redis_client):
        redis_client.hgetall.return_value = {
            "b1": json.dumps({"worker_id": "w1", "bot_type": "slack"}),
            "b2": json.dumps({"worker_id": "w2", "bot_type": "slack"}),
            "b3": json.dumps({"worker_id": "w1", "bot_type": "whatsapp"}),
        }

        assert state.get_bots_for_worker("w1") == [("b1", BotType.SLACK), ("b3", BotType.WHATSAPP)]

    def test_get_all_assigned_bot_ids(self, state, redis_client):
        redis_client.hkeys.return_value = ("b1", "b2")

        assert state.get_all_assigned_bot_ids() == ["b1", "b2"]


class TestEvents:
    def test_publish_bot_event(self, state, redis_client):
        redis_client.xadd.return_value = "1-0"
        event = BotEvent(BotEventType.ACTIVATE, "b1", BotType.SLACK, 1.0)

        assert state.publish_bot_event(event) == "1-0"
        redis_client.xadd.assert_called_once_with("bot_worker:events", event.to_dict())

    def test_read_bot_events_parses_and_skips_bad(self, state, redis_client):
        good = {"type": "activate", "bot_id": "b1", "bot_type": "slack", "timestamp": "1", "metadata": "{}"}
        bad = {"type": "bogus", "bot_id": "b2", "bot_type": "slack", "timestamp": "1"}
        redis_client.xread.return_value = [("bot_worker:events", [("1-0", good), ("2-0", bad)])]

        events = state.read_bot_events(last_id="0-5", count=10, block=100)

        redis_client.xread.assert_called_once_with({"bot_worker:events": "0-5"}, count=10, block=100)
        assert len(events) == 1
        assert events[0][0] == "1-0"
        assert events[0][1].bot_id == "b1"

    def test_read_bot_events_empty(self, state, redis_client):
        redis_client.xread.return_value = None

        assert state.read_bot_events() == []

    def test_get_latest_event_id(self, state, redis_client):
        redis_client.xrevrange.return_value = [("5-1", {})]
        assert state.get_latest_event_id() == "5-1"
        redis_client.xrevrange.assert_called_with("bot_worker:events", "+", "-", count=1)

        redis_client.xrevrange.return_value = [(b"6-0", {})]
        assert state.get_latest_event_id() == "6-0"

        redis_client.xrevrange.return_value = []
        assert state.get_latest_event_id() == "0"

    def test_trim_bot_events(self, state, redis_client):
        state.trim_bot_events(max_len=5)

        redis_client.xtrim.assert_called_once_with("bot_worker:events", maxlen=5, approximate=True)


class TestCommandsAndUtility:
    def test_send_worker_command(self, state, redis_client):
        redis_client.publish.return_value = 2

        assert state.send_worker_command("w1", {"action": "stop"}) == 2
        redis_client.publish.assert_called_once_with("bot_worker:commands:w1", '{"action": "stop"}')

    def test_subscribe_to_commands(self, state, redis_client):
        pubsub = state.subscribe_to_commands("w1")

        assert pubsub is redis_client.pubsub.return_value
        pubsub.subscribe.assert_called_once_with("bot_worker:commands:w1")

    def test_clear_all_state_with_keys(self, state, redis_client):
        redis_client.keys.return_value = ["bot_worker:a", "bot_worker:b"]

        state.clear_all_state()

        redis_client.keys.assert_called_once_with("bot_worker:*")
        redis_client.delete.assert_called_once_with("bot_worker:a", "bot_worker:b")

    def test_clear_all_state_no_keys(self, state, redis_client):
        redis_client.keys.return_value = []

        state.clear_all_state()

        redis_client.delete.assert_not_called()
