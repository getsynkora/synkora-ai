"""Unit tests for the Redis-backed ExecutionRegistry using an in-memory fake Redis."""

import json
from unittest.mock import patch
from uuid import uuid4

import pytest

from src.services.agents import execution_registry as mod
from src.services.agents.execution_registry import ExecutionRegistry, execution_registry

pytestmark = pytest.mark.unit


class _FakePipeline:
    def __init__(self, redis: "_FakeRedis"):
        self._redis = redis
        self._ops: list = []

    def hset(self, key, mapping):
        self._ops.append(lambda: self._redis.hashes.setdefault(key, {}).update(mapping))

    def expire(self, key, ttl):
        self._ops.append(lambda: self._redis.ttls.__setitem__(key, ttl))

    def sadd(self, key, member):
        self._ops.append(lambda: self._redis.sets.setdefault(key, set()).add(member))

    def srem(self, key, member):
        self._ops.append(lambda: self._redis.sets.setdefault(key, set()).discard(member))

    def lpush(self, key, value):
        self._ops.append(lambda: self._redis.lists.setdefault(key, []).insert(0, value))

    def rpush(self, key, value):
        self._ops.append(lambda: self._redis.lists.setdefault(key, []).append(value))

    def ltrim(self, key, start, end):
        def _trim():
            self._redis.lists[key] = self._redis.lists.get(key, [])[start : end + 1]

        self._ops.append(_trim)

    def hgetall(self, key):
        self._ops.append(lambda: dict(self._redis.hashes.get(key, {})))

    async def execute(self):
        return [op() for op in self._ops]


class _FakeRedis:
    def __init__(self):
        self.hashes: dict[str, dict] = {}
        self.sets: dict[str, set] = {}
        self.lists: dict[str, list] = {}
        self.ttls: dict[str, int] = {}

    def pipeline(self):
        return _FakePipeline(self)

    async def hget(self, key, field):
        return self.hashes.get(key, {}).get(field)

    async def hgetall(self, key):
        return dict(self.hashes.get(key, {}))

    async def smembers(self, key):
        return set(self.sets.get(key, set()))

    async def lrange(self, key, start, end):
        items = self.lists.get(key, [])
        return items[start:] if end == -1 else items[start : end + 1]


@pytest.fixture
def redis():
    fake = _FakeRedis()
    with patch.object(mod, "get_redis_async", return_value=fake):
        yield fake


class TestRegister:
    async def test_register_stores_hash_and_marks_active(self, redis):
        tenant_id, agent_id, conv_id = uuid4(), uuid4(), uuid4()

        eid = await ExecutionRegistry.register(
            tenant_id,
            agent_id,
            "Helper",
            "slack",
            conversation_id=conv_id,
            trigger_detail="#general",
            message_preview="x" * 500,
        )

        key = f"exec:{tenant_id}:{eid}"
        data = redis.hashes[key]
        assert data["id"] == eid
        assert data["agent_id"] == str(agent_id)
        assert data["agent_name"] == "Helper"
        assert data["trigger_source"] == "slack"
        assert data["trigger_detail"] == "#general"
        assert data["conversation_id"] == str(conv_id)
        assert data["status"] == "running"
        assert len(data["message_preview"]) == 200
        assert data["tools_used"] == "[]"
        assert data["started_at"]
        assert redis.ttls[key] == 86400
        assert redis.sets[f"exec:active:{tenant_id}"] == {eid}

    async def test_register_uses_given_execution_id_and_blank_defaults(self, redis):
        eid = await ExecutionRegistry.register("t1", "a1", "Agent", "chat", execution_id="fixed-id")

        assert eid == "fixed-id"
        data = redis.hashes["exec:t1:fixed-id"]
        assert data["conversation_id"] == ""
        assert data["trigger_detail"] == ""
        assert data["message_preview"] == ""


class TestUpdateStatus:
    async def test_terminal_status_moves_execution_to_recent(self, redis):
        eid = await ExecutionRegistry.register("t1", "a1", "Agent", "chat")

        await ExecutionRegistry.update_status("t1", eid, "error", error="e" * 600, total_tokens=42, cost=0.5)

        data = redis.hashes[f"exec:t1:{eid}"]
        assert data["status"] == "error"
        assert data["completed_at"]
        assert len(data["error"]) == 500
        assert data["total_tokens"] == "42"
        assert data["cost"] == "0.5"
        assert redis.sets["exec:active:t1"] == set()
        assert redis.lists["exec:recent:t1"] == [eid]
        assert redis.ttls["exec:recent:t1"] == 86400

    async def test_non_terminal_status_keeps_execution_active(self, redis):
        eid = await ExecutionRegistry.register("t1", "a1", "Agent", "chat")

        await ExecutionRegistry.update_status("t1", eid, "waiting")

        data = redis.hashes[f"exec:t1:{eid}"]
        assert data["status"] == "waiting"
        assert data["completed_at"] == ""
        assert data["total_tokens"] == "0"
        assert redis.sets["exec:active:t1"] == {eid}
        assert "exec:recent:t1" not in redis.lists

    async def test_recent_list_is_trimmed_to_max(self, redis):
        redis.lists["exec:recent:t1"] = [f"old-{i}" for i in range(mod._RECENT_MAX)]

        await ExecutionRegistry.update_status("t1", "new", "complete")

        recent = redis.lists["exec:recent:t1"]
        assert len(recent) == mod._RECENT_MAX
        assert recent[0] == "new"
        assert f"old-{mod._RECENT_MAX - 1}" not in recent


class TestRecordTool:
    async def test_tools_are_recorded_once_each(self, redis):
        eid = await ExecutionRegistry.register("t1", "a1", "Agent", "chat")

        await ExecutionRegistry.record_tool("t1", eid, "search")
        await ExecutionRegistry.record_tool("t1", eid, "search")
        await ExecutionRegistry.record_tool("t1", eid, "fetch")

        data = redis.hashes[f"exec:t1:{eid}"]
        assert json.loads(data["tools_used"]) == ["search", "fetch"]
        assert data["total_tools"] == "2"

    async def test_record_tool_when_no_existing_hash(self, redis):
        await ExecutionRegistry.record_tool("t1", "unknown", "search")

        data = redis.hashes["exec:t1:unknown"]
        assert json.loads(data["tools_used"]) == ["search"]
        assert data["total_tools"] == "1"


class TestEvents:
    async def test_append_and_get_events_round_trip(self, redis):
        with patch.object(mod.time, "time", return_value=123.0):
            await ExecutionRegistry.append_event("e1", {"type": "start"})
            await ExecutionRegistry.append_event("e1", {"type": "chunk", "content": "hi"})

        events = await ExecutionRegistry.get_events("e1")

        assert events == [
            {"type": "start", "_ts": 123.0},
            {"type": "chunk", "content": "hi", "_ts": 123.0},
        ]
        assert redis.ttls["exec:events:e1"] == 86400

    async def test_get_events_empty(self, redis):
        assert await ExecutionRegistry.get_events("nope") == []


class TestGetExecution:
    async def test_returns_none_when_missing(self, redis):
        assert await ExecutionRegistry.get_execution("t1", "missing") is None

    async def test_parses_numeric_and_json_fields(self, redis):
        eid = await ExecutionRegistry.register("t1", "a1", "Agent", "api")
        await ExecutionRegistry.record_tool("t1", eid, "search")
        await ExecutionRegistry.update_status("t1", eid, "complete", total_tokens=10, cost=1.25)

        data = await ExecutionRegistry.get_execution("t1", eid)

        assert data["tools_used"] == ["search"]
        assert data["total_tokens"] == 10
        assert data["total_tools"] == 1
        assert data["cost"] == 1.25
        assert data["status"] == "complete"

    async def test_defaults_when_fields_absent(self, redis):
        redis.hashes["exec:t1:bare"] = {"id": "bare"}

        data = await ExecutionRegistry.get_execution("t1", "bare")

        assert data == {"id": "bare", "tools_used": [], "total_tokens": 0, "total_tools": 0, "cost": 0.0}


class TestListActive:
    async def test_empty_when_no_active_ids(self, redis):
        assert await ExecutionRegistry.list_active("t1") == []

    async def test_lists_active_sorted_newest_first_and_skips_expired(self, redis):
        redis.sets["exec:active:t1"] = {"old", "new", "expired"}
        redis.hashes["exec:t1:old"] = {"id": "old", "started_at": "2024-01-01T00:00:00", "tools_used": '["a"]'}
        redis.hashes["exec:t1:new"] = {
            "id": "new",
            "started_at": "2024-06-01T00:00:00",
            "total_tokens": "7",
            "total_tools": "2",
            "cost": "0.25",
        }

        result = await ExecutionRegistry.list_active("t1")

        assert [e["id"] for e in result] == ["new", "old"]
        assert result[0]["total_tokens"] == 7
        assert result[0]["total_tools"] == 2
        assert result[0]["cost"] == 0.25
        assert result[0]["tools_used"] == []
        assert result[1]["tools_used"] == ["a"]


class TestListRecent:
    async def test_empty_when_no_recent_ids(self, redis):
        assert await ExecutionRegistry.list_recent("t1") == []

    async def test_respects_offset_and_limit_and_skips_expired(self, redis):
        redis.lists["exec:recent:t1"] = ["e0", "e1", "gone", "e3"]
        for eid in ("e0", "e1", "e3"):
            redis.hashes[f"exec:t1:{eid}"] = {"id": eid, "tools_used": '["x"]', "total_tokens": "3", "cost": "2"}

        result = await ExecutionRegistry.list_recent("t1", limit=3, offset=1)

        assert [e["id"] for e in result] == ["e1", "e3"]
        assert result[0]["tools_used"] == ["x"]
        assert result[0]["total_tokens"] == 3
        assert result[0]["total_tools"] == 0
        assert result[0]["cost"] == 2.0

    async def test_full_lifecycle_appears_in_recent(self, redis):
        eid = await execution_registry.register("t1", "a1", "Agent", "chat")
        await execution_registry.update_status("t1", eid, "cancelled")

        assert await execution_registry.list_active("t1") == []
        recent = await execution_registry.list_recent("t1")
        assert [e["id"] for e in recent] == [eid]
        assert recent[0]["status"] == "cancelled"
