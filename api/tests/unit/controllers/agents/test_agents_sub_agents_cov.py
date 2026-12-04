"""Coverage tests for the sub-agents controller."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.agents.sub_agents import router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.models.agent_sub_agent import AgentSubAgent

TENANT_ID = uuid.uuid4()
BASE = "/agents/parent/sub-agents"


def _res(scalar=None, scalars=None, rows=None):
    """Build a mock SQLAlchemy result."""
    result = MagicMock()
    result.scalar_one_or_none.return_value = scalar
    result.scalars.return_value.all.return_value = scalars or []
    result.all.return_value = rows or []
    return result


def _agent(name="Agent", parent_agent_id=None):
    return SimpleNamespace(
        id=uuid.uuid4(),
        agent_name=name,
        slug=name.lower(),
        description=f"{name} desc",
        agent_type="llm",
        status="active",
        allow_transfer=True,
        transfer_scope="sub_agents",
        parent_agent_id=parent_agent_id,
    )


def _rel(parent, sub, with_sub=True):
    now = datetime(2025, 1, 1, tzinfo=UTC)
    return SimpleNamespace(
        id=uuid.uuid4(),
        parent_agent_id=parent.id,
        sub_agent_id=sub.id,
        sub_agent=sub if with_sub else None,
        execution_order=1,
        is_active=True,
        config={"k": "v"},
        created_at=now,
        updated_at=None,
    )


@pytest.fixture
def db():
    session = AsyncMock()
    session.add = MagicMock()
    return session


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


class TestListSubAgents:
    def test_parent_not_found(self, client, db):
        db.execute.side_effect = [_res()]
        resp = client.get(BASE)
        assert resp.status_code == 404
        assert "parent" in resp.json()["detail"]

    def test_lists_relationships_skipping_orphans(self, client, db):
        parent, sub = _agent("Parent"), _agent("Child")
        rel = _rel(parent, sub)
        orphan = _rel(parent, sub, with_sub=False)
        db.execute.side_effect = [_res(scalar=parent), _res(scalars=[rel, orphan])]

        resp = client.get(BASE)

        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["parent_agent_id"] == str(parent.id)
        assert data["allow_transfer"] is True
        assert len(data["sub_agents"]) == 1
        assert "is_active" in str(db.execute.call_args_list[1].args[0]).split("WHERE", 1)[1]
        item = data["sub_agents"][0]
        assert item["sub_agent_name"] == "Child"
        assert item["created_at"] == rel.created_at.isoformat()
        assert item["updated_at"] is None

    def test_active_only_false(self, client, db):
        parent = _agent("Parent")
        db.execute.side_effect = [_res(scalar=parent), _res(scalars=[])]
        resp = client.get(BASE, params={"active_only": "false"})
        assert resp.status_code == 200
        assert resp.json()["message"] == "Retrieved 0 sub-agents"
        where_clause = str(db.execute.call_args_list[1].args[0]).split("WHERE", 1)[1]
        assert "is_active" not in where_clause


class TestAddSubAgent:
    def _post(self, client, sub_id=None):
        return client.post(BASE, json={"sub_agent_id": str(sub_id or uuid.uuid4()), "execution_order": 3})

    def test_parent_not_found(self, client, db):
        db.execute.side_effect = [_res()]
        assert self._post(client).status_code == 404

    def test_sub_agent_not_found(self, client, db):
        db.execute.side_effect = [_res(scalar=_agent("Parent")), _res()]
        resp = self._post(client)
        assert resp.status_code == 404
        assert "Sub-agent with ID" in resp.json()["detail"]

    def test_self_reference_rejected(self, client, db):
        parent = _agent("Parent")
        db.execute.side_effect = [_res(scalar=parent), _res(scalar=parent)]
        resp = self._post(client, parent.id)
        assert resp.status_code == 400
        assert "own sub-agent" in resp.json()["detail"]

    def test_existing_relationship_conflict(self, client, db):
        parent, sub = _agent("Parent"), _agent("Child")
        db.execute.side_effect = [_res(scalar=parent), _res(scalar=sub), _res(scalar=_rel(parent, sub))]
        resp = self._post(client, sub.id)
        assert resp.status_code == 409

    def test_circular_dependency(self, client, db):
        parent = _agent("Parent")
        sub = _agent("Child", parent_agent_id=parent.id)
        db.execute.side_effect = [_res(scalar=parent), _res(scalar=sub), _res()]
        resp = self._post(client, sub.id)
        assert resp.status_code == 400
        assert "Circular dependency" in resp.json()["detail"]
        db.add.assert_not_called()

    def test_success(self, client, db):
        parent, sub = _agent("Parent"), _agent("Child")
        db.execute.side_effect = [_res(scalar=parent), _res(scalar=sub), _res()]
        new_id = uuid.uuid4()

        async def _refresh(obj):
            obj.id = new_id
            obj.is_active = True

        db.refresh.side_effect = _refresh

        resp = self._post(client, sub.id)

        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["id"] == str(new_id)
        assert data["execution_order"] == 3
        assert data["sub_agent_name"] == "Child"
        created = db.add.call_args.args[0]
        assert isinstance(created, AgentSubAgent)
        assert created.parent_agent_id == parent.id
        assert created.sub_agent_id == sub.id
        db.commit.assert_awaited_once()


class TestUpdateSubAgent:
    def test_parent_not_found(self, client, db):
        db.execute.side_effect = [_res()]
        assert client.patch(f"{BASE}/{uuid.uuid4()}", json={}).status_code == 404

    def test_relationship_not_found(self, client, db):
        db.execute.side_effect = [_res(scalar=_agent("Parent")), _res()]
        resp = client.patch(f"{BASE}/{uuid.uuid4()}", json={})
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Sub-agent relationship not found"

    def test_updates_fields(self, client, db):
        parent, sub = _agent("Parent"), _agent("Child")
        rel = _rel(parent, sub)
        db.execute.side_effect = [_res(scalar=parent), _res(scalar=rel), _res(scalar=sub)]

        resp = client.patch(f"{BASE}/{rel.id}", json={"execution_order": 9, "is_active": False, "config": {"a": 1}})

        assert resp.status_code == 200
        assert rel.execution_order == 9
        assert rel.is_active is False
        assert rel.config == {"a": 1}
        assert resp.json()["data"]["sub_agent_name"] == "Child"
        db.commit.assert_awaited_once()

    def test_no_changes_and_missing_sub_agent(self, client, db):
        parent, sub = _agent("Parent"), _agent("Child")
        rel = _rel(parent, sub)
        db.execute.side_effect = [_res(scalar=parent), _res(scalar=rel), _res()]

        resp = client.patch(f"{BASE}/{rel.id}", json={})

        assert resp.status_code == 200
        assert rel.execution_order == 1
        assert resp.json()["data"]["sub_agent_name"] is None


class TestRemoveSubAgent:
    def test_parent_not_found(self, client, db):
        db.execute.side_effect = [_res()]
        assert client.delete(f"{BASE}/{uuid.uuid4()}").status_code == 404

    def test_relationship_not_found(self, client, db):
        db.execute.side_effect = [_res(scalar=_agent("Parent")), _res()]
        assert client.delete(f"{BASE}/{uuid.uuid4()}").status_code == 404
        db.delete.assert_not_awaited()

    def test_success(self, client, db):
        parent, sub = _agent("Parent"), _agent("Child")
        rel = _rel(parent, sub)
        db.execute.side_effect = [_res(scalar=parent), _res(scalar=rel), _res(scalar=sub)]
        resp = client.delete(f"{BASE}/{rel.id}")
        assert resp.status_code == 200
        assert resp.json()["data"]["removed_sub_agent"] == "Child"
        db.delete.assert_awaited_once_with(rel)

    def test_success_unknown_sub_agent(self, client, db):
        parent, sub = _agent("Parent"), _agent("Child")
        rel = _rel(parent, sub)
        db.execute.side_effect = [_res(scalar=parent), _res(scalar=rel), _res()]
        resp = client.delete(f"{BASE}/{rel.id}")
        assert resp.json()["data"]["removed_sub_agent"] == "Unknown"


class TestListAvailableAgents:
    def test_parent_not_found(self, client, db):
        db.execute.side_effect = [_res()]
        assert client.get(f"{BASE}/available").status_code == 404

    def test_excludes_linked(self, client, db):
        parent, other = _agent("Parent"), _agent("Other")
        linked = uuid.uuid4()
        db.execute.side_effect = [_res(scalar=parent), _res(rows=[(linked,)]), _res(scalars=[other])]

        resp = client.get(f"{BASE}/available")

        assert resp.status_code == 200
        agents = resp.json()["data"]["available_agents"]
        assert agents == [
            {
                "id": str(other.id),
                "agent_name": "Other",
                "description": "Other desc",
                "agent_type": "llm",
                "status": "active",
            }
        ]
        assert "NOT IN" in str(db.execute.call_args_list[2].args[0])

    def test_no_linked(self, client, db):
        db.execute.side_effect = [_res(scalar=_agent("Parent")), _res(rows=[]), _res(scalars=[])]
        resp = client.get(f"{BASE}/available")
        assert resp.json()["message"] == "Retrieved 0 available agents"
        assert "NOT IN" not in str(db.execute.call_args_list[2].args[0])
