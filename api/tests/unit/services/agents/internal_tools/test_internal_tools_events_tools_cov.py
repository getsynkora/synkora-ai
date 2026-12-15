"""Coverage tests for src/services/agents/internal_tools/events_tools.py."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.internal_tools import events_tools
from src.services.agents.internal_tools.events_tools import (
    _build_event_result,
    _default_base_url,
    _get_provider_config,
    _impact_to_multiplier,
    internal_get_predicthq_events,
    internal_get_ticketmaster_events,
)

# The vendor's own host is called with a plain client; any other base URL is tenant-set and
# goes through the guarded request (covered in tests/unit/test_sec3_tools_exec.py).
CFG = {
    "api_key": "secret",
    "base_url": "https://api.predicthq.com/",
    "timeout": 7.0,
    "impact_weight": 0.3,
    "max_radius_km": 12.0,
    "categories": None,
}


TM_CFG = {**CFG, "base_url": "https://app.ticketmaster.com/"}


def _http_client(response):
    client = MagicMock()
    client.get = AsyncMock(return_value=response)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=client)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm, client


def _response(payload=None, ok=True, status=200, text=""):
    resp = MagicMock()
    resp.is_success = ok
    resp.status_code = status
    resp.text = text
    resp.json.return_value = payload or {}
    return resp


def _session_factory(*scalars):
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[MagicMock(scalar_one_or_none=MagicMock(return_value=s)) for s in scalars])

    @asynccontextmanager
    async def _ctx():
        yield db

    return _ctx, db


class TestHelpers:
    def test_default_base_url(self):
        assert _default_base_url("PredictHQ") == "https://api.predicthq.com"
        assert _default_base_url("ticketmaster") == "https://app.ticketmaster.com"
        assert _default_base_url("other") == ""

    def test_impact_to_multiplier(self):
        assert _impact_to_multiplier(0) == 1.0
        assert _impact_to_multiplier(100, 0.3) == pytest.approx(4.0)
        assert _impact_to_multiplier(50, 0.1) == pytest.approx(1.5)

    def test_build_event_result_empty(self):
        result = _build_event_result([], "PredictHQ")
        assert result["events"] == []
        assert result["peak_multiplier"] == 1.0
        assert result["has_major_event"] is False
        assert "PredictHQ" in result["summary"]

    def test_build_event_result_caps_combined(self):
        events = [
            {"name": "Big", "category": "concerts", "impact_score": 80.0, "demand_multiplier": 3.4},
            {"name": "Mid", "category": "sports", "impact_score": 40.0, "demand_multiplier": 2.2},
        ]
        result = _build_event_result(events, "X")
        assert result["peak_multiplier"] == 3.4
        assert result["combined_multiplier"] == 4.0
        assert result["has_major_event"] is True
        assert result["summary"] == "2 event(s) nearby — top: 'Big' (concerts) with 80/100 impact"


class TestGetProviderConfig:
    async def _run(self, factory, provider="predicthq"):
        with (
            patch("src.core.database.get_async_session_factory", return_value=factory),
            patch("src.services.agents.credential_resolver.CredentialResolver") as resolver,
            patch("src.services.agents.security.decrypt_value", side_effect=lambda v: f"dec:{v}"),
        ):
            cfg = await _get_provider_config(SimpleNamespace(agent_id="agent-1"), "tool", provider)
        return cfg, resolver

    async def test_no_agent_tool(self):
        factory, _ = _session_factory(None)
        cfg, _ = await self._run(factory)
        assert cfg is None

    async def test_agent_tool_without_oauth_app(self):
        factory, db = _session_factory(SimpleNamespace(oauth_app_id=None))
        cfg, _ = await self._run(factory)
        assert cfg is None
        assert db.execute.await_count == 1

    async def test_oauth_app_missing_token(self):
        factory, _ = _session_factory(SimpleNamespace(oauth_app_id="app"), SimpleNamespace(api_token=None, config={}))
        cfg, _ = await self._run(factory)
        assert cfg is None

    async def test_defaults_applied(self):
        factory, _ = _session_factory(
            SimpleNamespace(oauth_app_id="app"), SimpleNamespace(api_token="tok", config=None)
        )
        cfg, resolver = await self._run(factory, "ticketmaster")
        assert cfg == {
            "api_key": "dec:tok",
            "base_url": "https://app.ticketmaster.com",
            "timeout": 15.0,
            "impact_weight": 0.30,
            "max_radius_km": 10.0,
            "categories": None,
        }
        resolver.return_value.oauth_apps_query.assert_called_once()

    async def test_config_overrides(self):
        app_config = {
            "base_url": "https://proxy",
            "timeout_seconds": "3",
            "impact_weight": "0.5",
            "max_radius_km": 25,
            "categories": ["sports"],
        }
        factory, _ = _session_factory(
            SimpleNamespace(oauth_app_id="app"), SimpleNamespace(api_token="tok", config=app_config)
        )
        cfg, _ = await self._run(factory)
        assert cfg["base_url"] == "https://proxy"
        assert cfg["timeout"] == 3.0
        assert cfg["impact_weight"] == 0.5
        assert cfg["max_radius_km"] == 25.0
        assert cfg["categories"] == ["sports"]

    async def test_db_error_returns_none(self):
        with patch("src.core.database.get_async_session_factory", side_effect=RuntimeError("db down")):
            cfg = await _get_provider_config(SimpleNamespace(agent_id="a"), "tool", "predicthq")
        assert cfg is None


class TestPredictHQ:
    async def test_requires_runtime_context(self):
        result = await internal_get_predicthq_events()
        assert result == {"success": False, "error": "No runtime context available."}

    async def test_not_configured(self):
        with patch.object(events_tools, "_get_provider_config", AsyncMock(return_value=None)):
            result = await internal_get_predicthq_events(runtime_context=object())
        assert result["success"] is False
        assert "PredictHQ not configured" in result["error"]

    async def test_api_error(self):
        cm, _ = _http_client(_response(ok=False, status=401, text="unauthorized"))
        with (
            patch.object(events_tools, "_get_provider_config", AsyncMock(return_value=dict(CFG))),
            patch.object(events_tools.httpx, "AsyncClient", return_value=cm),
        ):
            result = await internal_get_predicthq_events(runtime_context=object(), lat=1.0, lng=2.0)
        assert result == {"success": False, "error": "PredictHQ API error 401: unauthorized"}

    async def test_success_sorted_by_impact(self):
        payload = {
            "results": [
                {"id": "1", "title": "Small", "category": "community", "phq_attendance": 2000, "entities": []},
                {
                    "id": "2",
                    "title": "Huge",
                    "category": "concerts",
                    "phq_attendance": 80000,
                    "start": "s",
                    "end": "e",
                    "entities": [{"name": "Arena"}],
                },
                {"id": "3", "title": "Unknown", "phq_attendance": None},
            ]
        }
        cm, client = _http_client(_response(payload))
        cfg = {**CFG, "categories": ["concerts", "sports"]}
        with (
            patch.object(events_tools, "_get_provider_config", AsyncMock(return_value=cfg)),
            patch.object(events_tools.httpx, "AsyncClient", return_value=cm) as client_cls,
        ):
            result = await internal_get_predicthq_events(
                runtime_context=object(), lat=40.5, lng=-73.9, hours_ahead=9999, radius_km=0
            )

        assert result["success"] is True
        assert [e["name"] for e in result["events"]] == ["Huge", "Small", "Unknown"]
        top = result["events"][0]
        assert top["venue"] == "Arena"
        assert top["attendance"] == 80000
        assert top["impact_score"] == 80.0
        assert top["demand_multiplier"] == 3.4
        assert result["events"][2]["attendance"] == 0
        assert result["has_major_event"] is True
        assert result["peak_multiplier"] == 3.4

        client_cls.assert_called_once_with(timeout=7.0)
        args, kwargs = client.get.await_args
        assert args[0] == "https://api.predicthq.com/v1/events/"
        assert kwargs["headers"]["Authorization"] == "Bearer secret"
        # radius_km=0 falls back to the configured maximum radius
        assert kwargs["params"]["within"] == "12.0km@40.5,-73.9"
        assert kwargs["params"]["category"] == "concerts,sports"

    async def test_exception_returns_error(self):
        with patch.object(events_tools, "_get_provider_config", AsyncMock(side_effect=RuntimeError("boom"))):
            result = await internal_get_predicthq_events(runtime_context=object())
        assert result == {"success": False, "error": "boom"}


class TestTicketmaster:
    async def test_requires_runtime_context(self):
        result = await internal_get_ticketmaster_events()
        assert result == {"success": False, "error": "No runtime context available."}

    async def test_not_configured(self):
        with patch.object(events_tools, "_get_provider_config", AsyncMock(return_value=None)):
            result = await internal_get_ticketmaster_events(runtime_context=object())
        assert result["success"] is False
        assert "Ticketmaster not configured" in result["error"]

    async def test_api_error(self):
        cm, _ = _http_client(_response(ok=False, status=500, text="oops"))
        with (
            patch.object(events_tools, "_get_provider_config", AsyncMock(return_value=dict(TM_CFG))),
            patch.object(events_tools.httpx, "AsyncClient", return_value=cm),
        ):
            result = await internal_get_ticketmaster_events(runtime_context=object())
        assert result == {"success": False, "error": "Ticketmaster API error 500: oops"}

    async def test_success_parses_attendance_and_segments(self):
        payload = {
            "_embedded": {
                "events": [
                    {
                        "id": "a",
                        "name": "Default Impact",
                        "type": "event",
                        "dates": {"start": {"dateTime": "2026-01-01T20:00:00Z"}},
                    },
                    {
                        "id": "b",
                        "name": "Stadium Game",
                        "classifications": [{"segment": {"name": "Sports"}}],
                        "_embedded": {
                            "venues": [{"name": "Stadium", "generalInfo": {"generalRule": "70,000 seats max"}}]
                        },
                    },
                    {
                        "id": "c",
                        "name": "Text Rule",
                        "classifications": [{"segment": None}],
                        "_embedded": {"venues": [{"name": "Club", "generalInfo": {"generalRule": "No smoking"}}]},
                    },
                ]
            }
        }
        cm, client = _http_client(_response(payload))
        with (
            patch.object(events_tools, "_get_provider_config", AsyncMock(return_value=dict(TM_CFG))),
            patch.object(events_tools.httpx, "AsyncClient", return_value=cm),
        ):
            result = await internal_get_ticketmaster_events(
                runtime_context=object(), lat=1.5, lng=2.5, hours_ahead=0, radius_km=3
            )

        assert result["success"] is True
        by_id = {e["id"]: e for e in result["events"]}
        assert result["events"][0]["id"] == "b"
        assert by_id["b"]["attendance"] == 70000
        assert by_id["b"]["impact_score"] == 70.0
        assert by_id["b"]["category"] == "Sports"
        assert by_id["b"]["venue"] == "Stadium"
        # Unknown attendance falls back to a default impact of 30
        assert by_id["a"]["attendance"] == 0
        assert by_id["a"]["impact_score"] == 30
        assert by_id["a"]["category"] == "event"
        assert by_id["a"]["start_iso"] == "2026-01-01T20:00:00Z"
        assert by_id["c"]["attendance"] == 0
        assert by_id["c"]["category"] == ""

        args, kwargs = client.get.await_args
        assert args[0] == "https://app.ticketmaster.com/discovery/v2/events.json"
        assert kwargs["params"]["apikey"] == "secret"
        assert kwargs["params"]["latlong"] == "1.5,2.5"
        assert kwargs["params"]["radius"] == 3.0

    async def test_no_events(self):
        cm, _ = _http_client(_response({}))
        with (
            patch.object(events_tools, "_get_provider_config", AsyncMock(return_value=dict(TM_CFG))),
            patch.object(events_tools.httpx, "AsyncClient", return_value=cm),
        ):
            result = await internal_get_ticketmaster_events(runtime_context=object())
        assert result["events"] == []
        assert "Ticketmaster" in result["summary"]

    async def test_exception_returns_error(self):
        with patch.object(events_tools, "_get_provider_config", AsyncMock(side_effect=RuntimeError("boom"))):
            result = await internal_get_ticketmaster_events(runtime_context=object())
        assert result == {"success": False, "error": "boom"}
