"""Unit tests for src/services/video/minimax_client.py."""

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from src.services.video import minimax_client

MODULE = "src.services.video.minimax_client"


class FakeClient:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        if self.error:
            raise self.error
        return self.response

    async def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        if self.error:
            raise self.error
        return self.response


def _response(body, error=None):
    resp = MagicMock()
    resp.json.return_value = body
    resp.raise_for_status = MagicMock(side_effect=error)
    return resp


class TestSubmitTextToVideo:
    async def test_submits_and_returns_task_id(self):
        client = FakeClient(_response({"task_id": "mm-1"}))
        with patch(f"{MODULE}.httpx.AsyncClient", return_value=client) as ctor:
            task_id = await minimax_client.submit_text_to_video("a cat", 6, "group-1", "key-1")

        assert task_id == "mm-1"
        ctor.assert_called_once_with(timeout=30)
        method, url, kwargs = client.calls[0]
        assert method == "POST"
        assert url == "https://api.minimaxi.com/v1/video_generation"
        assert kwargs["headers"] == {"Authorization": "Bearer key-1", "Content-Type": "application/json"}
        assert kwargs["params"] == {"GroupId": "group-1"}
        assert kwargs["json"] == {"model": "video-01", "prompt": "a cat"}

    async def test_custom_model(self):
        client = FakeClient(_response({"task_id": "mm-2"}))
        with patch(f"{MODULE}.httpx.AsyncClient", return_value=client):
            await minimax_client.submit_text_to_video("p", 6, "g", "k", model="video-02")

        assert client.calls[0][2]["json"]["model"] == "video-02"

    async def test_missing_task_id_raises(self):
        client = FakeClient(_response({"base_resp": {"status_code": 1004}}))
        with (
            patch(f"{MODULE}.httpx.AsyncClient", return_value=client),
            pytest.raises(ValueError, match="no task_id in response"),
        ):
            await minimax_client.submit_text_to_video("p", 6, "g", "k")

    async def test_http_error_propagates(self):
        error = httpx.HTTPStatusError("401", request=MagicMock(), response=MagicMock())
        client = FakeClient(_response({}, error=error))
        with patch(f"{MODULE}.httpx.AsyncClient", return_value=client), pytest.raises(httpx.HTTPStatusError):
            await minimax_client.submit_text_to_video("p", 6, "g", "k")


class TestPollTask:
    async def test_processing(self):
        body = {"status": "Processing"}
        client = FakeClient(_response(body))
        with patch(f"{MODULE}.httpx.AsyncClient", return_value=client):
            result = await minimax_client.poll_task("mm-1", "group-1", "key-1")

        assert result == {"status": "Processing", "video_url": None, "raw": body}
        method, url, kwargs = client.calls[0]
        assert method == "GET"
        assert url == "https://api.minimaxi.com/v1/query/video_generation"
        assert kwargs["headers"] == {"Authorization": "Bearer key-1"}
        assert kwargs["params"] == {"task_id": "mm-1", "GroupId": "group-1"}

    async def test_success_with_direct_video_url(self):
        body = {"status": "Success", "video_url": "https://cdn/video.mp4"}
        client = FakeClient(_response(body))
        with (
            patch(f"{MODULE}.httpx.AsyncClient", return_value=client),
            patch(f"{MODULE}._fetch_file_url", AsyncMock()) as fetch,
        ):
            result = await minimax_client.poll_task("mm-1", "g", "k")

        assert result == {"status": "Success", "video_url": "https://cdn/video.mp4", "raw": body}
        fetch.assert_not_awaited()

    async def test_success_without_any_url(self):
        client = FakeClient(_response({"status": "Success"}))
        with patch(f"{MODULE}.httpx.AsyncClient", return_value=client):
            result = await minimax_client.poll_task("mm-1", "g", "k")

        assert result["status"] == "Success"
        assert result["video_url"] is None

    async def test_missing_status_defaults_to_empty(self):
        client = FakeClient(_response({}))
        with patch(f"{MODULE}.httpx.AsyncClient", return_value=client):
            result = await minimax_client.poll_task("mm-1", "g", "k")

        assert result == {"status": "", "video_url": None, "raw": {}}

    async def test_http_error_propagates(self):
        error = httpx.HTTPStatusError("500", request=MagicMock(), response=MagicMock())
        client = FakeClient(_response({}, error=error))
        with patch(f"{MODULE}.httpx.AsyncClient", return_value=client), pytest.raises(httpx.HTTPStatusError):
            await minimax_client.poll_task("mm-1", "g", "k")


class TestFetchFileUrl:
    async def test_returns_download_url(self):
        client = FakeClient(_response({"file": {"download_url": "https://cdn/file.mp4"}}))
        with patch(f"{MODULE}.httpx.AsyncClient", return_value=client):
            url = await minimax_client._fetch_file_url("file-1", "group-1", "key-1")

        assert url == "https://cdn/file.mp4"
        method, called_url, kwargs = client.calls[0]
        assert method == "GET"
        assert called_url == "https://api.minimaxi.com/v1/files/retrieve"
        assert kwargs["headers"] == {"Authorization": "Bearer key-1"}
        assert kwargs["params"] == {"file_id": "file-1", "GroupId": "group-1"}

    async def test_missing_file_returns_none(self):
        client = FakeClient(_response({}))
        with patch(f"{MODULE}.httpx.AsyncClient", return_value=client):
            assert await minimax_client._fetch_file_url("file-1", "g", "k") is None

    async def test_http_error_is_swallowed(self):
        error = httpx.HTTPStatusError("404", request=MagicMock(), response=MagicMock())
        client = FakeClient(_response({}, error=error))
        with patch(f"{MODULE}.httpx.AsyncClient", return_value=client):
            assert await minimax_client._fetch_file_url("file-1", "g", "k") is None

    async def test_transport_error_is_swallowed(self):
        client = FakeClient(error=httpx.ConnectError("down"))
        with patch(f"{MODULE}.httpx.AsyncClient", return_value=client):
            assert await minimax_client._fetch_file_url("file-1", "g", "k") is None
        assert len(client.calls) == 1
