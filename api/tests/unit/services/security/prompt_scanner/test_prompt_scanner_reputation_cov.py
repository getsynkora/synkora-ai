"""Unit tests for the Redis-backed prompt scanner reputation store (Redis is mocked)."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.security.prompt_scanner.reputation import RedisBackedReputationStore


@pytest.fixture
def store():
    return RedisBackedReputationStore(ttl_seconds=300)


@pytest.fixture
def redis():
    client = MagicMock()
    with patch("src.config.redis.get_redis", return_value=client):
        yield client


@pytest.fixture
def async_redis():
    client = MagicMock()
    client.get = AsyncMock()
    client.setex = AsyncMock()
    client.delete = AsyncMock()
    pipe = MagicMock()
    pipe.execute = AsyncMock()
    client.pipeline.return_value = pipe
    with patch("src.config.redis.get_redis_async", return_value=client):
        yield client


def test_sync_operations_require_redis(store):
    with (
        patch("src.config.redis.get_redis", return_value=None),
        pytest.raises(RuntimeError, match="Redis is required"),
    ):
        store.get_violations("user_1")


async def test_async_operations_require_redis(store):
    with (
        patch("src.config.redis.get_redis_async", return_value=None),
        pytest.raises(RuntimeError, match="Redis is required"),
    ):
        await store.get_violations_async("user_1")


def test_get_violations_updates_local_mirror(store, redis):
    redis.get.return_value = b"3"
    assert store.get_violations("user_1") == 3
    redis.get.assert_called_once_with("reputation:user_1")
    assert store.cache == {"user_1": {"score": 0, "violations": 3}}
    redis.get.return_value = None
    assert store.get_violations("user_1") == 0
    assert store.cache == {}


def test_set_violations_persists_or_clears(store, redis):
    pipe = redis.pipeline.return_value
    store.set_violations("ip_1", 2)
    pipe.setex.assert_called_once_with("reputation:ip_1", 300, 2)
    assert store.cache["ip_1"]["violations"] == 2

    store.set_violations("ip_1", 0)
    pipe.delete.assert_called_once_with("reputation:ip_1")
    assert pipe.execute.call_count == 2
    assert "ip_1" not in store.cache


def test_increment_violations(store, redis):
    pipe = redis.pipeline.return_value
    pipe.execute.return_value = [4, True]
    assert store.increment_violations("user_1", amount=2) == 4
    pipe.incrby.assert_called_once_with("reputation:user_1", 2)
    pipe.expire.assert_called_once_with("reputation:user_1", 300)
    assert store.cache["user_1"]["violations"] == 4


async def test_get_violations_async(store, async_redis):
    async_redis.get.return_value = "5"
    assert await store.get_violations_async("user_1") == 5
    async_redis.get.assert_awaited_once_with("reputation:user_1")
    assert store.cache["user_1"] == {"score": 0, "violations": 5}
    async_redis.get.return_value = None
    assert await store.get_violations_async("user_1") == 0
    assert store.cache == {}


async def test_set_violations_async(store, async_redis):
    await store.set_violations_async("ip_1", 7)
    async_redis.setex.assert_awaited_once_with("reputation:ip_1", 300, 7)
    assert store.cache["ip_1"]["violations"] == 7

    await store.set_violations_async("ip_1", 0)
    async_redis.delete.assert_awaited_once_with("reputation:ip_1")
    assert store.cache == {}


async def test_increment_violations_async(store, async_redis):
    pipe = async_redis.pipeline.return_value
    pipe.execute.return_value = ["9", True]
    assert await store.increment_violations_async("user_1") == 9
    pipe.incrby.assert_called_once_with("reputation:user_1", 1)
    pipe.expire.assert_called_once_with("reputation:user_1", 300)
    assert store.cache["user_1"]["violations"] == 9
