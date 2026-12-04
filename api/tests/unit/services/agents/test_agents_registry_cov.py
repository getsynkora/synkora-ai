"""Unit tests for AgentRegistry capacity resolution, LRU eviction and Redis-sync failure branches."""

import asyncio
from unittest.mock import MagicMock, patch

import pytest

from src.services.agents import registry as registry_mod
from src.services.agents.registry import (
    DEFAULT_RUNTIME_ID,
    AgentRegistry,
    _get_redis_registry,
    _resolve_registry_capacity,
)

GET_REDIS_REGISTRY = "src.services.agents.registry._get_redis_registry"


def _agent(name: str) -> MagicMock:
    agent = MagicMock()
    agent.config.name = name
    agent.config.description = f"Agent {name}"
    agent.config.system_prompt = "prompt"
    agent.get_stats.return_value = {"requests": 1}
    return agent


@pytest.fixture
def redis_registry():
    """A mocked Redis registry wired into the module's lazy accessor."""
    mock = MagicMock()
    with patch(GET_REDIS_REGISTRY, return_value=mock):
        yield mock


@pytest.mark.unit
class TestResolveCapacity:
    def test_default_capacity(self, monkeypatch):
        monkeypatch.delenv("AGENT_REGISTRY_MAX_AGENTS", raising=False)
        assert _resolve_registry_capacity() == 256

    def test_env_override(self, monkeypatch):
        monkeypatch.setenv("AGENT_REGISTRY_MAX_AGENTS", "12")
        assert _resolve_registry_capacity() == 12
        assert AgentRegistry().max_agents == 12

    def test_invalid_value_falls_back_to_default(self, monkeypatch):
        monkeypatch.setenv("AGENT_REGISTRY_MAX_AGENTS", "lots")
        assert _resolve_registry_capacity() == 256

    def test_capacity_is_at_least_one(self, monkeypatch):
        monkeypatch.setenv("AGENT_REGISTRY_MAX_AGENTS", "-4")
        assert _resolve_registry_capacity() == 1


@pytest.mark.unit
class TestLazyRedisRegistry:
    def test_returns_global_redis_registry(self):
        sentinel = object()
        with patch("src.services.agents.redis_registry.get_redis_registry", return_value=sentinel):
            assert _get_redis_registry() is sentinel

    def test_returns_none_when_unavailable(self):
        with patch("src.services.agents.redis_registry.get_redis_registry", side_effect=RuntimeError("no redis")):
            assert _get_redis_registry() is None


@pytest.mark.unit
class TestLruEviction:
    def test_sync_context_unregisters_evicted_runtime_directly(self, redis_registry):
        registry = AgentRegistry(max_agents=2)
        registry.register(_agent("a"), tenant_id="t1")
        registry.register(_agent("b"), tenant_id="t1", runtime_id="r2")
        # touching "a" makes "b" the least recently used
        assert registry.get("a", "t1") is not None

        registry.register(_agent("c"), tenant_id="t1")

        assert len(registry) == 2
        assert registry.contains("b", "t1") is False
        assert registry.contains("a", "t1") is True
        assert registry.contains("c", "t1") is True
        assert registry.get_config("b", "t1", "r2") is None
        redis_registry.unregister_runtime.assert_called_once_with(tenant_id="t1", agent_name="b", runtime_id="r2")

    def test_eviction_tolerates_redis_failure(self, redis_registry):
        redis_registry.unregister_runtime.side_effect = RuntimeError("redis down")
        registry = AgentRegistry(max_agents=1)
        registry.register(_agent("a"))

        registry.register(_agent("b"))

        assert registry.list_agents() == ["b"]
        redis_registry.unregister_runtime.assert_called_once_with(
            tenant_id="", agent_name="a", runtime_id=DEFAULT_RUNTIME_ID
        )

    def test_eviction_without_redis_registry(self):
        with patch(GET_REDIS_REGISTRY, return_value=None):
            registry = AgentRegistry(max_agents=1)
            registry.register(_agent("a"))
            registry.register(_agent("b"))
        assert registry.list_agents() == ["b"]

    async def test_async_context_offloads_redis_unregister_to_executor(self, redis_registry):
        registry = AgentRegistry(max_agents=1)
        registry.register(_agent("a"), tenant_id="t1")
        loop = asyncio.get_running_loop()

        with patch.object(loop, "run_in_executor") as run_in_executor:
            registry.register(_agent("b"), tenant_id="t1")

        assert registry.list_agents() == ["b"]
        # Nothing ran inline on the event loop ...
        redis_registry.unregister_runtime.assert_not_called()
        executor, offloaded = run_in_executor.call_args.args
        assert executor is None
        # ... the offloaded callable performs the Redis cleanup for the evicted key
        offloaded()
        redis_registry.unregister_runtime.assert_called_once_with(
            tenant_id="t1", agent_name="a", runtime_id=DEFAULT_RUNTIME_ID
        )


@pytest.mark.unit
class TestRuntimeScopedOperations:
    def test_unregister_specific_runtime_keeps_others(self, redis_registry):
        registry = AgentRegistry(max_agents=10)
        registry.register(_agent("a"), tenant_id="t1", runtime_id="r1")
        registry.register(_agent("a"), tenant_id="t1", runtime_id="r2")

        registry.unregister("a", tenant_id="t1", runtime_id="r1")

        assert registry.contains("a", "t1", "r1") is False
        assert registry.contains("a", "t1", "r2") is True
        redis_registry.unregister_runtime.assert_called_once_with(tenant_id="t1", agent_name="a", runtime_id="r1")

    def test_unregister_unknown_runtime_raises(self, redis_registry):
        registry = AgentRegistry(max_agents=10)
        registry.register(_agent("a"), tenant_id="t1", runtime_id="r1")
        with pytest.raises(KeyError, match="not found in registry"):
            registry.unregister("a", tenant_id="t1", runtime_id="other")
        assert registry.contains("a", "t1", "r1") is True

    def test_unregister_all_runtimes_tolerates_redis_failure(self, redis_registry):
        redis_registry.unregister_runtime.side_effect = RuntimeError("redis down")
        registry = AgentRegistry(max_agents=10)
        registry.register(_agent("a"), tenant_id="t1", runtime_id="r1")
        registry.register(_agent("a"), tenant_id="t1", runtime_id="r2")
        registry.register(_agent("a"), tenant_id="t2")

        registry.unregister("a", tenant_id="t1")

        assert registry.contains("a", "t1") is False
        assert registry.contains("a", "t2") is True
        assert redis_registry.unregister_runtime.call_count == 2

    def test_contains_is_tenant_scoped(self, redis_registry):
        registry = AgentRegistry(max_agents=10)
        registry.register(_agent("a"), tenant_id="t1", runtime_id="r1")
        assert registry.contains("a", "t1") is True
        assert registry.contains("a", "t2") is False
        assert registry.contains("zzz", "t1") is False
        assert registry.contains("a", "t1", "r1") is True
        assert registry.contains("a", "t1", "r2") is False

    def test_stats_labels_include_tenant_and_runtime(self, redis_registry):
        registry = AgentRegistry(max_agents=10)
        registry.register(_agent("a"))
        registry.register(_agent("a"), runtime_id="r1")
        registry.register(_agent("a"), tenant_id="t1")
        registry.register(_agent("a"), tenant_id="t1", runtime_id="r1")
        assert set(registry.get_all_stats()) == {"a", "a:r1", "t1:a", "t1:a:r1"}
        assert "max_agents=10" in repr(registry)

    def test_clear_tolerates_redis_failure(self, redis_registry):
        redis_registry.unregister_runtime.side_effect = RuntimeError("redis down")
        registry = AgentRegistry(max_agents=10)
        registry.register(_agent("a"), tenant_id="t1")
        registry.register(_agent("b"), tenant_id="t1", runtime_id="r1")

        registry.clear()

        assert len(registry) == 0
        assert redis_registry.unregister_runtime.call_count == 2
        redis_registry.unregister_runtime.assert_any_call(tenant_id="t1", agent_name="b", runtime_id="r1")


@pytest.mark.unit
class TestGlobalRegistry:
    def test_get_registry_creates_singleton_lazily(self, monkeypatch):
        monkeypatch.setattr(registry_mod, "_global_registry", None)
        first = registry_mod.get_registry()
        assert isinstance(first, AgentRegistry)
        assert registry_mod.get_registry() is first
