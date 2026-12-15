"""Coverage tests for the MCP Streamable HTTP server host controller."""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.controllers.agents import mcp_server_host as mod
from src.core.database import get_async_db

AGENT_ID = uuid.uuid4()
TENANT_ID = uuid.uuid4()


def _agent(enabled=True, public=True):
    return SimpleNamespace(
        id=AGENT_ID,
        tenant_id=TENANT_ID,
        agent_metadata={"integrations_config": {"mcp_server_enabled": enabled, "mcp_server_public": public}},
    )


@pytest.fixture
def db():
    return AsyncMock()


@pytest.fixture
def client(db):
    app = FastAPI()
    app.include_router(mod.mcp_host_router, prefix="/mcp")

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    return TestClient(app)


def _set_agent(db, agent):
    res = MagicMock()
    res.scalar_one_or_none.return_value = agent
    db.execute.return_value = res


class TestHelpers:
    async def test_get_agent_invalid_id(self, db):
        with pytest.raises(HTTPException) as exc:
            await mod._get_agent("not-a-uuid", db)
        assert exc.value.status_code == 400

    async def test_get_agent_not_found(self, db):
        _set_agent(db, None)
        with pytest.raises(HTTPException) as exc:
            await mod._get_agent(str(AGENT_ID), db)
        assert exc.value.status_code == 404

    async def test_check_enabled(self):
        assert await mod._check_mcp_enabled(_agent()) is None
        with pytest.raises(HTTPException) as exc:
            await mod._check_mcp_enabled(SimpleNamespace(agent_metadata=None))
        assert exc.value.status_code == 403

    async def test_authenticate_key_scoping(self, db):
        agent = _agent(public=False)
        request = MagicMock()
        with patch.object(mod.AgentApiAuthMiddleware, "authenticate_request", new_callable=AsyncMock) as auth:
            auth.return_value = SimpleNamespace(tenant_id=TENANT_ID, agent_id=None)
            assert await mod._authenticate(request, agent, db) is None
            auth.assert_awaited_once_with(request, required_permission="mcp_server")

            auth.return_value = SimpleNamespace(tenant_id=uuid.uuid4(), agent_id=None)
            with pytest.raises(HTTPException) as exc:
                await mod._authenticate(request, agent, db)
            assert exc.value.status_code == 403

            auth.return_value = SimpleNamespace(tenant_id=TENANT_ID, agent_id=uuid.uuid4())
            with pytest.raises(HTTPException) as exc:
                await mod._authenticate(request, agent, db)
            assert exc.value.status_code == 403


class TestEndpoints:
    def test_post_json_rpc(self, client, db):
        agent = _agent()
        _set_agent(db, agent)
        payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        with patch.object(mod._mcp_service, "handle_request", new_callable=AsyncMock) as handle:
            handle.return_value = {"jsonrpc": "2.0", "id": 1, "result": {"tools": []}}
            resp = client.post(f"/mcp/{AGENT_ID}", json=payload)
        assert resp.status_code == 200
        assert resp.json()["result"] == {"tools": []}
        handle.assert_awaited_once_with(agent, payload, db)

    def test_post_invalid_json(self, client, db):
        _set_agent(db, _agent())
        resp = client.post(f"/mcp/{AGENT_ID}", content=b"{not json", headers={"Content-Type": "application/json"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid JSON body"

    def test_post_disabled(self, client, db):
        # Without a key the answer does not say whether the agent exists or has MCP switched off
        _set_agent(db, _agent(enabled=False))
        assert client.post(f"/mcp/{AGENT_ID}", json={}).status_code == 401

    def test_post_streams_tools_call(self, client, db):
        agent = _agent()
        _set_agent(db, agent)
        seen = {}

        async def fake_stream(a, params, session):
            seen["args"] = (a, params, session)
            yield "data: one\n\n"
            yield "data: two\n\n"

        with patch.object(mod._mcp_service, "stream_tools_call", fake_stream):
            resp = client.post(
                f"/mcp/{AGENT_ID}",
                json={"method": "tools/call", "params": {"name": "chat"}},
                headers={"Accept": "text/event-stream"},
            )
        assert resp.status_code == 200
        assert resp.headers["MCP-Protocol-Version"] == mod.MCP_PROTOCOL_VERSION
        assert resp.text == "data: one\n\ndata: two\n\n"
        assert seen["args"] == (agent, {"name": "chat"}, db)

    def test_delete(self, client, db):
        _set_agent(db, _agent())
        resp = client.delete(f"/mcp/{AGENT_ID}")
        assert resp.status_code == 204

    async def test_get_opens_ping_stream(self, db):
        _set_agent(db, _agent())
        resp = await mod.mcp_get(str(AGENT_ID), MagicMock(), db)
        assert resp.media_type == "text/event-stream"
        assert resp.headers["MCP-Protocol-Version"] == mod.MCP_PROTOCOL_VERSION

        with patch("asyncio.sleep", new_callable=AsyncMock) as sleep:
            first = await anext(resp.body_iterator)
            second = await anext(resp.body_iterator)
            await resp.body_iterator.aclose()
        ping = json.loads(first.removeprefix("data: "))
        assert ping["method"] == "ping"
        assert second == ": keep-alive\n\n"
        sleep.assert_awaited_once_with(30)
