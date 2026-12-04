"""Additional DigitalOceanAdapter tests: error mapping and transport failures."""

from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from src.services.cloud_providers.digitalocean_adapter import DigitalOceanAdapter

RECONNECT = "DigitalOcean token is invalid or expired — please reconnect in Integrations."


def _resp(status=200, json_data=None, text=""):
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status
    resp.is_success = 200 <= status < 300
    resp.text = text
    resp.json.return_value = json_data if json_data is not None else {}
    return resp


@pytest.fixture
def adapter():
    instance = DigitalOceanAdapter({"api_token": "tok"})
    instance._request = AsyncMock(return_value=_resp())
    return instance


CALLS = [
    ("get_metrics", ("cpu", "s", "e", "123"), "metrics"),
    ("list_alerts", (), "alerts"),
    ("get_resource_health", ("123",), "droplet status"),
]


class TestFriendlyError:
    @pytest.mark.parametrize("status", [401, 403])
    def test_auth(self, adapter, status):
        assert adapter._friendly_error(_resp(status)) == RECONNECT

    def test_other(self, adapter):
        assert adapter._friendly_error(_resp(500, text="oops")) == "DigitalOcean error (500): oops"


@pytest.mark.parametrize(("method", "args", "label"), CALLS)
class TestFailureModes:
    async def test_api_error(self, adapter, method, args, label):
        adapter._request.return_value = _resp(429, text="rate limited")
        result = await getattr(adapter, method)(*args)
        assert result == {"success": False, "error": "DigitalOcean error (429): rate limited"}

    async def test_auth_error(self, adapter, method, args, label):
        adapter._request.return_value = _resp(401)
        assert await getattr(adapter, method)(*args) == {"success": False, "error": RECONNECT}

    async def test_transport_error(self, adapter, method, args, label):
        adapter._request.side_effect = httpx.ReadTimeout("timed out")
        result = await getattr(adapter, method)(*args)
        assert result == {"success": False, "error": f"DigitalOcean {label} request failed: timed out"}


class TestSuccessShapes:
    async def test_get_metrics(self, adapter):
        adapter._request.return_value = _resp(json_data={"data": {"result": [{"values": [1]}]}})
        result = await adapter.get_metrics("cpu", "s", "e", "123")
        assert result == {"success": True, "error": None, "data": [{"values": [1]}]}
        adapter._request.assert_awaited_once_with(
            "GET", "/monitoring/metrics/droplet/cpu", params={"host_id": "123", "start": "s", "end": "e"}
        )

    async def test_list_alerts_filters_enabled(self, adapter):
        policies = [{"uuid": "a", "enabled": True}, {"uuid": "b", "enabled": False}]
        adapter._request.return_value = _resp(json_data={"policies": policies})
        assert (await adapter.list_alerts())["data"] == [policies[0]]
        assert (await adapter.list_alerts(active_only=False))["data"] == policies

    async def test_resource_health(self, adapter):
        adapter._request.return_value = _resp(json_data={"droplet": {"id": 123, "status": "active"}})
        assert (await adapter.get_resource_health("123"))["data"] == {"id": 123, "status": "active"}
        adapter._request.assert_awaited_once_with("GET", "/droplets/123")

    async def test_unsupported_operations(self, adapter):
        expected = {"success": False, "error": "Not supported by DigitalOcean"}
        assert await adapter.get_logs("x", "s", "e") == expected
        assert await adapter.list_security_findings() == expected
        adapter._request.assert_not_awaited()
