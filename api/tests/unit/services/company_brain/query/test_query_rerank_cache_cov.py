"""Unit tests for the Company Brain rerank cache."""

import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.company_brain.query import rerank_cache as rc

SETTINGS = "src.config.settings.get_settings"
REDIS = "src.config.redis.get_redis_async"
INTENT = {"domains": ["b", "a"], "source_types": None, "tiers": None, "time_from": "2024-01-01"}


@pytest.fixture
def redis():
    client = MagicMock()
    client.get = AsyncMock(return_value=None)
    client.setex = AsyncMock()
    with patch(REDIS, return_value=client), patch.object(rc, "_cache_ttl", return_value=60):
        yield client


def _expected_key():
    return rc._cache_key("t1", "q", rc._filter_repr(INTENT))


class TestKeying:
    def test_cache_key_format(self):
        digest = hashlib.md5(b"q|f").hexdigest()
        assert rc._cache_key("t1", "q", "f") == f"brain:rc:t1:{digest}"

    def test_filter_repr_is_order_insensitive_with_defaults(self):
        parsed = json.loads(rc._filter_repr(INTENT))
        assert parsed == {
            "domains": ["a", "b"],
            "source_types": [],
            "tiers": ["hot"],
            "time_from": "2024-01-01",
            "time_to": None,
        }
        assert rc._filter_repr({"domains": ["a", "b"], "time_from": "2024-01-01"}) == rc._filter_repr(INTENT)

    def test_ttl_from_settings(self):
        with patch(SETTINGS, return_value=SimpleNamespace(company_brain_rerank_cache_ttl=5)):
            assert rc._cache_ttl() == 5

    def test_ttl_default_when_setting_missing_or_settings_broken(self):
        with patch(SETTINGS, return_value=SimpleNamespace()):
            assert rc._cache_ttl() == 60
        with patch(SETTINGS, side_effect=RuntimeError("boom")):
            assert rc._cache_ttl() == 60


class TestGetCached:
    async def test_hit(self, redis):
        redis.get.return_value = json.dumps({"context": "c"})
        assert await rc.get_cached("t1", "q", INTENT) == {"context": "c"}
        redis.get.assert_awaited_once_with(_expected_key())

    async def test_miss(self, redis):
        assert await rc.get_cached("t1", "q", INTENT) is None

    async def test_redis_error_is_a_miss(self, redis):
        redis.get.side_effect = RuntimeError("boom")
        assert await rc.get_cached("t1", "q", INTENT) is None

    async def test_disabled_when_ttl_zero(self, redis):
        with patch.object(rc, "_cache_ttl", return_value=0):
            assert await rc.get_cached("t1", "q", INTENT) is None
        redis.get.assert_not_awaited()


class TestSetCached:
    async def test_stores_json_with_ttl(self, redis):
        await rc.set_cached("t1", "q", INTENT, {"context": "c", "result_count": 1})
        key, ttl, payload = redis.setex.await_args.args
        assert (key, ttl) == (_expected_key(), 60)
        assert json.loads(payload) == {"context": "c", "result_count": 1}

    async def test_redis_error_swallowed(self, redis):
        redis.setex.side_effect = RuntimeError("boom")
        assert await rc.set_cached("t1", "q", INTENT, {}) is None
        redis.setex.assert_awaited_once()

    async def test_disabled_when_ttl_zero(self, redis):
        with patch.object(rc, "_cache_ttl", return_value=0):
            await rc.set_cached("t1", "q", INTENT, {})
        redis.setex.assert_not_awaited()
