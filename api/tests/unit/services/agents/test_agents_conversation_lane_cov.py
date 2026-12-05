"""Unit tests for ConversationLane (per-conversation concurrency control)."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents import conversation_lane as mod
from src.services.agents.conversation_lane import ConversationLane, get_conversation_lane

pytestmark = pytest.mark.unit

REDIS_PATH = "src.config.redis.get_redis_async"


def _redis(set_result=True):
    redis = MagicMock()
    redis.set = AsyncMock(return_value=set_result)
    redis.eval = AsyncMock(return_value=1)
    return redis


@pytest.fixture
def no_redis():
    """Distributed lock unavailable -> lane falls back to local locks only."""
    with patch(REDIS_PATH, side_effect=RuntimeError("redis down")) as getter:
        yield getter


class TestSingleton:
    def test_get_instance_is_cached(self, monkeypatch):
        monkeypatch.setattr(ConversationLane, "_instance", None)

        first = ConversationLane.get_instance()

        assert isinstance(first, ConversationLane)
        assert ConversationLane.get_instance() is first
        assert get_conversation_lane() is first

    def test_lock_ttl_read_from_env(self, monkeypatch):
        monkeypatch.setenv("CONVERSATION_LANE_LOCK_TTL_SECONDS", "12")

        assert ConversationLane()._lock_ttl_seconds == 12

    def test_distributed_key(self):
        assert ConversationLane()._distributed_key("abc") == "conversation_lane:abc"


class TestAcquireLocal:
    async def test_empty_conversation_id_skips_locking(self, no_redis):
        lane = ConversationLane()

        async with lane.acquire(""):
            assert lane.get_stats()["total_locks"] == 0

        no_redis.assert_not_called()

    async def test_acquire_tracks_and_cleans_up_state(self, no_redis):
        lane = ConversationLane()

        async with lane.acquire("c1"):
            assert lane.is_conversation_active("c1") is True
            assert lane.get_queue_length("c1") == 1
            assert lane.get_active_duration("c1") >= 0
            stats = lane.get_stats()
            assert stats["active_conversations"] == 1
            assert stats["total_locks"] == 1
            assert stats["conversations"]["c1"]["waiting"] == 1
            assert stats["conversations"]["c1"]["duration"] >= 0

        assert lane.is_conversation_active("c1") is False
        assert lane.get_active_duration("c1") is None
        assert lane.get_queue_length("c1") == 0
        assert lane.get_stats() == {"active_conversations": 0, "total_locks": 0, "conversations": {}}

    async def test_acquire_without_timeout(self, no_redis):
        lane = ConversationLane()

        async with lane.acquire("c1", timeout=None):
            assert lane.is_conversation_active("c1") is True

        assert lane.get_stats()["total_locks"] == 0

    async def test_state_released_when_body_raises(self, no_redis):
        lane = ConversationLane()

        with pytest.raises(ValueError, match="body failed"):
            async with lane.acquire("c1"):
                raise ValueError("body failed")

        assert lane.is_conversation_active("c1") is False
        assert lane.get_stats()["total_locks"] == 0

    async def test_second_caller_times_out_while_lane_is_held(self, no_redis):
        lane = ConversationLane()

        async with lane.acquire("c1"):
            with pytest.raises(TimeoutError):
                async with lane.acquire("c1", timeout=0.01):
                    pytest.fail("second caller must not enter the lane")

            # First holder still owns the local lock after the waiter gives up
            assert lane._locks["c1"].locked() is True
            assert lane.get_queue_length("c1") == 1

        assert lane.get_stats()["total_locks"] == 0

    async def test_executions_in_same_lane_are_serialized(self, no_redis):
        lane = ConversationLane()
        events: list[str] = []
        first_inside = asyncio.Event()
        release_first = asyncio.Event()

        async def first():
            async with lane.acquire("c1"):
                events.append("first-start")
                first_inside.set()
                await release_first.wait()
                events.append("first-end")

        async def second():
            await first_inside.wait()
            async with lane.acquire("c1"):
                events.append("second-start")

        t1 = asyncio.create_task(first())
        t2 = asyncio.create_task(second())
        await first_inside.wait()
        for _ in range(5):
            await asyncio.sleep(0)
        assert lane.get_queue_length("c1") == 2
        release_first.set()
        await asyncio.gather(t1, t2)

        assert events == ["first-start", "first-end", "second-start"]
        assert lane.get_stats()["total_locks"] == 0

    async def test_execute_in_lane_returns_coroutine_result(self, no_redis):
        lane = ConversationLane()

        async def work():
            assert lane.is_conversation_active("c1")
            return 42

        assert await lane.execute_in_lane("c1", work()) == 42
        assert lane.is_conversation_active("c1") is False


class TestAcquireDistributed:
    async def test_distributed_lock_acquired_and_released(self):
        redis = _redis()
        lane = ConversationLane()

        with patch(REDIS_PATH, return_value=redis):
            async with lane.acquire("c1"):
                set_call = redis.set.await_args
                token = set_call.args[1]
                assert set_call.args[0] == "conversation_lane:c1"
                assert set_call.kwargs == {"nx": True, "ex": lane._lock_ttl_seconds}
                redis.eval.assert_not_awaited()

        # Release script is run with the same token that was acquired
        release_args = redis.eval.await_args.args
        assert release_args[1:] == (1, "conversation_lane:c1", token)
        assert "DEL" in release_args[0]
        assert lane.get_stats()["total_locks"] == 0

    async def test_acquire_distributed_returns_token_after_retry(self):
        redis = _redis()
        redis.set = AsyncMock(side_effect=[False, True])
        lane = ConversationLane()

        with patch(REDIS_PATH, return_value=redis), patch.object(mod.asyncio, "sleep", AsyncMock()) as sleep:
            token = await lane._acquire_distributed_lock("c1", None)

        assert isinstance(token, str)
        assert len(token) == 32
        assert redis.set.await_count == 2
        sleep.assert_awaited_once_with(0.25)

    async def test_acquire_distributed_times_out(self):
        redis = _redis(set_result=False)
        lane = ConversationLane()

        with patch(REDIS_PATH, return_value=redis), pytest.raises(TimeoutError):
            await lane._acquire_distributed_lock("c1", 0.0)

        redis.set.assert_awaited_once()

    async def test_acquire_distributed_returns_none_when_redis_unavailable(self, no_redis):
        lane = ConversationLane()

        assert await lane._acquire_distributed_lock("c1", 1.0) is None

    async def test_acquire_distributed_returns_none_when_set_fails(self):
        redis = _redis()
        redis.set = AsyncMock(side_effect=ConnectionError("lost"))

        with patch(REDIS_PATH, return_value=redis):
            assert await ConversationLane()._acquire_distributed_lock("c1", 1.0) is None


class TestRenewAndRelease:
    async def test_renew_loops_until_lock_is_lost(self, monkeypatch):
        monkeypatch.setenv("CONVERSATION_LANE_LOCK_TTL_SECONDS", "90")
        redis = _redis()
        redis.eval = AsyncMock(side_effect=[RuntimeError("blip"), 1, 0])
        lane = ConversationLane()

        with patch(REDIS_PATH, return_value=redis), patch.object(mod.asyncio, "sleep", AsyncMock()) as sleep:
            await lane._renew_distributed_lock("c1", "tok")

        assert redis.eval.await_count == 3
        assert sleep.await_count == 3
        sleep.assert_awaited_with(30)
        script, numkeys, key, token, ttl = redis.eval.await_args.args
        assert "EXPIRE" in script
        assert (numkeys, key, token, ttl) == (1, "conversation_lane:c1", "tok", 90)

    async def test_renew_interval_has_one_second_floor(self, monkeypatch):
        monkeypatch.setenv("CONVERSATION_LANE_LOCK_TTL_SECONDS", "2")
        redis = _redis()
        redis.eval = AsyncMock(return_value=0)

        with patch(REDIS_PATH, return_value=redis), patch.object(mod.asyncio, "sleep", AsyncMock()) as sleep:
            await ConversationLane()._renew_distributed_lock("c1", "tok")

        sleep.assert_awaited_once_with(1)

    async def test_release_swallows_redis_errors(self):
        redis = _redis()
        redis.eval = AsyncMock(side_effect=ConnectionError("gone"))

        with patch(REDIS_PATH, return_value=redis):
            await ConversationLane()._release_distributed_lock("c1", "tok")

        redis.eval.assert_awaited_once()

    async def test_release_swallows_missing_redis(self, no_redis):
        await ConversationLane()._release_distributed_lock("c1", "tok")

        no_redis.assert_called_once()
