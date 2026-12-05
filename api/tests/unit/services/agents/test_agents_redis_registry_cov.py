"""Unit tests for RedisAgentRegistry runtime tracking, stats parsing and failure handling."""

import json
from unittest.mock import MagicMock, patch

import pytest

from src.services.agents.redis_registry import RedisAgentRegistry


def _make_redis():
    redis = MagicMock()
    pipe = MagicMock()
    redis.pipeline.return_value = pipe
    return redis, pipe


def _registry(redis=None, pod_id="pod-a"):
    registry = RedisAgentRegistry(redis_client=redis, ttl=120)
    registry._pod_id = pod_id
    return registry


@pytest.fixture
def no_redis():
    registry = _registry()
    with patch.object(registry, "_get_redis", return_value=None):
        yield registry


@pytest.mark.unit
class TestGetRedis:
    def test_explicit_client_is_used(self):
        redis, _ = _make_redis()
        assert _registry(redis)._get_redis() is redis

    def test_falls_back_to_global_client(self):
        redis, _ = _make_redis()
        with patch("src.config.redis.get_redis", return_value=redis):
            assert _registry()._get_redis() is redis

    def test_global_client_error_returns_none(self):
        with patch("src.config.redis.get_redis", side_effect=ConnectionError("down")):
            assert _registry()._get_redis() is None


@pytest.mark.unit
class TestKeys:
    def test_runtime_and_pod_keys(self):
        registry = _registry()
        assert registry._runtime_key("t1", "bot", "r1") == "pod-a:t1:bot:r1"
        assert registry._pod_runtime_set_key() == f"{RedisAgentRegistry.KEY_PREFIX}:pod:pod-a:runtimes"


@pytest.mark.unit
class TestRegisterRuntime:
    def test_returns_false_without_redis(self, no_redis):
        assert no_redis.register_runtime("t1", "bot", "r1", {}) is False

    def test_stores_sanitised_runtime_payload(self):
        redis, pipe = _make_redis()
        registry = _registry(redis)

        ok = registry.register_runtime("t1", "bot", "r1", {"name": "bot", "api_key": "sk-123"}, {"type": "X"})

        assert ok is True
        runtime_key = "pod-a:t1:bot:r1"
        pipe.sadd.assert_any_call(RedisAgentRegistry.RUNTIME_SET_KEY, runtime_key)
        pipe.sadd.assert_any_call(registry._pod_runtime_set_key(), runtime_key)
        key, ttl, raw = pipe.setex.call_args.args
        assert key == registry._config_key(runtime_key)
        assert ttl == 120
        assert json.loads(raw) == {
            "pod_id": "pod-a",
            "tenant_id": "t1",
            "agent_name": "bot",
            "runtime_id": "r1",
            "config": {"name": "bot", "api_key": "[REDACTED]"},
            "metadata": {"type": "X"},
        }
        pipe.execute.assert_called_once()

    def test_metadata_defaults_to_empty_dict(self):
        redis, pipe = _make_redis()
        assert _registry(redis).register_runtime("t1", "bot", "r1", {}) is True
        assert json.loads(pipe.setex.call_args.args[2])["metadata"] == {}

    def test_pipeline_error_returns_false(self):
        redis, pipe = _make_redis()
        pipe.execute.side_effect = RuntimeError("pipeline broke")
        assert _registry(redis).register_runtime("t1", "bot", "r1", {}) is False


@pytest.mark.unit
class TestUnregisterRuntime:
    MEMBERS = {"pod-a:t1:bot:r1", "pod-a:t1:bot:r2", "pod-a:t1:other:r1", "pod-a:t2:bot:r1"}

    def test_returns_false_without_redis(self, no_redis):
        assert no_redis.unregister_runtime("t1", "bot") is False

    def test_removes_single_runtime(self):
        redis, pipe = _make_redis()
        redis.smembers.return_value = set(self.MEMBERS)
        registry = _registry(redis)

        assert registry.unregister_runtime("t1", "bot", "r2") is True

        redis.smembers.assert_called_once_with(registry._pod_runtime_set_key())
        key = "pod-a:t1:bot:r2"
        pipe.srem.assert_any_call(RedisAgentRegistry.RUNTIME_SET_KEY, key)
        pipe.srem.assert_any_call(registry._pod_runtime_set_key(), key)
        assert pipe.srem.call_count == 2
        deleted = {call.args[0] for call in pipe.delete.call_args_list}
        assert deleted == {registry._config_key(key), registry._stats_key(key)}
        pipe.execute.assert_called_once()

    def test_removes_all_runtimes_for_agent_when_runtime_id_omitted(self):
        redis, pipe = _make_redis()
        redis.smembers.return_value = set(self.MEMBERS)
        registry = _registry(redis)

        assert registry.unregister_runtime("t1", "bot") is True

        removed = {call.args[1] for call in pipe.srem.call_args_list}
        assert removed == {"pod-a:t1:bot:r1", "pod-a:t1:bot:r2"}

    def test_returns_false_when_nothing_matches(self):
        redis, pipe = _make_redis()
        redis.smembers.return_value = None
        assert _registry(redis).unregister_runtime("t1", "bot", "r9") is False
        redis.pipeline.assert_not_called()
        pipe.execute.assert_not_called()

    def test_redis_error_returns_false(self):
        redis, _ = _make_redis()
        redis.smembers.side_effect = RuntimeError("down")
        assert _registry(redis).unregister_runtime("t1", "bot") is False


@pytest.mark.unit
class TestErrorHandling:
    """Every public operation degrades to a safe default when Redis raises."""

    def test_unregister_error(self):
        redis, pipe = _make_redis()
        pipe.execute.side_effect = RuntimeError("down")
        assert _registry(redis).unregister("bot") is False

    def test_get_config_error(self):
        redis, _ = _make_redis()
        redis.get.side_effect = RuntimeError("down")
        assert _registry(redis).get_config("bot") is None

    def test_get_config_invalid_json(self):
        redis, _ = _make_redis()
        redis.get.return_value = "{not json"
        assert _registry(redis).get_config("bot") is None

    def test_list_agents_error(self):
        redis, _ = _make_redis()
        redis.smembers.side_effect = RuntimeError("down")
        assert _registry(redis).list_agents() == []

    def test_exists_error(self):
        redis, _ = _make_redis()
        redis.sismember.side_effect = RuntimeError("down")
        assert _registry(redis).exists("bot") is False

    def test_update_stats_error(self):
        redis, pipe = _make_redis()
        pipe.execute.side_effect = RuntimeError("down")
        assert _registry(redis).update_stats("bot", {"requests": 1}) is False

    def test_refresh_ttl_error(self):
        redis, pipe = _make_redis()
        pipe.execute.side_effect = RuntimeError("down")
        assert _registry(redis).refresh_ttl("bot") is False

    def test_refresh_ttl_without_redis(self, no_redis):
        assert no_redis.refresh_ttl("bot") is False

    def test_clear_error(self):
        redis, pipe = _make_redis()
        redis.smembers.return_value = {"bot"}
        pipe.execute.side_effect = RuntimeError("down")
        assert _registry(redis).clear() is False


@pytest.mark.unit
class TestGetStats:
    def test_returns_empty_without_redis(self, no_redis):
        assert no_redis.get_stats("bot") == {}

    def test_returns_empty_when_no_stats_stored(self):
        redis, _ = _make_redis()
        redis.hgetall.return_value = {}
        registry = _registry(redis)
        assert registry.get_stats("bot") == {}
        redis.hgetall.assert_called_once_with(registry._stats_key("bot"))

    def test_parses_json_values_and_keeps_raw_strings(self):
        redis, _ = _make_redis()
        redis.hgetall.return_value = {
            "requests": "12.5",
            "last_model": '"gpt-4o"',
            "tags": '["a", "b"]',
            "status": "not json",
            "blob": None,
        }
        assert _registry(redis).get_stats("bot") == {
            "requests": 12.5,
            "last_model": "gpt-4o",
            "tags": ["a", "b"],
            "status": "not json",
            "blob": None,
        }

    def test_redis_error_returns_empty(self):
        redis, _ = _make_redis()
        redis.hgetall.side_effect = RuntimeError("down")
        assert _registry(redis).get_stats("bot") == {}
