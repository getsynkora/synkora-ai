"""Unit tests for Company Brain ingestion dedup backends."""

import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.company_brain.ingestion import dedup
from src.services.company_brain.ingestion.dedup import PostgresDedup, RedisSetDedup, get_dedup_backend

TENANT = "11111111-2222-3333-4444-555555555555"
KEY = "cb_dedup:11111111222233334444555555555555:slack"


def _redis():
    pipe = MagicMock()
    pipe.execute = AsyncMock(return_value=[])
    client = MagicMock()
    client.pipeline.return_value = pipe
    client.sismember = AsyncMock(return_value=0)
    return client, pipe


@pytest.fixture
def redis_dedup():
    client, pipe = _redis()
    backend = RedisSetDedup(ttl_days=2)
    with patch("src.config.redis.get_redis_async", return_value=client):
        yield backend, client, pipe


class TestHelpers:
    def test_dedup_key_strips_dashes(self):
        assert dedup._dedup_key(TENANT, "slack") == KEY

    def test_short_external_id_kept_verbatim(self):
        assert dedup._hash_external_id("a" * 64) == "a" * 64

    def test_long_external_id_is_hashed(self):
        long_id = "b" * 65
        assert dedup._hash_external_id(long_id) == hashlib.sha256(long_id.encode()).hexdigest()


class TestRedisSetDedup:
    def test_sync_redis_accessor(self):
        sentinel = object()
        with patch("src.config.redis.get_redis", return_value=sentinel):
            assert RedisSetDedup()._get_redis() is sentinel

    async def test_is_seen(self, redis_dedup):
        backend, client, _ = redis_dedup
        client.sismember.return_value = 1
        assert await backend.is_seen(TENANT, "slack", "m1") is True
        client.sismember.assert_awaited_once_with(KEY, "m1")

    async def test_is_not_seen(self, redis_dedup):
        backend, _, _ = redis_dedup
        assert await backend.is_seen(TENANT, "slack", "m1") is False

    async def test_mark_seen_adds_member_and_refreshes_ttl(self, redis_dedup):
        backend, _, pipe = redis_dedup
        await backend.mark_seen(TENANT, "slack", "m1")
        pipe.sadd.assert_called_once_with(KEY, "m1")
        pipe.expire.assert_called_once_with(KEY, 2 * 86_400)
        pipe.execute.assert_awaited_once()

    async def test_mark_seen_batch(self, redis_dedup):
        backend, _, pipe = redis_dedup
        await backend.mark_seen_batch(TENANT, "slack", ["m1", "m2"])
        pipe.sadd.assert_called_once_with(KEY, "m1", "m2")
        pipe.expire.assert_called_once_with(KEY, 2 * 86_400)
        pipe.execute.assert_awaited_once()

    async def test_mark_seen_batch_empty_is_noop(self, redis_dedup):
        backend, client, _ = redis_dedup
        await backend.mark_seen_batch(TENANT, "slack", [])
        client.pipeline.assert_not_called()

    async def test_filter_unseen(self, redis_dedup):
        backend, _, pipe = redis_dedup
        pipe.execute.return_value = [1, 0, 0]
        assert await backend.filter_unseen(TENANT, "slack", ["a", "b", "c"]) == ["b", "c"]
        assert [c.args for c in pipe.sismember.call_args_list] == [(KEY, "a"), (KEY, "b"), (KEY, "c")]

    async def test_filter_unseen_empty(self, redis_dedup):
        backend, client, _ = redis_dedup
        assert await backend.filter_unseen(TENANT, "slack", []) == []
        client.pipeline.assert_not_called()


class TestPostgresDedup:
    @pytest.fixture
    def conn(self):
        conn = MagicMock()
        conn.fetch = AsyncMock(return_value=[{"external_id": "a"}])
        conn.close = AsyncMock()
        settings = SimpleNamespace(database_url="postgresql://x")
        with (
            patch("asyncpg.connect", AsyncMock(return_value=conn)) as connect,
            patch("src.config.settings.get_settings", return_value=settings),
        ):
            conn.connect = connect
            yield conn

    async def test_filter_unseen_excludes_existing_rows(self, conn):
        assert await PostgresDedup().filter_unseen(TENANT, "slack", ["a", "b"]) == ["b"]
        conn.connect.assert_awaited_once_with("postgresql://x")
        _sql, tenant, source_type, ids = conn.fetch.await_args.args
        assert (tenant, source_type, ids) == (TENANT, "SLACK", ["a", "b"])
        conn.close.assert_awaited_once()

    async def test_filter_unseen_empty(self, conn):
        assert await PostgresDedup().filter_unseen(TENANT, "slack", []) == []
        conn.connect.assert_not_awaited()

    async def test_filter_unseen_fails_open_and_closes_connection(self, conn):
        conn.fetch.side_effect = RuntimeError("boom")
        assert await PostgresDedup().filter_unseen(TENANT, "slack", ["a", "b"]) == ["a", "b"]
        conn.close.assert_awaited_once()

    async def test_is_seen(self, conn):
        backend = PostgresDedup()
        assert await backend.is_seen(TENANT, "slack", "a") is True
        assert await backend.is_seen(TENANT, "slack", "zzz") is False

    async def test_mark_seen_is_stateless(self, conn):
        backend = PostgresDedup()
        assert await backend.mark_seen(TENANT, "slack", "a") is None
        assert await backend.mark_seen_batch(TENANT, "slack", ["a"]) is None
        conn.connect.assert_not_awaited()


class TestGetDedupBackend:
    def test_explicit_postgres(self):
        assert isinstance(get_dedup_backend("postgres"), PostgresDedup)

    def test_settings_driven_redis_with_ttl(self):
        settings = SimpleNamespace(company_brain_dedup_backend="redis_set", company_brain_dedup_ttl_days=3)
        with patch("src.config.settings.get_settings", return_value=settings):
            backend = get_dedup_backend()
        assert isinstance(backend, RedisSetDedup)
        assert backend._ttl_seconds == 3 * 86_400

    def test_settings_driven_postgres(self):
        settings = SimpleNamespace(company_brain_dedup_backend="postgres")
        with patch("src.config.settings.get_settings", return_value=settings):
            assert isinstance(get_dedup_backend(), PostgresDedup)
