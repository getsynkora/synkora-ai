"""Unit tests for AgentCacheService (Redis-backed agent cache with pub/sub invalidation)."""

import asyncio
import json
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import src.services.cache.agent_cache_service as mod
from src.services.cache.agent_cache_service import CACHE_INVALIDATION_CHANNEL, AgentCacheService, get_agent_cache


def _redis():
    redis = MagicMock()
    redis.get = AsyncMock(return_value=None)
    redis.setex = AsyncMock()
    redis.delete = AsyncMock()
    redis.publish = AsyncMock()
    return redis


@pytest.fixture
def redis():
    return _redis()


@pytest.fixture
def svc(redis):
    service = AgentCacheService(redis_client=redis)
    service._pod_id = "pod-a"
    return service


@pytest.fixture
def no_redis_svc():
    service = AgentCacheService()
    with patch.object(AgentCacheService, "_get_redis", return_value=None):
        yield service


# (getter name, setter name, args, key suffix)
GET_SET_CASES = [
    ("get_agent_tools", "set_agent_tools", "tools"),
    ("get_mcp_tools", "set_mcp_tools", "mcp_tools"),
    ("get_knowledge_bases", "set_knowledge_bases", "kbs"),
    ("get_context_files", "set_context_files", "context_files"),
]


class TestGetRedis:
    def test_returns_injected_client(self, svc, redis):
        assert svc._get_redis() is redis

    def test_falls_back_to_global_client(self):
        sentinel = object()
        with patch("src.config.redis.get_redis_async", return_value=sentinel):
            assert AgentCacheService()._get_redis() is sentinel

    def test_returns_none_when_global_lookup_fails(self):
        with patch("src.config.redis.get_redis_async", side_effect=RuntimeError("down")):
            assert AgentCacheService()._get_redis() is None


class TestKeys:
    def test_config_key_is_tenant_scoped(self, svc):
        assert svc._agent_config_key("bot", "t1") == "agent_cache:config:t1:bot"

    def test_config_key_requires_tenant(self, svc):
        with pytest.raises(ValueError, match="tenant_id is required"):
            svc._agent_config_key("bot", "")


class TestAgentConfig:
    async def test_get_hit(self, svc, redis):
        redis.get.return_value = json.dumps({"name": "x"})
        assert await svc.get_agent_config("bot", "t1") == {"name": "x"}
        redis.get.assert_awaited_once_with("agent_cache:config:t1:bot")

    async def test_get_miss(self, svc):
        assert await svc.get_agent_config("bot", "t1") is None

    async def test_get_error_returns_none(self, svc, redis):
        redis.get.side_effect = RuntimeError("boom")
        assert await svc.get_agent_config("bot", "t1") is None

    async def test_get_without_tenant_returns_none_and_skips_redis(self, svc, redis):
        assert await svc.get_agent_config("bot", "") is None
        redis.get.assert_not_awaited()

    async def test_get_no_redis(self, no_redis_svc):
        assert await no_redis_svc.get_agent_config("bot", "t1") is None

    async def test_set_default_ttl(self, svc, redis):
        assert await svc.set_agent_config("bot", {"a": 1}, "t1") is True
        redis.setex.assert_awaited_once_with("agent_cache:config:t1:bot", timedelta(seconds=300), '{"a": 1}')

    async def test_set_custom_ttl(self, svc, redis):
        assert await svc.set_agent_config("bot", {}, "t1", ttl=7) is True
        assert redis.setex.await_args.args[1] == timedelta(seconds=7)

    async def test_set_error(self, svc, redis):
        redis.setex.side_effect = RuntimeError("boom")
        assert await svc.set_agent_config("bot", {}, "t1") is False

    async def test_set_no_redis(self, no_redis_svc):
        assert await no_redis_svc.set_agent_config("bot", {}, "t1") is False


@pytest.mark.parametrize(("getter", "setter", "prefix"), GET_SET_CASES)
class TestPerAgentListCaches:
    async def test_get_hit(self, svc, redis, getter, setter, prefix):
        redis.get.return_value = json.dumps([{"id": 1}])
        assert await getattr(svc, getter)("a1") == [{"id": 1}]
        redis.get.assert_awaited_once_with(f"agent_cache:{prefix}:a1")

    async def test_get_miss(self, svc, getter, setter, prefix):
        assert await getattr(svc, getter)("a1") is None

    async def test_get_error(self, svc, redis, getter, setter, prefix):
        redis.get.side_effect = RuntimeError("boom")
        assert await getattr(svc, getter)("a1") is None

    async def test_get_no_redis(self, no_redis_svc, getter, setter, prefix):
        assert await getattr(no_redis_svc, getter)("a1") is None

    async def test_set_ok(self, svc, redis, getter, setter, prefix):
        assert await getattr(svc, setter)("a1", [1, 2]) is True
        redis.setex.assert_awaited_once_with(f"agent_cache:{prefix}:a1", timedelta(seconds=300), "[1, 2]")

    async def test_set_custom_ttl(self, svc, redis, getter, setter, prefix):
        assert await getattr(svc, setter)("a1", [], ttl=9) is True
        assert redis.setex.await_args.args[1] == timedelta(seconds=9)

    async def test_set_error(self, svc, redis, getter, setter, prefix):
        redis.setex.side_effect = RuntimeError("boom")
        assert await getattr(svc, setter)("a1", []) is False

    async def test_set_no_redis(self, no_redis_svc, getter, setter, prefix):
        assert await getattr(no_redis_svc, setter)("a1", []) is False


class TestAgentsList:
    async def test_get_hit(self, svc, redis):
        redis.get.return_value = json.dumps({"total": 2})
        assert await svc.get_agents_list("t1", page=2, page_size=5) == {"total": 2}
        redis.get.assert_awaited_once_with("agent_cache:list:t1:2:5")

    async def test_get_miss(self, svc):
        assert await svc.get_agents_list("t1") is None

    async def test_get_error(self, svc, redis):
        redis.get.side_effect = RuntimeError("boom")
        assert await svc.get_agents_list("t1") is None

    async def test_get_no_redis(self, no_redis_svc):
        assert await no_redis_svc.get_agents_list("t1") is None

    async def test_set_uses_60s_default(self, svc, redis):
        assert await svc.set_agents_list("t1", {"total": 0}) is True
        redis.setex.assert_awaited_once_with("agent_cache:list:t1:1:10", timedelta(seconds=60), '{"total": 0}')

    async def test_set_error(self, svc, redis):
        redis.setex.side_effect = RuntimeError("boom")
        assert await svc.set_agents_list("t1", {}) is False

    async def test_set_no_redis(self, no_redis_svc):
        assert await no_redis_svc.set_agents_list("t1", {}) is False

    async def test_invalidate_deletes_keys_and_broadcasts(self, svc, redis):
        async def scan_iter(pattern):
            assert pattern == "agent_cache:list:t1:*"
            for key in ("k1", "k2"):
                yield key

        redis.scan_iter = scan_iter
        await svc.invalidate_agents_list("t1")

        redis.delete.assert_awaited_once_with("k1", "k2")
        channel, payload = redis.publish.await_args.args
        assert channel == CACHE_INVALIDATION_CHANNEL
        assert json.loads(payload) == {
            "type": "agents_list_cache_invalidation",
            "tenant_id": "t1",
            "source_pod": "pod-a",
        }

    async def test_invalidate_no_keys_no_broadcast(self, svc, redis):
        async def scan_iter(_pattern):
            return
            yield

        redis.scan_iter = scan_iter
        await svc.invalidate_agents_list("t1", broadcast=False)
        redis.delete.assert_not_awaited()
        redis.publish.assert_not_awaited()

    async def test_invalidate_swallows_errors(self, svc, redis):
        redis.scan_iter = MagicMock(side_effect=RuntimeError("boom"))
        await svc.invalidate_agents_list("t1")
        redis.delete.assert_not_awaited()
        redis.publish.assert_not_awaited()

    async def test_invalidate_no_redis(self, no_redis_svc):
        assert await no_redis_svc.invalidate_agents_list("t1") is None

    async def test_publish_list_invalidation_error_is_swallowed(self, svc, redis):
        redis.publish.side_effect = RuntimeError("boom")
        await svc._publish_list_invalidation("t1")
        redis.publish.assert_awaited_once()

    async def test_publish_list_invalidation_no_redis(self, no_redis_svc):
        assert await no_redis_svc._publish_list_invalidation("t1") is None


class TestContextFileContent:
    async def test_get_hit(self, svc, redis):
        redis.get.return_value = json.dumps("hello")
        assert await svc.get_context_file_content("f1") == "hello"
        redis.get.assert_awaited_once_with("agent_cache:context_file_content:f1")

    async def test_get_miss(self, svc):
        assert await svc.get_context_file_content("f1") is None

    async def test_get_error(self, svc, redis):
        redis.get.side_effect = RuntimeError("boom")
        assert await svc.get_context_file_content("f1") is None

    async def test_get_no_redis(self, no_redis_svc):
        assert await no_redis_svc.get_context_file_content("f1") is None

    async def test_set_uses_24h_ttl(self, svc, redis):
        assert await svc.set_context_file_content("f1", "text") is True
        redis.setex.assert_awaited_once_with("agent_cache:context_file_content:f1", timedelta(seconds=86400), '"text"')

    async def test_set_error(self, svc, redis):
        redis.setex.side_effect = RuntimeError("boom")
        assert await svc.set_context_file_content("f1", "text") is False

    async def test_set_no_redis(self, no_redis_svc):
        assert await no_redis_svc.set_context_file_content("f1", "text") is False

    async def test_invalidate(self, svc, redis):
        await svc.invalidate_context_file_content("f1")
        redis.delete.assert_awaited_once_with("agent_cache:context_file_content:f1")

    async def test_invalidate_error_swallowed(self, svc, redis):
        redis.delete.side_effect = RuntimeError("boom")
        await svc.invalidate_context_file_content("f1")
        redis.delete.assert_awaited_once()

    async def test_invalidate_no_redis(self, no_redis_svc):
        assert await no_redis_svc.invalidate_context_file_content("f1") is None


class TestInvalidateAgent:
    async def test_slug_tenant_and_agent_id(self, svc, redis):
        await svc.invalidate_agent(slug="bot", agent_id="a1", tenant_id="t1")

        redis.delete.assert_awaited_once_with(
            "agent_cache:config:t1:bot",
            "agent_cache:llm_configs:bot",
            "agent_cache:tools:a1",
            "agent_cache:mcp_tools:a1",
            "agent_cache:kbs:a1",
            "agent_cache:context_files:a1",
        )
        assert json.loads(redis.publish.await_args.args[1]) == {
            "type": "agent_cache_invalidation",
            "agent_slug": "bot",
            "agent_id": "a1",
            "source_pod": "pod-a",
        }

    async def test_slug_without_tenant_skips_config_key(self, svc, redis):
        await svc.invalidate_agent(slug="bot", broadcast=False)
        redis.delete.assert_not_awaited()
        redis.publish.assert_not_awaited()

    async def test_error_swallowed(self, svc, redis):
        redis.delete.side_effect = RuntimeError("boom")
        await svc.invalidate_agent(agent_id="a1")
        redis.publish.assert_not_awaited()

    async def test_no_redis(self, no_redis_svc):
        assert await no_redis_svc.invalidate_agent(agent_id="a1") is None

    async def test_publish_error_swallowed(self, svc, redis):
        redis.publish.side_effect = RuntimeError("boom")
        await svc._publish_invalidation("bot", "a1")
        redis.publish.assert_awaited_once()

    async def test_publish_no_redis(self, no_redis_svc):
        assert await no_redis_svc._publish_invalidation("bot", "a1") is None


def _pubsub():
    pubsub = MagicMock()
    pubsub.subscribe = AsyncMock()
    pubsub.unsubscribe = AsyncMock()
    pubsub.aclose = AsyncMock()
    pubsub.get_message = AsyncMock(return_value=None)
    return pubsub


class TestSubscriberLifecycle:
    async def test_start_subscribes_and_spawns_task_then_stop_cleans_up(self, svc, redis):
        pubsub = _pubsub()
        redis.pubsub.return_value = pubsub
        started = asyncio.Event()

        async def listen():
            started.set()
            await asyncio.Event().wait()

        with patch.object(svc, "_listen_for_invalidations", listen):
            await svc.start_invalidation_subscriber()
            pubsub.subscribe.assert_awaited_once_with(CACHE_INVALIDATION_CHANNEL)
            task = svc._subscriber_task
            assert isinstance(task, asyncio.Task)
            await started.wait()

            await svc.stop_invalidation_subscriber()

        assert task.cancelled()
        assert svc._subscriber_task is None
        assert svc._pubsub is None
        pubsub.unsubscribe.assert_awaited_once()
        pubsub.aclose.assert_awaited_once()

    async def test_start_no_redis(self, no_redis_svc):
        await no_redis_svc.start_invalidation_subscriber()
        assert no_redis_svc._subscriber_task is None
        assert no_redis_svc._pubsub is None

    async def test_start_error_swallowed(self, svc, redis):
        redis.pubsub.side_effect = RuntimeError("boom")
        await svc.start_invalidation_subscriber()
        assert svc._subscriber_task is None

    async def test_stop_tolerates_pubsub_close_error(self, svc):
        pubsub = _pubsub()
        pubsub.unsubscribe.side_effect = RuntimeError("boom")
        svc._pubsub = pubsub
        await svc.stop_invalidation_subscriber()
        assert svc._pubsub is None
        pubsub.aclose.assert_not_awaited()

    async def test_stop_when_never_started(self, svc):
        await svc.stop_invalidation_subscriber()
        assert svc._subscriber_task is None
        assert svc._pubsub is None


class TestListenForInvalidations:
    async def _run(self, svc, messages):
        """Feed messages to the listener, then cancel it via CancelledError from get_message."""
        pubsub = _pubsub()
        pubsub.get_message.side_effect = [*messages, asyncio.CancelledError()]
        svc._pubsub = pubsub
        with patch.object(mod.asyncio, "sleep", AsyncMock()) as sleep, pytest.raises(asyncio.CancelledError):
            await svc._listen_for_invalidations()
        return pubsub, sleep

    @staticmethod
    def _msg(payload):
        data = payload if isinstance(payload, str) else json.dumps(payload)
        return {"type": "message", "data": data}

    async def test_agent_invalidation_from_other_pod(self, svc):
        svc.invalidate_agent = AsyncMock()
        svc.invalidate_agents_list = AsyncMock()
        await self._run(svc, [self._msg({"agent_slug": "bot", "agent_id": "a1", "source_pod": "pod-b"})])

        svc.invalidate_agent.assert_awaited_once_with(slug="bot", agent_id="a1", broadcast=False)
        svc.invalidate_agents_list.assert_not_awaited()

    async def test_list_invalidation_from_other_pod(self, svc):
        svc.invalidate_agent = AsyncMock()
        svc.invalidate_agents_list = AsyncMock()
        await self._run(
            svc,
            [self._msg({"type": "agents_list_cache_invalidation", "tenant_id": "t1", "source_pod": "pod-b"})],
        )

        svc.invalidate_agents_list.assert_awaited_once_with(tenant_id="t1", broadcast=False)
        svc.invalidate_agent.assert_not_awaited()

    async def test_own_messages_invalid_json_and_non_messages_are_ignored(self, svc):
        svc.invalidate_agent = AsyncMock()
        svc.invalidate_agents_list = AsyncMock()
        pubsub, _ = await self._run(
            svc,
            [
                self._msg({"agent_id": "a1", "source_pod": "pod-a"}),
                self._msg("{not json"),
                {"type": "subscribe", "data": 1},
                None,
            ],
        )

        assert pubsub.get_message.await_count == 5
        svc.invalidate_agent.assert_not_awaited()
        svc.invalidate_agents_list.assert_not_awaited()

    async def test_connection_error_triggers_reconnect(self, svc):
        pubsub = _pubsub()
        pubsub.get_message.side_effect = [ConnectionError("dropped"), asyncio.CancelledError()]
        svc._pubsub = pubsub
        svc._reconnect_pubsub = AsyncMock()

        with patch.object(mod.asyncio, "sleep", AsyncMock()) as sleep, pytest.raises(asyncio.CancelledError):
            await svc._listen_for_invalidations()

        sleep.assert_awaited_once_with(5)
        svc._reconnect_pubsub.assert_awaited_once()


class TestReconnectPubsub:
    async def test_replaces_pubsub(self, svc, redis):
        old, new = _pubsub(), _pubsub()
        svc._pubsub = old
        redis.pubsub.return_value = new

        await svc._reconnect_pubsub()

        old.unsubscribe.assert_awaited_once()
        old.aclose.assert_awaited_once()
        assert svc._pubsub is new
        new.subscribe.assert_awaited_once_with(CACHE_INVALIDATION_CHANNEL)

    async def test_old_pubsub_close_error_is_ignored(self, svc, redis):
        old, new = _pubsub(), _pubsub()
        old.unsubscribe.side_effect = RuntimeError("dead socket")
        svc._pubsub = old
        redis.pubsub.return_value = new

        await svc._reconnect_pubsub()
        assert svc._pubsub is new

    async def test_redis_unavailable_leaves_pubsub_unset(self):
        service = AgentCacheService()
        service._pubsub = _pubsub()
        with patch.object(AgentCacheService, "_get_redis", return_value=None):
            await service._reconnect_pubsub()
        assert service._pubsub is None

    async def test_subscribe_failure_swallowed(self, svc, redis):
        new = _pubsub()
        new.subscribe.side_effect = RuntimeError("boom")
        redis.pubsub.return_value = new
        await svc._reconnect_pubsub()
        new.subscribe.assert_awaited_once()


class TestGlobalInstance:
    def test_singleton(self, monkeypatch):
        monkeypatch.setattr(mod, "_cache_service", None)
        first = get_agent_cache()
        assert isinstance(first, AgentCacheService)
        assert get_agent_cache() is first
