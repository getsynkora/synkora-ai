"""Coverage tests for Higgsfield internal tools."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.internal_tools import higgsfield_tools as hf

MOD = "src.services.agents.internal_tools.higgsfield_tools"
FACTORY = "src.core.database.get_async_session_factory"
RESOLVER = "src.services.agents.credential_resolver.CredentialResolver"
DECRYPT = "src.services.agents.security.decrypt_value"
CFG = {
    "token": "id:secret",
    "tenant_id": "ten",
    "image_model": "img/model",
    "video_model": "vid/model",
    "image_to_video_model": "i2v/model",
    "timeout": 10.0,
}
CTX = SimpleNamespace(agent_id=uuid.uuid4(), tenant_id=uuid.uuid4())


def _resp(status_code=200, payload=None, text="", content=b""):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = payload
    resp.text = text
    resp.content = content
    return resp


def _http_client(post=None, get=None):
    client = MagicMock()
    client.post = AsyncMock(return_value=post)
    client.get = AsyncMock(side_effect=get) if isinstance(get, list | Exception) else AsyncMock(return_value=get)
    factory = MagicMock()
    factory.return_value.__aenter__ = AsyncMock(return_value=client)
    factory.return_value.__aexit__ = AsyncMock(return_value=False)
    return factory, client


def _session_factory(*scalars):
    results = []
    for value in scalars:
        result = MagicMock()
        result.scalar_one_or_none.return_value = value
        results.append(result)
    db = MagicMock()
    db.execute = AsyncMock(side_effect=results)
    session_cm = MagicMock()
    session_cm.__aenter__ = AsyncMock(return_value=db)
    session_cm.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=MagicMock(return_value=session_cm))


class TestGetConfig:
    async def test_tool_not_linked(self):
        with patch(FACTORY, _session_factory(None)), pytest.raises(ValueError, match="No integration configured"):
            await hf._get_higgsfield_config(CTX, "tool_x")

    async def test_no_active_integration(self):
        tool = SimpleNamespace(oauth_app_id=uuid.uuid4())
        with (
            patch(FACTORY, _session_factory(tool, None)),
            patch(RESOLVER),
            pytest.raises(ValueError, match="No active Higgsfield integration"),
        ):
            await hf._get_higgsfield_config(CTX, "tool_x")

    async def test_missing_token(self):
        tool = SimpleNamespace(oauth_app_id=uuid.uuid4())
        app = SimpleNamespace(api_token=None)
        with (
            patch(FACTORY, _session_factory(tool, app)),
            patch(RESOLVER),
            pytest.raises(ValueError, match="API key is missing"),
        ):
            await hf._get_higgsfield_config(CTX, "tool_x")

    async def test_malformed_token(self):
        tool = SimpleNamespace(oauth_app_id=uuid.uuid4())
        app = SimpleNamespace(api_token="enc")
        with (
            patch(FACTORY, _session_factory(tool, app)),
            patch(RESOLVER),
            patch(DECRYPT, return_value="nocolon"),
            pytest.raises(ValueError, match="KEY_ID:KEY_SECRET"),
        ):
            await hf._get_higgsfield_config(CTX, "tool_x")

    async def test_success_with_defaults_and_overrides(self):
        tool = SimpleNamespace(oauth_app_id=uuid.uuid4())
        tenant = uuid.uuid4()
        app = SimpleNamespace(api_token="enc", tenant_id=tenant, config={"image_model": "x/y", "timeout_seconds": 60})
        with patch(FACTORY, _session_factory(tool, app)), patch(RESOLVER), patch(DECRYPT, return_value=" id:secret "):
            cfg = await hf._get_higgsfield_config(CTX, "tool_x")
        assert cfg == {
            "token": "id:secret",
            "tenant_id": str(tenant),
            "image_model": "x/y",
            "video_model": hf.DEFAULT_VIDEO_MODEL,
            "image_to_video_model": hf.DEFAULT_IMAGE_TO_VIDEO_MODEL,
            "timeout": 60.0,
        }

    async def test_shared_tenant_when_app_has_none(self):
        tool = SimpleNamespace(oauth_app_id=uuid.uuid4())
        app = SimpleNamespace(api_token="enc", tenant_id=None, config=None)
        with patch(FACTORY, _session_factory(tool, app)), patch(RESOLVER), patch(DECRYPT, return_value="id:secret"):
            cfg = await hf._get_higgsfield_config(CTX, "tool_x")
        assert cfg["tenant_id"] == "shared"
        assert cfg["image_model"] == hf.DEFAULT_IMAGE_MODEL
        assert cfg["timeout"] == 300.0


class TestSubmitAndWait:
    async def test_rejected_submission(self):
        factory, _ = _http_client(post=_resp(422, text="bad prompt"))
        with patch(f"{MOD}.httpx.AsyncClient", factory):
            result = await hf._submit_and_wait(CFG, "/img/model/", {"prompt": "p"})
        assert result == {"success": False, "error": "Higgsfield rejected the request (422): bad prompt"}

    async def test_completed_after_polling(self):
        done = {"status": "completed", "images": [{"url": "https://h/i.png"}]}
        factory, client = _http_client(
            post=_resp(200, {"request_id": "r1"}),
            get=[_resp(200, {"status": "in_progress"}), _resp(200, done)],
        )
        with patch(f"{MOD}.httpx.AsyncClient", factory), patch(f"{MOD}.asyncio.sleep", AsyncMock()) as sleep:
            result = await hf._submit_and_wait(CFG, "/img/model/", {"prompt": "p"})
        assert result == {"success": True, "request_id": "r1", "status": done}
        assert client.post.await_args.args[0] == f"{hf.API_BASE}/img/model"
        assert client.post.await_args.kwargs["headers"]["Authorization"] == "Key id:secret"
        assert client.get.await_args.args[0] == f"{hf.API_BASE}/requests/r1/status"
        assert sleep.await_count == 2

    async def test_status_check_failure(self):
        factory, _ = _http_client(post=_resp(200, {"request_id": "r1", "status_url": "https://s"}), get=_resp(500))
        with patch(f"{MOD}.httpx.AsyncClient", factory), patch(f"{MOD}.asyncio.sleep", AsyncMock()):
            result = await hf._submit_and_wait(CFG, "m", {})
        assert result == {"success": False, "request_id": "r1", "error": "Status check failed (500)"}

    async def test_timeout_returns_pending(self):
        factory, client = _http_client(post=_resp(200, {"request_id": "r1"}))
        with (
            patch(f"{MOD}.httpx.AsyncClient", factory),
            patch(f"{MOD}.time.monotonic", side_effect=[0.0, 100.0]),
        ):
            result = await hf._submit_and_wait(CFG, "m", {})
        assert result["success"] is False
        assert result["pending"] is True
        assert result["request_id"] == "r1"
        client.get.assert_not_awaited()

    @pytest.mark.parametrize(
        ("status", "expected"),
        [
            ({"status": "nsfw"}, "Rejected by content moderation (nsfw)."),
            ({"status": "canceled"}, "Generation was canceled."),
            ({"status": "failed", "error": "gpu oom"}, "Generation failed: gpu oom"),
            ({"status": "failed"}, "Generation failed: unknown"),
        ],
    )
    async def test_terminal_failures(self, status, expected):
        factory, _ = _http_client(post=_resp(200, {"request_id": "r1"}), get=_resp(200, status))
        with patch(f"{MOD}.httpx.AsyncClient", factory), patch(f"{MOD}.asyncio.sleep", AsyncMock()):
            result = await hf._submit_and_wait(CFG, "m", {})
        assert result == {"success": False, "request_id": "r1", "error": expected}


class TestPersist:
    async def test_copies_to_storage(self):
        resp = _resp(200, content=b"BYTES")
        factory, client = _http_client(get=resp)
        s3 = MagicMock()
        s3.generate_presigned_url.return_value = "https://signed"
        with (
            patch(f"{MOD}.httpx.AsyncClient", factory),
            patch("src.services.storage.s3_storage.get_s3_storage", return_value=s3),
        ):
            url = await hf._persist("https://h/i.png", "ten", "png", "image/png")
        assert url == "https://signed"
        client.get.assert_awaited_once_with("https://h/i.png")
        kwargs = s3.upload_file.call_args.kwargs
        assert kwargs["file_content"] == b"BYTES"
        assert kwargs["content_type"] == "image/png"
        assert kwargs["key"].startswith("generated-media/ten/")
        assert kwargs["key"].endswith(".png")

    async def test_falls_back_to_original_url(self):
        factory, _ = _http_client(get=RuntimeError("download failed"))
        with patch(f"{MOD}.httpx.AsyncClient", factory):
            assert await hf._persist("https://h/i.png", "ten", "png", "image/png") == "https://h/i.png"


class TestGenerateImage:
    async def test_no_runtime_context(self):
        assert await hf.internal_higgsfield_generate_image("p") == {
            "success": False,
            "error": "No runtime context available.",
        }

    async def test_blank_prompt(self):
        result = await hf.internal_higgsfield_generate_image("  ", runtime_context=CTX)
        assert result == {"success": False, "error": "prompt is required."}

    async def test_success_with_context_from_config(self):
        waited = {"success": True, "request_id": "r1", "status": {"images": [{"url": "https://h/i.png"}]}}
        with (
            patch(f"{MOD}._get_higgsfield_config", AsyncMock(return_value=CFG)),
            patch(f"{MOD}._submit_and_wait", AsyncMock(return_value=waited)) as submit,
            patch(f"{MOD}._persist", AsyncMock(return_value="https://ours/i.png")) as persist,
        ):
            result = await hf.internal_higgsfield_generate_image(
                "a cat", aspect_ratio="16:9", config={"_runtime_context": CTX}
            )
        submit.assert_awaited_once_with(CFG, "img/model", {"prompt": "a cat", "aspect_ratio": "16:9"})
        persist.assert_awaited_once_with("https://h/i.png", "ten", "png", "image/png")
        assert result["success"] is True
        assert result["url"] == "https://ours/i.png"
        assert result["size"] == "16:9"
        assert result["request_id"] == "r1"

    async def test_submit_failure_passthrough(self):
        failure = {"success": False, "error": "rejected"}
        with (
            patch(f"{MOD}._get_higgsfield_config", AsyncMock(return_value=CFG)),
            patch(f"{MOD}._submit_and_wait", AsyncMock(return_value=failure)),
        ):
            assert await hf.internal_higgsfield_generate_image("a cat", runtime_context=CTX) == failure

    async def test_no_image_in_result(self):
        waited = {"success": True, "request_id": "r1", "status": {"images": []}}
        with (
            patch(f"{MOD}._get_higgsfield_config", AsyncMock(return_value=CFG)),
            patch(f"{MOD}._submit_and_wait", AsyncMock(return_value=waited)),
        ):
            result = await hf.internal_higgsfield_generate_image("a cat", model="custom/m", runtime_context=CTX)
        assert result == {"success": False, "request_id": "r1", "error": "No image in the result."}

    async def test_config_error(self):
        with patch(f"{MOD}._get_higgsfield_config", AsyncMock(side_effect=ValueError("not connected"))):
            result = await hf.internal_higgsfield_generate_image("a cat", runtime_context=CTX)
        assert result == {"success": False, "error": "not connected"}


class TestGenerateVideo:
    async def test_no_runtime_context(self):
        result = await hf.internal_higgsfield_generate_video("p")
        assert result == {"success": False, "error": "No runtime context available."}

    async def test_requires_prompt_or_image(self):
        result = await hf.internal_higgsfield_generate_video("", runtime_context=CTX)
        assert result == {"success": False, "error": "prompt or image_url is required."}

    async def test_text_to_video(self):
        waited = {"success": True, "request_id": "r2", "status": {"video": {"url": "https://h/v.mp4"}}}
        with (
            patch(f"{MOD}._get_higgsfield_config", AsyncMock(return_value=CFG)),
            patch(f"{MOD}._submit_and_wait", AsyncMock(return_value=waited)) as submit,
            patch(f"{MOD}._persist", AsyncMock(return_value="https://ours/v.mp4")) as persist,
        ):
            result = await hf.internal_higgsfield_generate_video(
                "a wave", duration=99, aspect_ratio="9:16", runtime_context=CTX
            )
        _, model_path, body = submit.await_args.args
        assert model_path == "vid/model"
        assert body == {
            "duration": 15,
            "resolution": "720p",
            "generate_audio": True,
            "prompt": "a wave",
            "aspect_ratio": "9:16",
        }
        persist.assert_awaited_once_with("https://h/v.mp4", "ten", "mp4", "video/mp4")
        assert result["video_url"] == "https://ours/v.mp4"
        assert result["duration"] == 15

    async def test_image_to_video_omits_aspect_ratio(self):
        waited = {"success": True, "request_id": "r2", "status": {"video": {"url": "https://h/v.mp4"}}}
        with (
            patch(f"{MOD}._get_higgsfield_config", AsyncMock(return_value=CFG)),
            patch(f"{MOD}._submit_and_wait", AsyncMock(return_value=waited)) as submit,
            patch(f"{MOD}._persist", AsyncMock(return_value="u")),
        ):
            result = await hf.internal_higgsfield_generate_video(
                "", image_url="https://x/i.png", duration=1, aspect_ratio="9:16", config={"_runtime_context": CTX}
            )
        _, model_path, body = submit.await_args.args
        assert model_path == "i2v/model"
        assert body == {"duration": 4, "resolution": "720p", "generate_audio": True, "image_url": "https://x/i.png"}
        assert result["success"] is True

    async def test_submit_failure_passthrough(self):
        failure = {"success": False, "pending": True, "request_id": "r"}
        with (
            patch(f"{MOD}._get_higgsfield_config", AsyncMock(return_value=CFG)),
            patch(f"{MOD}._submit_and_wait", AsyncMock(return_value=failure)),
        ):
            assert await hf.internal_higgsfield_generate_video("a wave", runtime_context=CTX) == failure

    async def test_no_video_in_result(self):
        waited = {"success": True, "request_id": "r2", "status": {}}
        with (
            patch(f"{MOD}._get_higgsfield_config", AsyncMock(return_value=CFG)),
            patch(f"{MOD}._submit_and_wait", AsyncMock(return_value=waited)),
        ):
            result = await hf.internal_higgsfield_generate_video("a wave", runtime_context=CTX)
        assert result == {"success": False, "request_id": "r2", "error": "No video in the result."}

    async def test_exception(self):
        with patch(f"{MOD}._get_higgsfield_config", AsyncMock(side_effect=ValueError("no key"))):
            result = await hf.internal_higgsfield_generate_video("a wave", runtime_context=CTX)
        assert result == {"success": False, "error": "no key"}


class TestCheckRequest:
    async def test_no_runtime_context(self):
        result = await hf.internal_higgsfield_check_request("r1")
        assert result == {"success": False, "error": "No runtime context available."}

    async def _check(self, resp):
        factory, client = _http_client(get=resp)
        with (
            patch(f"{MOD}._get_higgsfield_config", AsyncMock(return_value=CFG)),
            patch(f"{MOD}.httpx.AsyncClient", factory),
        ):
            result = await hf.internal_higgsfield_check_request("r1", config={"_runtime_context": CTX})
        assert client.get.await_args.args[0] == f"{hf.API_BASE}/requests/r1/status"
        return result

    async def test_http_error(self):
        assert await self._check(_resp(404)) == {"success": False, "error": "Status check failed (404)"}

    async def test_in_progress(self):
        result = await self._check(_resp(200, {"status": "queued"}))
        assert result == {"success": True, "status": "queued", "request_id": "r1"}

    async def test_failed(self):
        result = await self._check(_resp(200, {"status": "failed", "error": "oom"}))
        assert result == {"success": False, "status": "failed", "request_id": "r1", "error": "oom"}

    async def test_completed(self):
        payload = {
            "status": "completed",
            "images": [{"url": "https://h/i.png"}, "junk"],
            "video": {"url": "https://h/v"},
        }
        result = await self._check(_resp(200, payload))
        assert result == {
            "success": True,
            "status": "completed",
            "request_id": "r1",
            "image_urls": ["https://h/i.png"],
            "video_urls": ["https://h/v"],
        }

    async def test_exception(self):
        with patch(f"{MOD}._get_higgsfield_config", AsyncMock(side_effect=ValueError("no key"))):
            result = await hf.internal_higgsfield_check_request("r1", runtime_context=CTX)
        assert result == {"success": False, "error": "no key"}
