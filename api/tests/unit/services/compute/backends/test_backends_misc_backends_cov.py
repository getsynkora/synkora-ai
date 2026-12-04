"""Unit tests for the compute backend factory and the not-yet-implemented AWS backends."""

import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.services.compute.backends.factory import get_backend_for_tenant
from src.services.compute.backends.fargate_backend import FargateComputeBackend
from src.services.compute.backends.lambda_backend import LambdaComputeBackend
from src.services.compute.backends.sandbox_backend import SandboxComputeBackend

SETTINGS_MODULE = "src.config.settings"


class TestFactory:
    async def test_returns_sandbox_backend(self, monkeypatch):
        monkeypatch.setattr(
            sys.modules[SETTINGS_MODULE],
            "settings",
            SimpleNamespace(sandbox_service_url="http://sandbox:9000/", sandbox_api_key="k"),
        )
        backend = await get_backend_for_tenant(123, MagicMock())
        assert isinstance(backend, SandboxComputeBackend)
        assert backend._tenant_id == "123"
        assert backend._sandbox_url == "http://sandbox:9000"
        assert backend._sandbox_api_key == "k"

    async def test_missing_url_raises(self, monkeypatch):
        monkeypatch.setattr(
            sys.modules[SETTINGS_MODULE], "settings", SimpleNamespace(sandbox_service_url=None, sandbox_api_key=None)
        )
        with pytest.raises(RuntimeError, match="SANDBOX_SERVICE_URL is not configured"):
            await get_backend_for_tenant("t", MagicMock())


@pytest.mark.parametrize(
    ("cls", "backend_type", "label"),
    [(FargateComputeBackend, "aws_fargate", "Fargate"), (LambdaComputeBackend, "aws_lambda", "Lambda")],
)
class TestPendingAwsBackends:
    def test_config_and_type(self, cls, backend_type, label):
        assert cls()._config == {}
        backend = cls({"region": "us-east-1"})
        assert backend._config == {"region": "us-east-1"}
        assert backend.backend_type == backend_type

    async def test_checkout_not_implemented(self, cls, backend_type, label):
        with pytest.raises(NotImplementedError, match=f"AWS {label} compute backend is not yet implemented"):
            await cls().checkout_session("a", "t", "c")

    async def test_return_closes_session(self, cls, backend_type, label):
        session = MagicMock()
        session.close = AsyncMock()
        await cls().return_session(session)
        session.close.assert_awaited_once_with()
