"""Coverage tests for src/controllers/agents/custom_tools.py."""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.agents.custom_tools import agents_custom_tools_router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id


def _result(value=None, items=None):
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    res.scalars.return_value.all.return_value = items if items is not None else []
    return res


@pytest.fixture
def ctx():
    app = FastAPI()
    app.include_router(agents_custom_tools_router)
    db = AsyncMock()
    db.add = MagicMock()

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: uuid.uuid4()
    app.dependency_overrides[get_current_account] = lambda: MagicMock(id=uuid.uuid4())
    with patch("src.middleware.auth_middleware.AuthService.check_permission", AsyncMock(return_value=True)):
        yield TestClient(app), db


AGENT = str(uuid.uuid4())
TOOL = str(uuid.uuid4())
BASE = f"/{AGENT}/custom-tools/{TOOL}/operations"


class TestListOperations:
    def test_invalid_ids(self, ctx):
        client, _ = ctx
        resp = client.get("/not-a-uuid/custom-tools/also-bad/operations")
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid ID format"

    def test_agent_not_found(self, ctx):
        client, db = ctx
        db.execute = AsyncMock(side_effect=[_result(None)])
        resp = client.get(BASE)
        assert resp.status_code == 404
        assert "Agent with ID" in resp.json()["detail"]

    def test_custom_tool_not_found(self, ctx):
        client, db = ctx
        db.execute = AsyncMock(side_effect=[_result(MagicMock()), _result(None)])
        resp = client.get(BASE)
        assert resp.status_code == 404
        assert "Custom tool with ID" in resp.json()["detail"]

    def test_success_marks_enabled_operations(self, ctx):
        client, db = ctx
        tool = MagicMock(openapi_schema={"openapi": "3.0.0"}, server_url="https://api.example.com")
        tool.name = "Pet Store"
        enabled = MagicMock(operation_id="listPets")
        db.execute = AsyncMock(side_effect=[_result(MagicMock()), _result(tool), _result(items=[enabled])])
        ops = [
            {"operation_id": "listPets", "method": "GET", "path": "/pets", "summary": "List"},
            {"operation_id": "addPet", "method": "POST", "path": "/pets", "parameters": [{"name": "x"}]},
        ]
        with patch("src.services.custom_tools.OpenAPIParser") as parser_cls:
            parser_cls.return_value.get_available_operations.return_value = ops
            resp = client.get(BASE)
        assert resp.status_code == 200
        parser_cls.assert_called_once_with(schema={"openapi": "3.0.0"}, server_url="https://api.example.com")
        data = resp.json()["data"]
        assert data["custom_tool_id"] == TOOL
        assert data["custom_tool_name"] == "Pet Store"
        assert [(o["operation_id"], o["enabled"]) for o in data["operations"]] == [
            ("listPets", True),
            ("addPet", False),
        ]
        assert data["operations"][0]["summary"] == "List"
        assert data["operations"][1]["description"] == ""
        assert data["operations"][1]["parameters"] == [{"name": "x"}]

    def test_unexpected_error_returns_500(self, ctx):
        client, db = ctx
        db.execute = AsyncMock(side_effect=RuntimeError("db down"))
        resp = client.get(BASE)
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to list operations"


class TestEnableOperation:
    def test_invalid_ids(self, ctx):
        client, _ = ctx
        resp = client.post("/bad/custom-tools/bad/operations/op1")
        assert resp.status_code == 400

    def test_agent_not_found(self, ctx):
        client, db = ctx
        db.execute = AsyncMock(side_effect=[_result(None)])
        assert client.post(f"{BASE}/op1").status_code == 404

    def test_custom_tool_not_found(self, ctx):
        client, db = ctx
        db.execute = AsyncMock(side_effect=[_result(MagicMock()), _result(None)])
        resp = client.post(f"{BASE}/op1")
        assert resp.status_code == 404
        assert "Custom tool" in resp.json()["detail"]

    def test_already_enabled(self, ctx):
        client, db = ctx
        db.execute = AsyncMock(side_effect=[_result(MagicMock()), _result(MagicMock()), _result(MagicMock())])
        resp = client.post(f"{BASE}/op1")
        assert resp.status_code == 200
        assert resp.json()["message"] == "Operation 'op1' already enabled"
        db.add.assert_not_called()

    def test_enables_new_operation(self, ctx):
        client, db = ctx
        tool = MagicMock()
        tool.name = "Pet Store"
        db.execute = AsyncMock(side_effect=[_result(MagicMock()), _result(tool), _result(None)])
        resp = client.post(f"{BASE}/op1")
        assert resp.status_code == 200
        assert resp.json()["data"] == {"operation_id": "op1", "tool_name": "pet_store_op1"}
        added = db.add.call_args.args[0]
        assert added.tool_name == "pet_store_op1"
        assert str(added.agent_id) == AGENT
        assert str(added.custom_tool_id) == TOOL
        assert added.enabled is True
        db.commit.assert_awaited_once()

    def test_commit_failure_rolls_back(self, ctx):
        client, db = ctx
        tool = MagicMock()
        tool.name = "T"
        db.execute = AsyncMock(side_effect=[_result(MagicMock()), _result(tool), _result(None)])
        db.commit = AsyncMock(side_effect=RuntimeError("boom"))
        resp = client.post(f"{BASE}/op1")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to enable operation"
        db.rollback.assert_awaited_once()


class TestDisableOperation:
    def test_invalid_ids(self, ctx):
        client, _ = ctx
        assert client.delete("/bad/custom-tools/bad/operations/op1").status_code == 400

    def test_agent_not_found(self, ctx):
        client, db = ctx
        db.execute = AsyncMock(side_effect=[_result(None)])
        assert client.delete(f"{BASE}/op1").status_code == 404

    def test_operation_not_enabled(self, ctx):
        client, db = ctx
        db.execute = AsyncMock(side_effect=[_result(MagicMock()), _result(None)])
        resp = client.delete(f"{BASE}/op1")
        assert resp.status_code == 404
        assert "not enabled" in resp.json()["detail"]

    def test_disables_operation(self, ctx):
        client, db = ctx
        agent_tool = MagicMock()
        db.execute = AsyncMock(side_effect=[_result(MagicMock()), _result(agent_tool)])
        resp = client.delete(f"{BASE}/op1")
        assert resp.status_code == 200
        assert resp.json()["message"] == "Operation 'op1' disabled successfully"
        db.delete.assert_awaited_once_with(agent_tool)
        db.commit.assert_awaited_once()

    def test_delete_failure_rolls_back(self, ctx):
        client, db = ctx
        db.execute = AsyncMock(side_effect=[_result(MagicMock()), _result(MagicMock())])
        db.delete = AsyncMock(side_effect=RuntimeError("boom"))
        resp = client.delete(f"{BASE}/op1")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to disable operation"
        db.rollback.assert_awaited_once()
