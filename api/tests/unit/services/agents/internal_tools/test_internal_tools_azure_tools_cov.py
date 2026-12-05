"""Additional coverage tests for azure_tools error paths."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.internal_tools import azure_tools

MOD = "src.services.agents.internal_tools.azure_tools"

TOOLS = [
    (
        azure_tools.internal_azure_get_logs,
        "get_logs",
        {"log_source": "ws", "start_time": "a", "end_time": "b"},
        "Azure Monitor Logs request failed",
    ),
    (
        azure_tools.internal_azure_get_metrics,
        "get_metrics",
        {"metric_name": "cpu", "start_time": "a", "end_time": "b"},
        "Azure Monitor Metrics request failed",
    ),
    (azure_tools.internal_azure_list_alerts, "list_alerts", {}, "Azure Monitor alerts request failed"),
    (azure_tools.internal_azure_get_resource_health, "get_resource_health", {}, "Azure Resource Health request failed"),
    (
        azure_tools.internal_azure_list_security_findings,
        "list_security_findings",
        {},
        "Defender for Cloud request failed",
    ),
]


@pytest.mark.parametrize("func,method,kwargs,prefix", TOOLS)
class TestAzureErrorPaths:
    async def test_no_runtime_context(self, func, method, kwargs, prefix):
        result = await func(None, **kwargs)
        assert result == {"success": False, "error": "No runtime context available."}

    async def test_config_value_error(self, func, method, kwargs, prefix):
        with patch(f"{MOD}.get_cloud_provider_config", AsyncMock(side_effect=ValueError("Azure not connected"))):
            result = await func(MagicMock(), **kwargs)
        assert result == {"success": False, "error": "Azure not connected"}

    async def test_adapter_unexpected_error(self, func, method, kwargs, prefix):
        adapter = MagicMock()
        setattr(adapter, method, AsyncMock(side_effect=RuntimeError("503")))
        with (
            patch(f"{MOD}.get_cloud_provider_config", AsyncMock(return_value={"tenant": "t"})),
            patch(f"{MOD}.AzureAdapter", return_value=adapter) as adapter_cls,
        ):
            result = await func(MagicMock(), **kwargs)
        assert result == {"success": False, "error": f"{prefix}: 503"}
        adapter_cls.assert_called_once_with({"tenant": "t"})

    async def test_success_returns_adapter_result(self, func, method, kwargs, prefix):
        adapter = MagicMock()
        setattr(adapter, method, AsyncMock(return_value={"success": True, "items": [1]}))
        with (
            patch(f"{MOD}.get_cloud_provider_config", AsyncMock(return_value={})),
            patch(f"{MOD}.AzureAdapter", return_value=adapter),
        ):
            result = await func(MagicMock(), **kwargs)
        assert result == {"success": True, "items": [1]}
        getattr(adapter, method).assert_awaited_once()
