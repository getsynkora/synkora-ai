"""Unit tests for the streaming / credential paths of the OpenAI and Anthropic providers."""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from src.core.model_providers.anthropic_provider import AnthropicProvider
from src.core.model_providers.base import ModelConfig, ModelProviderType
from src.core.model_providers.openai_provider import OpenAIProvider

MESSAGES = [{"role": "system", "content": "Be brief"}, {"role": "user", "content": "Hi"}]


def _response(payload=None, error=None):
    resp = MagicMock()
    resp.raise_for_status = MagicMock(side_effect=error)
    resp.json.return_value = payload or {}
    return resp


def _stream_response(lines, error=None):
    resp = MagicMock()
    resp.raise_for_status = MagicMock(side_effect=error)

    async def aiter_lines():
        for line in lines:
            yield line

    resp.aiter_lines = aiter_lines
    return resp


def _client(module, *, post=None, get=None, stream_response=None):
    """Patch httpx.AsyncClient in the provider module; returns (patcher, client mock)."""
    client = MagicMock()
    client.post = post or AsyncMock()
    client.get = get or AsyncMock()
    stream_cm = MagicMock()
    stream_cm.__aenter__ = AsyncMock(return_value=stream_response)
    stream_cm.__aexit__ = AsyncMock(return_value=False)
    client.stream = MagicMock(return_value=stream_cm)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=client)
    cm.__aexit__ = AsyncMock(return_value=False)
    return patch(f"src.core.model_providers.{module}.httpx.AsyncClient", return_value=cm), client


def _http_error():
    return httpx.HTTPStatusError("401", request=MagicMock(), response=MagicMock(status_code=401))


class TestOpenAIProvider:
    def test_provider_type_and_org_header(self):
        provider = OpenAIProvider(api_key="sk-test", organization="org-1")
        assert provider.provider_type == ModelProviderType.OPENAI
        assert provider._get_headers() == {
            "Authorization": "Bearer sk-test",
            "Content-Type": "application/json",
            "OpenAI-Organization": "org-1",
        }
        assert "OpenAI-Organization" not in OpenAIProvider(api_key="sk-test")._get_headers()

    async def test_generate_includes_stop_and_maps_usage(self):
        provider = OpenAIProvider(api_key="sk-test")
        payload = {
            "id": "cmpl-1",
            "model": "gpt-4",
            "choices": [{"message": {"content": "hello"}, "finish_reason": "length"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        }
        patcher, client = _client("openai_provider", post=AsyncMock(return_value=_response(payload)))
        with patcher:
            result = await provider.generate(MESSAGES, ModelConfig(model="gpt-4", stop=["END"]))
        assert result.content == "hello"
        assert result.finish_reason == "length"
        assert result.usage == {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}
        args, kwargs = client.post.await_args
        assert args == ("https://api.openai.com/v1/chat/completions",)
        assert kwargs["json"]["stop"] == ["END"]
        assert kwargs["json"]["messages"] == MESSAGES

    async def test_generate_rejects_invalid_config(self):
        provider = OpenAIProvider(api_key="sk-test")
        patcher, client = _client("openai_provider")
        with patcher, pytest.raises(ValueError, match="Temperature"):
            await provider.generate(MESSAGES, ModelConfig(model="gpt-4", temperature=5))
        client.post.assert_not_awaited()

    async def test_generate_stream_yields_content_chunks(self):
        provider = OpenAIProvider(api_key="sk-test", base_url="https://proxy.test/v1")
        lines = [
            "",
            ": keep-alive",
            "data: " + json.dumps({"choices": [{"delta": {"role": "assistant"}}]}),
            "data: " + json.dumps({"choices": [{"delta": {"content": "Hel"}}]}),
            "data: {broken json",
            "data: " + json.dumps({"choices": []}),
            "data: " + json.dumps({"choices": [{"delta": {"content": "lo"}}]}),
            "data: [DONE]",
        ]
        patcher, client = _client("openai_provider", stream_response=_stream_response(lines))
        with patcher:
            chunks = [c async for c in provider.generate_stream(MESSAGES, ModelConfig(model="gpt-4", stop=["X"]))]
        assert chunks == ["Hel", "lo"]
        args, kwargs = client.stream.call_args
        assert args == ("POST", "https://proxy.test/v1/chat/completions")
        assert kwargs["json"]["stream"] is True
        assert kwargs["json"]["stop"] == ["X"]
        assert kwargs["headers"]["Authorization"] == "Bearer sk-test"

    async def test_generate_stream_without_stop_omits_key(self):
        provider = OpenAIProvider(api_key="sk-test")
        patcher, client = _client("openai_provider", stream_response=_stream_response([]))
        with patcher:
            chunks = [c async for c in provider.generate_stream(MESSAGES, ModelConfig(model="gpt-4"))]
        assert chunks == []
        assert "stop" not in client.stream.call_args.kwargs["json"]

    async def test_generate_stream_raises_http_error(self):
        provider = OpenAIProvider(api_key="sk-test")
        patcher, _ = _client("openai_provider", stream_response=_stream_response([], error=_http_error()))
        with patcher, pytest.raises(httpx.HTTPStatusError):
            _ = [c async for c in provider.generate_stream(MESSAGES, ModelConfig(model="gpt-4"))]

    async def test_validate_credentials_true(self):
        provider = OpenAIProvider(api_key="sk-test")
        patcher, client = _client("openai_provider", get=AsyncMock(return_value=_response()))
        with patcher:
            assert await provider.validate_credentials() is True
        client.get.assert_awaited_once_with(
            "https://api.openai.com/v1/models", headers=provider._get_headers(), timeout=10.0
        )

    async def test_validate_credentials_false_on_http_error(self):
        provider = OpenAIProvider(api_key="bad")
        patcher, _ = _client("openai_provider", get=AsyncMock(return_value=_response(error=_http_error())))
        with patcher:
            assert await provider.validate_credentials() is False

    async def test_validate_credentials_false_on_connection_error(self):
        provider = OpenAIProvider(api_key="bad")
        patcher, _ = _client("openai_provider", get=AsyncMock(side_effect=httpx.ConnectError("down")))
        with patcher:
            assert await provider.validate_credentials() is False

    def test_calculate_tokens(self):
        assert OpenAIProvider(api_key="k").calculate_tokens("a" * 41) == 10


class TestAnthropicProvider:
    def test_provider_type_and_headers(self):
        provider = AnthropicProvider(api_key="ak-test")
        assert provider.provider_type == ModelProviderType.ANTHROPIC
        assert provider._get_headers() == {
            "x-api-key": "ak-test",
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }

    async def test_generate_sends_system_and_stop_sequences(self):
        provider = AnthropicProvider(api_key="ak-test")
        payload = {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-x",
            "content": [{"text": "hey"}],
            "usage": {"input_tokens": 4, "output_tokens": 6},
            "stop_reason": "stop_sequence",
        }
        patcher, client = _client("anthropic_provider", post=AsyncMock(return_value=_response(payload)))
        with patcher:
            result = await provider.generate(MESSAGES, ModelConfig(model="claude-x", stop=["END"]))
        assert result.content == "hey"
        assert result.usage == {"prompt_tokens": 4, "completion_tokens": 6, "total_tokens": 10}
        assert result.finish_reason == "stop_sequence"
        assert result.metadata == {"id": "msg_1", "type": "message", "role": "assistant"}
        body = client.post.await_args.kwargs["json"]
        assert body["system"] == "Be brief"
        assert body["stop_sequences"] == ["END"]
        assert body["messages"] == [{"role": "user", "content": "Hi"}]

    async def test_generate_without_system_or_stop(self):
        provider = AnthropicProvider(api_key="ak-test")
        payload = {"model": "claude-x", "content": [{"text": "ok"}]}
        patcher, client = _client("anthropic_provider", post=AsyncMock(return_value=_response(payload)))
        with patcher:
            result = await provider.generate([{"role": "user", "content": "Hi"}], ModelConfig(model="claude-x"))
        body = client.post.await_args.kwargs["json"]
        assert "system" not in body
        assert "stop_sequences" not in body
        assert result.finish_reason == "end_turn"
        assert result.usage["total_tokens"] == 0

    async def test_generate_stream_yields_text_deltas(self):
        provider = AnthropicProvider(api_key="ak-test", base_url="https://proxy.test/v1")
        lines = [
            "",
            "event: content_block_delta",
            "data: " + json.dumps({"type": "message_start"}),
            "data: " + json.dumps({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hel"}}),
            "data: " + json.dumps({"type": "content_block_delta", "delta": {"type": "input_json_delta"}}),
            "data: not-json",
            "data: " + json.dumps({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "lo"}}),
            "data: " + json.dumps({"type": "message_stop"}),
        ]
        patcher, client = _client("anthropic_provider", stream_response=_stream_response(lines))
        with patcher:
            chunks = [c async for c in provider.generate_stream(MESSAGES, ModelConfig(model="claude-x", stop=["STOP"]))]
        assert chunks == ["Hel", "lo"]
        args, kwargs = client.stream.call_args
        assert args == ("POST", "https://proxy.test/v1/messages")
        assert kwargs["json"]["stream"] is True
        assert kwargs["json"]["system"] == "Be brief"
        assert kwargs["json"]["stop_sequences"] == ["STOP"]
        assert kwargs["json"]["messages"] == [{"role": "user", "content": "Hi"}]

    async def test_generate_stream_without_system_or_stop(self):
        provider = AnthropicProvider(api_key="ak-test")
        patcher, client = _client("anthropic_provider", stream_response=_stream_response([]))
        with patcher:
            chunks = [
                c
                async for c in provider.generate_stream(
                    [{"role": "user", "content": "Hi"}], ModelConfig(model="claude-x")
                )
            ]
        assert chunks == []
        body = client.stream.call_args.kwargs["json"]
        assert "system" not in body
        assert "stop_sequences" not in body

    async def test_generate_stream_raises_http_error(self):
        provider = AnthropicProvider(api_key="ak-test")
        patcher, _ = _client("anthropic_provider", stream_response=_stream_response([], error=_http_error()))
        with patcher, pytest.raises(httpx.HTTPStatusError):
            _ = [c async for c in provider.generate_stream(MESSAGES, ModelConfig(model="claude-x"))]

    async def test_generate_stream_rejects_invalid_config(self):
        provider = AnthropicProvider(api_key="ak-test")
        with pytest.raises(ValueError, match="max_tokens"):
            _ = [c async for c in provider.generate_stream(MESSAGES, ModelConfig(model="claude-x", max_tokens=0))]

    async def test_validate_credentials_true(self):
        provider = AnthropicProvider(api_key="ak-test")
        patcher, client = _client("anthropic_provider", post=AsyncMock(return_value=_response()))
        with patcher:
            assert await provider.validate_credentials() is True
        args, kwargs = client.post.await_args
        assert args == ("https://api.anthropic.com/v1/messages",)
        assert kwargs["json"]["max_tokens"] == 10
        assert kwargs["timeout"] == 10.0

    async def test_validate_credentials_false(self):
        provider = AnthropicProvider(api_key="bad")
        patcher, _ = _client("anthropic_provider", post=AsyncMock(return_value=_response(error=_http_error())))
        with patcher:
            assert await provider.validate_credentials() is False

    def test_calculate_tokens(self):
        assert AnthropicProvider(api_key="k").calculate_tokens("abcdefgh") == 2
