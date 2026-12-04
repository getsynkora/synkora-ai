"""Additional GCPAdapter tests: request shaping, API errors, auth failures and unexpected errors."""

import json
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from src.services.cloud_providers.gcp_adapter import GCPAdapter

AUTH_ERROR = "GCP credentials are invalid or expired — please reconnect in Integrations."


def _resp(status=200, json_data=None, text=""):
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status
    resp.is_success = 200 <= status < 300
    resp.text = text
    resp.json.return_value = json_data if json_data is not None else {}
    return resp


@pytest.fixture
def adapter():
    service_account = {"client_email": "sa@p.iam.gserviceaccount.com", "private_key": "KEY", "project_id": "sa-proj"}
    instance = GCPAdapter({"api_token": json.dumps(service_account), "config": {"project_id": "proj-1"}})
    instance._request = AsyncMock(return_value=_resp())
    return instance


CALLS = [
    ("get_logs", ("syslog", "s", "e"), "GCP Logging"),
    ("get_metrics", ("cpu", "s", "e"), "GCP Monitoring"),
    ("list_alerts", (), "GCP Monitoring"),
    ("get_resource_health", (), "GCP Compute"),
    ("list_security_findings", (), "GCP Security Command Center"),
]


def test_project_id_falls_back_to_service_account():
    adapter = GCPAdapter({"api_token": json.dumps({"project_id": "sa-proj"})})
    assert adapter.project_id == "sa-proj"


@pytest.mark.parametrize(("method", "args", "label"), CALLS)
class TestFailureModes:
    async def test_api_error_text_is_truncated(self, adapter, method, args, label):
        adapter._request.return_value = _resp(500, text="x" * 400)
        result = await getattr(adapter, method)(*args)
        assert result == {"success": False, "error": f"{label} error 500: {'x' * 300}"}

    async def test_invalid_credentials(self, adapter, method, args, label):
        adapter._request.side_effect = ValueError(AUTH_ERROR)
        assert await getattr(adapter, method)(*args) == {"success": False, "error": AUTH_ERROR}

    async def test_unexpected_error(self, adapter, method, args, label):
        adapter._request.side_effect = httpx.ConnectError("no route")
        assert await getattr(adapter, method)(*args) == {"success": False, "error": "GCP error: no route"}


class TestRequestShaping:
    async def test_get_logs_filter(self, adapter):
        adapter._request.return_value = _resp(json_data={"entries": [{"textPayload": "hi"}]})

        result = await adapter.get_logs("syslog", "s", "e", filter_query="severity>=ERROR", limit=5000)

        assert result == {"success": True, "error": None, "entries": [{"textPayload": "hi"}]}
        body = adapter._request.await_args.kwargs["json"]
        assert body == {
            "resourceNames": ["projects/proj-1"],
            "filter": (
                'timestamp>="s" AND timestamp<="e" AND logName="projects/proj-1/logs/syslog" AND severity>=ERROR'
            ),
            "pageSize": 1000,
            "orderBy": "timestamp desc",
        }

    async def test_get_logs_without_source(self, adapter):
        await adapter.get_logs("", "s", "e")
        assert adapter._request.await_args.kwargs["json"]["filter"] == 'timestamp>="s" AND timestamp<="e"'

    async def test_get_metrics_with_resource(self, adapter):
        adapter._request.return_value = _resp(json_data={"timeSeries": [{"points": []}]})
        result = await adapter.get_metrics("compute/cpu", "s", "e", resource_id="42", period_seconds=60)
        assert result["datapoints"] == [{"points": []}]
        assert adapter._request.await_args.kwargs["params"] == {
            "filter": 'metric.type="compute/cpu" AND resource.labels.instance_id="42"',
            "interval.startTime": "s",
            "interval.endTime": "e",
            "aggregation.alignmentPeriod": "60s",
        }

    async def test_list_alerts_enabled_by_default(self, adapter):
        policies = [{"name": "a"}, {"name": "b", "enabled": False}, {"name": "c", "enabled": True}]
        adapter._request.return_value = _resp(json_data={"alertPolicies": policies})
        assert (await adapter.list_alerts())["alerts"] == [policies[0], policies[2]]
        assert (await adapter.list_alerts(active_only=False))["alerts"] == policies

    async def test_resource_health_flattens_zones_and_filters(self, adapter):
        adapter._request.return_value = _resp(
            json_data={
                "items": {
                    "zones/a": {"instances": [{"name": "vm1", "status": "RUNNING", "zone": "a"}]},
                    "zones/b": {"instances": [{"name": "vm2", "status": "TERMINATED", "zone": "b"}]},
                    "zones/c": {},
                }
            }
        )
        assert (await adapter.get_resource_health())["instances"] == [
            {"name": "vm1", "status": "RUNNING", "zone": "a"},
            {"name": "vm2", "status": "TERMINATED", "zone": "b"},
        ]
        assert (await adapter.get_resource_health("vm2"))["instances"] == [
            {"name": "vm2", "status": "TERMINATED", "zone": "b"}
        ]

    async def test_security_findings_severity(self, adapter):
        adapter._request.return_value = _resp(json_data={"listFindingsResults": [{"finding": {"name": "f1"}}, {}]})
        result = await adapter.list_security_findings("critical")
        assert result["findings"] == [{"name": "f1"}, {}]
        assert adapter._request.await_args.kwargs["params"] == {"filter": 'severity="CRITICAL"'}
