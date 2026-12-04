"""Unit tests for cache edge cases (conversation cache, LLM response cache) and buffered usage tracking."""

import json
from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.services.billing import usage_tracking_service as usage_mod
from src.services.cache import llm_response_cache as llm_cache
from src.services.cache.conversation_cache_service import ConversationCacheService

# (method name, args, value returned when Redis is missing or failing)
CONVERSATION_CALLS = [
    ("get_conversation_history", ("c1",), None),
    ("set_conversation_history", ("c1", [{"role": "user", "content": "hi"}]), False),
    ("append_message", ("c1", {"role": "user", "content": "hi"}), False),
    ("get_conversation_summary", ("c1",), None),
    ("set_conversation_summary", ("c1", "summary"), False),
    ("get_conversation_metadata", ("c1",), None),
    ("set_conversation_metadata", ("c1", {"total_messages": 1}), False),
    ("invalidate", ("c1",), None),
    ("invalidate_history_only", ("c1",), None),
]


def _failing_redis():
    redis = MagicMock()
    for name in ("get", "setex", "delete"):
        getattr(redis, name).side_effect = RuntimeError("redis down")
    return redis


class TestConversationCacheFailureModes:
    def test_get_redis_falls_back_to_global_client(self):
        sentinel = object()
        with patch("src.config.redis.get_redis_async", return_value=sentinel):
            assert ConversationCacheService()._get_redis() is sentinel

    def test_get_redis_returns_none_when_unavailable(self):
        with patch("src.config.redis.get_redis_async", side_effect=RuntimeError("down")):
            assert ConversationCacheService()._get_redis() is None

    @pytest.mark.parametrize(("method", "args", "fallback"), CONVERSATION_CALLS)
    async def test_redis_errors_are_swallowed(self, method, args, fallback):
        redis = _failing_redis()
        service = ConversationCacheService(redis_client=redis)

        assert await getattr(service, method)(*args) is fallback
        assert redis.get.called or redis.setex.called or redis.delete.called

    @pytest.mark.parametrize(("method", "args", "fallback"), CONVERSATION_CALLS)
    async def test_noop_without_redis(self, method, args, fallback):
        service = ConversationCacheService()
        with patch.object(ConversationCacheService, "_get_redis", return_value=None):
            assert await getattr(service, method)(*args) is fallback

    async def test_update_metadata_field_without_redis(self):
        service = ConversationCacheService()
        with patch.object(ConversationCacheService, "_get_redis", return_value=None):
            assert await service.update_metadata_field("c1", "total_tokens", 5) is False

    async def test_update_metadata_field_error(self):
        service = ConversationCacheService(redis_client=MagicMock())
        service.get_conversation_metadata = AsyncMock(side_effect=RuntimeError("boom"))
        assert await service.update_metadata_field("c1", "total_tokens", 5) is False


class TestConversationCacheBehaviour:
    async def test_append_trims_to_max_cached_messages(self):
        existing = [{"role": "user", "content": str(i)} for i in range(ConversationCacheService.MAX_CACHED_MESSAGES)]
        redis = MagicMock()
        redis.get.return_value = json.dumps(existing)
        service = ConversationCacheService(redis_client=redis)

        assert await service.append_message("c1", {"role": "assistant", "content": "newest"}) is True

        key, _ttl, payload = redis.setex.call_args.args
        stored = json.loads(payload)
        assert key == "conv_history:c1"
        assert len(stored) == ConversationCacheService.MAX_CACHED_MESSAGES
        assert stored[0]["content"] == "1"
        assert stored[-1] == {"role": "assistant", "content": "newest"}

    async def test_summary_bytes_are_decoded(self):
        redis = MagicMock()
        redis.get.return_value = b"short summary"
        service = ConversationCacheService(redis_client=redis)
        assert await service.get_conversation_summary("c1") == "short summary"
        redis.get.assert_called_once_with("conv_summary:c1")

    async def test_update_metadata_field_starts_from_empty_metadata(self):
        redis = MagicMock()
        redis.get.return_value = None
        service = ConversationCacheService(redis_client=redis)

        assert await service.update_metadata_field("c1", "total_tokens", 42) is True
        assert json.loads(redis.setex.call_args.args[2]) == {"total_tokens": 42}

    async def test_invalidate_history_only_keeps_summary_and_metadata(self):
        redis = MagicMock()
        service = ConversationCacheService(redis_client=redis)
        await service.invalidate_history_only("c1")
        redis.delete.assert_called_once_with("conv_history:c1")


MESSAGES = [{"role": "user", "content": "What is the capital of France?"}]


class TestLlmResponseCache:
    @pytest.fixture
    def redis(self):
        client = MagicMock()
        client.get = AsyncMock(return_value=None)
        client.set = AsyncMock()
        with patch.object(llm_cache, "get_redis_async", return_value=client):
            yield client

    @pytest.mark.parametrize("stored", [b"Paris", "Paris"])
    async def test_hit_returns_text(self, redis, stored):
        redis.get.return_value = stored
        assert await llm_cache.get_cached_response("openai", "gpt-4o", 0.0, MESSAGES, "sp") == "Paris"
        assert redis.get.await_args.args[0].startswith(llm_cache.LLM_RESPONSE_CACHE_PREFIX)

    async def test_set_uses_nx_and_ttl_with_same_key_as_get(self, redis):
        await llm_cache.set_cached_response("openai", "gpt-4o", 0.0, MESSAGES, "Paris", "sp", tenant_id="t1")
        await llm_cache.get_cached_response("openai", "gpt-4o", 0.0, MESSAGES, "sp", tenant_id="t1")

        key, value = redis.set.await_args.args
        assert value == "Paris"
        assert redis.set.await_args.kwargs == {"ex": llm_cache.LLM_RESPONSE_CACHE_TTL, "nx": True}
        assert redis.get.await_args.args[0] == key

    async def test_oversized_response_is_not_cached(self, redis):
        big = "x" * (llm_cache.MAX_CACHED_RESPONSE_BYTES + 1)
        await llm_cache.set_cached_response("openai", "gpt-4o", 0.0, MESSAGES, big, "sp")
        redis.set.assert_not_awaited()

    async def test_uncacheable_request_is_never_written(self, redis):
        await llm_cache.set_cached_response("openai", "gpt-4o", 0.9, MESSAGES, "Paris", "sp")
        redis.set.assert_not_awaited()

    async def test_write_errors_fail_open(self, redis):
        redis.set.side_effect = RuntimeError("redis down")
        assert await llm_cache.set_cached_response("openai", "gpt-4o", 0.0, MESSAGES, "Paris", "sp") is None
        redis.set.assert_awaited_once()


class TestBufferedUsage:
    def test_to_date(self):
        assert usage_mod._to_date(datetime(2025, 3, 4, 12, tzinfo=UTC)) == date(2025, 3, 4)
        assert usage_mod._to_date(date(2025, 3, 4)) == date(2025, 3, 4)

    async def test_increments_counters_with_ttl(self):
        tenant_id, agent_id = uuid4(), uuid4()
        pipe = MagicMock()
        pipe.execute = AsyncMock()
        redis = MagicMock()
        redis.pipeline.return_value = pipe

        with patch("src.config.redis.get_redis_async", return_value=redis):
            await usage_mod.record_usage_buffered(
                tenant_id, "chat_messages", count=2, credits=3, agent_id=agent_id, analytics_date=date(2025, 3, 4)
            )

        key = f"usage:{tenant_id}:{agent_id}:chat_messages:2025-03-04"
        assert [call.args for call in pipe.hincrby.call_args_list] == [(key, "count", 2), (key, "credits", 3)]
        pipe.expire.assert_called_once_with(key, 172800)
        pipe.execute.assert_awaited_once()

    async def test_tenant_wide_metric_defaults_to_today(self):
        tenant_id = uuid4()
        pipe = MagicMock()
        pipe.execute = AsyncMock()
        redis = MagicMock()
        redis.pipeline.return_value = pipe

        with patch("src.config.redis.get_redis_async", return_value=redis):
            await usage_mod.record_usage_buffered(tenant_id, "api_calls")

        key = pipe.expire.call_args.args[0]
        assert key.startswith(f"usage:{tenant_id}:none:api_calls:")
        assert date.fromisoformat(key.rsplit(":", 1)[1]) in {datetime.now(UTC).date(), date.today()}

    async def test_redis_errors_do_not_reach_the_hot_path(self):
        with patch("src.config.redis.get_redis_async", side_effect=RuntimeError("down")):
            assert await usage_mod.record_usage_buffered(uuid4(), "api_calls") is None
