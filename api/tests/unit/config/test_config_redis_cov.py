"""Coverage tests for src/config/redis.py (sentinel + async client paths)."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import src.config.redis as redis_mod


@pytest.fixture(autouse=True)
def _reset_globals(monkeypatch):
    monkeypatch.setattr(redis_mod, "_redis_client", None)
    monkeypatch.setattr(redis_mod, "_redis_async_client", None)
    monkeypatch.setattr(redis_mod, "_redis_async_client_loop", None)
    for var in ("REDIS_SENTINEL_HOSTS", "REDIS_MASTER_NAME", "REDIS_SENTINEL_PASSWORD", "REDIS_PASSWORD"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def settings():
    s = MagicMock()
    s.redis_url = "redis://localhost:6379/0"
    s.redis_max_connections = 7
    with patch("src.config.settings.settings", s):
        yield s


def test_parse_sentinel_hosts():
    assert redis_mod._parse_sentinel_hosts("h1:1000, h2 ,h3:26380") == [("h1", 1000), ("h2", 26379), ("h3", 26380)]


class TestGetRedisSync:
    def test_sentinel_mode_with_password(self, settings, monkeypatch):
        monkeypatch.setenv("REDIS_SENTINEL_HOSTS", "s1:26379,s2")
        monkeypatch.setenv("REDIS_MASTER_NAME", "primary")
        monkeypatch.setenv("REDIS_SENTINEL_PASSWORD", "spw")
        monkeypatch.setenv("REDIS_PASSWORD", "rpw")

        with patch.object(redis_mod, "Sentinel") as sentinel_cls:
            client = redis_mod.get_redis()

        sentinel_cls.assert_called_once_with(
            [("s1", 26379), ("s2", 26379)],
            sentinel_kwargs={"password": "spw"},
            socket_timeout=5.0,
            socket_connect_timeout=5.0,
        )
        sentinel_cls.return_value.master_for.assert_called_once_with(
            "primary", socket_timeout=5.0, password="rpw", decode_responses=True, max_connections=7
        )
        assert client is sentinel_cls.return_value.master_for.return_value
        client.ping.assert_called_once()

    def test_sentinel_mode_without_password_uses_default_master(self, settings, monkeypatch):
        monkeypatch.setenv("REDIS_SENTINEL_HOSTS", "s1")

        with patch.object(redis_mod, "Sentinel") as sentinel_cls:
            redis_mod.get_redis()

        assert sentinel_cls.call_args.kwargs["sentinel_kwargs"] == {}
        assert sentinel_cls.return_value.master_for.call_args.args == ("mymaster",)

    def test_missing_redis_url_raises(self, settings):
        settings.redis_url = None

        with pytest.raises(ValueError, match="REDIS_URL is required"):
            redis_mod.get_redis()

        assert redis_mod._redis_client is None


class TestCloseRedisSync:
    def test_close_disconnects_pool_and_resets(self):
        client = MagicMock()
        redis_mod._redis_client = client

        redis_mod.close_redis()

        client.connection_pool.disconnect.assert_called_once()
        client.close.assert_called_once()
        assert redis_mod._redis_client is None

    def test_close_swallows_errors_and_still_resets(self):
        client = MagicMock()
        client.close.side_effect = RuntimeError("boom")
        redis_mod._redis_client = client

        redis_mod.close_redis()

        assert redis_mod._redis_client is None


class TestGetRedisAsync:
    def test_standard_mode_without_running_loop(self, settings):
        with patch("redis.asyncio.from_url") as from_url:
            client = redis_mod.get_redis_async()
            again = redis_mod.get_redis_async()

        from_url.assert_called_once_with(
            "redis://localhost:6379/0",
            decode_responses=True,
            max_connections=7,
            socket_timeout=5.0,
            socket_connect_timeout=5.0,
        )
        assert client is from_url.return_value
        assert again is client
        assert redis_mod._redis_async_client_loop is None

    async def test_client_recreated_when_loop_changes(self, settings):
        stale = MagicMock(name="stale")
        redis_mod._redis_async_client = stale
        redis_mod._redis_async_client_loop = MagicMock(name="other-loop")

        with patch("redis.asyncio.from_url") as from_url:
            client = redis_mod.get_redis_async()
            cached = redis_mod.get_redis_async()

        assert client is from_url.return_value
        assert client is not stale
        assert cached is client
        from_url.assert_called_once()

    def test_missing_redis_url_raises(self, settings):
        settings.redis_url = None

        with pytest.raises(ValueError, match="REDIS_URL is required"):
            redis_mod.get_redis_async()

    def test_sentinel_mode(self, settings, monkeypatch):
        monkeypatch.setenv("REDIS_SENTINEL_HOSTS", "s1:1,s2:2")
        monkeypatch.setenv("REDIS_SENTINEL_PASSWORD", "spw")
        monkeypatch.setenv("REDIS_PASSWORD", "rpw")

        with patch("redis.asyncio.sentinel.Sentinel") as sentinel_cls:
            client = redis_mod.get_redis_async()

        sentinel_cls.assert_called_once_with([("s1", 1), ("s2", 2)], sentinel_kwargs={"password": "spw"})
        sentinel_cls.return_value.master_for.assert_called_once_with(
            "mymaster", password="rpw", decode_responses=True, max_connections=7
        )
        assert client is sentinel_cls.return_value.master_for.return_value

    def test_sentinel_mode_without_password(self, settings, monkeypatch):
        monkeypatch.setenv("REDIS_SENTINEL_HOSTS", "s1")

        with patch("redis.asyncio.sentinel.Sentinel") as sentinel_cls:
            redis_mod.get_redis_async()

        assert sentinel_cls.call_args.kwargs["sentinel_kwargs"] == {}


class TestCloseRedisAsync:
    async def test_close_awaits_aclose_and_resets(self):
        client = MagicMock()
        client.aclose = AsyncMock()
        redis_mod._redis_async_client = client
        redis_mod._redis_async_client_loop = object()

        await redis_mod.close_redis_async()

        client.aclose.assert_awaited_once()
        assert redis_mod._redis_async_client is None
        assert redis_mod._redis_async_client_loop is None

    async def test_close_swallows_errors(self):
        client = MagicMock()
        client.aclose = AsyncMock(side_effect=RuntimeError("boom"))
        redis_mod._redis_async_client = client

        await redis_mod.close_redis_async()

        client.aclose.assert_awaited_once()
        assert redis_mod._redis_async_client is None

    async def test_close_without_client_is_noop(self):
        await redis_mod.close_redis_async()

        assert redis_mod._redis_async_client is None
