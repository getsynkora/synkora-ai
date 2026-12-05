"""Error-path unit tests for src/services/voice/openai_provider.py."""

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from src.services.voice.openai_provider import OpenAITTSProvider, OpenAIWhisperProvider

CLIENT = "src.services.voice.openai_provider.httpx.AsyncClient"


def _failing_client(error: Exception):
    client = MagicMock()
    client.post = AsyncMock(side_effect=error)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    return client


class TestWhisperTransportError:
    async def test_transport_error_propagates_unchanged(self):
        provider = OpenAIWhisperProvider(api_key="sk-test")
        client = _failing_client(httpx.ConnectError("network down"))

        with patch(CLIENT, return_value=client), pytest.raises(httpx.ConnectError, match="network down"):
            await provider.transcribe(b"audio", language="en", prompt="names", temperature=0.2)

        kwargs = client.post.await_args.kwargs
        assert client.post.await_args.args[0].endswith("/audio/transcriptions")
        assert kwargs["data"] == {"model": "whisper-1", "language": "en", "prompt": "names", "temperature": 0.2}
        assert kwargs["headers"] == {"Authorization": "Bearer sk-test"}


class TestTtsErrors:
    async def test_transport_error_propagates_unchanged(self):
        provider = OpenAITTSProvider(api_key="sk-test")
        client = _failing_client(httpx.ReadTimeout("too slow"))

        with patch(CLIENT, return_value=client), pytest.raises(httpx.ReadTimeout, match="too slow"):
            await provider.synthesize("hello", speed="9")

        payload = client.post.await_args.kwargs["json"]
        assert payload["input"] == "hello"
        assert payload["voice"] == "alloy"
        assert "speed" not in payload  # out-of-range speed is dropped

    async def test_http_status_error_is_wrapped(self):
        provider = OpenAITTSProvider(api_key="sk-test")
        response = MagicMock()
        response.raise_for_status.side_effect = httpx.HTTPStatusError(
            "400", request=MagicMock(), response=MagicMock(status_code=400, text="bad input")
        )
        client = MagicMock()
        client.post = AsyncMock(return_value=response)
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)

        with patch(CLIENT, return_value=client), pytest.raises(Exception, match="Speech synthesis failed: bad input"):
            await provider.synthesize("hello", speed=1.5)

        assert client.post.await_args.kwargs["json"]["speed"] == 1.5

    def test_supported_languages(self):
        languages = OpenAITTSProvider(api_key="sk-test").get_supported_languages()

        assert {"en", "zh", "de"} <= set(languages)
        assert len(languages) == len(set(languages))
