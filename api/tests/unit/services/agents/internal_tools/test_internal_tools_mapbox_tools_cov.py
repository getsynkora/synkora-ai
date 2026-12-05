"""Coverage tests for mapbox_tools.py."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import unquote

import httpx
import pytest

from src.services.agents.internal_tools import mapbox_tools as mod

CFG = {"access_token": "pk.test", "style": "mapbox/streets-v12", "timeout": 5.0}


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


def _patch_http(monkeypatch, response=None, exc=None):
    client = MagicMock()
    client.get = AsyncMock(return_value=response, side_effect=exc)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=client)
    cm.__aexit__ = AsyncMock(return_value=False)
    factory = MagicMock(return_value=cm)
    monkeypatch.setattr(httpx, "AsyncClient", factory)
    return client, factory


def _resp(ok=True, status=200, payload=None):
    r = MagicMock()
    r.is_success = ok
    r.status_code = status
    r.json.return_value = payload or {}
    return r


class TestNormalizers:
    def test_style_alias(self):
        assert mod._normalize_style(" satellite ") == "mapbox/satellite-v9"

    def test_style_without_slash_gets_prefix(self):
        assert mod._normalize_style("custom-v1") == "mapbox/custom-v1"

    def test_style_with_slash_untouched(self):
        assert mod._normalize_style("me/abc") == "me/abc"

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (None, "f44336"),
            ("", "f44336"),
            ("Blue", "2196f3"),
            ("#ABCDEF", "ABCDEF"),
            ("fff", "fff"),
            ("nope", "f44336"),
        ],
    )
    def test_color(self, raw, expected):
        assert mod._normalize_color(raw) == expected


class TestGetConfig:
    async def test_no_agent_tool(self, monkeypatch):
        _patch_db(monkeypatch, [_result(None)])
        with pytest.raises(ValueError, match="No OAuth app configured for tool 'internal_get_static_map'"):
            await mod._get_mapbox_config(_ctx(), "internal_get_static_map")

    async def test_agent_tool_without_app_id(self, monkeypatch):
        _patch_db(monkeypatch, [_result(SimpleNamespace(oauth_app_id=None))])
        with pytest.raises(ValueError, match="No OAuth app configured"):
            await mod._get_mapbox_config(_ctx(), "t")

    async def test_no_oauth_app(self, monkeypatch):
        _patch_db(monkeypatch, [_result(SimpleNamespace(oauth_app_id=1)), _result(None)])
        with pytest.raises(ValueError, match="No active Mapbox OAuth app"):
            await mod._get_mapbox_config(_ctx(), "t")

    async def test_missing_token(self, monkeypatch):
        app = SimpleNamespace(api_token=None, config=None)
        _patch_db(monkeypatch, [_result(SimpleNamespace(oauth_app_id=1)), _result(app)])
        with pytest.raises(ValueError, match="API key is missing"):
            await mod._get_mapbox_config(_ctx(), "t")

    async def test_success_defaults(self, monkeypatch):
        app = SimpleNamespace(api_token="enc", config=None)
        db = _patch_db(monkeypatch, [_result(SimpleNamespace(oauth_app_id=1)), _result(app)])
        cfg = await mod._get_mapbox_config(_ctx(), "t")
        assert cfg == {"access_token": "dec:enc", "style": "mapbox/streets-v12", "timeout": 15.0}
        assert db.execute.await_count == 2

    async def test_success_custom_config(self, monkeypatch):
        app = SimpleNamespace(api_token="enc", config={"style": "dark", "timeout_seconds": "3"})
        _patch_db(monkeypatch, [_result(SimpleNamespace(oauth_app_id=1)), _result(app)])
        cfg = await mod._get_mapbox_config(_ctx(), "t")
        assert cfg["style"] == "mapbox/dark-v11"
        assert cfg["timeout"] == 3.0


class TestBuildUrl:
    def test_no_overlays(self):
        url = mod._build_static_map_url("tok", "mapbox/streets-v12", 1.5, 2.5, 10, 300, 200, None, None)
        assert url == "https://api.mapbox.com/styles/v1/mapbox/streets-v12/static/1.5,2.5,10/300x200?access_token=tok"

    def test_markers_with_and_without_label(self):
        markers = [{"lat": 1, "lng": 2, "label": "AB", "color": "green"}, {"lat": 3, "lng": 4}]
        url = mod._build_static_map_url("tok", "s/x", 0, 0, 1, 64, 64, markers, None)
        assert "pin-s-a+4caf50(2.0,1.0),pin-s+f44336(4.0,3.0)" in url

    def test_marker_limit_20(self):
        markers = [{"lat": i, "lng": i} for i in range(30)]
        url = mod._build_static_map_url("tok", "s/x", 0, 0, 1, 64, 64, markers, None)
        assert url.count("pin-s+") == 20

    def test_path_is_downsampled_geojson(self):
        path = [{"lat": i, "lng": i + 0.5} for i in range(120)]
        url = mod._build_static_map_url("tok", "s/x", 0, 0, 1, 64, 64, None, path)
        decoded = unquote(url)
        assert '"type":"LineString"' in decoded
        assert decoded.count("],[") == 24  # 25 sampled points
        assert "[0.5,0.0]" in decoded

    def test_single_point_path_ignored(self):
        url = mod._build_static_map_url("tok", "s/x", 0, 0, 1, 64, 64, None, [{"lat": 1, "lng": 1}])
        assert "geojson" not in url


class TestStaticMap:
    async def test_no_runtime_context(self):
        assert await mod.internal_get_static_map() == {"success": False, "error": "No runtime context available."}

    async def test_success_clamps_values_and_style_override(self):
        result = await mod.internal_get_static_map(
            runtime_context=_ctx(),
            center_lat=10.0,
            center_lng=20.0,
            zoom=99,
            width=5,
            height=5000,
            markers=[{"lat": 1, "lng": 2}],
            style="dark",
            _resolved_cfg=CFG,
        )
        assert result["success"] is True
        assert result["zoom"] == 22
        assert result["marker_count"] == 1
        assert "/mapbox/dark-v11/static/" in result["map_url"]
        assert "/20.0,10.0,22/64x1280?access_token=pk.test" in result["map_url"]
        assert result["embed_url"] == "https://maps.google.com/?q=10.0,20.0&z=22"
        assert result["center"] == {"lat": 10.0, "lng": 20.0}

    async def test_resolves_config_when_not_supplied(self, monkeypatch):
        getter = AsyncMock(return_value=CFG)
        monkeypatch.setattr(mod, "_get_mapbox_config", getter)
        ctx = _ctx()
        result = await mod.internal_get_static_map(runtime_context=ctx)
        assert result["success"] is True
        assert result["marker_count"] == 0
        assert "/mapbox/streets-v12/static/" in result["map_url"]
        getter.assert_awaited_once_with(ctx, "internal_get_static_map")

    async def test_error(self, monkeypatch):
        monkeypatch.setattr(mod, "_get_mapbox_config", AsyncMock(side_effect=ValueError("no app")))
        result = await mod.internal_get_static_map(runtime_context=_ctx())
        assert result == {"success": False, "error": "no app"}


ROUTE = {
    "routes": [
        {
            "distance": 12345,
            "duration": 630,
            "legs": [
                {"steps": [{"maneuver": {"instruction": "Turn left"}, "distance": 10.4, "duration": 4.6}, {}]},
            ],
            "geometry": {"coordinates": [[1.0, 2.0], [1.5, 2.5], [2.0, 3.0]]},
        }
    ]
}


class TestDirections:
    async def test_no_runtime_context(self):
        assert (await mod.internal_get_directions())["error"] == "No runtime context available."

    async def test_success_with_waypoints(self, monkeypatch):
        monkeypatch.setattr(mod, "_get_mapbox_config", AsyncMock(return_value=CFG))
        client, factory = _patch_http(monkeypatch, _resp(payload=ROUTE))
        result = await mod.internal_get_directions(
            runtime_context=_ctx(),
            origin_lat=1.0,
            origin_lng=2.0,
            dest_lat=3.0,
            dest_lng=4.0,
            profile="flying",
            waypoints=[{"lat": 2, "lng": 3}],
        )
        assert result["success"] is True
        assert result["profile"] == "driving"
        assert result["distance_km"] == 12.35
        assert result["duration_min"] == 10.5
        assert result["steps"] == [
            {"instruction": "Turn left", "distance_m": 10, "duration_s": 5},
            {"instruction": "", "distance_m": 0, "duration_s": 0},
        ]
        assert result["embed_url"] == "https://www.google.com/maps/dir/1.0,2.0/2.0,3.0/3.0,4.0"
        assert "pin-s-a+4caf50(2.0,1.0)" in result["map_url"]
        assert "pin-s-1+2196f3(3.0,2.0)" in result["map_url"]
        assert "pin-s-b+f44336(4.0,3.0)" in result["map_url"]
        assert result["origin"] == {"lat": 1.0, "lng": 2.0}
        assert result["destination"] == {"lat": 3.0, "lng": 4.0}
        url = client.get.await_args.args[0]
        assert url == "https://api.mapbox.com/directions/v5/mapbox/driving/2.0,1.0;3.0,2.0;4.0,3.0"
        assert client.get.await_args.kwargs["params"]["access_token"] == "pk.test"
        factory.assert_called_once_with(timeout=5.0)

    async def test_api_error(self, monkeypatch):
        monkeypatch.setattr(mod, "_get_mapbox_config", AsyncMock(return_value=CFG))
        _patch_http(monkeypatch, _resp(ok=False, status=422))
        result = await mod.internal_get_directions(runtime_context=_ctx(), profile="walking")
        assert result == {"success": False, "error": "Mapbox Directions error 422"}

    async def test_no_routes(self, monkeypatch):
        monkeypatch.setattr(mod, "_get_mapbox_config", AsyncMock(return_value=CFG))
        _patch_http(monkeypatch, _resp(payload={"routes": []}))
        result = await mod.internal_get_directions(runtime_context=_ctx())
        assert result == {"success": False, "error": "No route found between the given coordinates."}

    async def test_static_map_failure_yields_none_map_url(self, monkeypatch):
        monkeypatch.setattr(mod, "_get_mapbox_config", AsyncMock(return_value=CFG))
        _patch_http(monkeypatch, _resp(payload=ROUTE))
        monkeypatch.setattr(mod, "internal_get_static_map", AsyncMock(return_value={"success": False, "error": "boom"}))
        result = await mod.internal_get_directions(runtime_context=_ctx(), profile="cycling")
        assert result["success"] is True
        assert result["map_url"] is None
        assert result["profile"] == "cycling"

    async def test_exception(self, monkeypatch):
        monkeypatch.setattr(mod, "_get_mapbox_config", AsyncMock(return_value=CFG))
        _patch_http(monkeypatch, exc=httpx.ConnectError("down"))
        result = await mod.internal_get_directions(runtime_context=_ctx())
        assert result == {"success": False, "error": "down"}
