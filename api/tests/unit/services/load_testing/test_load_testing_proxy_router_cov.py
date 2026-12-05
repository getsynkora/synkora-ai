"""Unit tests for the load-testing LLM proxy router (DB and Redis mocked)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from src.models.proxy_config import ProxyConfig, ProxyProvider
from src.services.load_testing.mock_providers import AnthropicMockProvider, GoogleMockProvider, OpenAIMockProvider
from src.services.load_testing.mock_providers.base import MockError
from src.services.load_testing.proxy_router import LLMProxyRouter

MOCK_CONFIG = {
    "latency": {"ttft_min_ms": 0, "ttft_max_ms": 0, "inter_token_min_ms": 0, "inter_token_max_ms": 0},
    "response": {"min_tokens": 8, "max_tokens": 8},
    "errors": {"rate": 0.0},
}


def _config(provider=ProxyProvider.OPENAI, **overrides):
    values = {
        "id": "cfg-1",
        "provider": provider,
        "is_active": True,
        "mock_config": dict(MOCK_CONFIG),
        "default_mock_config": {"default": True},
        "rate_limit": 5,
        "usage_count": 0,
        "total_tokens_generated": 0,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _db_returning(config):
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = config
    db.execute.return_value = result
    return db


@pytest.fixture
def redis():
    client = MagicMock()
    client.get.return_value = None
    with patch("src.config.redis.get_redis", return_value=client):
        yield client


class TestGetProvider:
    async def test_invalid_key(self):
        router = LLMProxyRouter(_db_returning(None))
        with pytest.raises(HTTPException) as exc:
            await router.get_provider("sk-nope")
        assert exc.value.status_code == 401

    async def test_inactive_key(self):
        router = LLMProxyRouter(_db_returning(_config(is_active=False)))
        with pytest.raises(HTTPException) as exc:
            await router.get_provider("sk-off")
        assert exc.value.status_code == 403

    async def test_creates_and_caches_provider(self):
        config = _config()
        db = _db_returning(config)
        router = LLMProxyRouter(db)
        first = await router.get_provider("sk-ok")
        second = await router.get_provider("sk-ok")
        assert first[0] is config
        assert isinstance(first[1], OpenAIMockProvider)
        assert second[1] is first[1]
        db.execute.assert_awaited_once()
        assert ProxyConfig.hash_api_key("sk-ok") in router._provider_cache

    @pytest.mark.parametrize(
        ("provider", "cls"),
        [
            (ProxyProvider.OPENAI, OpenAIMockProvider),
            (ProxyProvider.ANTHROPIC, AnthropicMockProvider),
            (ProxyProvider.GOOGLE, GoogleMockProvider),
            (ProxyProvider.AZURE_OPENAI, OpenAIMockProvider),
            (ProxyProvider.CUSTOM, OpenAIMockProvider),
        ],
    )
    def test_create_provider_by_type(self, provider, cls):
        created = LLMProxyRouter(AsyncMock())._create_provider(_config(provider))
        assert type(created) is cls
        assert created.config == MOCK_CONFIG

    def test_create_provider_falls_back_to_default_mock_config(self):
        created = LLMProxyRouter(AsyncMock())._create_provider(_config(mock_config=None))
        assert created.config == {"default": True}


class TestRedisTracking:
    async def test_rate_limit_allows_and_increments(self, redis):
        assert await LLMProxyRouter(AsyncMock()).check_rate_limit(_config()) is True
        pipe = redis.pipeline.return_value
        pipe.incr.assert_called_once_with("proxy:cfg-1:ratelimit")
        pipe.expire.assert_called_once_with("proxy:cfg-1:ratelimit", 1)
        pipe.execute.assert_called_once_with()

    async def test_rate_limit_below_limit(self, redis):
        redis.get.return_value = b"4"
        assert await LLMProxyRouter(AsyncMock()).check_rate_limit(_config()) is True

    async def test_rate_limit_exceeded(self, redis):
        redis.get.return_value = b"5"
        with pytest.raises(HTTPException) as exc:
            await LLMProxyRouter(AsyncMock()).check_rate_limit(_config())
        assert exc.value.status_code == 429
        assert exc.value.headers == {"Retry-After": "1"}
        redis.pipeline.assert_not_called()

    async def test_track_usage(self, redis):
        db = AsyncMock()
        config = _config()
        await LLMProxyRouter(db).track_usage(config, tokens=12)
        assert config.usage_count == 1
        assert config.total_tokens_generated == 12
        pipe = redis.pipeline.return_value
        assert [c.args[0] for c in pipe.incr.call_args_list] == [
            "proxy:cfg-1:requests:hour",
            "proxy:cfg-1:requests:day",
        ]
        assert [c.args for c in pipe.expire.call_args_list] == [
            ("proxy:cfg-1:requests:hour", 3600),
            ("proxy:cfg-1:requests:day", 86400),
        ]
        pipe.execute.assert_called_once_with()
        db.commit.assert_awaited_once()

    async def test_track_error(self, redis):
        await LLMProxyRouter(AsyncMock()).track_error(_config())
        pipe = redis.pipeline.return_value
        pipe.incr.assert_called_once_with("proxy:cfg-1:errors:day")
        pipe.expire.assert_called_once_with("proxy:cfg-1:errors:day", 86400)
        pipe.execute.assert_called_once_with()


def _router_with(config, provider):
    router = LLMProxyRouter(AsyncMock())
    router.get_provider = AsyncMock(return_value=(config, provider))
    router.check_rate_limit = AsyncMock(return_value=True)
    router.track_usage = AsyncMock()
    router.track_error = AsyncMock()
    return router


class TestChatCompletion:
    async def test_non_stream_tracks_completion_tokens(self):
        config = _config()
        router = _router_with(config, OpenAIMockProvider(MOCK_CONFIG))
        resp = await router.handle_chat_completion("k", {"messages": []})
        assert resp["object"] == "chat.completion"
        router.check_rate_limit.assert_awaited_once_with(config)
        router.track_usage.assert_awaited_once_with(config, 8)

    async def test_stream_counts_content_chunks(self):
        config = _config()
        router = _router_with(config, OpenAIMockProvider(MOCK_CONFIG))
        stream = await router.handle_chat_completion("k", {"stream": True})
        chunks = [c async for c in stream]
        assert chunks[-1] == "data: [DONE]\n\n"
        content_chunks = sum(1 for c in chunks if "content" in c or "text" in c)
        assert content_chunks >= 6
        router.track_usage.assert_awaited_once_with(config, content_chunks)

    async def test_mock_error_becomes_http_error(self):
        config = _config()
        provider = MagicMock()
        provider.generate_response = AsyncMock(side_effect=MockError("timeout", "Request timed out.", 504))
        router = _router_with(config, provider)
        with pytest.raises(HTTPException) as exc:
            await router.handle_chat_completion("k", {})
        assert (exc.value.status_code, exc.value.detail) == (504, "Request timed out.")
        router.track_error.assert_awaited_once_with(config)
        router.track_usage.assert_not_awaited()

    async def test_unexpected_error_becomes_500(self):
        config = _config()
        provider = MagicMock()
        provider.generate_response = AsyncMock(side_effect=RuntimeError("kaboom"))
        router = _router_with(config, provider)
        with pytest.raises(HTTPException) as exc:
            await router.handle_chat_completion("k", {})
        assert (exc.value.status_code, exc.value.detail) == (500, "kaboom")
        router.track_error.assert_awaited_once_with(config)


class TestAnthropicMessages:
    async def test_forces_anthropic_provider(self):
        config = _config()
        router = _router_with(config, OpenAIMockProvider(MOCK_CONFIG))
        resp = await router.handle_anthropic_messages("k", {"messages": []})
        assert resp["type"] == "message"
        router.track_usage.assert_awaited_once_with(config, 8)

    async def test_stream(self):
        config = _config(ProxyProvider.ANTHROPIC)
        router = _router_with(config, AnthropicMockProvider(MOCK_CONFIG))
        stream = await router.handle_anthropic_messages("k", {}, stream=True)
        chunks = [c async for c in stream]
        assert chunks[0].startswith("event: message_start")
        assert chunks[-1].startswith("event: message_stop")
        router.track_usage.assert_awaited_once()

    async def test_mock_error(self):
        config = _config(ProxyProvider.ANTHROPIC)
        provider = AnthropicMockProvider({**MOCK_CONFIG, "errors": {"rate": 1.0, "types": ["rate_limit"]}})
        router = _router_with(config, provider)
        with pytest.raises(HTTPException) as exc:
            await router.handle_anthropic_messages("k", {})
        assert exc.value.status_code == 429
        router.track_error.assert_awaited_once_with(config)

    async def test_unexpected_error(self):
        config = _config(ProxyProvider.ANTHROPIC)
        provider = AnthropicMockProvider(MOCK_CONFIG)
        router = _router_with(config, provider)
        router.track_usage.side_effect = RuntimeError("db gone")
        with pytest.raises(HTTPException) as exc:
            await router.handle_anthropic_messages("k", {})
        assert (exc.value.status_code, exc.value.detail) == (500, "db gone")
        router.track_error.assert_awaited_once_with(config)


class TestGoogleGenerate:
    async def test_forces_google_provider(self):
        config = _config()
        router = _router_with(config, OpenAIMockProvider(MOCK_CONFIG))
        resp = await router.handle_google_generate("k", "gemini-pro", {"contents": []})
        assert resp["candidates"][0]["finishReason"] == "STOP"
        router.track_usage.assert_awaited_once_with(config, 8)

    async def test_stream(self):
        config = _config(ProxyProvider.GOOGLE)
        router = _router_with(config, GoogleMockProvider(MOCK_CONFIG))
        stream = await router.handle_google_generate("k", "gemini-pro", {}, stream=True)
        chunks = [c async for c in stream]
        assert chunks
        router.track_usage.assert_awaited_once_with(config, len(chunks))

    async def test_mock_error(self):
        config = _config(ProxyProvider.GOOGLE)
        provider = GoogleMockProvider({**MOCK_CONFIG, "errors": {"rate": 1.0, "types": ["authentication"]}})
        router = _router_with(config, provider)
        with pytest.raises(HTTPException) as exc:
            await router.handle_google_generate("k", "gemini-pro", {})
        assert exc.value.status_code == 401
        router.track_error.assert_awaited_once_with(config)

    async def test_unexpected_error(self):
        config = _config(ProxyProvider.GOOGLE)
        router = _router_with(config, GoogleMockProvider(MOCK_CONFIG))
        router.track_usage.side_effect = RuntimeError("db gone")
        with pytest.raises(HTTPException) as exc:
            await router.handle_google_generate("k", "gemini-pro", {})
        assert exc.value.status_code == 500
        router.track_error.assert_awaited_once_with(config)


class TestGetModels:
    async def test_openai_provider_lists_models(self):
        provider = OpenAIMockProvider({"models": {"allowed": ["m1"]}})
        router = _router_with(_config(), provider)
        assert [m["id"] for m in (await router.get_models("k"))["data"]] == ["m1"]

    async def test_other_provider_returns_generic_list(self):
        router = _router_with(_config(ProxyProvider.ANTHROPIC), AnthropicMockProvider(MOCK_CONFIG))
        assert await router.get_models("k") == {
            "object": "list",
            "data": [{"id": "mock-model", "object": "model", "owned_by": "synkora"}],
        }
