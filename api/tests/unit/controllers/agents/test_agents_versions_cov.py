"""Coverage tests for the agent versions controller."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.agents.versions import versions_router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id

TENANT_ID = uuid.uuid4()
ACCOUNT_ID = uuid.uuid4()
MOD = "src.controllers.agents.versions"


def _res(scalar=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = scalar
    return result


def _agent():
    return SimpleNamespace(id=uuid.uuid4(), slug="bot", tenant_id=TENANT_ID)


def _version(number=2, created_by=None, changed_fields=None, snapshot=None):
    return SimpleNamespace(
        id=uuid.uuid4(),
        version_number=number,
        change_description="edit",
        created_by=created_by,
        created_at=datetime(2025, 1, 1, tzinfo=UTC),
        changed_fields=changed_fields,
        snapshot=snapshot,
    )


@pytest.fixture
def db():
    return AsyncMock()


@pytest.fixture
def client(db):
    app = FastAPI()
    app.include_router(versions_router)

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: TENANT_ID
    app.dependency_overrides[get_current_account] = lambda: SimpleNamespace(id=ACCOUNT_ID)
    with patch("src.middleware.auth_middleware.AuthService.check_permission", new=AsyncMock(return_value=True)):
        yield TestClient(app)


class TestListVersions:
    def test_agent_not_found(self, client, db):
        db.execute.side_effect = [_res()]
        resp = client.get("/bot/versions")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Agent 'bot' not found"

    def test_lists_summaries(self, client, db):
        agent = _agent()
        db.execute.side_effect = [_res(scalar=agent)]
        v1 = _version(1, created_by=ACCOUNT_ID, changed_fields=["name"])
        v2 = _version(2, changed_fields={"not": "a list"})
        with patch(f"{MOD}.list_versions", new=AsyncMock(return_value=[v2, v1])) as mock_list:
            resp = client.get("/bot/versions", params={"limit": 5})

        assert resp.status_code == 200
        body = resp.json()
        assert [v["version_number"] for v in body] == [2, 1]
        assert body[0]["changed_fields"] is None
        assert body[0]["created_by"] is None
        assert body[1]["changed_fields"] == ["name"]
        assert body[1]["created_by"] == str(ACCOUNT_ID)
        mock_list.assert_awaited_once_with(db, agent_id=agent.id, tenant_id=TENANT_ID, limit=5)


class TestGetVersion:
    def test_version_not_found(self, client, db):
        db.execute.side_effect = [_res(scalar=_agent()), _res()]
        resp = client.get("/bot/versions/7")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Version 7 not found for agent 'bot'"

    def test_returns_detail(self, client, db):
        version = _version(3, created_by=ACCOUNT_ID, changed_fields=["a"], snapshot={"x": 1})
        db.execute.side_effect = [_res(scalar=_agent()), _res(scalar=version)]
        resp = client.get("/bot/versions/3")
        assert resp.status_code == 200
        assert resp.json()["snapshot"] == {"x": 1}
        assert resp.json()["id"] == str(version.id)

    def test_detail_defaults_empty_snapshot(self, client, db):
        db.execute.side_effect = [_res(scalar=_agent()), _res(scalar=_version(3))]
        resp = client.get("/bot/versions/3")
        assert resp.json()["snapshot"] == {}
        assert resp.json()["changed_fields"] is None


class TestRestoreVersion:
    def test_success_invalidates_cache(self, client, db):
        agent, version = _agent(), _version(2)
        db.execute.side_effect = [_res(scalar=agent), _res(scalar=version)]
        cache = AsyncMock()
        new_version = _version(5)
        with (
            patch(f"{MOD}.restore_version", new=AsyncMock(return_value=new_version)) as mock_restore,
            patch(f"{MOD}.get_agent_cache", return_value=cache),
        ):
            resp = client.post("/bot/versions/2/restore")

        assert resp.status_code == 200
        assert resp.json()["data"] == {"new_version_number": 5, "restored_from": 2}
        mock_restore.assert_awaited_once_with(db, agent, version, account_id=ACCOUNT_ID)
        db.commit.assert_awaited_once()
        cache.invalidate_agent.assert_awaited_once_with(slug="bot", agent_id=str(agent.id), tenant_id=str(TENANT_ID))
        cache.invalidate_agents_list.assert_awaited_once_with(str(TENANT_ID))

    def test_failure_rolls_back(self, client, db):
        db.execute.side_effect = [_res(scalar=_agent()), _res(scalar=_version(2))]
        with patch(f"{MOD}.restore_version", new=AsyncMock(side_effect=RuntimeError("boom"))):
            resp = client.post("/bot/versions/2/restore")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to restore agent version"
        db.rollback.assert_awaited_once()
        db.commit.assert_not_awaited()
