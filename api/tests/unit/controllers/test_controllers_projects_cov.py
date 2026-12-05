"""Coverage tests for the projects controller."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers import projects as pc
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id

TENANT_ID = uuid.uuid4()
NOW = datetime(2025, 3, 1, tzinfo=UTC)


def _agent(**overrides):
    data = {
        "id": uuid.uuid4(),
        "agent_name": "helper",
        "agent_type": "LLM",
        "role_id": uuid.uuid4(),
        "human_contact_id": None,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def _project(**overrides):
    data = {
        "id": uuid.uuid4(),
        "name": "Apollo",
        "description": "Moon",
        "status": "active",
        "knowledge_base_id": 7,
        "external_project_ref": {"jira": "AP"},
        "shared_context": {"k": "v"},
        "project_settings": {"x": 1},
        "created_at": NOW,
        "updated_at": NOW,
        "agents": [],
    }
    data.update(overrides)
    return SimpleNamespace(**data)


@pytest.fixture
def db():
    return AsyncMock()


@pytest.fixture
def service():
    with patch.object(pc, "ProjectService") as cls:
        cls.return_value = AsyncMock()
        yield cls.return_value


@pytest.fixture
def client(db, service):
    app = FastAPI()
    app.include_router(pc.router)

    async def _db():
        yield db

    account = MagicMock()
    account.id = uuid.uuid4()
    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: TENANT_ID
    app.dependency_overrides[get_current_account] = lambda: account

    with patch("src.middleware.auth_middleware.AuthService.check_permission", new=AsyncMock(return_value=True)):
        yield TestClient(app, raise_server_exceptions=False)


class TestListProjects:
    def test_success_skips_missing_agents(self, client, service):
        agent = _agent(human_contact_id=uuid.uuid4())
        project = _project(agents=[SimpleNamespace(agent=agent), SimpleNamespace(agent=None)])
        bare = _project(knowledge_base_id=None, name="Bare")
        service.list_projects.return_value = [project, bare]

        resp = client.get("/projects?status=active&search=apo")

        assert resp.status_code == 200
        data = resp.json()
        assert data[0]["knowledge_base_id"] == "7"
        assert data[0]["agents"] == [
            {
                "id": str(agent.id),
                "name": "helper",
                "agent_name": "helper",
                "type": "LLM",
                "role_id": str(agent.role_id),
                "human_contact_id": str(agent.human_contact_id),
            }
        ]
        assert data[1]["knowledge_base_id"] is None
        assert data[1]["agents"] == []
        service.list_projects.assert_awaited_once_with(tenant_id=TENANT_ID, status="active", search="apo")

    def test_error(self, client, service):
        service.list_projects.side_effect = RuntimeError("db")
        resp = client.get("/projects")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Internal server error"


class TestCreateProject:
    def test_success(self, client, service):
        project = _project()
        service.create_project.return_value = project

        resp = client.post("/projects", json={"name": "Apollo", "knowledge_base_id": "7", "status": "on_hold"})

        assert resp.status_code == 201
        assert resp.json()["id"] == str(project.id)
        assert resp.json()["created_at"] == NOW.isoformat()
        kwargs = service.create_project.call_args.kwargs
        assert kwargs["knowledge_base_id"] == 7
        assert kwargs["status"] == "on_hold"
        assert kwargs["tenant_id"] == TENANT_ID

    def test_without_knowledge_base(self, client, service):
        service.create_project.return_value = _project(knowledge_base_id=None)
        resp = client.post("/projects", json={"name": "Apollo"})
        assert resp.status_code == 201
        assert resp.json()["knowledge_base_id"] is None
        assert service.create_project.call_args.kwargs["knowledge_base_id"] is None

    def test_value_error(self, client, service):
        service.create_project.side_effect = ValueError("duplicate name")
        resp = client.post("/projects", json={"name": "Apollo"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "duplicate name"

    def test_error_rolls_back(self, client, service, db):
        service.create_project.side_effect = RuntimeError("db")
        resp = client.post("/projects", json={"name": "Apollo"})
        assert resp.status_code == 500
        db.rollback.assert_awaited_once()


class TestGetProject:
    def test_success(self, client, service):
        pid = uuid.uuid4()
        service.get_project_with_agents.return_value = {
            "project": {
                "id": str(pid),
                "name": "Apollo",
                "status": "active",
                "created_at": NOW.isoformat(),
                "updated_at": NOW.isoformat(),
            },
            "agents": [{"id": "a1", "name": "helper", "type": "LLM", "role_id": "r1"}],
        }

        resp = client.get(f"/projects/{pid}")

        assert resp.status_code == 200
        data = resp.json()
        assert data["id"] == str(pid)
        assert data["description"] is None
        assert data["agents"] == [
            {
                "id": "a1",
                "name": "helper",
                "agent_name": "helper",
                "type": "LLM",
                "role_id": "r1",
                "human_contact_id": None,
            }
        ]
        service.get_project_with_agents.assert_awaited_once_with(pid, tenant_id=TENANT_ID)

    def test_not_found(self, client, service):
        service.get_project_with_agents.return_value = None
        resp = client.get(f"/projects/{uuid.uuid4()}")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Project not found"

    def test_invalid_id(self, client, service):
        resp = client.get("/projects/not-a-uuid")
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid project ID format"
        service.get_project_with_agents.assert_not_called()

    def test_error(self, client, service):
        service.get_project_with_agents.side_effect = RuntimeError("db")
        resp = client.get(f"/projects/{uuid.uuid4()}")
        assert resp.status_code == 500


class TestUpdateProject:
    def test_success_converts_kb_id(self, client, service):
        project = _project(name="Renamed")
        service.update_project.return_value = project

        resp = client.put(f"/projects/{project.id}", json={"name": "Renamed", "knowledge_base_id": "12"})

        assert resp.status_code == 200
        assert resp.json()["name"] == "Renamed"
        service.update_project.assert_awaited_once_with(
            project_id=project.id, tenant_id=TENANT_ID, name="Renamed", knowledge_base_id=12
        )

    def test_not_found(self, client, service):
        service.update_project.return_value = None
        resp = client.put(f"/projects/{uuid.uuid4()}", json={"name": "x"})
        assert resp.status_code == 404

    def test_invalid_id(self, client):
        resp = client.put("/projects/bad", json={"name": "x"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid ID format"

    def test_error_rolls_back(self, client, service, db):
        service.update_project.side_effect = RuntimeError("db")
        resp = client.put(f"/projects/{uuid.uuid4()}", json={"name": "x"})
        assert resp.status_code == 500
        db.rollback.assert_awaited_once()


class TestDeleteProject:
    def test_success(self, client, service):
        pid = uuid.uuid4()
        service.delete_project.return_value = True
        resp = client.delete(f"/projects/{pid}")
        assert resp.status_code == 204
        service.delete_project.assert_awaited_once_with(project_id=pid, tenant_id=TENANT_ID)

    def test_not_found(self, client, service):
        service.delete_project.return_value = False
        resp = client.delete(f"/projects/{uuid.uuid4()}")
        assert resp.status_code == 404

    def test_invalid_id(self, client):
        resp = client.delete("/projects/bad")
        assert resp.status_code == 400

    def test_error_rolls_back(self, client, service, db):
        service.delete_project.side_effect = RuntimeError("db")
        resp = client.delete(f"/projects/{uuid.uuid4()}")
        assert resp.status_code == 500
        db.rollback.assert_awaited_once()

    def test_forbidden_without_admin_role(self, client, service):
        with patch("src.middleware.auth_middleware.AuthService.check_permission", new=AsyncMock(return_value=False)):
            resp = client.delete(f"/projects/{uuid.uuid4()}")
        assert resp.status_code == 403
        service.delete_project.assert_not_called()


class TestContext:
    def test_get_context(self, client, service):
        project = _project(shared_context=None)
        service.get_project.return_value = project
        resp = client.get(f"/projects/{project.id}/context")
        assert resp.status_code == 200
        assert resp.json() == {"success": True, "data": {"project_id": str(project.id), "context": {}}}

    def test_get_context_not_found(self, client, service):
        service.get_project.return_value = None
        resp = client.get(f"/projects/{uuid.uuid4()}/context")
        assert resp.status_code == 404

    def test_get_context_invalid_id(self, client):
        assert client.get("/projects/bad/context").status_code == 400

    def test_get_context_error(self, client, service):
        service.get_project.side_effect = RuntimeError("db")
        assert client.get(f"/projects/{uuid.uuid4()}/context").status_code == 500

    def test_update_context(self, client, service):
        project = _project(shared_context={"a": 1})
        service.update_context.return_value = project
        resp = client.put(f"/projects/{project.id}/context", json={"context": {"a": 1}})
        assert resp.status_code == 200
        assert resp.json()["data"] == {"project_id": str(project.id), "context": {"a": 1}}
        service.update_context.assert_awaited_once_with(project_id=project.id, tenant_id=TENANT_ID, context={"a": 1})

    def test_update_context_not_found(self, client, service):
        service.update_context.return_value = None
        resp = client.put(f"/projects/{uuid.uuid4()}/context", json={"context": {}})
        assert resp.status_code == 404

    def test_update_context_invalid_id(self, client):
        assert client.put("/projects/bad/context", json={"context": {}}).status_code == 400

    def test_update_context_error(self, client, service, db):
        service.update_context.side_effect = RuntimeError("db")
        resp = client.put(f"/projects/{uuid.uuid4()}/context", json={"context": {}})
        assert resp.status_code == 500
        db.rollback.assert_awaited_once()

    def test_set_value(self, client, service):
        project = _project()
        service.set_context_value.return_value = project
        resp = client.patch(f"/projects/{project.id}/context", json={"key": "phase", "value": [1, 2]})
        assert resp.status_code == 200
        assert resp.json()["data"] == {"project_id": str(project.id), "key": "phase", "value": [1, 2]}
        service.set_context_value.assert_awaited_once_with(
            project_id=project.id, tenant_id=TENANT_ID, key="phase", value=[1, 2]
        )

    def test_set_value_not_found(self, client, service):
        service.set_context_value.return_value = None
        resp = client.patch(f"/projects/{uuid.uuid4()}/context", json={"key": "k", "value": 1})
        assert resp.status_code == 404

    def test_set_value_invalid_id(self, client):
        assert client.patch("/projects/bad/context", json={"key": "k", "value": 1}).status_code == 400

    def test_set_value_error(self, client, service, db):
        service.set_context_value.side_effect = RuntimeError("db")
        resp = client.patch(f"/projects/{uuid.uuid4()}/context", json={"key": "k", "value": 1})
        assert resp.status_code == 500
        db.rollback.assert_awaited_once()

    def test_delete_key(self, client, service):
        project = _project()
        service.delete_context_key.return_value = project
        resp = client.delete(f"/projects/{project.id}/context/phase")
        assert resp.status_code == 200
        assert resp.json() == {"success": True, "message": "Key 'phase' deleted from context"}
        service.delete_context_key.assert_awaited_once_with(project_id=project.id, tenant_id=TENANT_ID, key="phase")

    def test_delete_key_not_found(self, client, service):
        service.delete_context_key.return_value = None
        assert client.delete(f"/projects/{uuid.uuid4()}/context/k").status_code == 404

    def test_delete_key_invalid_id(self, client):
        assert client.delete("/projects/bad/context/k").status_code == 400

    def test_delete_key_error(self, client, service, db):
        service.delete_context_key.side_effect = RuntimeError("db")
        assert client.delete(f"/projects/{uuid.uuid4()}/context/k").status_code == 500
        db.rollback.assert_awaited_once()


class TestProjectAgents:
    def test_add_agent(self, client, service):
        pid, aid = uuid.uuid4(), uuid.uuid4()
        service.add_agent_to_project.return_value = SimpleNamespace(project_id=pid, agent_id=aid)
        resp = client.post(f"/projects/{pid}/agents", json={"agent_id": str(aid)})
        assert resp.status_code == 201
        assert resp.json()["data"] == {"project_id": str(pid), "agent_id": str(aid)}
        service.add_agent_to_project.assert_awaited_once_with(project_id=pid, agent_id=aid, tenant_id=TENANT_ID)

    def test_add_agent_not_found(self, client, service):
        service.add_agent_to_project.return_value = None
        resp = client.post(f"/projects/{uuid.uuid4()}/agents", json={"agent_id": str(uuid.uuid4())})
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Project or agent not found"

    def test_add_agent_invalid_agent_id(self, client, service):
        resp = client.post(f"/projects/{uuid.uuid4()}/agents", json={"agent_id": "nope"})
        assert resp.status_code == 400
        service.add_agent_to_project.assert_not_called()

    def test_add_agent_error(self, client, service, db):
        service.add_agent_to_project.side_effect = RuntimeError("db")
        resp = client.post(f"/projects/{uuid.uuid4()}/agents", json={"agent_id": str(uuid.uuid4())})
        assert resp.status_code == 500
        db.rollback.assert_awaited_once()

    def test_remove_agent(self, client, service):
        pid, aid = uuid.uuid4(), uuid.uuid4()
        service.remove_agent_from_project.return_value = True
        resp = client.delete(f"/projects/{pid}/agents/{aid}")
        assert resp.status_code == 204
        service.remove_agent_from_project.assert_awaited_once_with(project_id=pid, agent_id=aid, tenant_id=TENANT_ID)

    def test_remove_agent_not_found(self, client, service):
        service.remove_agent_from_project.return_value = False
        resp = client.delete(f"/projects/{uuid.uuid4()}/agents/{uuid.uuid4()}")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Project-agent association not found"

    def test_remove_agent_invalid_id(self, client):
        assert client.delete(f"/projects/{uuid.uuid4()}/agents/bad").status_code == 400

    def test_remove_agent_error(self, client, service, db):
        service.remove_agent_from_project.side_effect = RuntimeError("db")
        resp = client.delete(f"/projects/{uuid.uuid4()}/agents/{uuid.uuid4()}")
        assert resp.status_code == 500
        db.rollback.assert_awaited_once()

    def test_get_agents(self, client, service):
        pid = uuid.uuid4()
        agent = _agent(role_id=None, human_contact_id=uuid.uuid4())
        service.get_project.return_value = _project(id=pid)
        service.get_project_agents.return_value = [agent]
        resp = client.get(f"/projects/{pid}/agents")
        assert resp.status_code == 200
        assert resp.json() == [
            {
                "id": str(agent.id),
                "name": "helper",
                "agent_name": "helper",
                "type": "LLM",
                "role_id": None,
                "human_contact_id": str(agent.human_contact_id),
            }
        ]
        service.get_project_agents.assert_awaited_once_with(pid, tenant_id=TENANT_ID)

    def test_get_agents_project_not_found(self, client, service):
        service.get_project.return_value = None
        resp = client.get(f"/projects/{uuid.uuid4()}/agents")
        assert resp.status_code == 404
        service.get_project_agents.assert_not_called()

    def test_get_agents_invalid_id(self, client):
        assert client.get("/projects/bad/agents").status_code == 400

    def test_get_agents_error(self, client, service):
        service.get_project.side_effect = RuntimeError("db")
        assert client.get(f"/projects/{uuid.uuid4()}/agents").status_code == 500
