"""Coverage tests for the agent <-> MCP server association controller."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.agents.mcp_servers import agents_mcp_servers_router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.services.auth_service import AuthService

TENANT_ID = uuid.uuid4()
AGENT_ID = str(uuid.uuid4())
SERVER_ID = str(uuid.uuid4())
NOW = datetime(2026, 1, 1, tzinfo=UTC)
BASE = f"/{AGENT_ID}/mcp-servers"


def _one(value):
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    return res


@pytest.fixture
def db():
    session = AsyncMock()
    session.add = MagicMock()
    return session


@pytest.fixture
def cache_mocks():
    manager = MagicMock()
    manager.close_agent_client = AsyncMock()
    cache = MagicMock()
    cache.invalidate_agent = AsyncMock()
    with (
        patch("src.services.mcp.mcp_client_manager", manager),
        patch("src.services.cache.get_agent_cache", return_value=cache),
    ):
        yield manager, cache


@pytest.fixture
def client(db, monkeypatch, cache_mocks):
    app = FastAPI()
    app.include_router(agents_mcp_servers_router)

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_account] = lambda: MagicMock(id=uuid.uuid4())
    app.dependency_overrides[get_current_tenant_id] = lambda: TENANT_ID
    monkeypatch.setattr(AuthService, "check_permission", AsyncMock(return_value=True))
    return TestClient(app)


def _server(name="github"):
    return SimpleNamespace(
        id=uuid.UUID(SERVER_ID), name=name, description="d", url="https://mcp.example", auth_type="none"
    )


def _assoc(**kw):
    defaults = {
        "mcp_server": _server(),
        "is_active": True,
        "mcp_config": {"a": 1},
        "created_at": NOW,
        "updated_at": NOW,
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


class TestAttach:
    def test_invalid_agent_id(self, client):
        resp = client.post("/nope/mcp-servers", json={"mcp_server_id": SERVER_ID})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid agent ID format"

    def test_agent_not_found(self, client, db):
        db.execute.return_value = _one(None)
        assert client.post(BASE, json={"mcp_server_id": SERVER_ID}).status_code == 404

    def test_invalid_server_id(self, client, db):
        db.execute.return_value = _one(MagicMock())
        resp = client.post(BASE, json={"mcp_server_id": "bad"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid MCP server ID format"

    def test_server_not_found(self, client, db):
        db.execute.side_effect = [_one(MagicMock()), _one(None)]
        assert client.post(BASE, json={"mcp_server_id": SERVER_ID}).status_code == 404

    def test_creates_association(self, client, db, cache_mocks):
        manager, cache = cache_mocks
        db.execute.side_effect = [_one(MagicMock()), _one(_server()), _one(None)]
        resp = client.post(BASE, json={"mcp_server_id": SERVER_ID, "mcp_config": {"enabled_tools": ["x"]}})
        assert resp.status_code == 200
        body = resp.json()
        assert body["message"] == "MCP server 'github' attached to agent"
        assert body["data"]["mcp_server_id"] == SERVER_ID
        added = db.add.call_args.args[0]
        assert str(added.agent_id) == AGENT_ID
        assert added.mcp_config == {"enabled_tools": ["x"]}
        db.commit.assert_awaited_once()
        manager.close_agent_client.assert_awaited_once_with(uuid.UUID(AGENT_ID))
        cache.invalidate_agent.assert_awaited_once_with(agent_id=AGENT_ID)

    def test_updates_existing_and_tolerates_cache_failure(self, client, db, cache_mocks):
        manager, _ = cache_mocks
        manager.close_agent_client.side_effect = RuntimeError("redis down")
        existing = SimpleNamespace(mcp_config={"old": 1}, is_active=False)
        db.execute.side_effect = [_one(MagicMock()), _one(_server()), _one(existing)]
        resp = client.post(BASE, json={"mcp_server_id": SERVER_ID})
        assert resp.status_code == 200
        assert resp.json()["message"] == "MCP server 'github' updated for agent"
        assert existing.mcp_config == {}
        assert existing.is_active is True
        db.add.assert_not_called()

    def test_unexpected_error_rolls_back(self, client, db):
        db.execute.side_effect = RuntimeError("db down")
        resp = client.post(BASE, json={"mcp_server_id": SERVER_ID})
        assert resp.status_code == 500
        db.rollback.assert_awaited_once()


class TestList:
    def test_invalid_agent_id(self, client):
        assert client.get("/nope/mcp-servers").status_code == 400

    def test_agent_not_found(self, client, db):
        db.execute.return_value = _one(None)
        assert client.get(BASE).status_code == 404

    def test_lists_servers(self, client, db):
        listing = MagicMock()
        listing.scalars.return_value.all.return_value = [_assoc()]
        db.execute.side_effect = [_one(MagicMock()), listing]
        resp = client.get(BASE)
        assert resp.status_code == 200
        servers = resp.json()["data"]["mcp_servers"]
        assert len(servers) == 1
        assert servers[0]["id"] == SERVER_ID
        assert servers[0]["name"] == "github"
        assert servers[0]["mcp_config"] == {"a": 1}
        assert servers[0]["created_at"] == NOW.isoformat()

    def test_unexpected_error(self, client, db):
        db.execute.side_effect = RuntimeError("db down")
        resp = client.get(BASE)
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to list MCP servers"


class TestUpdateConfig:
    URL = f"{BASE}/{SERVER_ID}/config"

    def test_invalid_ids(self, client, db):
        assert client.put(f"/nope/mcp-servers/{SERVER_ID}/config", json={}).status_code == 400
        db.execute.return_value = _one(MagicMock())
        assert client.put(f"{BASE}/bad/config", json={}).status_code == 400

    def test_not_found(self, client, db):
        db.execute.return_value = _one(None)
        assert client.put(self.URL, json={}).status_code == 404

        db.execute.side_effect = [_one(MagicMock()), _one(None)]
        resp = client.put(self.URL, json={})
        assert resp.status_code == 404
        assert resp.json()["detail"] == "MCP server not attached to this agent"

    def test_updates_config(self, client, db, cache_mocks):
        manager, cache = cache_mocks
        assoc = _assoc()
        db.execute.side_effect = [_one(MagicMock()), _one(assoc)]
        resp = client.put(self.URL, json={"enabled_tools": ["a", "b"]})
        assert resp.status_code == 200
        assert resp.json()["data"] == {"mcp_config": {"enabled_tools": ["a", "b"]}}
        assert assoc.mcp_config == {"enabled_tools": ["a", "b"]}
        db.commit.assert_awaited_once()
        manager.invalidate_tools_cache.assert_called_once_with(uuid.UUID(AGENT_ID))
        cache.invalidate_agent.assert_awaited_once_with(agent_id=AGENT_ID)

    def test_cache_failure_is_ignored(self, client, db, cache_mocks):
        manager, _ = cache_mocks
        manager.invalidate_tools_cache.side_effect = RuntimeError("boom")
        db.execute.side_effect = [_one(MagicMock()), _one(_assoc())]
        assert client.put(self.URL, json={"k": "v"}).status_code == 200

    def test_commit_failure_rolls_back(self, client, db):
        db.execute.side_effect = [_one(MagicMock()), _one(_assoc())]
        db.commit.side_effect = RuntimeError("db down")
        resp = client.put(self.URL, json={"k": "v"})
        assert resp.status_code == 500
        db.rollback.assert_awaited_once()


class TestDetach:
    URL = f"{BASE}/{SERVER_ID}"

    def test_invalid_ids(self, client, db):
        assert client.delete(f"/nope/mcp-servers/{SERVER_ID}").status_code == 400
        db.execute.return_value = _one(MagicMock())
        assert client.delete(f"{BASE}/bad").status_code == 400

    def test_not_found(self, client, db):
        db.execute.return_value = _one(None)
        assert client.delete(self.URL).status_code == 404

        db.execute.side_effect = [_one(MagicMock()), _one(None)]
        assert client.delete(self.URL).status_code == 404

    def test_detaches(self, client, db, cache_mocks):
        manager, cache = cache_mocks
        assoc = _assoc()
        db.execute.side_effect = [_one(MagicMock()), _one(assoc)]
        resp = client.delete(self.URL)
        assert resp.status_code == 200
        assert resp.json()["message"] == "MCP server 'github' detached from agent"
        db.delete.assert_awaited_once_with(assoc)
        db.commit.assert_awaited_once()
        manager.close_agent_client.assert_awaited_once_with(uuid.UUID(AGENT_ID))
        cache.invalidate_agent.assert_awaited_once()

    def test_cache_failure_is_ignored(self, client, db, cache_mocks):
        manager, _ = cache_mocks
        manager.close_agent_client.side_effect = RuntimeError("boom")
        db.execute.side_effect = [_one(MagicMock()), _one(_assoc())]
        assert client.delete(self.URL).status_code == 200

    def test_delete_failure_rolls_back(self, client, db):
        db.execute.side_effect = [_one(MagicMock()), _one(_assoc())]
        db.delete.side_effect = RuntimeError("db down")
        resp = client.delete(self.URL)
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to detach MCP server"
        db.rollback.assert_awaited_once()


class _DictTool:
    """Tool shape exposing the legacy pydantic-v1 ``dict()`` method only."""

    def dict(self):
        return {"name": "legacy"}


class _PlainTool:
    name = "plain"
    description = "a plain tool"
    inputSchema = {"type": "object"}


class TestListTools:
    URL = f"{BASE}/{SERVER_ID}/tools"

    def test_invalid_ids(self, client, db):
        assert client.get(f"/nope/mcp-servers/{SERVER_ID}/tools").status_code == 400
        db.execute.return_value = _one(MagicMock())
        assert client.get(f"{BASE}/bad/tools").status_code == 400

    def test_not_found(self, client, db):
        db.execute.return_value = _one(None)
        assert client.get(self.URL).status_code == 404

        db.execute.side_effect = [_one(MagicMock()), _one(None)]
        assert client.get(self.URL).status_code == 404

    def test_discovers_tools_of_every_shape(self, client, db):
        assoc = _assoc()
        db.execute.side_effect = [_one(MagicMock()), _one(assoc)]
        modern = MagicMock(spec=["model_dump"])
        modern.model_dump.return_value = {"name": "modern"}
        with patch("src.services.mcp.mcp_client.MCPClient") as client_cls:
            mcp = client_cls.return_value
            mcp.connect = AsyncMock()
            mcp.disconnect = AsyncMock()
            mcp.discover_tools = AsyncMock(return_value=[modern, _DictTool(), {"name": "raw"}, _PlainTool()])
            resp = client.get(self.URL)

        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert body["data"]["mcp_server_name"] == "github"
        assert body["data"]["tools"] == [
            {"name": "modern"},
            {"name": "legacy"},
            {"name": "raw"},
            {"name": "plain", "description": "a plain tool", "inputSchema": {"type": "object"}},
        ]
        client_cls.assert_called_once_with(servers=[assoc.mcp_server], timeout=30, max_retries=3)
        mcp.connect.assert_awaited_once()
        mcp.discover_tools.assert_awaited_once_with(force_refresh=True)
        mcp.disconnect.assert_awaited_once()

    def test_connection_failure_returns_soft_error(self, client, db):
        db.execute.side_effect = [_one(MagicMock()), _one(_assoc())]
        with patch("src.services.mcp.mcp_client.MCPClient") as client_cls:
            client_cls.return_value.connect = AsyncMock(side_effect=RuntimeError("connection refused"))
            resp = client.get(self.URL)
        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is False
        assert body["data"]["tools"] == []
        assert body["data"]["error"] == "connection refused"

    def test_unexpected_error(self, client, db):
        db.execute.side_effect = RuntimeError("db down")
        resp = client.get(self.URL)
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to list MCP server tools"
