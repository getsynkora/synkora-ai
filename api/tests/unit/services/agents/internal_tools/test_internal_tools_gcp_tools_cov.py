"""Additional coverage tests for gcp_tools error handling."""

from unittest.mock import AsyncMock, patch

import pytest

from src.services.agents.internal_tools import gcp_tools

MOD = "src.services.agents.internal_tools.gcp_tools"

TOOLS = [
    (gcp_tools.internal_gcp_get_logs, "get_logs"),
    (gcp_tools.internal_gcp_get_metrics, "get_metrics"),
    (gcp_tools.internal_gcp_list_alerts, "list_alerts"),
    (gcp_tools.internal_gcp_get_resource_health, "get_resource_health"),
    (gcp_tools.internal_gcp_list_security_findings, "list_security_findings"),
]


@pytest.mark.parametrize(("tool", "_method"), TOOLS)
async def test_requires_runtime_context(tool, _method):
    with patch(f"{MOD}.get_cloud_provider_config", new=AsyncMock()) as get_cfg:
        result = await tool(runtime_context=None)
    assert result == {"success": False, "error": "No runtime context available."}
    get_cfg.assert_not_awaited()


@pytest.mark.parametrize(("tool", "_method"), TOOLS)
async def test_credential_value_error_is_returned(tool, _method):
    ctx = object()
    with patch(f"{MOD}.get_cloud_provider_config", new=AsyncMock(side_effect=ValueError("no gcp app"))) as get_cfg:
        result = await tool(runtime_context=ctx)
    assert result == {"success": False, "error": "no gcp app"}
    get_cfg.assert_awaited_once_with(ctx, tool.__name__, "gcp")


@pytest.mark.parametrize(("tool", "method"), TOOLS)
async def test_adapter_failure_is_returned(tool, method):
    with (
        patch(f"{MOD}.get_cloud_provider_config", new=AsyncMock(return_value={"project_id": "p"})),
        patch(f"{MOD}.GCPAdapter") as adapter_cls,
    ):
        setattr(adapter_cls.return_value, method, AsyncMock(side_effect=RuntimeError("api quota exceeded")))
        result = await tool(runtime_context=object())
    assert result == {"success": False, "error": "api quota exceeded"}
    adapter_cls.assert_called_once_with({"project_id": "p"})
    getattr(adapter_cls.return_value, method).assert_awaited_once()


async def test_metrics_and_logs_forward_arguments():
    with (
        patch(f"{MOD}.get_cloud_provider_config", new=AsyncMock(return_value={})),
        patch(f"{MOD}.GCPAdapter") as adapter_cls,
    ):
        adapter_cls.return_value.get_metrics = AsyncMock(return_value={"success": True, "series": []})
        adapter_cls.return_value.get_resource_health = AsyncMock(return_value={"success": True})
        result = await gcp_tools.internal_gcp_get_metrics(
            runtime_context=object(),
            metric_name="m",
            start_time="a",
            end_time="b",
            resource_id="i-1",
            period_seconds=60,
        )
        await gcp_tools.internal_gcp_get_resource_health(runtime_context=object(), resource_id="vm-1")
    assert result == {"success": True, "series": []}
    adapter_cls.return_value.get_metrics.assert_awaited_once_with(
        metric_name="m", start_time="a", end_time="b", resource_id="i-1", period_seconds=60
    )
    adapter_cls.return_value.get_resource_health.assert_awaited_once_with(resource_id="vm-1")
