"""Additional coverage tests for aws_tools (error paths and TypeSafe client helper)."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.internal_tools import aws_tools

MOD = "src.services.agents.internal_tools.aws_tools"

TOOLS = [
    (aws_tools.internal_aws_get_logs, "get_logs", {"log_source": "/aws/lambda/x"}),
    (aws_tools.internal_aws_get_metrics, "get_metrics", {"metric_name": "CPUUtilization"}),
    (aws_tools.internal_aws_list_alerts, "list_alerts", {}),
    (aws_tools.internal_aws_get_resource_health, "get_resource_health", {"resource_id": "i-1"}),
    (aws_tools.internal_aws_list_security_findings, "list_security_findings", {"severity": "HIGH"}),
]


class TestGetTypesafeClient:
    async def test_no_runtime_context_returns_none(self):
        assert await aws_tools._get_typesafe_client(None) is None

    async def test_no_credentials_returns_none(self):
        resolver = MagicMock()
        resolver.get_typesafe_credentials = AsyncMock(return_value=None)
        with patch("src.services.agents.credential_resolver.CredentialResolver", return_value=resolver):
            assert await aws_tools._get_typesafe_client(MagicMock()) is None

    async def test_builds_client_from_credentials(self):
        resolver = MagicMock()
        creds = {"api_key": "k"}
        resolver.get_typesafe_credentials = AsyncMock(return_value=creds)
        client = MagicMock()
        with (
            patch("src.services.agents.credential_resolver.CredentialResolver", return_value=resolver),
            patch("src.core.typesafe_client.make_typesafe_client", return_value=client) as make,
        ):
            assert await aws_tools._get_typesafe_client(MagicMock()) is client
        make.assert_called_once_with(creds)

    async def test_resolver_error_returns_none(self):
        with patch("src.services.agents.credential_resolver.CredentialResolver", side_effect=RuntimeError("boom")):
            assert await aws_tools._get_typesafe_client(MagicMock()) is None


@pytest.mark.parametrize("func,method,kwargs", TOOLS)
class TestErrorPaths:
    async def test_no_runtime_context(self, func, method, kwargs):
        result = await func(runtime_context=None, **kwargs)
        assert result == {"success": False, "error": "No runtime context available."}

    async def test_config_value_error(self, func, method, kwargs):
        with patch(f"{MOD}.get_cloud_provider_config", AsyncMock(side_effect=ValueError("AWS not connected"))):
            result = await func(runtime_context=MagicMock(), **kwargs)
        assert result == {"success": False, "error": "AWS not connected"}

    async def test_adapter_unexpected_error(self, func, method, kwargs):
        adapter = MagicMock()
        setattr(adapter, method, AsyncMock(side_effect=RuntimeError("throttled")))
        with (
            patch(f"{MOD}.get_cloud_provider_config", AsyncMock(return_value={"region": "us-east-1"})),
            patch(f"{MOD}.AWSAdapter", return_value=adapter) as adapter_cls,
        ):
            result = await func(runtime_context=MagicMock(), **kwargs)
        assert result == {"success": False, "error": "throttled"}
        adapter_cls.assert_called_once_with({"region": "us-east-1"})
        getattr(adapter, method).assert_awaited_once()


class TestPassThrough:
    async def test_unsuccessful_logs_result_skips_triage(self):
        adapter = MagicMock()
        adapter.get_logs = AsyncMock(return_value={"success": False, "error": "no group"})
        with (
            patch(f"{MOD}.get_cloud_provider_config", AsyncMock(return_value={})),
            patch(f"{MOD}.AWSAdapter", return_value=adapter),
        ):
            result = await aws_tools.internal_aws_get_logs(runtime_context=MagicMock(), log_source="g", limit=5)
        assert result == {"success": False, "error": "no group"}
        assert adapter.get_logs.await_args.kwargs["limit"] == 5

    async def test_metrics_and_health_return_adapter_result(self):
        adapter = MagicMock()
        adapter.get_metrics = AsyncMock(return_value={"success": True, "datapoints": [1]})
        adapter.get_resource_health = AsyncMock(return_value={"success": True, "instances": []})
        with (
            patch(f"{MOD}.get_cloud_provider_config", AsyncMock(return_value={})),
            patch(f"{MOD}.AWSAdapter", return_value=adapter),
        ):
            metrics = await aws_tools.internal_aws_get_metrics(
                runtime_context=MagicMock(), metric_name="m", resource_id="i-1", period_seconds=60
            )
            health = await aws_tools.internal_aws_get_resource_health(runtime_context=MagicMock(), resource_id="i-1")
        assert metrics == {"success": True, "datapoints": [1]}
        assert health == {"success": True, "instances": []}
        assert adapter.get_metrics.await_args.kwargs["period_seconds"] == 60
        adapter.get_resource_health.assert_awaited_once_with(resource_id="i-1")
