"""Coverage tests for openmeteo_tools.py."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.services.agents.internal_tools import openmeteo_tools as mod


def _patch_http(monkeypatch, response=None, exc=None):
    client = MagicMock()
    client.get = AsyncMock(return_value=response, side_effect=exc)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=client)
    cm.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(mod.httpx, "AsyncClient", MagicMock(return_value=cm))
    return client


def _resp(ok=True, status=200, payload=None):
    r = MagicMock()
    r.is_success = ok
    r.status_code = status
    r.json.return_value = payload or {}
    return r


def _times(n, start_offset=0):
    base = datetime.now(tz=UTC).replace(minute=0, second=0, microsecond=0) + timedelta(hours=start_offset)
    return [(base + timedelta(hours=i)).strftime("%Y-%m-%dT%H:00") for i in range(n)]


class TestHelpers:
    def test_wmo_description(self):
        assert mod._wmo_description(95) == "thunderstorm"
        assert mod._wmo_description(None) == "clear sky"
        assert mod._wmo_description(1234) == "unknown"

    @pytest.mark.parametrize(
        ("temp", "precip", "wind", "expected"),
        [
            (20, 85, 0, 0.30),
            (20, 65, 0, 0.50),
            (-2, 0, 0, 0.45),
            (4, 0, 0, 0.60),
            (40, 0, 0, 0.65),
            (35, 0, 0, 0.80),
            (20, 0, 15, 0.75),
            (20, 10, 0, 1.25),
            (20, 30, 0, 1.0),
            (8, 0, 0, 1.0),
        ],
    )
    def test_demand_modifier(self, temp, precip, wind, expected):
        assert mod._compute_demand_modifier(temp, precip, wind, mod._DEFAULT_DEMAND_RULES) == expected


class TestForecast:
    async def test_success_favorable(self, monkeypatch):
        times = _times(5, start_offset=-2)
        payload = {
            "hourly": {
                "time": times,
                "temperature_2m": [20, 20, 20, 21.26, 22],
                "precipitation_probability": [0, 0, 5, 10, 0],
                "windspeed_10m": [36, 36, 36, 7.2, 0],
                "relativehumidity_2m": [50, 50, 55, 60, 65],
                "weathercode": [0, 0, 2, 3, 61],
            }
        }
        client = _patch_http(monkeypatch, _resp(payload=payload))
        result = await mod.internal_get_openmeteo_forecast(lat=1.0, lng=2.0, hours_ahead=2)
        assert result["success"] is True
        assert result["provider"] == "open-meteo"
        assert result["hours_ahead"] == 2
        first, second = result["hours"]
        assert first["dt_iso"] == times[2] + ":00+00:00"
        assert first == {
            "dt_iso": times[2] + ":00+00:00",
            "temp": 20.0,
            "feels_like": None,
            "precip_pct": 5,
            "wind_speed": 10.0,
            "humidity": 55,
            "description": "partly cloudy",
            "demand_modifier": 1.25,
        }
        assert second["temp"] == 21.3
        assert second["wind_speed"] == 2.0
        assert second["description"] == "overcast"
        assert result["overall_modifier"] == 1.25
        assert result["summary"] == "Favorable conditions — estimated demand +25%"
        assert client.get.await_args.kwargs["params"]["latitude"] == 1.0
        assert client.get.await_args.args[0] == mod.BASE_URL

    async def test_poor_conditions_and_missing_series_defaults(self, monkeypatch):
        times = _times(3)
        payload = {"hourly": {"time": times, "temperature_2m": [20, 20, 20], "precipitation_probability": [90, 90]}}
        _patch_http(monkeypatch, _resp(payload=payload))
        result = await mod.internal_get_openmeteo_forecast(hours_ahead=999)
        assert result["hours_ahead"] == 3
        # third hour has no precip data -> defaults to 0% -> ideal weather
        assert [h["demand_modifier"] for h in result["hours"]] == [0.3, 0.3, 1.25]
        assert result["hours"][0]["humidity"] == 0
        assert result["hours"][0]["wind_speed"] == 0.0
        assert result["hours"][0]["description"] == "clear sky"
        assert result["overall_modifier"] == 0.62
        assert result["summary"] == "Poor conditions — estimated demand -38%"

    async def test_neutral_when_no_data(self, monkeypatch):
        _patch_http(monkeypatch, _resp(payload={}))
        result = await mod.internal_get_openmeteo_forecast(hours_ahead=0)
        assert result["hours"] == []
        assert result["overall_modifier"] == 1.0
        assert result["summary"].startswith("Neutral conditions")

    async def test_api_error(self, monkeypatch):
        _patch_http(monkeypatch, _resp(ok=False, status=500))
        result = await mod.internal_get_openmeteo_forecast()
        assert result == {"success": False, "error": "Open-Meteo error 500"}

    async def test_exception(self, monkeypatch):
        _patch_http(monkeypatch, exc=RuntimeError("timeout"))
        result = await mod.internal_get_openmeteo_forecast()
        assert result == {"success": False, "error": "timeout"}


class TestCurrent:
    async def test_success(self, monkeypatch):
        payload = {
            "current_weather": {"temperature": 3.04, "windspeed": 18, "weathercode": 71},
            "hourly": {
                "time": _times(2),
                "precipitation_probability": [10, 20],
                "relativehumidity_2m": [77, 80],
            },
        }
        _patch_http(monkeypatch, _resp(payload=payload))
        result = await mod.internal_get_openmeteo_current(lat=5.0, lng=6.0)
        assert result == {
            "success": True,
            "provider": "open-meteo",
            "lat": 5.0,
            "lng": 6.0,
            "temp": 3.0,
            "feels_like": None,
            "description": "light snow",
            "wind_speed": 5.0,
            "humidity": 77,
            "rain_mm_1h": None,
            "units": "metric",
            "demand_modifier": 0.6,
        }

    async def test_missing_hourly_defaults(self, monkeypatch):
        _patch_http(monkeypatch, _resp(payload={"current_weather": {"temperature": 20}}))
        result = await mod.internal_get_openmeteo_current()
        assert result["success"] is True
        assert result["humidity"] == 0
        assert result["demand_modifier"] == 1.25

    async def test_api_error(self, monkeypatch):
        _patch_http(monkeypatch, _resp(ok=False, status=429))
        assert await mod.internal_get_openmeteo_current() == {"success": False, "error": "Open-Meteo error 429"}

    async def test_exception(self, monkeypatch):
        _patch_http(monkeypatch, exc=ValueError("bad"))
        assert await mod.internal_get_openmeteo_current() == {"success": False, "error": "bad"}
