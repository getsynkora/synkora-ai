"""Unit tests for src/services/video/kling_client.py."""

import base64
import hashlib
import hmac
import json
from unittest.mock import MagicMock, patch

import httpx
import pytest

from src.services.video import kling_client

MODULE = "src.services.video.kling_client"


class FakeClient:
    def __init__(self, response):
        self.response = response
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        return self.response

    async def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        return self.response


def _response(body, error=None):
    resp = MagicMock()
    resp.json.return_value = body
    resp.raise_for_status = MagicMock(side_effect=error)
    return resp


def _b64decode(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


class TestMakeJwt:
    def test_token_structure_and_signature(self, monkeypatch):
        monkeypatch.setattr(kling_client.time, "time", lambda: 1_000_000.9)

        token = kling_client._make_jwt("access", "secret")

        header, payload, signature = token.split(".")
        assert "=" not in token
        assert json.loads(_b64decode(header)) == {"alg": "HS256", "typ": "JWT"}
        assert json.loads(_b64decode(payload)) == {"iss": "access", "exp": 1_001_800, "nbf": 999_995}
        expected = hmac.new(b"secret", f"{header}.{payload}".encode(), hashlib.sha256).digest()
        assert _b64decode(signature) == expected

    def test_different_secret_changes_signature(self, monkeypatch):
        monkeypatch.setattr(kling_client.time, "time", lambda: 1_000_000)
        a = kling_client._make_jwt("access", "secret-a")
        b = kling_client._make_jwt("access", "secret-b")
        assert a.rsplit(".", 1)[0] == b.rsplit(".", 1)[0]
        assert a != b


class TestSubmitTextToVideo:
    async def test_submits_and_returns_nested_task_id(self):
        client = FakeClient(_response({"data": {"task_id": "task-1"}}))
        with (
            patch(f"{MODULE}.httpx.AsyncClient", return_value=client) as ctor,
            patch(f"{MODULE}._make_jwt", return_value="jwt-token") as make_jwt,
        ):
            task_id = await kling_client.submit_text_to_video("a cat", 30, "ak", "sk")

        assert task_id == "task-1"
        make_jwt.assert_called_once_with("ak", "sk")
        ctor.assert_called_once_with(timeout=30)
        method, url, kwargs = client.calls[0]
        assert method == "POST"
        assert url == "https://api.klingai.com/v1/videos/text2video"
        assert kwargs["headers"] == {"Authorization": "Bearer jwt-token", "Content-Type": "application/json"}
        assert kwargs["json"] == {
            "model_name": "kling-v1-5",
            "prompt": "a cat",
            "duration": "10",  # capped at 10 seconds
            "mode": "std",
            "aspect_ratio": "9:16",
        }

    async def test_top_level_task_id_and_custom_model(self):
        client = FakeClient(_response({"task_id": "task-2"}))
        with patch(f"{MODULE}.httpx.AsyncClient", return_value=client):
            task_id = await kling_client.submit_text_to_video("a dog", 5, "ak", "sk", model="kling-v2")

        assert task_id == "task-2"
        assert client.calls[0][2]["json"]["duration"] == "5"
        assert client.calls[0][2]["json"]["model_name"] == "kling-v2"

    async def test_missing_task_id_raises(self):
        client = FakeClient(_response({"code": 1, "data": {}}))
        with (
            patch(f"{MODULE}.httpx.AsyncClient", return_value=client),
            pytest.raises(ValueError, match="no task_id in response"),
        ):
            await kling_client.submit_text_to_video("p", 5, "ak", "sk")

    async def test_http_error_propagates(self):
        error = httpx.HTTPStatusError("401", request=MagicMock(), response=MagicMock())
        client = FakeClient(_response({}, error=error))
        with patch(f"{MODULE}.httpx.AsyncClient", return_value=client), pytest.raises(httpx.HTTPStatusError):
            await kling_client.submit_text_to_video("p", 5, "ak", "sk")


class TestPollTask:
    async def test_succeeded_returns_first_video_url(self):
        data = {"task_status": "succeed", "task_result": {"videos": [{"url": "https://v/1.mp4"}, {"url": "x"}]}}
        client = FakeClient(_response({"data": data}))
        with (
            patch(f"{MODULE}.httpx.AsyncClient", return_value=client),
            patch(f"{MODULE}._make_jwt", return_value="jwt-token"),
        ):
            result = await kling_client.poll_task("task-1", "ak", "sk")

        assert result == {"status": "succeed", "video_url": "https://v/1.mp4", "raw": data}
        method, url, kwargs = client.calls[0]
        assert method == "GET"
        assert url == "https://api.klingai.com/v1/videos/text2video/task-1"
        assert kwargs["headers"] == {"Authorization": "Bearer jwt-token"}

    async def test_succeeded_without_videos(self):
        client = FakeClient(_response({"data": {"task_status": "succeed", "task_result": {}}}))
        with patch(f"{MODULE}.httpx.AsyncClient", return_value=client):
            result = await kling_client.poll_task("task-1", "ak", "sk")

        assert result["status"] == "succeed"
        assert result["video_url"] is None

    async def test_processing_has_no_url(self):
        client = FakeClient(_response({"data": {"task_status": "processing"}}))
        with patch(f"{MODULE}.httpx.AsyncClient", return_value=client):
            result = await kling_client.poll_task("task-1", "ak", "sk")

        assert result == {"status": "processing", "video_url": None, "raw": {"task_status": "processing"}}

    async def test_missing_data_defaults(self):
        client = FakeClient(_response({}))
        with patch(f"{MODULE}.httpx.AsyncClient", return_value=client):
            result = await kling_client.poll_task("task-1", "ak", "sk")

        assert result == {"status": "", "video_url": None, "raw": {}}

    async def test_http_error_propagates(self):
        error = httpx.HTTPStatusError("500", request=MagicMock(), response=MagicMock())
        client = FakeClient(_response({}, error=error))
        with patch(f"{MODULE}.httpx.AsyncClient", return_value=client), pytest.raises(httpx.HTTPStatusError):
            await kling_client.poll_task("task-1", "ak", "sk")
