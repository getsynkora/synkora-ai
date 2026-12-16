"""Coverage tests for openweather_tools.py."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.services.agents.internal_tools import openweather_tools as mod

# OpenWeather's own host is called with a plain client; any other base URL is tenant-set and
# goes through the guarded request (covered in tests/unit/test_sec3_tools_exec.py).
CFG = {
    "api_key": "KEY",
    "base_url": "https://api.openweathermap.org/",
    "units": "metric",
    "demand_rules": mod._DEFAULT_DEMAND_RULES,
    "timeout": 7.0,
    "api_version": "3.0",
}


def _ctx():
    return SimpleNamespace(agent_id=uuid.uuid4(), tenant_id=uuid.uuid4(), user_id=None, db_session=None)


def _result(value):
    r = MagicMock()
    r.scalar_one_or_none.return_value = value
    return r


def _patch_db(monkeypatch, results):
    db = MagicMock()
    db.execute = AsyncMock(side_effect=results)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=db)
    cm.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr("src.core.database.get_async_session_factory", lambda: lambda: cm)
    monkeypatch.setattr("src.services.agents.security.decrypt_value", lambda v: f"dec:{v}")
    return db


def _patch_http(monkeypatch, responses=None, exc=None):
    client = MagicMock()
    client.get = AsyncMock(side_effect=exc or responses)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=client)
    cm.__aexit__ = AsyncMock(return_value=False)
    factory = MagicMock(return_value=cm)
    monkeypatch.setattr(mod.httpx, "AsyncClient", factory)
    return client, factory


def _resp(ok=True, status=200, payload=None):
    r = MagicMock()
    r.is_success = ok
    r.status_code = status
    r.json.return_value = payload or {}
    return r


class TestGetConfig:
    async def test_no_agent_tool(self, monkeypatch):
        _patch_db(monkeypatch, [_result(None)])
        with pytest.raises(ValueError, match="No OAuth app configured for tool 'tool_x'"):
            await mod._get_openweather_config(_ctx(), "tool_x")

    async def test_no_oauth_app(self, monkeypatch):
        _patch_db(monkeypatch, [_result(SimpleNamespace(oauth_app_id=1)), _result(None)])
        with pytest.raises(ValueError, match="No active OpenWeather OAuth app"):
            await mod._get_openweather_config(_ctx(), "t")

    async def test_missing_api_key(self, monkeypatch):
        app = SimpleNamespace(api_token="", config={})
        _patch_db(monkeypatch, [_result(SimpleNamespace(oauth_app_id=1)), _result(app)])
        with pytest.raises(ValueError, match="API key is missing"):
            await mod._get_openweather_config(_ctx(), "t")

    async def test_defaults(self, monkeypatch):
        app = SimpleNamespace(api_token="enc", config=None)
        _patch_db(monkeypatch, [_result(SimpleNamespace(oauth_app_id=1)), _result(app)])
        cfg = await mod._get_openweather_config(_ctx(), "t")
        assert cfg == {
            "api_key": "dec:enc",
            "base_url": "https://api.openweathermap.org",
            "units": "metric",
            "demand_rules": mod._DEFAULT_DEMAND_RULES,
            "timeout": 15.0,
            "api_version": "3.0",
        }

    async def test_overrides(self, monkeypatch):
        rules = [{"temp_c_gte": 1, "modifier": 2}]
        app = SimpleNamespace(
            api_token="enc",
            config={
                "base_url": "https://b",
                "units": "imperial",
                "weather_demand_rules": rules,
                "timeout_seconds": 4,
                "api_version": "2.5",
            },
        )
        _patch_db(monkeypatch, [_result(SimpleNamespace(oauth_app_id=1)), _result(app)])
        cfg = await mod._get_openweather_config(_ctx(), "t")
        assert cfg["base_url"] == "https://b"
        assert cfg["units"] == "imperial"
        assert cfg["demand_rules"] is rules
        assert cfg["timeout"] == 4.0
        assert cfg["api_version"] == "2.5"


class TestDemandModifier:
    @pytest.mark.parametrize(
        ("hour", "expected"),
        [
            ({"temp": 20, "pop": 0.9}, 0.30),
            ({"temp": 20, "pop": 0.6}, 0.50),
            ({"temp": -1}, 0.45),
            ({"temp": 5}, 0.60),
            ({"temp": 38}, 0.65),
            ({"temp": 34}, 0.80),
            ({"temp": 20, "wind_speed": 12}, 0.75),
            ({}, 1.25),
            ({"temp": 20, "pop": 0.3}, 1.0),
            ({"temp": 8}, 1.0),
        ],
    )
    def test_rules(self, hour, expected):
        assert mod._compute_demand_modifier(hour, mod._DEFAULT_DEMAND_RULES) == expected


class TestForecast:
    async def test_no_runtime_context(self):
        assert await mod.internal_get_weather_forecast() == {"success": False, "error": "No runtime context available."}

    async def test_onecall_success(self, monkeypatch):
        monkeypatch.setattr(mod, "_get_openweather_config", AsyncMock(return_value=CFG))
        hourly = [
            {
                "dt": 1700000000,
                "temp": 20,
                "feels_like": 19,
                "pop": 0.1,
                "wind_speed": 2,
                "weather": [{"description": "sunny"}],
            },
            {"dt": 1700003600, "temp": 21},
            {"dt": 1700007200, "temp": 22},
        ]
        client, factory = _patch_http(monkeypatch, [_resp(payload={"hourly": hourly})])
        result = await mod.internal_get_weather_forecast(runtime_context=_ctx(), lat=1.0, lng=2.0, hours_ahead=2)
        assert result["success"] is True
        assert result["hours_ahead"] == 2
        assert len(result["hours"]) == 2
        assert result["hours"][0] == {
            "dt_iso": "2023-11-14T22:13:20+00:00",
            "temp": 20,
            "feels_like": 19,
            "precip_pct": 10,
            "wind_speed": 2,
            "description": "sunny",
            "demand_modifier": 1.25,
        }
        assert result["hours"][1]["description"] == ""
        assert result["overall_modifier"] == 1.25
        assert result["summary"] == "Favorable conditions — estimated demand +25%"
        assert client.get.await_args.args[0] == "https://api.openweathermap.org/data/3.0/onecall"
        assert client.get.await_args.kwargs["params"]["appid"] == "KEY"
        factory.assert_called_once_with(timeout=7.0)

    async def test_fallback_to_25(self, monkeypatch):
        monkeypatch.setattr(mod, "_get_openweather_config", AsyncMock(return_value=CFG))
        fallback = _resp(payload={"list": [{"dt": 1700000000, "temp": 20, "pop": 0.95}]})
        client, _ = _patch_http(monkeypatch, [_resp(ok=False, status=401), fallback])
        result = await mod.internal_get_weather_forecast(runtime_context=_ctx(), hours_ahead=100)
        assert result["success"] is True
        assert result["hours_ahead"] == 48
        assert result["overall_modifier"] == 0.3
        assert result["summary"] == "Poor conditions — estimated demand -70%"
        second = client.get.await_args_list[1]
        assert second.args[0] == "https://api.openweathermap.org/data/2.5/forecast"
        assert second.kwargs["params"]["cnt"] == 40

    async def test_both_endpoints_fail(self, monkeypatch):
        monkeypatch.setattr(mod, "_get_openweather_config", AsyncMock(return_value=CFG))
        _patch_http(monkeypatch, [_resp(ok=False, status=401), _resp(ok=False, status=503)])
        result = await mod.internal_get_weather_forecast(runtime_context=_ctx())
        assert result == {"success": False, "error": "OpenWeather API error 503"}

    async def test_neutral_when_empty(self, monkeypatch):
        monkeypatch.setattr(mod, "_get_openweather_config", AsyncMock(return_value=CFG))
        _patch_http(monkeypatch, [_resp(payload={})])
        result = await mod.internal_get_weather_forecast(runtime_context=_ctx())
        assert result["hours"] == []
        assert result["overall_modifier"] == 1.0
        assert result["summary"].startswith("Neutral conditions")

    async def test_exception(self, monkeypatch):
        monkeypatch.setattr(mod, "_get_openweather_config", AsyncMock(side_effect=ValueError("no app")))
        result = await mod.internal_get_weather_forecast(runtime_context=_ctx())
        assert result == {"success": False, "error": "no app"}


class TestCurrent:
    async def test_no_runtime_context(self):
        assert await mod.internal_get_current_weather() == {"success": False, "error": "No runtime context available."}

    async def test_success(self, monkeypatch):
        monkeypatch.setattr(mod, "_get_openweather_config", AsyncMock(return_value=CFG))
        payload = {
            "main": {"temp": 20, "feels_like": 18, "humidity": 40},
            "wind": {"speed": 3},
            "rain": {"1h": 4.5},
            "weather": [{"description": "heavy rain"}],
        }
        client, _ = _patch_http(monkeypatch, [_resp(payload=payload)])
        result = await mod.internal_get_current_weather(runtime_context=_ctx(), lat=9.0, lng=8.0)
        assert result == {
            "success": True,
            "lat": 9.0,
            "lng": 8.0,
            "temp": 20,
            "feels_like": 18,
            "description": "heavy rain",
            "wind_speed": 3,
            "humidity": 40,
            "rain_mm_1h": 4.5,
            "units": "metric",
            "demand_modifier": 0.3,
        }
        assert client.get.await_args.args[0] == "https://api.openweathermap.org/data/2.5/weather"

    async def test_api_error(self, monkeypatch):
        monkeypatch.setattr(mod, "_get_openweather_config", AsyncMock(return_value=CFG))
        _patch_http(monkeypatch, [_resp(ok=False, status=404)])
        result = await mod.internal_get_current_weather(runtime_context=_ctx())
        assert result == {"success": False, "error": "OpenWeather error 404"}

    async def test_exception_on_malformed_payload(self, monkeypatch):
        monkeypatch.setattr(mod, "_get_openweather_config", AsyncMock(return_value=CFG))
        _patch_http(monkeypatch, [_resp(payload={"wind": {"speed": 1}})])
        result = await mod.internal_get_current_weather(runtime_context=_ctx())
        assert result["success"] is False
        assert "main" in result["error"]
