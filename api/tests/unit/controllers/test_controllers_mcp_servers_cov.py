"""Coverage tests for the MCP servers controller (error and validation branches)."""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers import mcp_servers as mod
from src.controllers.mcp_servers import router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.services.auth_service import AuthService
from src.services.mcp.mcp_client import MCPClientError

BASE = "/api/v1/mcp/servers"


@pytest.fixture(autouse=True)
def admin_role(monkeypatch):
    monkeypatch.setattr(AuthService, "check_permission", AsyncMock(return_value=True))


@pytest.fixture
def db():
    session = AsyncMock()
    session.add = MagicMock()
    return session


@pytest.fixture
def client(db):
    app = FastAPI()
    app.include_router(router)

    async def mock_db():
        yield db

    app.dependency_overrides[get_async_db] = mock_db
    app.dependency_overrides[get_current_tenant_id] = lambda: uuid.uuid4()
    app.dependency_overrides[get_current_account] = lambda: MagicMock(id=uuid.uuid4())
    return TestClient(app)


def _server(**overrides):
    server = MagicMock()
    server.id = uuid.uuid4()
    server.name = "srv"
    server.url = "https://mcp.example.com"
    server.transport_type = "http"
    server.command = None
    server.to_dict.return_value = {"id": str(server.id), "name": "srv"}
    for key, value in overrides.items():
        setattr(server, key, value)
    return server


def _found(db, server):
    result = MagicMock()
    result.scalar_one_or_none.return_value = server
    db.execute.return_value = result


@pytest.fixture
def no_transport_validation():
    """Bypass the transport/URL guard so the endpoints' own field validation is exercised."""
    with patch.object(mod, "_validate_transport") as guard:
        yield guard


class TestUnexpectedErrors:
    def test_list_error(self, client, db):
        db.execute.side_effect = RuntimeError("db down")
        response = client.get(BASE)
        assert response.status_code == 500
        assert response.json()["detail"] == "Internal server error"

    def test_get_error(self, client, db):
        db.execute.side_effect = RuntimeError("db down")
        response = client.get(f"{BASE}/{uuid.uuid4()}")
        assert response.status_code == 500

    def test_create_error_rolls_back(self, client, db, no_transport_validation):
        db.commit.side_effect = RuntimeError("boom")
        with patch.object(mod, "MCPServer"):
            response = client.post(BASE, json={"name": "n", "description": "d", "url": "https://mcp.example.com"})
        assert response.status_code == 500
        db.rollback.assert_awaited_once()

    def test_update_error_rolls_back(self, client, db, no_transport_validation):
        _found(db, _server())
        db.commit.side_effect = RuntimeError("boom")
        response = client.put(f"{BASE}/{uuid.uuid4()}", json={"name": "new"})
        assert response.status_code == 500
        db.rollback.assert_awaited_once()

    def test_delete_error_rolls_back(self, client, db):
        _found(db, _server())
        db.delete.side_effect = RuntimeError("boom")
        response = client.delete(f"{BASE}/{uuid.uuid4()}")
        assert response.status_code == 500
        db.rollback.assert_awaited_once()

    def test_test_endpoint_error(self, client, db):
        db.execute.side_effect = RuntimeError("db down")
        response = client.post(f"{BASE}/{uuid.uuid4()}/test")
        assert response.status_code == 500


class TestInvalidIds:
    def test_update_invalid_id(self, client, db):
        response = client.put(f"{BASE}/not-a-uuid", json={"name": "x"})
        assert response.status_code == 400
        assert response.json()["detail"] == "Invalid server ID format"

    def test_delete_invalid_id(self, client, db):
        response = client.delete(f"{BASE}/not-a-uuid")
        assert response.status_code == 400
        db.delete.assert_not_awaited()

    def test_test_endpoint_invalid_id(self, client, db):
        response = client.post(f"{BASE}/not-a-uuid/test")
        assert response.status_code == 400


class TestCreateValidation:
    def test_stdio_rejected_by_transport_guard(self, client, db):
        response = client.post(BASE, json={"name": "n", "description": "d", "transport_type": "stdio", "command": "x"})
        assert response.status_code == 400
        assert "isolated runner" in response.json()["detail"]
        db.add.assert_not_called()

    def test_stdio_requires_command(self, client, db, no_transport_validation):
        response = client.post(BASE, json={"name": "n", "description": "d", "transport_type": "stdio"})
        assert response.status_code == 400
        assert response.json()["detail"] == "Command is required for stdio transport"
        no_transport_validation.assert_called_once_with("stdio", None)

    def test_http_requires_url(self, client, db, no_transport_validation):
        response = client.post(BASE, json={"name": "n", "description": "d"})
        assert response.status_code == 400
        assert response.json()["detail"] == "URL is required for HTTP transport"

    def test_unknown_transport_type(self, client, db, no_transport_validation):
        response = client.post(
            BASE, json={"name": "n", "description": "d", "transport_type": "sse", "url": "https://mcp.example.com"}
        )
        assert response.status_code == 400
        assert response.json()["detail"] == "Transport type must be 'http' or 'stdio'"
        db.add.assert_not_called()


class TestUpdateValidation:
    def test_unknown_transport_type(self, client, db, no_transport_validation):
        _found(db, _server())
        response = client.put(f"{BASE}/{uuid.uuid4()}", json={"transport_type": "sse"})
        assert response.status_code == 400
        assert response.json()["detail"] == "Transport type must be 'http' or 'stdio'"
        db.commit.assert_not_awaited()

    def test_stdio_requires_command(self, client, db, no_transport_validation):
        _found(db, _server(command=None))
        response = client.put(f"{BASE}/{uuid.uuid4()}", json={"transport_type": "stdio"})
        assert response.status_code == 400
        assert response.json()["detail"] == "Command is required for stdio transport"

    def test_http_requires_url(self, client, db, no_transport_validation):
        _found(db, _server(url=None))
        response = client.put(f"{BASE}/{uuid.uuid4()}", json={"transport_type": "http"})
        assert response.status_code == 400
        assert response.json()["detail"] == "URL is required for HTTP transport"

    def test_only_allowlisted_fields_are_applied(self, client, db, no_transport_validation):
        server = _server(auth_type="none")
        _found(db, server)
        response = client.put(
            f"{BASE}/{uuid.uuid4()}", json={"transport_type": "http", "name": "renamed", "auth_type": "bearer"}
        )
        assert response.status_code == 200
        assert server.name == "renamed"
        assert server.auth_type == "none"
        db.commit.assert_awaited_once()


class TestConnectionTest:
    def test_discovery_failure_returns_502(self, client, db):
        _found(db, _server())
        mcp_client = MagicMock()
        mcp_client.__aenter__ = AsyncMock(return_value=mcp_client)
        mcp_client.__aexit__ = AsyncMock(return_value=False)
        mcp_client.discover_tools = AsyncMock(side_effect=MCPClientError("nope"))
        with patch("src.services.mcp.mcp_client.MCPClient", return_value=mcp_client):
            response = client.post(f"{BASE}/{uuid.uuid4()}/test")
        assert response.status_code == 502
        assert response.json()["detail"] == "MCP connection or tool discovery failed"
        mcp_client.discover_tools.assert_awaited_once_with(force_refresh=True)
