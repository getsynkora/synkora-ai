"""Coverage tests for the agent <-> knowledge base association controller."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.agents.knowledge_bases import agents_knowledge_bases_router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id

TENANT_ID = uuid.uuid4()
AGENT_ID = uuid.uuid4()
URL = f"/{AGENT_ID}/knowledge-bases"


def _one(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


def _rows(items):
    result = MagicMock()
    result.scalars.return_value.all.return_value = items
    return result


def _agent(tenant_id=TENANT_ID):
    return SimpleNamespace(id=AGENT_ID, tenant_id=tenant_id)


def _kb(name="Docs"):
    return SimpleNamespace(
        id=7, name=name, description="product docs", vector_db_provider="qdrant", total_documents=3, total_chunks=40
    )


def _agent_kb(kb, is_active=True):
    stamp = datetime(2026, 1, 1, tzinfo=UTC)
    return SimpleNamespace(
        knowledge_base=kb, is_active=is_active, retrieval_config={"max_results": 5}, created_at=stamp, updated_at=stamp
    )


@pytest.fixture
def db():
    session = AsyncMock()
    session.add = MagicMock()
    return session


@pytest.fixture
def client(db):
    app = FastAPI()
    app.include_router(agents_knowledge_bases_router)

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: TENANT_ID
    app.dependency_overrides[get_current_account] = lambda: SimpleNamespace(id=uuid.uuid4())
    with patch("src.middleware.auth_middleware.AuthService.check_permission", new=AsyncMock(return_value=True)):
        yield TestClient(app)


class TestAttachKnowledgeBase:
    def test_invalid_agent_id(self, client, db):
        response = client.post("/not-a-uuid/knowledge-bases", json={"knowledge_base_id": 7})

        assert response.status_code == 400
        assert response.json()["detail"] == "Invalid agent ID format"
        db.execute.assert_not_awaited()

    def test_agent_not_found(self, client, db):
        db.execute.side_effect = [_one(None)]

        response = client.post(URL, json={"knowledge_base_id": 7})

        assert response.status_code == 404
        assert str(AGENT_ID) in response.json()["detail"]

    def test_knowledge_base_not_found(self, client, db):
        db.execute.side_effect = [_one(_agent()), _one(None)]

        response = client.post(URL, json={"knowledge_base_id": 7})

        assert response.status_code == 404
        assert response.json()["detail"] == "Knowledge base with ID '7' not found"
        db.commit.assert_not_awaited()

    def test_creates_new_association(self, client, db):
        db.execute.side_effect = [_one(_agent()), _one(_kb()), _one(None)]

        response = client.post(URL, json={"knowledge_base_id": 7, "retrieval_config": {"max_results": 3}})

        assert response.status_code == 200
        body = response.json()
        assert body["success"] is True
        assert body["message"] == "Knowledge base 'Docs' attached to agent"
        assert body["data"] == {"agent_id": str(AGENT_ID), "knowledge_base_id": 7, "knowledge_base_name": "Docs"}
        added = db.add.call_args.args[0]
        assert added.agent_id == AGENT_ID
        assert added.knowledge_base_id == 7
        assert added.retrieval_config == {"max_results": 3}
        assert added.is_active is True
        db.commit.assert_awaited_once()

    def test_updates_existing_association(self, client, db):
        existing = SimpleNamespace(retrieval_config={"old": 1}, is_active=False)
        db.execute.side_effect = [_one(_agent()), _one(_kb()), _one(existing)]

        response = client.post(URL, json={"knowledge_base_id": 7})

        assert response.status_code == 200
        assert response.json()["message"] == "Knowledge base 'Docs' updated for agent"
        assert existing.retrieval_config == {}
        assert existing.is_active is True
        db.add.assert_not_called()
        db.commit.assert_awaited_once()

    def test_unexpected_error_rolls_back(self, client, db):
        db.execute.side_effect = RuntimeError("db down")

        response = client.post(URL, json={"knowledge_base_id": 7})

        assert response.status_code == 500
        assert response.json()["detail"] == "Failed to attach knowledge base"
        db.rollback.assert_awaited_once()

    def test_forbidden_without_admin_role(self, client, db):
        with patch("src.middleware.auth_middleware.AuthService.check_permission", new=AsyncMock(return_value=False)):
            response = client.post(URL, json={"knowledge_base_id": 7})

        assert response.status_code == 403
        db.execute.assert_not_awaited()


class TestListAgentKnowledgeBases:
    def test_invalid_agent_id(self, client):
        response = client.get("/not-a-uuid/knowledge-bases")

        assert response.status_code == 400

    def test_agent_not_found(self, client, db):
        db.execute.side_effect = [_one(None)]

        response = client.get(URL)

        assert response.status_code == 404

    def test_owner_sees_full_configuration(self, client, db):
        db.execute.side_effect = [_one(_agent()), _rows([_agent_kb(_kb(), is_active=False)])]

        response = client.get(URL)

        assert response.status_code == 200
        body = response.json()
        assert body["message"] == "Found 1 knowledge bases for agent"
        assert body["data"]["knowledge_bases"] == [
            {
                "id": 7,
                "name": "Docs",
                "description": "product docs",
                "vector_db_provider": "qdrant",
                "total_documents": 3,
                "total_chunks": 40,
                "is_active": False,
                "retrieval_config": {"max_results": 5},
                "created_at": "2026-01-01T00:00:00+00:00",
                "updated_at": "2026-01-01T00:00:00+00:00",
            }
        ]

    def test_other_tenant_sees_only_active_kb_summaries(self, client, db):
        db.execute.side_effect = [
            _one(_agent(tenant_id=uuid.uuid4())),
            _rows([_agent_kb(_kb("Public")), _agent_kb(_kb("Hidden"), is_active=False)]),
        ]

        response = client.get(URL)

        assert response.status_code == 200
        assert response.json()["data"]["knowledge_bases"] == [
            {"id": 7, "name": "Public", "description": "product docs", "is_active": True}
        ]

    def test_unexpected_error(self, client, db):
        db.execute.side_effect = RuntimeError("db down")

        response = client.get(URL)

        assert response.status_code == 500
        assert response.json()["detail"] == "Failed to list knowledge bases"


class TestUpdateRetrievalConfig:
    def test_invalid_agent_id(self, client):
        response = client.put("/not-a-uuid/knowledge-bases/7/config", json={"max_results": 2})

        assert response.status_code == 400

    def test_agent_not_found(self, client, db):
        db.execute.side_effect = [_one(None)]

        response = client.put(f"{URL}/7/config", json={"max_results": 2})

        assert response.status_code == 404

    def test_not_attached(self, client, db):
        db.execute.side_effect = [_one(_agent()), _one(None)]

        response = client.put(f"{URL}/7/config", json={"max_results": 2})

        assert response.status_code == 404
        assert response.json()["detail"] == "Knowledge base not attached to this agent"

    def test_updates_config(self, client, db):
        association = SimpleNamespace(retrieval_config={})
        db.execute.side_effect = [_one(_agent()), _one(association)]

        response = client.put(f"{URL}/7/config", json={"max_results": 2})

        assert response.status_code == 200
        assert response.json()["data"] == {"retrieval_config": {"max_results": 2}}
        assert association.retrieval_config == {"max_results": 2}
        db.commit.assert_awaited_once()

    def test_unexpected_error_rolls_back(self, client, db):
        db.execute.side_effect = RuntimeError("db down")

        response = client.put(f"{URL}/7/config", json={"max_results": 2})

        assert response.status_code == 500
        assert response.json()["detail"] == "Failed to update configuration"
        db.rollback.assert_awaited_once()


class TestDetachKnowledgeBase:
    def test_invalid_agent_id(self, client):
        response = client.delete("/not-a-uuid/knowledge-bases/7")

        assert response.status_code == 400

    def test_agent_not_found(self, client, db):
        db.execute.side_effect = [_one(None)]

        response = client.delete(f"{URL}/7")

        assert response.status_code == 404

    def test_not_attached(self, client, db):
        db.execute.side_effect = [_one(_agent()), _one(None)]

        response = client.delete(f"{URL}/7")

        assert response.status_code == 404
        db.delete.assert_not_awaited()

    def test_detaches_and_names_kb(self, client, db):
        association = _agent_kb(_kb())
        db.execute.side_effect = [_one(_agent()), _one(association)]

        response = client.delete(f"{URL}/7")

        assert response.status_code == 200
        assert response.json()["message"] == "Knowledge base 'Docs' detached from agent"
        db.delete.assert_awaited_once_with(association)
        db.commit.assert_awaited_once()

    def test_falls_back_to_id_when_kb_row_is_gone(self, client, db):
        db.execute.side_effect = [_one(_agent()), _one(_agent_kb(None))]

        response = client.delete(f"{URL}/7")

        assert response.json()["message"] == "Knowledge base '7' detached from agent"

    def test_unexpected_error_rolls_back(self, client, db):
        db.execute.side_effect = RuntimeError("db down")

        response = client.delete(f"{URL}/7")

        assert response.status_code == 500
        assert response.json()["detail"] == "Failed to detach knowledge base"
        db.rollback.assert_awaited_once()
