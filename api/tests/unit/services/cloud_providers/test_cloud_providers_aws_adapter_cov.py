"""Additional AWSAdapter tests with a mocked boto3 session (error mapping and request shaping)."""

from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError, NoCredentialsError

from src.services.cloud_providers.aws_adapter import AWSAdapter, _friendly_error

RECONNECT = "AWS credentials are invalid or expired — please reconnect in Integrations."
START, END = "2024-01-01T00:00:00Z", "2024-01-01T01:00:00Z"


def _client_error(code, message="nope"):
    return ClientError({"Error": {"Code": code, "Message": message}}, "Op")


@pytest.fixture
def adapter():
    instance = AWSAdapter({"client_id": "k", "api_token": "s", "config": {"region": "eu-west-1"}})
    instance.session = MagicMock()
    return instance


@pytest.fixture
def client(adapter):
    return adapter.session.client.return_value


class TestFriendlyError:
    def test_no_credentials(self):
        assert _friendly_error(NoCredentialsError()) == RECONNECT

    @pytest.mark.parametrize(
        "code", ["UnrecognizedClientException", "InvalidClientTokenId", "AccessDenied", "AccessDeniedException"]
    )
    def test_auth_codes(self, code):
        assert _friendly_error(_client_error(code)) == RECONNECT

    def test_other_client_error(self):
        assert _friendly_error(_client_error("Throttling", "slow down")) == "AWS error (Throttling): slow down"

    def test_generic_error(self):
        assert _friendly_error(RuntimeError("boom")) == "AWS error: boom"


class TestGetLogs:
    async def test_filter_pattern_limit_and_mapping(self, adapter, client):
        client.filter_log_events.return_value = {
            "events": [{"timestamp": 1, "message": "m", "logStreamName": "s"}, {"timestamp": 2, "message": "n"}]
        }

        result = await adapter.get_logs("/aws/app", START, END, filter_query="ERROR", limit=50_000)

        assert result == {
            "success": True,
            "error": None,
            "entries": [
                {"timestamp": 1, "message": "m", "log_stream": "s"},
                {"timestamp": 2, "message": "n", "log_stream": None},
            ],
        }
        client.filter_log_events.assert_called_once_with(
            logGroupName="/aws/app",
            startTime=1704067200000,
            endTime=1704070800000,
            limit=10000,
            filterPattern="ERROR",
        )

    async def test_no_filter_pattern_by_default(self, adapter, client):
        client.filter_log_events.return_value = {}
        result = await adapter.get_logs("/aws/app", START, END)
        assert result["entries"] == []
        assert "filterPattern" not in client.filter_log_events.call_args.kwargs

    async def test_client_error(self, adapter, client):
        client.filter_log_events.side_effect = _client_error("ResourceNotFoundException", "no group")
        assert await adapter.get_logs("/aws/app", START, END) == {
            "success": False,
            "error": "AWS error (ResourceNotFoundException): no group",
        }


class TestGetMetrics:
    async def test_namespace_split_dimensions_and_sorting(self, adapter, client):
        client.get_metric_statistics.return_value = {
            "Datapoints": [
                {"Timestamp": datetime(2024, 1, 1, 0, 10, tzinfo=UTC), "Average": 2.0, "Unit": "Percent"},
                {"Timestamp": datetime(2024, 1, 1, 0, 5, tzinfo=UTC), "Average": 1.0, "Maximum": 3.0, "Minimum": 0.5},
            ]
        }

        result = await adapter.get_metrics("AWS/RDS:CPUUtilization", START, END, resource_id="i-1", period_seconds=60)

        assert [d["average"] for d in result["datapoints"]] == [1.0, 2.0]
        assert result["datapoints"][0] == {
            "timestamp": "2024-01-01T00:05:00+00:00",
            "average": 1.0,
            "maximum": 3.0,
            "minimum": 0.5,
            "unit": None,
        }
        kwargs = client.get_metric_statistics.call_args.kwargs
        assert kwargs["Namespace"] == "AWS/RDS"
        assert kwargs["MetricName"] == "CPUUtilization"
        assert kwargs["Dimensions"] == [{"Name": "InstanceId", "Value": "i-1"}]
        assert kwargs["Period"] == 60
        assert kwargs["StartTime"] == datetime(2024, 1, 1, tzinfo=UTC)

    async def test_default_namespace_without_resource(self, adapter, client):
        client.get_metric_statistics.return_value = {}
        result = await adapter.get_metrics("CPUUtilization", START, END)
        assert result["datapoints"] == []
        kwargs = client.get_metric_statistics.call_args.kwargs
        assert (kwargs["Namespace"], kwargs["MetricName"], kwargs["Dimensions"]) == ("AWS/EC2", "CPUUtilization", [])

    async def test_botocore_error(self, adapter, client):
        client.get_metric_statistics.side_effect = EndpointConnectionError(endpoint_url="https://x")
        result = await adapter.get_metrics("CPUUtilization", START, END)
        assert result["success"] is False
        assert result["error"].startswith("AWS error: Could not connect to the endpoint URL")


class TestAlertsHealthFindings:
    async def test_list_alerts_all_states(self, adapter, client):
        client.describe_alarms.return_value = {"MetricAlarms": [{"AlarmName": "a", "StateValue": "OK"}]}
        result = await adapter.list_alerts(active_only=False)
        client.describe_alarms.assert_called_once_with()
        assert result["alerts"] == [
            {"AlarmName": "a", "StateValue": "OK", "MetricName": None, "Namespace": None, "Threshold": None}
        ]

    async def test_list_alerts_credentials_error(self, adapter, client):
        client.describe_alarms.side_effect = NoCredentialsError()
        assert await adapter.list_alerts() == {"success": False, "error": RECONNECT}
        client.describe_alarms.assert_called_once_with(StateValue="ALARM")

    async def test_resource_health_for_instance(self, adapter, client):
        client.describe_instance_status.return_value = {
            "InstanceStatuses": [
                {
                    "InstanceId": "i-1",
                    "InstanceState": {"Name": "running"},
                    "SystemStatus": {"Status": "ok"},
                    "InstanceStatus": {"Status": "impaired"},
                },
                {"InstanceId": "i-2"},
            ]
        }
        result = await adapter.get_resource_health("i-1")
        client.describe_instance_status.assert_called_once_with(IncludeAllInstances=True, InstanceIds=["i-1"])
        assert result["instances"] == [
            {"InstanceId": "i-1", "InstanceState": "running", "SystemStatus": "ok", "InstanceStatus": "impaired"},
            {"InstanceId": "i-2", "InstanceState": None, "SystemStatus": None, "InstanceStatus": None},
        ]

    async def test_resource_health_error(self, adapter, client):
        client.describe_instance_status.side_effect = _client_error("AccessDenied")
        assert await adapter.get_resource_health() == {"success": False, "error": RECONNECT}
        client.describe_instance_status.assert_called_once_with(IncludeAllInstances=True)

    async def test_security_findings_severity_filter(self, adapter, client):
        client.get_findings.return_value = {
            "Findings": [
                {
                    "Id": "f1",
                    "Title": "Open bucket",
                    "Severity": {"Label": "HIGH"},
                    "Resources": [{"Id": "arn:bucket"}],
                    "Description": "d",
                },
                {"Id": "f2", "Resources": []},
            ]
        }
        result = await adapter.list_security_findings("high")
        client.get_findings.assert_called_once_with(
            MaxResults=100, Filters={"SeverityLabel": [{"Value": "HIGH", "Comparison": "EQUALS"}]}
        )
        assert result["findings"] == [
            {"Id": "f1", "Title": "Open bucket", "Severity": "HIGH", "ResourceId": "arn:bucket", "Description": "d"},
            {"Id": "f2", "Title": None, "Severity": None, "ResourceId": None, "Description": None},
        ]

    async def test_security_findings_error(self, adapter, client):
        client.get_findings.side_effect = _client_error("InvalidAccessException", "not subscribed")
        result = await adapter.list_security_findings()
        assert result == {"success": False, "error": "AWS error (InvalidAccessException): not subscribed"}
        client.get_findings.assert_called_once_with(MaxResults=100)
