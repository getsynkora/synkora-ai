"""Additional unit tests for src/services/agents/internal_tools/zoom_tools.py (HTTP paths and error branches)."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.internal_tools import zoom_tools as zt

MOD = "src.services.agents.internal_tools.zoom_tools"
RESOLVER = "src.services.agents.credential_resolver.CredentialResolver"
AUTH_ERROR = "Zoom authentication expired or not configured"


class _Resp:
    """Async-context-manager response mimicking aiohttp's request context."""

    def __init__(self, status=200, payload=None):
        self.status = status
        self.json = AsyncMock(return_value=payload if payload is not None else {})

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _session(method, response=None, side_effect=None):
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    setattr(session, method, MagicMock(return_value=response, side_effect=side_effect))
    return session


@pytest.fixture
def token():
    """Patch CredentialResolver so get_zoom_token returns a token; yields the token mock."""
    with patch(RESOLVER) as resolver_cls:
        resolver_cls.return_value.get_zoom_token = AsyncMock(return_value="tok")
        yield resolver_cls.return_value.get_zoom_token


class TestGetZoomUserTimezone:
    async def test_returns_timezone(self):
        session = _session("get", _Resp(200, {"timezone": "Europe/Paris"}))
        with patch(f"{MOD}.aiohttp.ClientSession", return_value=session):
            assert await zt._get_zoom_user_timezone("tok") == "Europe/Paris"
        session.get.assert_called_once_with(f"{zt.ZOOM_API_BASE}/users/me", headers={"Authorization": "Bearer tok"})

    async def test_none_when_timezone_missing(self):
        session = _session("get", _Resp(200, {}))
        with patch(f"{MOD}.aiohttp.ClientSession", return_value=session):
            assert await zt._get_zoom_user_timezone("tok") is None

    async def test_none_on_non_200(self):
        response = _Resp(401, {"timezone": "Europe/Paris"})
        session = _session("get", response)
        with patch(f"{MOD}.aiohttp.ClientSession", return_value=session):
            assert await zt._get_zoom_user_timezone("tok") is None
        response.json.assert_not_awaited()

    async def test_none_on_exception(self):
        session = _session("get", side_effect=RuntimeError("network"))
        with patch(f"{MOD}.aiohttp.ClientSession", return_value=session):
            assert await zt._get_zoom_user_timezone("tok") is None


class TestCreateMeeting:
    async def test_falls_back_to_utc_and_sends_password(self, token):
        session = _session("post", _Resp(201, {"id": 42, "topic": "Sync", "join_url": "https://zoom/j/42"}))
        with (
            patch(f"{MOD}.aiohttp.ClientSession", return_value=session),
            patch(f"{MOD}._get_zoom_user_timezone", AsyncMock(return_value=None)) as tz,
        ):
            result = await zt.internal_zoom_create_meeting(
                "Sync", "2025-01-10T10:00:00Z", 30, agenda="Plan", password="pw", runtime_context=MagicMock()
            )

        assert result["success"] is True
        assert result["data"]["meeting_id"] == 42
        assert result["data"]["join_url"] == "https://zoom/j/42"
        tz.assert_awaited_once_with("tok")
        token.assert_awaited_once_with(tool_name="internal_zoom_create_meeting")
        body = session.post.call_args.kwargs["json"]
        assert body["timezone"] == "UTC"
        assert body["password"] == "pw"
        assert body["agenda"] == "Plan"
        assert session.post.call_args.args[0] == f"{zt.ZOOM_API_BASE}/users/me/meetings"

    async def test_explicit_timezone_skips_lookup(self, token):
        session = _session("post", _Resp(200, {"id": 1}))
        with (
            patch(f"{MOD}.aiohttp.ClientSession", return_value=session),
            patch(f"{MOD}._get_zoom_user_timezone", new_callable=AsyncMock) as tz,
        ):
            result = await zt.internal_zoom_create_meeting(
                "Sync", "2025-01-10T10:00:00Z", 30, timezone="Asia/Dhaka", runtime_context=MagicMock()
            )

        assert result["success"] is True
        tz.assert_not_awaited()
        body = session.post.call_args.kwargs["json"]
        assert body["timezone"] == "Asia/Dhaka"
        assert "password" not in body
        assert "agenda" not in body

    async def test_api_error(self, token):
        session = _session("post", _Resp(400, {"message": "Invalid start time"}))
        with patch(f"{MOD}.aiohttp.ClientSession", return_value=session):
            result = await zt.internal_zoom_create_meeting(
                "Sync", "bad", 30, timezone="UTC", runtime_context=MagicMock()
            )
        assert result == {"success": False, "error": "Failed to create meeting: Invalid start time"}

    async def test_exception(self):
        with patch(RESOLVER, side_effect=RuntimeError("resolver broke")):
            result = await zt.internal_zoom_create_meeting(
                "Sync", "2025-01-10T10:00:00Z", 30, runtime_context=MagicMock()
            )
        assert result == {"success": False, "error": "resolver broke"}


class TestListMeetings:
    async def test_no_token(self):
        with patch(RESOLVER) as resolver_cls:
            resolver_cls.return_value.get_zoom_token = AsyncMock(return_value=None)
            result = await zt.internal_zoom_list_meetings(runtime_context=MagicMock())
        assert result["success"] is False
        assert AUTH_ERROR in result["error"]

    async def test_success_caps_page_size(self, token):
        session = _session("get", _Resp(200, {"meetings": [{"id": 1, "topic": "A"}, {"id": 2, "topic": "B"}]}))
        with patch(f"{MOD}.aiohttp.ClientSession", return_value=session):
            result = await zt.internal_zoom_list_meetings("upcoming", page_size=1000, runtime_context=MagicMock())

        assert result["success"] is True
        assert result["data"]["total_count"] == 2
        assert result["data"]["meeting_type"] == "upcoming"
        assert [m["meeting_id"] for m in result["data"]["meetings"]] == [1, 2]
        assert session.get.call_args.kwargs["params"] == {"type": "upcoming", "page_size": 300}

    async def test_api_error(self, token):
        session = _session("get", _Resp(500, {}))
        with patch(f"{MOD}.aiohttp.ClientSession", return_value=session):
            result = await zt.internal_zoom_list_meetings(runtime_context=MagicMock())
        assert result == {"success": False, "error": "Failed to list meetings: Unknown error"}

    async def test_exception(self, token):
        token.side_effect = RuntimeError("boom")
        result = await zt.internal_zoom_list_meetings(runtime_context=MagicMock())
        assert result == {"success": False, "error": "boom"}


class TestGetMeeting:
    async def test_requires_runtime_context(self):
        result = await zt.internal_zoom_get_meeting("123")
        assert result == {"success": False, "error": "No runtime context available"}

    async def test_no_token(self):
        with patch(RESOLVER) as resolver_cls:
            resolver_cls.return_value.get_zoom_token = AsyncMock(return_value="")
            result = await zt.internal_zoom_get_meeting("123", runtime_context=MagicMock())
        assert result["success"] is False
        assert AUTH_ERROR in result["error"]

    async def test_success(self, token):
        session = _session("get", _Resp(200, {"id": 123, "topic": "A", "status": "waiting"}))
        with patch(f"{MOD}.aiohttp.ClientSession", return_value=session):
            result = await zt.internal_zoom_get_meeting("123", runtime_context=MagicMock())

        assert result["success"] is True
        assert result["data"]["meeting_id"] == 123
        assert result["data"]["status"] == "waiting"
        assert session.get.call_args.args[0] == f"{zt.ZOOM_API_BASE}/meetings/123"

    async def test_api_error(self, token):
        session = _session("get", _Resp(404, {"message": "Meeting does not exist"}))
        with patch(f"{MOD}.aiohttp.ClientSession", return_value=session):
            result = await zt.internal_zoom_get_meeting("123", runtime_context=MagicMock())
        assert result == {"success": False, "error": "Failed to get meeting: Meeting does not exist"}

    async def test_exception(self, token):
        token.side_effect = RuntimeError("boom")
        result = await zt.internal_zoom_get_meeting("123", runtime_context=MagicMock())
        assert result == {"success": False, "error": "boom"}


class TestUpdateMeeting:
    async def test_requires_runtime_context(self):
        result = await zt.internal_zoom_update_meeting("123", topic="T")
        assert result == {"success": False, "error": "No runtime context available"}

    async def test_no_token(self):
        with patch(RESOLVER) as resolver_cls:
            resolver_cls.return_value.get_zoom_token = AsyncMock(return_value=None)
            result = await zt.internal_zoom_update_meeting("123", topic="T", runtime_context=MagicMock())
        assert AUTH_ERROR in result["error"]

    async def test_success_sends_all_fields(self, token):
        session = _session("patch", _Resp(204))
        with patch(f"{MOD}.aiohttp.ClientSession", return_value=session):
            result = await zt.internal_zoom_update_meeting(
                "123",
                topic="T",
                start_time="2025-01-10T10:00:00Z",
                duration=45,
                agenda="A",
                runtime_context=MagicMock(),
            )

        assert result["success"] is True
        assert result["updated_fields"] == ["topic", "start_time", "duration", "agenda"]
        assert session.patch.call_args.kwargs["json"] == {
            "topic": "T",
            "start_time": "2025-01-10T10:00:00Z",
            "duration": 45,
            "agenda": "A",
        }

    async def test_api_error(self, token):
        session = _session("patch", _Resp(400, {"message": "nope"}))
        with patch(f"{MOD}.aiohttp.ClientSession", return_value=session):
            result = await zt.internal_zoom_update_meeting("123", topic="T", runtime_context=MagicMock())
        assert result == {"success": False, "error": "Failed to update meeting: nope"}

    async def test_exception(self, token):
        token.side_effect = RuntimeError("boom")
        result = await zt.internal_zoom_update_meeting("123", topic="T", runtime_context=MagicMock())
        assert result == {"success": False, "error": "boom"}


class TestDeleteMeeting:
    async def test_requires_runtime_context(self):
        result = await zt.internal_zoom_delete_meeting("123")
        assert result == {"success": False, "error": "No runtime context available"}

    async def test_no_token(self):
        with patch(RESOLVER) as resolver_cls:
            resolver_cls.return_value.get_zoom_token = AsyncMock(return_value=None)
            result = await zt.internal_zoom_delete_meeting("123", runtime_context=MagicMock())
        assert AUTH_ERROR in result["error"]

    async def test_success(self, token):
        session = _session("delete", _Resp(204))
        with patch(f"{MOD}.aiohttp.ClientSession", return_value=session):
            result = await zt.internal_zoom_delete_meeting("123", runtime_context=MagicMock())
        assert result == {"success": True, "message": "Successfully deleted meeting 123"}
        session.delete.assert_called_once_with(
            f"{zt.ZOOM_API_BASE}/meetings/123", headers={"Authorization": "Bearer tok"}
        )

    async def test_api_error(self, token):
        session = _session("delete", _Resp(404, {"message": "gone"}))
        with patch(f"{MOD}.aiohttp.ClientSession", return_value=session):
            result = await zt.internal_zoom_delete_meeting("123", runtime_context=MagicMock())
        assert result == {"success": False, "error": "Failed to delete meeting: gone"}

    async def test_exception(self, token):
        token.side_effect = RuntimeError("boom")
        result = await zt.internal_zoom_delete_meeting("123", runtime_context=MagicMock())
        assert result == {"success": False, "error": "boom"}


class TestGetMeetingRecordings:
    async def test_requires_runtime_context(self):
        result = await zt.internal_zoom_get_meeting_recordings("123")
        assert result == {"success": False, "error": "No runtime context available"}

    async def test_no_token(self):
        with patch(RESOLVER) as resolver_cls:
            resolver_cls.return_value.get_zoom_token = AsyncMock(return_value=None)
            result = await zt.internal_zoom_get_meeting_recordings("123", runtime_context=MagicMock())
        assert AUTH_ERROR in result["error"]

    async def test_success(self, token):
        payload = {"recording_files": [{"id": "r1", "meeting_id": "123", "file_type": "MP4", "file_size": 10}]}
        session = _session("get", _Resp(200, payload))
        with patch(f"{MOD}.aiohttp.ClientSession", return_value=session):
            result = await zt.internal_zoom_get_meeting_recordings("123", runtime_context=MagicMock())

        assert result["success"] is True
        assert result["data"]["total_count"] == 1
        assert result["data"]["meeting_id"] == "123"
        assert result["data"]["recordings"][0]["recording_id"] == "r1"
        assert result["data"]["recordings"][0]["file_type"] == "MP4"
        assert session.get.call_args.args[0] == f"{zt.ZOOM_API_BASE}/meetings/123/recordings"

    async def test_api_error(self, token):
        session = _session("get", _Resp(404, {"message": "no recordings"}))
        with patch(f"{MOD}.aiohttp.ClientSession", return_value=session):
            result = await zt.internal_zoom_get_meeting_recordings("123", runtime_context=MagicMock())
        assert result == {"success": False, "error": "Failed to get recordings: no recordings"}

    async def test_exception(self, token):
        token.side_effect = RuntimeError("boom")
        result = await zt.internal_zoom_get_meeting_recordings("123", runtime_context=MagicMock())
        assert result == {"success": False, "error": "boom"}
