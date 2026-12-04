"""Unit tests for src/services/voice/voice_service.py (provider wiring, error paths, usage tracking)."""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.voice_api_key import VoiceProvider
from src.models.voice_usage import OperationType, VoiceUsage
from src.services.voice.elevenlabs_provider import ElevenLabsProvider
from src.services.voice.openai_provider import OpenAITTSProvider, OpenAIWhisperProvider
from src.services.voice.voice_service import VoiceService

MODULE = "src.services.voice.voice_service"


@pytest.fixture
def db():
    session = MagicMock()
    session.execute = AsyncMock()
    session.commit = AsyncMock()
    return session


@pytest.fixture
def service(db):
    return VoiceService(db, uuid.uuid4())


class TestGetApiKey:
    async def test_returns_decrypted_key(self, service, db):
        result = MagicMock()
        result.scalar_one_or_none.return_value = MagicMock(api_key_encrypted="enc")
        db.execute.return_value = result

        with patch(f"{MODULE}.decrypt_value", return_value="plain") as decrypt:
            assert await service._get_api_key(VoiceProvider.OPENAI_TTS) == "plain"
        decrypt.assert_called_once_with("enc")

    async def test_missing_record_returns_none(self, service, db):
        result = MagicMock()
        result.scalar_one_or_none.return_value = None
        db.execute.return_value = result

        assert await service._get_api_key(VoiceProvider.ELEVENLABS) is None

    async def test_db_error_returns_none(self, service, db):
        db.execute.side_effect = RuntimeError("db down")

        assert await service._get_api_key(VoiceProvider.OPENAI_WHISPER) is None

    async def test_decrypt_error_returns_none(self, service, db):
        result = MagicMock()
        result.scalar_one_or_none.return_value = MagicMock(api_key_encrypted="enc")
        db.execute.return_value = result

        with patch(f"{MODULE}.decrypt_value", side_effect=ValueError("bad token")):
            assert await service._get_api_key(VoiceProvider.OPENAI_TTS) is None


class TestGetSttProvider:
    async def test_creates_and_caches_whisper_provider(self, service):
        with patch.object(service, "_get_api_key", AsyncMock(return_value="sk-1")) as get_key:
            provider = await service._get_stt_provider("openai_whisper", {"model": "whisper-large"})
            again = await service._get_stt_provider("openai_whisper")

        assert isinstance(provider, OpenAIWhisperProvider)
        assert provider.api_key == "sk-1"
        assert provider.model == "whisper-large"
        assert again is provider
        get_key.assert_awaited_once_with(VoiceProvider.OPENAI_WHISPER)

    async def test_unknown_provider_raises(self, service):
        with patch.object(service, "_get_api_key", AsyncMock()) as get_key:
            with pytest.raises(ValueError, match="Unknown STT provider: deepgram"):
                await service._get_stt_provider("deepgram")
        get_key.assert_not_awaited()


class TestGetTtsProvider:
    async def test_creates_and_caches_openai_tts(self, service):
        with patch.object(service, "_get_api_key", AsyncMock(return_value="sk-1")) as get_key:
            provider = await service._get_tts_provider("openai_tts")
            again = await service._get_tts_provider("openai_tts")

        assert isinstance(provider, OpenAITTSProvider)
        assert provider.api_key == "sk-1"
        assert again is provider
        get_key.assert_awaited_once_with(VoiceProvider.OPENAI_TTS)

    async def test_creates_elevenlabs(self, service):
        with patch.object(service, "_get_api_key", AsyncMock(return_value="xi-1")) as get_key:
            provider = await service._get_tts_provider("elevenlabs", {"model_id": "eleven_turbo_v2"})

        assert isinstance(provider, ElevenLabsProvider)
        assert provider.api_key == "xi-1"
        assert provider.model_id == "eleven_turbo_v2"
        assert service._tts_providers == {"elevenlabs": provider}
        get_key.assert_awaited_once_with(VoiceProvider.ELEVENLABS)

    async def test_unknown_provider_raises(self, service):
        with pytest.raises(ValueError, match="Unknown TTS provider: polly"):
            await service._get_tts_provider("polly")


class TestOperationErrors:
    async def test_transcribe_error_is_reraised_and_not_tracked(self, service):
        stt = MagicMock()
        stt.transcribe = AsyncMock(side_effect=RuntimeError("stt failed"))
        with (
            patch.object(service, "_get_stt_provider", AsyncMock(return_value=stt)),
            patch.object(service, "_track_usage", AsyncMock()) as track,
            pytest.raises(RuntimeError, match="stt failed"),
        ):
            await service.transcribe(b"audio")
        track.assert_not_awaited()

    async def test_synthesize_error_is_reraised_and_not_tracked(self, service):
        tts = MagicMock()
        tts.synthesize = AsyncMock(side_effect=RuntimeError("tts failed"))
        with (
            patch.object(service, "_get_tts_provider", AsyncMock(return_value=tts)),
            patch.object(service, "_track_usage", AsyncMock()) as track,
            pytest.raises(RuntimeError, match="tts failed"),
        ):
            await service.synthesize("hello")
        track.assert_not_awaited()

    async def test_get_voices_error_is_reraised(self, service):
        with pytest.raises(ValueError, match="Unknown TTS provider: nope"):
            await service.get_voices(provider="nope")

    async def test_get_voices_passes_language(self, service):
        tts = MagicMock()
        tts.get_voices = AsyncMock(return_value=[{"id": "v"}])
        with patch.object(service, "_get_tts_provider", AsyncMock(return_value=tts)) as get_provider:
            assert await service.get_voices(provider="elevenlabs", language="de") == [{"id": "v"}]
        get_provider.assert_awaited_once_with("elevenlabs")
        tts.get_voices.assert_awaited_once_with("de")


class TestSupportedProviders:
    async def test_lists_stt_and_tts(self, service):
        providers = await service.get_supported_providers()

        assert [p["id"] for p in providers["stt"]] == ["openai_whisper"]
        assert [p["id"] for p in providers["tts"]] == ["openai_tts", "elevenlabs"]
        assert all(p["requires_api_key"] for p in providers["stt"] + providers["tts"])


class TestTrackUsage:
    async def test_unknown_provider_is_not_recorded(self, service, db):
        await service._track_usage("mystery", OperationType.TTS, 10)

        db.add.assert_not_called()
        db.commit.assert_not_awaited()

    async def test_tts_usage_recorded(self, service, db):
        agent_id = uuid.uuid4()

        await service._track_usage("elevenlabs", OperationType.TTS, 1000, duration_seconds=7.9, agent_id=agent_id)

        usage = db.add.call_args.args[0]
        assert isinstance(usage, VoiceUsage)
        assert usage.tenant_id == service.tenant_id
        assert usage.agent_id == agent_id
        assert usage.provider == VoiceProvider.ELEVENLABS
        assert usage.operation_type == OperationType.TTS
        assert usage.input_length == 1000
        assert usage.output_length == 7
        assert usage.cost == pytest.approx(0.30)
        db.commit.assert_awaited_once()

    async def test_tts_usage_without_duration(self, service, db):
        await service._track_usage("openai_tts", OperationType.TTS, 2000)

        usage = db.add.call_args.args[0]
        assert usage.input_length == 2000
        assert usage.output_length == 0
        assert usage.cost == pytest.approx(0.03)

    async def test_stt_usage_recorded(self, service, db):
        await service._track_usage("openai_whisper", OperationType.STT, 750, duration_seconds=61.2)

        usage = db.add.call_args.args[0]
        assert usage.provider == VoiceProvider.OPENAI_WHISPER
        assert usage.input_length == 61
        assert usage.output_length == 750
        assert usage.cost == pytest.approx(0.006 / 60)

    async def test_commit_failure_is_swallowed(self, service, db):
        db.commit.side_effect = RuntimeError("db down")

        result = await service._track_usage("openai_tts", OperationType.TTS, 5)

        assert result is None
        db.add.assert_called_once()
        db.commit.assert_awaited_once()


class TestCalculateCost:
    def test_tts_rate_per_character(self, service):
        assert service._calculate_cost(VoiceProvider.OPENAI_TTS, OperationType.TTS, 1000) == pytest.approx(0.015)

    def test_stt_estimated_from_characters(self, service):
        cost = service._calculate_cost(VoiceProvider.OPENAI_WHISPER, OperationType.STT, 1500)
        assert cost == pytest.approx(2 * 0.006 / 60)

    def test_unsupported_combination_costs_nothing(self, service):
        assert service._calculate_cost(VoiceProvider.ELEVENLABS, OperationType.STT, 1000) == 0
        assert service._calculate_cost(VoiceProvider.OPENAI_WHISPER, OperationType.TTS, 1000) == 0
