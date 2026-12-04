"""Error-path unit tests for src/services/voice/elevenlabs_provider.py."""

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from src.services.voice.elevenlabs_provider import ElevenLabsProvider

CLIENT = "src.services.voice.elevenlabs_provider.httpx.AsyncClient"


def _client(*, status_error: bool = False, transport_error: Exception | None = None):
    """Build an AsyncClient mock whose get/post either fail at transport level or return an error response."""
    response = MagicMock()
    if status_error:
        error_response = MagicMock(status_code=429, text="quota exceeded")
        response.raise_for_status.side_effect = httpx.HTTPStatusError(
            "429", request=MagicMock(), response=error_response
        )
    method = AsyncMock(return_value=response, side_effect=transport_error)
    client = MagicMock()
    client.post = method
    client.get = method
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    return client


@pytest.fixture
def provider():
    return ElevenLabsProvider(api_key="xi-key")


class TestHttpStatusErrors:
    async def test_synthesize(self, provider):
        with patch(CLIENT, return_value=_client(status_error=True)):
            with pytest.raises(Exception, match="Speech synthesis failed: quota exceeded"):
                await provider.synthesize("hello")

    async def test_get_voices(self, provider):
        with patch(CLIENT, return_value=_client(status_error=True)):
            with pytest.raises(Exception, match="Failed to fetch voices: quota exceeded"):
                await provider.get_voices()

    async def test_get_models(self, provider):
        with patch(CLIENT, return_value=_client(status_error=True)):
            with pytest.raises(Exception, match="Failed to fetch models: quota exceeded"):
                await provider.get_models()

    async def test_get_user_info(self, provider):
        with patch(CLIENT, return_value=_client(status_error=True)):
            with pytest.raises(Exception, match="Failed to fetch user info: quota exceeded"):
                await provider.get_user_info()


class TestTransportErrorsPropagateUnchanged:
    async def test_synthesize(self, provider):
        client = _client(transport_error=httpx.ConnectError("network down"))
        with patch(CLIENT, return_value=client), pytest.raises(httpx.ConnectError, match="network down"):
            await provider.synthesize("hello", voice_id="v1")
        assert client.post.await_args.args[0].endswith("/text-to-speech/v1")

    async def test_get_voices(self, provider):
        client = _client(transport_error=httpx.ConnectError("network down"))
        with patch(CLIENT, return_value=client), pytest.raises(httpx.ConnectError, match="network down"):
            await provider.get_voices()
        client.get.assert_awaited_once()

    async def test_get_models(self, provider):
        client = _client(transport_error=httpx.ReadTimeout("too slow"))
        with patch(CLIENT, return_value=client), pytest.raises(httpx.ReadTimeout, match="too slow"):
            await provider.get_models()
        assert client.get.await_args.args[0].endswith("/models")

    async def test_get_user_info(self, provider):
        client = _client(transport_error=httpx.ReadTimeout("too slow"))
        with patch(CLIENT, return_value=client), pytest.raises(httpx.ReadTimeout, match="too slow"):
            await provider.get_user_info()
        assert client.get.await_args.args[0].endswith("/user")
