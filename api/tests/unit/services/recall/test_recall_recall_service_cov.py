"""Unit tests for src/services/recall/recall_service.py."""

import base64
import hashlib
import hmac
import time
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.services.recall import recall_service as mod
from src.services.recall.recall_service import BOT_STATUS_CODES, RecallService


class _Ctx:
    """Async context manager yielding a fixed value."""

    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, *exc):
        return False


def _response(status, payload=None):
    response = MagicMock()
    response.status = status
    response.json = AsyncMock(return_value=payload)
    return response


@pytest.fixture
def http(monkeypatch):
    """Patch aiohttp.ClientSession; queue responses with http.queue(...)."""
    session = MagicMock()
    responses = []

    def _next(*_args, **_kwargs):
        item = responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return _Ctx(item)

    session.post = MagicMock(side_effect=_next)
    session.get = MagicMock(side_effect=_next)
    session.queue = responses.append
    monkeypatch.setattr(mod.aiohttp, "ClientSession", lambda: _Ctx(session))
    return session


@pytest.fixture
def service():
    return RecallService("api-key", region="eu-central-1", webhook_base_url="https://api.example.com")


def test_init_builds_base_url_and_headers(service):
    assert service.base_url == "https://eu-central-1.recall.ai/api/v1"
    assert service.headers == {"Authorization": "Token api-key", "Content-Type": "application/json"}
    assert service.webhook_base_url == "https://api.example.com"
    assert RecallService("k").region == "us-east-1"
    assert BOT_STATUS_CODES["done"] == "Recording complete and processed"


async def test_send_bot_builds_default_payload(service, http):
    http.queue(_response(201, {"id": "bot-1", "status": {"code": "ready"}}))
    join_at = datetime(2026, 1, 2, 3, 4, tzinfo=UTC)

    result = await service.send_bot_to_meeting("https://meet/x", join_at=join_at, agent_id="agent-9")

    assert result["success"] is True
    assert result["data"] == {
        "bot_id": "bot-1",
        "status": "ready",
        "meeting_url": "https://meet/x",
        "bot_name": "Synkora Agent",
        "join_at": join_at.isoformat(),
    }
    args, kwargs = http.post.call_args
    assert args == ("https://eu-central-1.recall.ai/api/v1/bot/",)
    payload = kwargs["json"]
    assert payload["automatic_leave"] == {"waiting_room_timeout": 300, "noone_joined_timeout": 120}
    assert payload["metadata"] == {"synkora_agent_id": "agent-9"}
    assert payload["recording_config"]["transcript"] == {"provider": {"recallai_streaming": {}}}
    endpoint = payload["recording_config"]["realtime_endpoints"][0]
    assert endpoint["url"] == "https://api.example.com/api/webhooks/recall?agent_id=agent-9"
    assert "transcript.data" in endpoint["events"]


async def test_send_bot_respects_custom_config(http):
    service = RecallService("k")
    http.queue(_response(200, {"id": "bot-2"}))
    config = {"transcript": {"provider": {"custom": {}}}}

    result = await service.send_bot_to_meeting(
        "https://meet/y", bot_name="Notes", automatic_leave={"waiting_room_timeout": 1}, recording_config=config
    )

    assert result["data"]["status"] is None
    assert result["data"]["join_at"] is None
    assert result["message"] == "Bot 'Notes' sent to join meeting"
    payload = http.post.call_args.kwargs["json"]
    assert payload["recording_config"] == {"transcript": {"provider": {"custom": {}}}}
    assert payload["automatic_leave"] == {"waiting_room_timeout": 1}
    assert "metadata" not in payload
    assert "join_at" not in payload


async def test_send_bot_webhook_url_without_agent(service, http):
    http.queue(_response(200, {"id": "bot-3"}))
    await service.send_bot_to_meeting("https://meet/z")
    endpoint = http.post.call_args.kwargs["json"]["recording_config"]["realtime_endpoints"][0]
    assert endpoint["url"] == "https://api.example.com/api/webhooks/recall"


async def test_send_bot_api_error_and_exception(service, http):
    http.queue(_response(400, {"detail": "bad meeting url"}))
    assert await service.send_bot_to_meeting("nope") == {"success": False, "error": "bad meeting url"}

    http.queue(RuntimeError("connection reset"))
    assert await service.send_bot_to_meeting("nope") == {"success": False, "error": "connection reset"}


async def test_get_bot_success(service, http):
    http.queue(
        _response(
            200,
            {
                "status": {"code": "done", "message": "finished"},
                "meeting_url": {"url": "https://meet/x"},
                "bot_name": "Notes",
                "join_at": "2026-01-01T00:00:00Z",
                "recordings": [{"id": "r1"}],
                "media_shortcuts": {
                    "video_mixed": {"data": {"download_url": "https://video"}},
                    "transcript": {"data": {"download_url": "https://transcript"}},
                },
                "created_at": "2026-01-01",
            },
        )
    )

    result = await service.get_bot("bot-1")

    assert result["success"] is True
    assert result["data"] == {
        "bot_id": "bot-1",
        "status_code": "done",
        "status_message": "finished",
        "meeting_url": "https://meet/x",
        "bot_name": "Notes",
        "join_at": "2026-01-01T00:00:00Z",
        "recordings": [{"id": "r1"}],
        "video_url": "https://video",
        "transcript_url": "https://transcript",
        "created_at": "2026-01-01",
    }
    assert http.get.call_args.args == ("https://eu-central-1.recall.ai/api/v1/bot/bot-1/",)


async def test_get_bot_errors(service, http):
    http.queue(_response(404))
    assert await service.get_bot("gone") == {"success": False, "error": "Bot gone not found"}

    http.queue(_response(500, {"message": "oops"}))
    assert await service.get_bot("b") == {"success": False, "error": "{'message': 'oops'}"}

    http.queue(RuntimeError("timeout"))
    assert await service.get_bot("b") == {"success": False, "error": "timeout"}


async def test_list_bots_formats_results_and_passes_filters(service, http):
    http.queue(
        _response(
            200,
            {
                "results": [
                    {"id": "b1", "bot_name": "A", "status": {"code": "done"}, "meeting_url": {"url": "u1"}},
                    {"id": "b2", "created_at": "2026"},
                ]
            },
        )
    )

    result = await service.list_bots(status="done", meeting_url="u1", limit=5)

    assert result["success"] is True
    assert result["data"]["total"] == 2
    assert result["data"]["bots"][0] == {
        "bot_id": "b1",
        "bot_name": "A",
        "status_code": "done",
        "meeting_url": "u1",
        "created_at": None,
    }
    assert result["data"]["bots"][1]["created_at"] == "2026"
    assert http.get.call_args.kwargs["params"] == {"limit": 5, "status": "done", "meeting_url": "u1"}


async def test_list_bots_errors(service, http):
    http.queue(_response(403, {"detail": "forbidden"}))
    assert await service.list_bots() == {"success": False, "error": "forbidden"}
    assert http.get.call_args.kwargs["params"] == {"limit": 50}

    http.queue(RuntimeError("down"))
    assert await service.list_bots() == {"success": False, "error": "down"}


async def test_remove_bot(service, http):
    http.queue(_response(204))
    assert await service.remove_bot("b1") == {"success": True, "message": "Bot b1 removed from meeting"}
    assert http.post.call_args.args == ("https://eu-central-1.recall.ai/api/v1/bot/b1/leave_call/",)

    http.queue(_response(404))
    assert await service.remove_bot("b1") == {"success": False, "error": "Bot b1 not found"}

    http.queue(_response(409, {"detail": "not in call"}))
    assert await service.remove_bot("b1") == {"success": False, "error": "not in call"}

    http.queue(RuntimeError("down"))
    assert await service.remove_bot("b1") == {"success": False, "error": "down"}


def _bot(status="done", **data):
    return {"success": True, "data": {"status_code": status, **data}}


def _transcript_download(monkeypatch, status, payload=None):
    """The transcript URL comes from a response body, so it is fetched with the guarded public fetcher."""
    import httpx

    fetch = AsyncMock(return_value=httpx.Response(status, json=payload))
    monkeypatch.setattr("src.services.security.public_http.fetch_public_url", fetch)
    return fetch


async def test_get_transcript_formats_segments(service, monkeypatch):
    monkeypatch.setattr(service, "get_bot", AsyncMock(return_value=_bot(transcript_url="https://transcript")))
    fetch = _transcript_download(
        monkeypatch,
        200,
        [
            {
                "speaker": "Ann",
                "words": [{"text": "Hello", "start_timestamp": 1.5}, {"text": "all"}],
            },
            {"words": []},
        ],
    )

    result = await service.get_transcript("b1")

    assert result["success"] is True
    assert result["data"]["segment_count"] == 2
    assert result["data"]["segments"][0] == {"speaker": "Ann", "text": "Hello all", "start_time": 1.5}
    assert result["data"]["segments"][1] == {"speaker": "Unknown", "text": "", "start_time": None}
    assert result["data"]["full_text"] == "**Ann**: Hello all\n\n**Unknown**: "
    assert fetch.await_args.args == ("https://transcript",)
    assert fetch.await_args.kwargs["https_only"] is True


async def test_get_transcript_failure_paths(service, http, monkeypatch):
    get_bot = AsyncMock()
    monkeypatch.setattr(service, "get_bot", get_bot)

    get_bot.return_value = {"success": False, "error": "Bot b1 not found"}
    assert await service.get_transcript("b1") == {"success": False, "error": "Bot b1 not found"}

    get_bot.return_value = _bot(status="in_call_recording")
    assert "in_call_recording" in (await service.get_transcript("b1"))["error"]

    get_bot.return_value = _bot()
    assert (await service.get_transcript("b1"))["error"] == "No transcript available for this meeting"

    get_bot.return_value = _bot(transcript_url="https://transcript")
    _transcript_download(monkeypatch, 500)
    assert await service.get_transcript("b1") == {"success": False, "error": "Failed to fetch transcript"}

    get_bot.side_effect = RuntimeError("exploded")
    assert await service.get_transcript("b1") == {"success": False, "error": "exploded"}


async def test_get_recording(service, monkeypatch):
    get_bot = AsyncMock(return_value=_bot(video_url="https://video", meeting_url="https://meet"))
    monkeypatch.setattr(service, "get_bot", get_bot)
    assert await service.get_recording("b1") == {
        "success": True,
        "data": {"bot_id": "b1", "video_url": "https://video", "meeting_url": "https://meet"},
    }

    get_bot.return_value = {"success": False, "error": "nope"}
    assert await service.get_recording("b1") == {"success": False, "error": "nope"}

    get_bot.return_value = _bot(status="joining_call")
    assert "joining_call" in (await service.get_recording("b1"))["error"]

    get_bot.return_value = _bot()
    assert (await service.get_recording("b1"))["error"] == "No recording available for this meeting"

    get_bot.side_effect = RuntimeError("exploded")
    assert await service.get_recording("b1") == {"success": False, "error": "exploded"}


def _signed_headers(payload, key, prefix="webhook", timestamp=None):
    timestamp = str(int(time.time()) if timestamp is None else timestamp)
    signed = f"msg-1.{timestamp}.".encode() + payload
    signature = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    return {f"{prefix}-id": "msg-1", f"{prefix}-timestamp": timestamp, f"{prefix}-signature": f"v1,{signature}"}


def test_verify_webhook_signature_accepts_valid_signatures():
    key = b"super-secret-key"
    secret = "whsec_" + base64.b64encode(key).decode()
    payload = b'{"event": "bot.status_change"}'

    assert RecallService.verify_webhook_signature(payload, _signed_headers(payload, key), secret) is True
    assert RecallService.verify_webhook_signature(payload, _signed_headers(payload, key, prefix="svix"), secret) is True

    rotated = _signed_headers(payload, key)
    rotated["webhook-signature"] = "v1,AAAA " + rotated["webhook-signature"]
    assert RecallService.verify_webhook_signature(payload, rotated, secret) is True


def test_verify_webhook_signature_rejects_invalid_input():
    key = b"super-secret-key"
    secret = "whsec_" + base64.b64encode(key).decode()
    payload = b"{}"
    good = _signed_headers(payload, key)

    assert RecallService.verify_webhook_signature(b'{"tampered": 1}', good, secret) is False
    assert RecallService.verify_webhook_signature(payload, {}, secret) is False
    assert RecallService.verify_webhook_signature(payload, good, base64.b64encode(key).decode()) is False
    assert RecallService.verify_webhook_signature(payload, good, "whsec_") is False
    assert RecallService.verify_webhook_signature(payload, good, "whsec_!!!not-base64") is False
    stale = _signed_headers(payload, key, timestamp=int(time.time()) - 1000)
    assert RecallService.verify_webhook_signature(payload, stale, secret) is False
    assert RecallService.verify_webhook_signature(payload, {**good, "webhook-timestamp": "abc"}, secret) is False
    unversioned = {**good, "webhook-signature": good["webhook-signature"][3:]}
    assert RecallService.verify_webhook_signature(payload, unversioned, secret) is False
    assert RecallService.verify_webhook_signature(payload, None, secret) is False
