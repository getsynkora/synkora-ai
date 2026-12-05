"""Coverage tests for src/services/agents/internal_tools/digitalocean_tools.py."""

from unittest.mock import AsyncMock, patch

import pytest

from src.services.agents.internal_tools import digitalocean_tools as do

CASES = [
    (
        do.internal_digitalocean_get_logs,
        {"log_source": "app", "start_time": "s", "end_time": "e"},
        "get_logs",
        {"log_source": "app", "start_time": "s", "end_time": "e", "filter_query": "", "limit": 100},
        "DigitalOcean request failed",
    ),
    (
        do.internal_digitalocean_get_metrics,
        {"metric_name": "cpu", "start_time": "s", "end_time": "e", "resource_id": "d1"},
        "get_metrics",
        {"metric_name": "cpu", "start_time": "s", "end_time": "e", "resource_id": "d1", "period_seconds": 300},
        "DigitalOcean metrics request failed",
    ),
    (
        do.internal_digitalocean_list_alerts,
        {"active_only": False},
        "list_alerts",
        {"active_only": False},
        "DigitalOcean alerts request failed",
    ),
    (
        do.internal_digitalocean_get_resource_health,
        {"resource_id": "d1"},
        "get_resource_health",
        {"resource_id": "d1"},
        "DigitalOcean droplet status request failed",
    ),
    (
        do.internal_digitalocean_list_security_findings,
        {"severity": "high"},
        "list_security_findings",
        {"severity": "high"},
        "DigitalOcean request failed",
    ),
]
IDS = [c[2] for c in CASES]


@pytest.mark.parametrize(("func", "kwargs", "method", "expected_call", "prefix"), CASES, ids=IDS)
class TestDigitalOceanWrappers:
    async def test_requires_runtime_context(self, func, kwargs, method, expected_call, prefix):
        result = await func(None, **kwargs)
        assert result == {"success": False, "error": "No runtime context available."}

    async def test_delegates_to_adapter(self, func, kwargs, method, expected_call, prefix):
        ctx = object()
        with (
            patch.object(do, "get_cloud_provider_config", AsyncMock(return_value={"api_token": "t"})) as get_cfg,
            patch.object(do, "DigitalOceanAdapter") as adapter_cls,
        ):
            adapter_method = AsyncMock(return_value={"success": True, "items": [1]})
            setattr(adapter_cls.return_value, method, adapter_method)
            result = await func(ctx, **kwargs)

        assert result == {"success": True, "items": [1]}
        get_cfg.assert_awaited_once_with(ctx, func.__name__, "digitalocean")
        adapter_cls.assert_called_once_with({"api_token": "t"})
        adapter_method.assert_awaited_once_with(**expected_call)

    async def test_config_value_error_is_returned_verbatim(self, func, kwargs, method, expected_call, prefix):
        with patch.object(do, "get_cloud_provider_config", AsyncMock(side_effect=ValueError("not configured"))):
            result = await func(object(), **kwargs)
        assert result == {"success": False, "error": "not configured"}

    async def test_adapter_failure_is_prefixed(self, func, kwargs, method, expected_call, prefix):
        with (
            patch.object(do, "get_cloud_provider_config", AsyncMock(return_value={})),
            patch.object(do, "DigitalOceanAdapter") as adapter_cls,
        ):
            setattr(adapter_cls.return_value, method, AsyncMock(side_effect=RuntimeError("503")))
            result = await func(object(), **kwargs)
        assert result == {"success": False, "error": f"{prefix}: 503"}
