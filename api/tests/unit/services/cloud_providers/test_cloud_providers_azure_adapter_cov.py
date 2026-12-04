"""Additional AzureAdapter tests: API error responses, auth failures and transport errors."""

from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from src.services.cloud_providers.azure_adapter import AzureAdapter

AUTH_ERROR = "Azure credentials are invalid or expired — please reconnect in Integrations."
RESOURCE = "/subscriptions/sub-1/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/vm"


def _resp(status=200, json_data=None, text=""):
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status
    resp.is_success = 200 <= status < 300
    resp.text = text
    resp.json.return_value = json_data if json_data is not None else {}
    return resp


@pytest.fixture
def adapter():
    instance = AzureAdapter(
        {"client_id": "cid", "api_token": "secret", "config": {"tenant_id": "tid", "subscription_id": "sub-1"}}
    )
    instance._request = AsyncMock(return_value=_resp())
    return instance


# (method name, call args, error label)
CALLS = [
    ("get_logs", ("ws-1", "s", "e"), "Azure Monitor Logs"),
    ("get_metrics", ("cpu", "s", "e", RESOURCE), "Azure Monitor Metrics"),
    ("list_alerts", (), "Azure Monitor alerts"),
    ("get_resource_health", (RESOURCE,), "Azure Resource Health"),
    ("list_security_findings", (), "Defender for Cloud"),
]


@pytest.mark.parametrize(("method", "args", "label"), CALLS)
class TestFailureModes:
    async def test_api_error_response(self, adapter, method, args, label):
        adapter._request.return_value = _resp(403, text="Forbidden")
        result = await getattr(adapter, method)(*args)
        assert result == {"success": False, "error": f"{label} error (403): Forbidden"}

    async def test_invalid_credentials(self, adapter, method, args, label):
        adapter._request.side_effect = ValueError(AUTH_ERROR)
        assert await getattr(adapter, method)(*args) == {"success": False, "error": AUTH_ERROR}

    async def test_transport_error(self, adapter, method, args, label):
        adapter._request.side_effect = httpx.ConnectError("dns failure")
        result = await getattr(adapter, method)(*args)
        assert result == {"success": False, "error": f"{label} request failed: dns failure"}


class TestSuccessShapes:
    async def test_get_logs_zips_columns_and_rows(self, adapter):
        adapter._request.return_value = _resp(
            json_data={"tables": [{"columns": [{"name": "TimeGenerated"}, {"name": "Msg"}], "rows": [["t1", "hello"]]}]}
        )
        result = await adapter.get_logs("ws-1", "s", "e", limit=5)

        assert result == {"success": True, "error": None, "data": [{"TimeGenerated": "t1", "Msg": "hello"}]}
        call = adapter._request.await_args
        assert call.args == ("POST", "https://api.loganalytics.io/v1/workspaces/ws-1/query")
        assert call.kwargs["json"] == {"query": "union * | order by TimeGenerated desc | take 5", "timespan": "s/e"}

    async def test_get_metrics_interval_floor_is_one_minute(self, adapter):
        adapter._request.return_value = _resp(json_data={"value": [{"name": "cpu"}]})
        result = await adapter.get_metrics("cpu", "s", "e", RESOURCE, period_seconds=10)
        assert result["data"] == [{"name": "cpu"}]
        assert adapter._request.await_args.args[1].endswith("&timespan=s/e&interval=PT1M")

    async def test_list_alerts_filters_new_state(self, adapter):
        new = {"properties": {"essentials": {"alertState": "New"}}}
        closed = {"properties": {"essentials": {"alertState": "Closed"}}}
        adapter._request.return_value = _resp(json_data={"value": [new, closed, {}]})

        assert (await adapter.list_alerts())["data"] == [new]
        assert (await adapter.list_alerts(active_only=False))["data"] == [new, closed, {}]

    async def test_security_findings_severity_filter_is_case_insensitive(self, adapter):
        high = {"properties": {"status": {"severity": "High"}}}
        low = {"properties": {"status": {"severity": "Low"}}}
        adapter._request.return_value = _resp(json_data={"value": [high, low, {}]})

        assert (await adapter.list_security_findings("HIGH"))["data"] == [high]
        assert (await adapter.list_security_findings())["data"] == [high, low, {}]

    async def test_resource_health_returns_body(self, adapter):
        adapter._request.return_value = _resp(json_data={"properties": {"availabilityState": "Available"}})
        result = await adapter.get_resource_health(RESOURCE)
        assert result["data"] == {"properties": {"availabilityState": "Available"}}

    @pytest.mark.parametrize("method", ["get_metrics", "get_resource_health"])
    async def test_resource_id_required(self, adapter, method):
        args = ("cpu", "s", "e") if method == "get_metrics" else ()
        result = await getattr(adapter, method)(*args)
        assert result["success"] is False
        assert "resource_id is required" in result["error"]
        adapter._request.assert_not_awaited()
