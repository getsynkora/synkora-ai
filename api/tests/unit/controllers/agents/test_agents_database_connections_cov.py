"""Coverage tests for the agent database-connections controller."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.agents.database_connections import router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id

MODULE = "src.controllers.agents.database_connections"
TENANT_ID = uuid.uuid4()


def _rows(items):
    result = MagicMock()
    result.scalars.return_value.all.return_value = items
    return result


def _conn(**overrides):
    values = {
        "id": uuid.uuid4(),
        "name": "warehouse",
        "database_type": "postgresql",
        "host": "db.example.com",
        "port": 5432,
        "database_name": "analytics",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.fixture
def db():
    return AsyncMock()


@pytest.fixture
def client(db):
    app = FastAPI()
    app.include_router(router)

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: TENANT_ID
    app.dependency_overrides[get_current_account] = lambda: SimpleNamespace(id=uuid.uuid4())
    with patch("src.middleware.auth_middleware.AuthService.check_permission", new=AsyncMock(return_value=True)):
        yield TestClient(app)


class TestGetAgentDatabaseConnections:
    def test_agent_not_found(self, client, db):
        db.scalar.return_value = None

        response = client.get("/missing/database-connections")

        assert response.status_code == 404
        assert response.json()["detail"] == "Agent not found"

    def test_marks_attached_connections(self, client, db):
        attached, other = _conn(name="a"), _conn(name="b")
        db.scalar.return_value = SimpleNamespace(agent_metadata={"allowed_database_connections": [str(attached.id)]})
        db.execute.return_value = _rows([attached, other])

        response = client.get("/my-agent/database-connections")

        assert response.status_code == 200
        body = response.json()
        assert body[0] == {
            "id": str(attached.id),
            "name": "a",
            "type": "postgresql",
            "host": "db.example.com",
            "port": 5432,
            "database": "analytics",
            "attached": True,
        }
        assert body[1]["attached"] is False

    def test_agent_without_metadata_has_nothing_attached(self, client, db):
        db.scalar.return_value = SimpleNamespace(agent_metadata=None)
        db.execute.return_value = _rows([_conn()])

        response = client.get("/my-agent/database-connections")

        assert [c["attached"] for c in response.json()] == [False]


class TestUpdateAgentDatabaseConnections:
    def test_agent_not_found(self, client, db):
        db.scalar.return_value = None

        response = client.put("/missing/database-connections", json={"connection_ids": []})

        assert response.status_code == 404
        db.commit.assert_not_awaited()

    def test_rejects_ids_outside_tenant(self, client, db):
        db.scalar.return_value = SimpleNamespace(agent_metadata={}, slug="my-agent", id=uuid.uuid4())
        db.execute.return_value = _rows([_conn()])

        response = client.put(
            "/my-agent/database-connections", json={"connection_ids": [str(uuid.uuid4()), str(uuid.uuid4())]}
        )

        assert response.status_code == 400
        assert response.json()["detail"] == "One or more connection IDs are invalid"
        db.commit.assert_not_awaited()

    def test_replaces_allowed_connections_and_invalidates_cache(self, client, db):
        conn = _conn()
        agent = MagicMock()
        agent.agent_metadata = {"keep": 1, "allowed_database_connections": ["old"]}
        agent.slug = "my-agent"
        agent.id = uuid.uuid4()
        db.scalar.return_value = agent
        db.execute.return_value = _rows([conn])
        cache = MagicMock(invalidate_agent=AsyncMock())

        with (
            patch(f"{MODULE}.validate_connection_target", new=AsyncMock()) as validate,
            patch(f"{MODULE}.flag_modified") as flag_modified,
            patch(f"{MODULE}.get_agent_cache", return_value=cache),
        ):
            response = client.put("/my-agent/database-connections", json={"connection_ids": [str(conn.id)]})

        assert response.status_code == 200
        assert response.json() == {"connection_ids": [str(conn.id)]}
        validate.assert_awaited_once_with("postgresql", "db.example.com", 5432)
        assert agent.agent_metadata == {"keep": 1, "allowed_database_connections": [str(conn.id)]}
        flag_modified.assert_called_once_with(agent, "agent_metadata")
        db.commit.assert_awaited_once()
        cache.invalidate_agent.assert_awaited_once_with(
            slug="my-agent", agent_id=str(agent.id), tenant_id=str(TENANT_ID)
        )

    def test_empty_list_skips_validation(self, client, db):
        agent = MagicMock()
        agent.agent_metadata = None
        db.scalar.return_value = agent
        cache = MagicMock(invalidate_agent=AsyncMock())

        with (
            patch(f"{MODULE}.validate_connection_target", new=AsyncMock()) as validate,
            patch(f"{MODULE}.flag_modified"),
            patch(f"{MODULE}.get_agent_cache", return_value=cache),
        ):
            response = client.put("/my-agent/database-connections", json={"connection_ids": []})

        assert response.status_code == 200
        assert agent.agent_metadata == {"allowed_database_connections": []}
        validate.assert_not_awaited()
        db.execute.assert_not_awaited()

    def test_forbidden_without_admin_role(self, client, db):
        with patch("src.middleware.auth_middleware.AuthService.check_permission", new=AsyncMock(return_value=False)):
            response = client.put("/my-agent/database-connections", json={"connection_ids": []})

        assert response.status_code == 403
        db.scalar.assert_not_awaited()
