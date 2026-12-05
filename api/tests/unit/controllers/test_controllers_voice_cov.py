"""Additional coverage tests for the voice controller (upload validation and failure paths)."""

import uuid
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import src.controllers.voice as voice_mod
from src.controllers.voice import MAX_AUDIO_FILE_SIZE, _validate_audio_file, voice_router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.models.voice_api_key import VoiceApiKey, VoiceProvider
from src.services.auth_service import AuthService

MP3 = b"\xff\xfb\x90\x00" + b"\x00" * 64


@pytest.fixture(autouse=True)
def admin_role(monkeypatch):
    monkeypatch.setattr(AuthService, "check_permission", AsyncMock(return_value=True))


@pytest.fixture
def db():
    mock_db = AsyncMock()
    mock_db.add = MagicMock()
    return mock_db


@pytest.fixture
def tenant_id():
    return uuid.uuid4()


@pytest.fixture
def client(db, tenant_id):
    app = FastAPI()
    app.include_router(voice_router)

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: tenant_id
    app.dependency_overrides[get_current_account] = lambda: MagicMock(id=uuid.uuid4())
    return TestClient(app)


@pytest.fixture
def service(monkeypatch):
    instance = MagicMock()
    instance.transcribe = AsyncMock(return_value={"text": "hello"})
    instance.synthesize = AsyncMock(return_value=b"audio-bytes")
    instance.get_voices = AsyncMock(return_value=[])
    instance.get_supported_providers = AsyncMock(return_value={})
    monkeypatch.setattr(voice_mod, "VoiceService", MagicMock(return_value=instance))
    return instance


def _upload(filename="clip.mp3", content_type="audio/mpeg"):
    return SimpleNamespace(filename=filename, content_type=content_type)


class TestValidateAudioFile:
    def test_file_over_the_size_limit(self):
        with pytest.raises(HTTPException) as exc:
            _validate_audio_file(_upload(), b"\xff\xfb" + b"\x00" * MAX_AUDIO_FILE_SIZE)

        assert exc.value.status_code == 413
        assert "25 MB" in exc.value.detail

    def test_extension_that_is_not_audio(self):
        with pytest.raises(HTTPException) as exc:
            _validate_audio_file(_upload(filename="payload.EXE"), MP3)

        assert exc.value.status_code == 400
        assert "Invalid audio file extension" in exc.value.detail

    def test_unexpected_mime_type_is_only_logged(self, caplog):
        with caplog.at_level("WARNING", logger="src.controllers.voice"):
            assert _validate_audio_file(_upload(content_type="application/octet-stream"), MP3) is None

        assert "Unexpected audio MIME type: application/octet-stream" in caplog.text

    def test_mp4_container_is_accepted(self):
        m4a = b"\x00\x00\x00\x20ftypM4A " + b"\x00" * 32

        assert _validate_audio_file(_upload(filename="voice.m4a", content_type="audio/mp4"), m4a) is None

    def test_content_that_is_not_audio(self):
        with pytest.raises(HTTPException) as exc:
            _validate_audio_file(_upload(), b"MZ" + b"\x90" * 32)

        assert exc.value.status_code == 400
        assert "does not match expected audio format" in exc.value.detail


class TestTranscribe:
    def _post(self, client, **params):
        return client.post("/transcribe", files={"file": ("clip.mp3", BytesIO(MP3), "audio/mpeg")}, params=params)

    def test_agent_id_is_passed_as_uuid(self, client, service):
        agent_id = uuid.uuid4()
        response = self._post(client, agent_id=str(agent_id))

        assert response.status_code == 200
        assert service.transcribe.await_args.kwargs["agent_id"] == agent_id

    def test_invalid_agent_id(self, client, service):
        response = self._post(client, agent_id="nope")

        assert response.status_code == 400
        assert response.json()["detail"] == "Invalid agent ID format"
        service.transcribe.assert_not_awaited()

    def test_provider_value_error_is_400(self, client, service):
        service.transcribe.side_effect = ValueError("No API key configured for openai_whisper")
        response = self._post(client)

        assert response.status_code == 400
        assert response.json()["detail"] == "No API key configured for openai_whisper"

    def test_unexpected_failure_is_500(self, client, service):
        service.transcribe.side_effect = RuntimeError("provider timeout")
        response = self._post(client)

        assert response.status_code == 500
        assert response.json()["detail"] == "Transcription failed"


class TestSynthesize:
    def test_provider_value_error_is_400(self, client, service):
        service.synthesize.side_effect = ValueError("Text is too long")
        response = client.post("/synthesize", json={"text": "hi"})

        assert response.status_code == 400
        assert response.json()["detail"] == "Text is too long"

    def test_unexpected_failure_is_500(self, client, service):
        service.synthesize.side_effect = RuntimeError("provider down")
        response = client.post("/synthesize", json={"text": "hi"})

        assert response.status_code == 500
        assert response.json()["detail"] == "Synthesis failed"


class TestListingFailures:
    def test_list_voices_failure(self, client, service):
        service.get_voices.side_effect = RuntimeError("boom")
        response = client.get("/voices?provider=elevenlabs&language=de")

        assert response.status_code == 500
        assert response.json()["detail"] == "Failed to list voices"
        service.get_voices.assert_awaited_once_with(provider="elevenlabs", language="de")

    def test_list_providers_failure(self, client, service):
        service.get_supported_providers.side_effect = RuntimeError("boom")
        response = client.get("/providers")

        assert response.status_code == 500
        assert response.json()["detail"] == "Failed to list providers"

    def test_list_api_keys_failure(self, client, db):
        db.execute.side_effect = RuntimeError("boom")
        response = client.get("/api-keys")

        assert response.status_code == 500
        assert response.json()["detail"] == "Failed to list API keys"

    def test_usage_failure(self, client, db):
        db.execute.side_effect = RuntimeError("boom")
        response = client.get("/usage")

        assert response.status_code == 500
        assert response.json()["detail"] == "Failed to get usage statistics"


class TestApiKeys:
    def test_new_key_is_stored_encrypted(self, client, db, tenant_id):
        db.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=None))
        with patch.object(voice_mod, "encrypt_value", side_effect=lambda v: f"enc({v})"):
            response = client.post("/api-keys", json={"provider": "ElevenLabs", "api_key": "sk-123"})

        assert response.status_code == 201
        assert response.json()["message"] == "API key for ElevenLabs saved successfully"
        added = db.add.call_args.args[0]
        assert isinstance(added, VoiceApiKey)
        assert (added.tenant_id, added.provider) == (tenant_id, VoiceProvider.ELEVENLABS)
        assert added.api_key_encrypted == "enc(sk-123)"
        assert added.is_active is True
        db.commit.assert_awaited_once()

    def test_save_failure_rolls_back(self, client, db):
        db.execute.side_effect = RuntimeError("boom")
        response = client.post("/api-keys", json={"provider": "openai_tts", "api_key": "sk-123"})

        assert response.status_code == 500
        assert response.json()["detail"] == "Failed to save API key"
        db.rollback.assert_awaited_once()

    def test_delete_failure_rolls_back(self, client, db):
        db.execute.side_effect = RuntimeError("boom")
        response = client.delete(f"/api-keys/{uuid.uuid4()}")

        assert response.status_code == 500
        assert response.json()["detail"] == "Failed to delete API key"
        db.rollback.assert_awaited_once()
