"""Coverage tests for google_calendar_tools.py: auth failures, request shaping and meeting-slot search."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.services.agents.internal_tools import google_calendar_tools as gc

CTX = SimpleNamespace(agent_id="agent-1")
BASE = gc.CALENDAR_API_BASE


def _response(payload=None):
    resp = MagicMock()
    resp.json.return_value = payload if payload is not None else {}
    return resp


@pytest.fixture
def cal(monkeypatch):
    """Stub the credential resolver and httpx client. `cal.token.return_value = None` simulates missing auth."""
    token = AsyncMock(return_value="tok")
    resolver_cls = MagicMock()
    resolver_cls.return_value.get_google_calendar_token = token
    monkeypatch.setattr("src.services.agents.credential_resolver.CredentialResolver", resolver_cls)

    client = MagicMock()
    for verb in ("get", "post", "put", "delete"):
        setattr(client, verb, AsyncMock(return_value=_response()))
    ctx_mgr = MagicMock()
    ctx_mgr.__aenter__ = AsyncMock(return_value=client)
    ctx_mgr.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(gc.httpx, "AsyncClient", MagicMock(return_value=ctx_mgr))

    return SimpleNamespace(token=token, client=client)


AUTH_CALLS = [
    (gc.internal_google_calendar_get_event, {"event_id": "e1"}),
    (gc.internal_google_calendar_create_event, {"summary": "s", "start_time": "a", "end_time": "b"}),
    (gc.internal_google_calendar_update_event, {"event_id": "e1"}),
    (gc.internal_google_calendar_delete_event, {"event_id": "e1"}),
    (gc.internal_google_calendar_get_free_busy, {"time_min": "a", "time_max": "b"}),
    (
        gc.internal_google_calendar_find_meeting_time,
        {"attendees": ["a@x.com"], "duration_minutes": 30, "time_min": "a", "time_max": "b"},
    ),
    (gc.internal_google_calendar_list_calendars, {}),
]
AUTH_IDS = [fn.__name__ for fn, _ in AUTH_CALLS]


class TestAuth:
    @pytest.mark.parametrize(("fn", "kwargs"), AUTH_CALLS, ids=AUTH_IDS)
    async def test_missing_runtime_context(self, fn, kwargs):
        result = await fn(**kwargs)
        assert result["success"] is False
        assert "Runtime context not available" in result["error"]

    @pytest.mark.parametrize(("fn", "kwargs"), AUTH_CALLS, ids=AUTH_IDS)
    async def test_missing_token(self, cal, fn, kwargs):
        cal.token.return_value = None

        result = await fn(runtime_context=CTX, **kwargs)

        assert result["success"] is False
        assert "authentication expired or not configured" in result["error"]
        cal.token.assert_awaited_once_with(tool_name=fn.__name__)
        for verb in ("get", "post", "put", "delete"):
            getattr(cal.client, verb).assert_not_awaited()


class TestListEvents:
    async def test_appends_utc_suffix_and_passes_time_max(self, cal):
        cal.client.get.return_value = _response(
            {
                "items": [
                    {"id": "e1", "start": {"date": "2025-01-10"}, "end": {"date": "2025-01-11"}},
                ]
            }
        )

        result = await gc.internal_google_calendar_list_events(
            time_min="2025-01-10T00:00:00",
            time_max="2025-01-12T00:00:00",
            max_results=3,
            calendar_id="team",
            runtime_context=CTX,
        )

        url = cal.client.get.await_args.args[0]
        params = cal.client.get.await_args.kwargs["params"]
        assert url == f"{BASE}/calendars/team/events"
        assert params["timeMin"] == "2025-01-10T00:00:00Z"
        assert params["timeMax"] == "2025-01-12T00:00:00Z"
        assert params["maxResults"] == 3
        assert result["count"] == 1
        assert result["events"][0]["summary"] == "No title"
        assert result["events"][0]["start"] == "2025-01-10"
        assert result["events"][0]["attendees"] == []

    async def test_keeps_explicit_offsets(self, cal):
        await gc.internal_google_calendar_list_events(
            time_min="2025-01-10T00:00:00+02:00", time_max="2025-01-12T00:00:00Z", runtime_context=CTX
        )
        params = cal.client.get.await_args.kwargs["params"]
        assert params["timeMin"] == "2025-01-10T00:00:00+02:00"
        assert params["timeMax"] == "2025-01-12T00:00:00Z"


class TestGetEvent:
    async def test_returns_event(self, cal):
        cal.client.get.return_value = _response({"id": "e1", "summary": "Standup"})

        result = await gc.internal_google_calendar_get_event("e1", calendar_id="team", runtime_context=CTX)

        cal.client.get.assert_awaited_once_with(
            f"{BASE}/calendars/team/events/e1", headers={"Authorization": "Bearer tok"}
        )
        cal.client.get.return_value.raise_for_status.assert_called_once()
        assert result == {"success": True, "event": {"id": "e1", "summary": "Standup"}}


class TestCreateEvent:
    async def test_full_payload(self, cal):
        cal.client.post.return_value = _response({"id": "new1", "htmlLink": "https://cal/new1"})

        result = await gc.internal_google_calendar_create_event(
            summary="Kickoff",
            start_time="2025-01-15T14:00:00",
            end_time="2025-01-15T15:00:00",
            description="Agenda",
            location="Room 1",
            attendees=["a@x.com", "b@x.com"],
            send_notifications=False,
            runtime_context=CTX,
        )

        kwargs = cal.client.post.await_args.kwargs
        assert kwargs["json"] == {
            "summary": "Kickoff",
            "start": {"dateTime": "2025-01-15T14:00:00Z", "timeZone": "UTC"},
            "end": {"dateTime": "2025-01-15T15:00:00Z", "timeZone": "UTC"},
            "description": "Agenda",
            "location": "Room 1",
            "attendees": [{"email": "a@x.com"}, {"email": "b@x.com"}],
        }
        assert kwargs["params"] == {"sendUpdates": "none"}
        assert result == {
            "success": True,
            "event_id": "new1",
            "html_link": "https://cal/new1",
            "message": "Event 'Kickoff' created successfully",
        }

    async def test_keeps_existing_offsets(self, cal):
        cal.client.post.return_value = _response({"id": "new2"})

        await gc.internal_google_calendar_create_event(
            summary="Sync",
            start_time="2025-01-15T14:00:00-05:00",
            end_time="2025-01-15T15:00:00+01:00",
            runtime_context=CTX,
        )

        body = cal.client.post.await_args.kwargs["json"]
        assert body["start"]["dateTime"] == "2025-01-15T14:00:00-05:00"
        assert body["end"]["dateTime"] == "2025-01-15T15:00:00+01:00"
        assert "description" not in body
        assert cal.client.post.await_args.kwargs["params"] == {"sendUpdates": "all"}


class TestUpdateEvent:
    async def test_updates_every_field(self, cal):
        cal.client.get.return_value = _response({"id": "e1", "summary": "Old", "etag": "x"})

        result = await gc.internal_google_calendar_update_event(
            "e1",
            summary="New",
            start_time="2025-02-01T09:00:00",
            end_time="2025-02-01T10:00:00",
            description="",
            location="HQ",
            attendees=["a@x.com"],
            runtime_context=CTX,
        )

        put = cal.client.put.await_args
        assert put.args[0] == f"{BASE}/calendars/primary/events/e1"
        assert put.kwargs["json"] == {
            "id": "e1",
            "etag": "x",
            "summary": "New",
            "start": {"dateTime": "2025-02-01T09:00:00Z", "timeZone": "UTC"},
            "end": {"dateTime": "2025-02-01T10:00:00Z", "timeZone": "UTC"},
            "description": "",
            "location": "HQ",
            "attendees": [{"email": "a@x.com"}],
        }
        assert put.kwargs["params"] == {"sendUpdates": "all"}
        assert result == {"success": True, "message": "Event updated successfully"}

    async def test_no_changes_resends_current_event(self, cal):
        current = {"id": "e1", "summary": "Keep", "start": {"dateTime": "s"}, "end": {"dateTime": "e"}}
        cal.client.get.return_value = _response(dict(current))

        await gc.internal_google_calendar_update_event("e1", send_notifications=False, runtime_context=CTX)

        assert cal.client.put.await_args.kwargs["json"] == current
        assert cal.client.put.await_args.kwargs["params"] == {"sendUpdates": "none"}

    async def test_times_with_offsets_are_preserved(self, cal):
        cal.client.get.return_value = _response({"id": "e1"})

        await gc.internal_google_calendar_update_event(
            "e1", start_time="2025-02-01T09:00:00Z", end_time="2025-02-01T10:00:00+00:00", runtime_context=CTX
        )

        body = cal.client.put.await_args.kwargs["json"]
        assert body["start"]["dateTime"] == "2025-02-01T09:00:00Z"
        assert body["end"]["dateTime"] == "2025-02-01T10:00:00+00:00"


class TestDeleteEvent:
    async def test_deletes(self, cal):
        result = await gc.internal_google_calendar_delete_event("e1", send_notifications=False, runtime_context=CTX)
        cal.client.delete.assert_awaited_once_with(
            f"{BASE}/calendars/primary/events/e1",
            headers={"Authorization": "Bearer tok"},
            params={"sendUpdates": "none"},
        )
        assert result == {"success": True, "message": "Event deleted successfully"}


class TestFreeBusy:
    async def test_defaults_to_primary_and_adds_suffix(self, cal):
        cal.client.post.return_value = _response({"calendars": {"primary": {"busy": []}}})

        result = await gc.internal_google_calendar_get_free_busy(
            time_min="2025-01-10T09:00:00", time_max="2025-01-10T17:00:00", runtime_context=CTX
        )

        assert cal.client.post.await_args.args[0] == f"{BASE}/freeBusy"
        assert cal.client.post.await_args.kwargs["json"] == {
            "timeMin": "2025-01-10T09:00:00Z",
            "timeMax": "2025-01-10T17:00:00Z",
            "items": [{"id": "primary"}],
        }
        assert result == {"success": True, "free_busy": {"primary": {"busy": []}}}


class TestFindMeetingTime:
    async def test_skips_busy_slots(self, cal):
        cal.client.post.return_value = _response(
            {
                "calendars": {
                    "a@x.com": {"busy": [{"start": "2025-01-10T09:30:00Z", "end": "2025-01-10T10:30:00Z"}]},
                    "b@x.com": {"busy": []},
                }
            }
        )

        result = await gc.internal_google_calendar_find_meeting_time(
            attendees=["a@x.com", "b@x.com"],
            duration_minutes=60,
            time_min="2025-01-10T09:00:00",
            time_max="2025-01-10T12:00:00Z",
            runtime_context=CTX,
        )

        assert cal.client.post.await_args.kwargs["json"]["items"] == [{"id": "a@x.com"}, {"id": "b@x.com"}]
        assert result["success"] is True
        assert result["count"] == 2
        assert [slot["start"] for slot in result["available_slots"]] == [
            "2025-01-10T10:30:00+00:00",
            "2025-01-10T11:00:00+00:00",
        ]
        assert result["available_slots"][-1]["end"] == "2025-01-10T12:00:00+00:00"

    async def test_window_shorter_than_duration(self, cal):
        cal.client.post.return_value = _response({"calendars": {}})

        result = await gc.internal_google_calendar_find_meeting_time(
            attendees=["a@x.com"],
            duration_minutes=90,
            time_min="2025-01-10T09:00:00Z",
            time_max="2025-01-10T10:00:00Z",
            runtime_context=CTX,
        )

        assert result == {"success": True, "available_slots": [], "count": 0}


class TestListCalendars:
    async def test_lists(self, cal):
        cal.client.get.return_value = _response(
            {
                "items": [
                    {"id": "primary", "summary": "Me", "primary": True, "accessRole": "owner"},
                    {"id": "team", "description": "Team cal"},
                ]
            }
        )

        result = await gc.internal_google_calendar_list_calendars(runtime_context=CTX)

        assert cal.client.get.await_args.args[0] == f"{BASE}/users/me/calendarList"
        assert result == {
            "success": True,
            "calendars": [
                {"id": "primary", "summary": "Me", "description": None, "primary": True, "access_role": "owner"},
                {"id": "team", "summary": None, "description": "Team cal", "primary": False, "access_role": None},
            ],
        }
