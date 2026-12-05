"""Coverage for the compute status / sandbox test controller."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.config.settings import settings
from src.controllers.tenant_compute_config import router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id

TENANT_ID = uuid.uuid4()
FACTORY = "src.services.compute.backends.factory.get_backend_for_tenant"


@pytest.fixture
def account():
    return SimpleNamespace(id=uuid.uuid4(), is_platform_admin=False)


@pytest.fixture
def client(account):
    app = FastAPI()
    app.include_router(router)

    async def _db():
        yield AsyncMock()

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_account] = lambda: account
    app.dependency_overrides[get_current_tenant_id] = lambda: TENANT_ID
    return TestClient(app)


def _httpx_client(get):
    http = MagicMock()
    http.get = get
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=http)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return ctx


class TestComputeStatus:
    def test_no_sandbox_configured(self, client, monkeypatch):
        monkeypatch.setattr(settings, "sandbox_service_url", None)
        with patch("httpx.AsyncClient") as http_cls:
            resp = client.get("/compute/status")
        assert resp.status_code == 200
        assert resp.json() == {"sandbox_service_url": None, "sandbox_available": False}
        http_cls.assert_not_called()

    def test_healthy_sandbox_hides_url_from_ordinary_members(self, client, monkeypatch):
        monkeypatch.setattr(settings, "sandbox_service_url", "http://sandbox:9000/")
        get = AsyncMock(return_value=SimpleNamespace(status_code=200))
        with patch("httpx.AsyncClient", return_value=_httpx_client(get)):
            resp = client.get("/compute/status")
        assert resp.json() == {"sandbox_service_url": None, "sandbox_available": True}
        get.assert_awaited_once_with("http://sandbox:9000/health")

    def test_platform_admin_sees_the_url(self, client, account, monkeypatch):
        account.is_platform_admin = True
        monkeypatch.setattr(settings, "sandbox_service_url", "http://sandbox:9000")
        get = AsyncMock(return_value=SimpleNamespace(status_code=503))
        with patch("httpx.AsyncClient", return_value=_httpx_client(get)):
            resp = client.get("/compute/status")
        assert resp.json() == {"sandbox_service_url": "http://sandbox:9000", "sandbox_available": False}

    def test_unreachable_sandbox_is_reported_unavailable(self, client, monkeypatch):
        monkeypatch.setattr(settings, "sandbox_service_url", "http://sandbox:9000")
        get = AsyncMock(side_effect=ConnectionError("refused"))
        with patch("httpx.AsyncClient", return_value=_httpx_client(get)):
            resp = client.get("/compute/status")
        assert resp.status_code == 200
        assert resp.json()["sandbox_available"] is False


class TestComputeTest:
    def test_backend_resolution_failure(self, client):
        with patch(FACTORY, AsyncMock(side_effect=RuntimeError("no backend"))):
            resp = client.post("/compute/test")
        assert resp.status_code == 200
        assert resp.json() == {"success": False, "error": "no backend", "latency_ms": 0}

    def test_successful_command_closes_the_session(self, client):
        session = AsyncMock()
        session.exec_command.return_value = {"success": True, "output": "sandbox-ok\n"}
        backend = AsyncMock()
        backend.checkout_session.return_value = session
        with patch(FACTORY, AsyncMock(return_value=backend)):
            resp = client.post("/compute/test")
        body = resp.json()
        assert body["success"] is True
        assert body["output"] == "sandbox-ok"
        assert body["error"] == ""
        assert body["latency_ms"] >= 0
        session.exec_command.assert_awaited_once_with(["echo", "sandbox-ok"])
        kwargs = backend.checkout_session.await_args.kwargs
        assert kwargs["agent_id"] == f"test-{TENANT_ID}"
        assert kwargs["tenant_id"] == str(TENANT_ID)
        session.close.assert_awaited_once()

    def test_checkout_failure_reports_error(self, client):
        backend = AsyncMock()
        backend.checkout_session.side_effect = RuntimeError("pool exhausted")
        with patch(FACTORY, AsyncMock(return_value=backend)):
            resp = client.post("/compute/test")
        body = resp.json()
        assert body["success"] is False
        assert body["error"] == "pool exhausted"

    def test_command_failure_still_closes_and_close_errors_are_ignored(self, client):
        session = AsyncMock()
        session.exec_command.side_effect = RuntimeError("exec failed")
        session.close.side_effect = RuntimeError("already closed")
        backend = AsyncMock()
        backend.checkout_session.return_value = session
        with patch(FACTORY, AsyncMock(return_value=backend)):
            resp = client.post("/compute/test")
        assert resp.status_code == 200
        assert resp.json()["success"] is False
        assert resp.json()["error"] == "exec failed"
        session.close.assert_awaited_once()
