"""Unit tests for the A2A protocol controller."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.controllers.agents import a2a as mod
from src.core.database import get_async_db

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _res(scalar=None, items=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = scalar
    result.scalars.return_value.all.return_value = items or []
    return result


def _agent(enabled=True, public=False, tenant_id=None):
    return SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id=tenant_id or uuid.uuid4(),
        agent_name="Bot",
        description=None,
        agent_metadata={"integrations_config": {"a2a_enabled": enabled, "a2a_public": public}},
    )


def _task(status="submitted", output_text=None):
    return SimpleNamespace(
        task_id="t-1",
        context_id="c-1",
        status=status,
        updated_at=NOW,
        output_text=output_text,
        error_code=None,
        error_message=None,
    )


@pytest.fixture
def ctx():
    db = AsyncMock()
    app = FastAPI()
    app.include_router(mod.a2a_router)

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db

    key = SimpleNamespace(tenant_id=uuid.uuid4(), agent_id=None)

    async def _auth(request, required_permission=None):
        assert required_permission == "a2a"
        request.state.api_key = key

    service = MagicMock()
    service.send_message = AsyncMock(return_value={"id": "t-1"})
    service.create_task = AsyncMock(return_value=_task())
    service.get_task = AsyncMock(return_value=_task())
    service.cancel_task = AsyncMock(return_value=_task(status="canceled"))

    with (
        patch.object(mod.AgentApiAuthMiddleware, "authenticate_request", new=AsyncMock(side_effect=_auth)) as auth,
        patch.object(mod, "_a2a_service", service),
        patch.object(mod, "get_app_base_url", new=AsyncMock(return_value="https://app.test")),
    ):
        yield SimpleNamespace(client=TestClient(app), db=db, key=key, auth=auth, service=service)


class TestHelpers:
    async def test_get_agent_invalid_id(self):
        with pytest.raises(HTTPException) as exc:
            await mod._get_agent("not-a-uuid", AsyncMock())
        assert exc.value.status_code == 400

    async def test_get_agent_not_found(self):
        db = AsyncMock()
        db.execute.return_value = _res(None)
        with pytest.raises(HTTPException) as exc:
            await mod._get_agent(str(uuid.uuid4()), db, tenant_id=uuid.uuid4())
        assert exc.value.status_code == 404

    async def test_check_a2a_enabled(self):
        await mod._check_a2a_enabled(_agent(enabled=True))
        with pytest.raises(HTTPException) as exc:
            await mod._check_a2a_enabled(SimpleNamespace(agent_metadata=None))
        assert exc.value.status_code == 403

    def test_check_key_agent(self):
        agent = _agent()
        mod._check_key_agent(SimpleNamespace(agent_id=None), agent)
        mod._check_key_agent(SimpleNamespace(agent_id=agent.id), agent)
        with pytest.raises(HTTPException) as exc:
            mod._check_key_agent(SimpleNamespace(agent_id=uuid.uuid4()), agent)
        assert exc.value.status_code == 403

    def test_jsonrpc_envelopes(self):
        assert mod._jsonrpc_error(1, -1, "bad") == {"jsonrpc": "2.0", "id": 1, "error": {"code": -1, "message": "bad"}}
        assert mod._jsonrpc_result("a", {"x": 1}) == {"jsonrpc": "2.0", "id": "a", "result": {"x": 1}}


class TestAgentCard:
    def test_public_card_needs_no_auth(self, ctx):
        agent = _agent(public=True)
        ctx.db.execute.return_value = _res(agent)
        ctx.service.get_agent_card.return_value = {"name": "Bot"}
        resp = ctx.client.get(f"/agents/{agent.id}/.well-known/agent.json")
        assert resp.status_code == 200
        assert resp.json() == {"name": "Bot"}
        ctx.auth.assert_not_awaited()
        ctx.service.get_agent_card.assert_called_once_with(agent, "https://app.test")

    def test_private_card_authenticates_and_refetches(self, ctx):
        agent = _agent(public=False)
        ctx.db.execute.side_effect = [_res(agent), _res(agent)]
        ctx.service.get_agent_card.return_value = {"name": "Bot"}
        resp = ctx.client.get(f"/agents/{agent.id}/.well-known/agent.json")
        assert resp.status_code == 200
        ctx.auth.assert_awaited_once()
        assert ctx.db.execute.await_count == 2

    def test_private_card_other_tenant_is_404(self, ctx):
        agent = _agent(public=False)
        ctx.db.execute.side_effect = [_res(agent), _res(None)]
        resp = ctx.client.get(f"/agents/{agent.id}/.well-known/agent.json")
        assert resp.status_code == 404

    def test_disabled_agent_is_403(self, ctx):
        agent = _agent(enabled=False)
        ctx.db.execute.return_value = _res(agent)
        resp = ctx.client.get(f"/agents/{agent.id}/.well-known/agent.json")
        assert resp.status_code == 403


class TestDirectory:
    def test_lists_only_public_enabled_agents(self, ctx):
        visible = _agent(public=True)
        ctx.db.execute.return_value = _res(
            items=[
                visible,
                _agent(public=False),
                _agent(enabled=False, public=True),
                SimpleNamespace(agent_metadata=None),
            ]
        )
        resp = ctx.client.get("/.well-known/agents")
        assert resp.status_code == 200
        assert resp.json() == {"agents": [{"id": str(visible.id), "name": "Bot", "description": ""}]}


class TestDispatch:
    def _post(self, ctx, agent, payload=None, **kw):
        ctx.db.execute.return_value = _res(agent)
        if payload is None:
            return ctx.client.post(f"/agents/{agent.id}", **kw)
        return ctx.client.post(f"/agents/{agent.id}", json=payload)

    def test_invalid_json(self, ctx):
        resp = self._post(ctx, _agent(), content=b"{nope", headers={"content-type": "application/json"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid JSON body"

    def test_key_scoped_to_other_agent(self, ctx):
        ctx.key.agent_id = uuid.uuid4()
        resp = self._post(ctx, _agent(), {"method": "message/send", "id": 1})
        assert resp.status_code == 403

    def test_unknown_method(self, ctx):
        resp = self._post(ctx, _agent(), {"method": "nope", "id": 7})
        assert resp.status_code == 200
        assert resp.json()["error"] == {"code": -32601, "message": "Method not found: nope"}
        assert resp.json()["id"] == 7

    def test_message_send(self, ctx):
        agent = _agent()
        resp = self._post(ctx, agent, {"method": "message/send", "id": 1, "params": {"message": "hi"}})
        assert resp.json() == {"jsonrpc": "2.0", "id": 1, "result": {"id": "t-1"}}
        assert ctx.service.send_message.await_args.args[:2] == (agent, {"message": "hi"})

    def test_tasks_send(self, ctx):
        resp = self._post(ctx, _agent(), {"method": "tasks/send", "id": 2, "params": {"message": "hi"}})
        result = resp.json()["result"]
        assert result["id"] == "t-1"
        assert result["status"]["state"] == "submitted"
        caller_info = ctx.service.create_task.await_args.args[2]
        assert set(caller_info) == {"ip"}

    def test_tasks_get_requires_id(self, ctx):
        resp = self._post(ctx, _agent(), {"method": "tasks/get", "id": 3})
        assert resp.json()["error"]["code"] == -32602
        ctx.service.get_task.assert_not_awaited()

    def test_tasks_get_not_found(self, ctx):
        ctx.service.get_task.return_value = None
        resp = self._post(ctx, _agent(), {"method": "tasks/get", "id": 3, "params": {"id": "zz"}})
        assert resp.json()["error"]["message"] == "Task zz not found"

    def test_tasks_get_found(self, ctx):
        agent = _agent()
        resp = self._post(ctx, agent, {"method": "tasks/get", "id": 3, "params": {"id": "t-1"}})
        assert resp.json()["result"]["contextId"] == "c-1"
        assert ctx.service.get_task.await_args.args[:2] == (str(agent.id), "t-1")

    def test_tasks_cancel_requires_id(self, ctx):
        resp = self._post(ctx, _agent(), {"method": "tasks/cancel", "id": 4, "params": {}})
        assert resp.json()["error"]["message"] == "Parameter 'id' is required"

    def test_tasks_cancel_not_found(self, ctx):
        ctx.service.get_task.return_value = None
        resp = self._post(ctx, _agent(), {"method": "tasks/cancel", "id": 4, "params": {"id": "zz"}})
        assert resp.json()["error"]["message"] == "Task zz not found"
        ctx.service.cancel_task.assert_not_awaited()

    def test_tasks_cancel(self, ctx):
        resp = self._post(ctx, _agent(), {"method": "tasks/cancel", "id": 4, "params": {"id": "t-1"}})
        assert resp.json()["result"]["status"]["state"] == "canceled"
        ctx.service.cancel_task.assert_awaited_once()

    def test_tasks_send_subscribe_streams(self, ctx):
        async def _stream(agent, task, db):
            yield "data: one\n\n"
            yield "data: two\n\n"

        ctx.service.stream_task = _stream
        resp = self._post(ctx, _agent(), {"method": "tasks/sendSubscribe", "id": 5, "params": {}})
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        assert resp.headers["cache-control"] == "no-cache, no-transform"
        assert resp.text == "data: one\n\ndata: two\n\n"
