"""Coverage tests for the AI image generation internal tool."""

from __future__ import annotations

import base64
import sys
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.internal_tools import image_generation_tools as igt

MOD = "src.services.agents.internal_tools.image_generation_tools"


def _ctx(agent_id=None, db_session=None):
    return SimpleNamespace(tenant_id=uuid.uuid4(), agent_id=agent_id, db_session=db_session)


def _cfg(model: str, provider: str = "openai", api_base: str | None = None) -> dict:
    return {"model_name": model, "provider": provider, "api_key": "sk-x", "api_base": api_base}


def _scalar_result(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


class TestInternalGenerateImage:
    async def test_no_runtime_context(self):
        assert await igt.internal_generate_image("a cat") == {
            "success": False,
            "error": "No runtime context available.",
        }

    async def test_config_error_is_returned(self):
        err = {"success": False, "error": "nope"}
        with patch(f"{MOD}._load_image_llm_config", AsyncMock(return_value=err)):
            assert await igt.internal_generate_image("a cat", config={"_runtime_context": _ctx()}) == err

    async def test_google_model_routes_to_imagen(self):
        ctx = _ctx()
        with (
            patch(f"{MOD}._load_image_llm_config", AsyncMock(return_value=_cfg("imagen-3.0-generate-002", "google"))),
            patch(f"{MOD}._generate_google", AsyncMock(return_value={"success": True})) as gen,
        ):
            result = await igt.internal_generate_image("a cat", size=" Landscape ", config={"_runtime_context": ctx})
        assert result == {"success": True}
        kwargs = gen.await_args.kwargs
        assert kwargs["aspect_ratio"] == "16:9"
        assert kwargs["model"] == "imagen-3.0-generate-002"
        assert kwargs["tenant_id"] == str(ctx.tenant_id)
        assert len(kwargs["file_id"]) == 12

    async def test_grok_provider_uses_xai_defaults(self):
        with (
            patch(f"{MOD}._load_image_llm_config", AsyncMock(return_value=_cfg("anything", "XAI"))),
            patch(f"{MOD}._generate_openai_compat", AsyncMock(return_value={"success": True})) as gen,
        ):
            await igt.internal_generate_image("a cat", size="bogus", config={"_runtime_context": _ctx()})
        kwargs = gen.await_args.kwargs
        assert kwargs["api_base"] == "https://api.x.ai/v1"
        assert kwargs["model"] == "grok-2-image"
        assert kwargs["quality"] is None
        assert kwargs["size"] == "1024x1024"
        assert kwargs["provider_label"] == "xai"

    async def test_gpt_image_quality_mapping(self):
        with (
            patch(f"{MOD}._load_image_llm_config", AsyncMock(return_value=_cfg("gpt-image-1"))),
            patch(f"{MOD}._generate_openai_compat", AsyncMock(return_value={"success": True})) as gen,
        ):
            await igt.internal_generate_image(
                "a cat", size="portrait", quality="HD", config={"_runtime_context": _ctx()}
            )
        kwargs = gen.await_args.kwargs
        assert kwargs["quality"] == "high"
        assert kwargs["size"] == "1024x1536"
        assert kwargs["provider_label"] == "openai"

    async def test_dalle_quality_mapping(self):
        with (
            patch(f"{MOD}._load_image_llm_config", AsyncMock(return_value=_cfg("dall-e-3"))),
            patch(f"{MOD}._generate_openai_compat", AsyncMock(return_value={"success": True})) as gen,
        ):
            await igt.internal_generate_image("a cat", quality="high", config={"_runtime_context": _ctx()})
        assert gen.await_args.kwargs["quality"] == "hd"

    async def test_unsupported_model(self):
        with patch(f"{MOD}._load_image_llm_config", AsyncMock(return_value=_cfg("gpt-4o"))):
            result = await igt.internal_generate_image("a cat", config={"_runtime_context": _ctx()})
        assert result["success"] is False
        assert "'gpt-4o' is not a supported image generation model" in result["error"]


class TestLoadImageLlmConfig:
    async def test_missing_agent_context(self):
        result = await igt._load_image_llm_config(_ctx())
        assert result == {"success": False, "error": "No agent context available for image generation."}

    async def test_no_agent_metadata(self):
        db = MagicMock()
        db.execute = AsyncMock(return_value=_scalar_result(None))
        result = await igt._load_image_llm_config(_ctx(uuid.uuid4(), db))
        assert result["success"] is False
        assert "No image generation model configured" in result["error"]

    async def test_no_config_id_in_metadata(self):
        db = MagicMock()
        db.execute = AsyncMock(return_value=_scalar_result({"other": 1}))
        result = await igt._load_image_llm_config(_ctx(uuid.uuid4(), db))
        assert "No image generation model configured" in result["error"]

    async def test_config_row_missing(self):
        db = MagicMock()
        db.execute = AsyncMock(
            side_effect=[_scalar_result({"image_generation_llm_config_id": "cfg-1"}), _scalar_result(None)]
        )
        result = await igt._load_image_llm_config(_ctx(uuid.uuid4(), db))
        assert "'cfg-1' not found" in result["error"]

    async def test_config_disabled(self):
        cfg = SimpleNamespace(enabled=False, name="Images")
        db = MagicMock()
        db.execute = AsyncMock(
            side_effect=[_scalar_result({"image_generation_llm_config_id": "cfg-1"}), _scalar_result(cfg)]
        )
        result = await igt._load_image_llm_config(_ctx(uuid.uuid4(), db))
        assert result == {"success": False, "error": "Image generation LLM config 'Images' is disabled."}

    async def test_no_api_key(self):
        cfg = SimpleNamespace(enabled=True, name="Images", api_key="enc")
        db = MagicMock()
        db.execute = AsyncMock(
            side_effect=[_scalar_result({"image_generation_llm_config_id": "cfg-1"}), _scalar_result(cfg)]
        )
        with patch("src.services.agents.security.decrypt_value", return_value=""):
            result = await igt._load_image_llm_config(_ctx(uuid.uuid4(), db))
        assert result == {"success": False, "error": "Image generation LLM config has no API key."}

    async def test_success(self):
        cfg = SimpleNamespace(
            enabled=True, name="Images", api_key="enc", model_name="dall-e-3", provider="openai", api_base=None
        )
        db = MagicMock()
        db.execute = AsyncMock(
            side_effect=[_scalar_result({"image_generation_llm_config_id": "cfg-1"}), _scalar_result(cfg)]
        )
        with patch("src.services.agents.security.decrypt_value", return_value="sk-plain") as decrypt:
            result = await igt._load_image_llm_config(_ctx(uuid.uuid4(), db))
        decrypt.assert_called_once_with("enc")
        assert result == {"model_name": "dall-e-3", "provider": "openai", "api_key": "sk-plain", "api_base": None}

    async def test_db_error(self):
        db = MagicMock()
        db.execute = AsyncMock(side_effect=RuntimeError("db down"))
        result = await igt._load_image_llm_config(_ctx(uuid.uuid4(), db))
        assert result == {"success": False, "error": "Failed to load image generation config: db down"}


def _openai_client(image):
    client = MagicMock()
    client.images.generate = AsyncMock(return_value=SimpleNamespace(data=[image]))
    return client


class TestGenerateOpenAICompat:
    async def test_dalle_success(self):
        image = SimpleNamespace(b64_json=base64.b64encode(b"PNG").decode(), revised_prompt="a nicer cat")
        client = _openai_client(image)
        with (
            patch("openai.AsyncOpenAI", return_value=client) as ctor,
            patch(f"{MOD}._upload_to_s3", return_value="https://s3/img.png") as upload,
        ):
            result = await igt._generate_openai_compat(
                "a cat", "sk", "https://base", "dall-e-3", "1024x1024", "hd", "t1", "2026-01-01", "abc"
            )
        ctor.assert_called_once_with(api_key="sk", base_url="https://base")
        kwargs = client.images.generate.await_args.kwargs
        assert kwargs["response_format"] == "b64_json"
        assert kwargs["quality"] == "hd"
        upload.assert_called_once_with(b"PNG", "t1", "2026-01-01", "abc", "png")
        assert result["success"] is True
        assert result["url"] == "https://s3/img.png"
        assert result["revised_prompt"] == "a nicer cat"
        assert result["provider"] == "openai"

    async def test_gpt_image_omits_response_format_and_quality(self):
        image = SimpleNamespace(b64_json=None)
        client = _openai_client(image)
        with (
            patch("openai.AsyncOpenAI", return_value=client) as ctor,
            patch(f"{MOD}._upload_to_s3", return_value=None),
        ):
            result = await igt._generate_openai_compat(
                "a cat", "sk", None, "gpt-image-1", "1024x1024", None, "t", "d", "f"
            )
        ctor.assert_called_once_with(api_key="sk")
        kwargs = client.images.generate.await_args.kwargs
        assert "response_format" not in kwargs
        assert "quality" not in kwargs
        assert result["revised_prompt"] == "a cat"
        assert result["url"] is None

    async def test_failure(self):
        client = MagicMock()
        client.images.generate = AsyncMock(side_effect=RuntimeError("quota"))
        with patch("openai.AsyncOpenAI", return_value=client):
            result = await igt._generate_openai_compat("a cat", "sk", None, "dall-e-2", "s", None, "t", "d", "f")
        assert result == {"success": False, "error": "Image generation failed: quota"}


@pytest.fixture
def real_google_modules(monkeypatch):
    """Drop MagicMock stand-ins that other test modules leave in sys.modules for the google packages.

    Several pre-existing test files replace ``google*`` / ``googleapiclient*`` in ``sys.modules`` at import
    time and never restore them, so without this the code under test would import a mock instead of the
    library, depending on collection order.
    """
    for name in list(sys.modules):
        if name.split(".")[0] in {"google", "googleapiclient"} and isinstance(sys.modules[name], MagicMock):
            monkeypatch.delitem(sys.modules, name)


@pytest.mark.usefixtures("real_google_modules")
class TestGenerateGoogle:
    async def test_success(self):
        response = SimpleNamespace(generated_images=[SimpleNamespace(image=SimpleNamespace(image_bytes=b"IMG"))])
        client = MagicMock()
        client.models.generate_images.return_value = response
        with (
            patch("google.genai.Client", return_value=client) as ctor,
            patch(f"{MOD}._upload_to_s3", return_value="https://s3/g.png") as upload,
        ):
            result = await igt._generate_google("a cat", "gk", "1:1", "t1", "d", "f")
        ctor.assert_called_once_with(api_key="gk")
        call = client.models.generate_images.call_args.kwargs
        assert call["model"] == "imagen-3.0-generate-002"
        assert call["config"].aspect_ratio == "1:1"
        upload.assert_called_once_with(b"IMG", "t1", "d", "f", "png")
        assert result["success"] is True
        assert result["provider"] == "google"
        assert result["size"] == "1:1"

    async def test_no_images(self):
        client = MagicMock()
        client.models.generate_images.return_value = SimpleNamespace(generated_images=[])
        with patch("google.genai.Client", return_value=client):
            result = await igt._generate_google("a cat", "gk", "1:1", "t1", "d", "f")
        assert result["success"] is False
        assert "returned no images" in result["error"]

    async def test_failure(self):
        with patch("google.genai.Client", side_effect=RuntimeError("bad key")):
            result = await igt._generate_google("a cat", "gk", "1:1", "t1", "d", "f")
        assert result == {"success": False, "error": "Google Imagen generation failed: bad key"}


class TestUploadToS3:
    def test_success(self):
        s3 = MagicMock()
        s3.generate_presigned_url.return_value = "https://signed"
        with patch("src.services.storage.s3_storage.get_s3_storage", return_value=s3):
            assert igt._upload_to_s3(b"x", "t1", "2026-01-01", "abc", "png") == "https://signed"
        s3.upload_file.assert_called_once_with(
            file_content=b"x", key="generated-images/t1/2026-01-01/abc.png", content_type="image/png"
        )

    def test_failure_returns_none(self):
        with patch("src.services.storage.s3_storage.get_s3_storage", side_effect=RuntimeError("no s3")):
            assert igt._upload_to_s3(b"x", "t1", "d", "f", "png") is None
