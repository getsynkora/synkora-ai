"""A user's next reply reuses the MCP connection their last reply opened, and only theirs, and only while fresh."""

import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastmcp import FastMCP
from fastmcp.client.transports import FastMCPTransport

from src.services.mcp import mcp_client as mod
from src.services.mcp.mcp_client import MCPClient, RequestMCPClients, idle_user_connections

pytestmark = pytest.mark.unit


def _server(**overrides):
    values = {
        "id": uuid.UUID(int=1),
        "tenant_id": uuid.UUID(int=2),
        "name": "tools",
        "url": "https://tools.example.com/mcp",
        "status": "ACTIVE",
        "transport_type": "http",
        "command": None,
        "args": [],
        "env_vars": {},
        "auth_type": "none",
        "auth_config": {},
        "headers": {},
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _db_factory(server):
    @asynccontextmanager
    async def session():
        result = MagicMock()
        result.scalars.return_value.all.return_value = [SimpleNamespace(mcp_server=server, mcp_config={})]
        db = AsyncMock()
        db.execute.return_value = result
        yield db

    return session


@pytest.fixture
async def tool_server():
    """A real in-process MCP server; counts the connections opened to it."""
    server = FastMCP("tools")

    @server.tool
    def whoami() -> str:
        return "ok"

    opened = []

    def transport(self, _server):
        opened.append(self)
        return FastMCPTransport(server)

    with patch.object(MCPClient, "_create_transport", transport):
        yield SimpleNamespace(opened=opened)
    await idle_user_connections.close_all()


async def _reply(agent_id, token, server, user_key=None):
    """One reply: open (or reuse) the user's connection, call a tool, end the reply."""
    connections = RequestMCPClients()
    client = await connections.get(agent_id, token, _db_factory(server), user_key=user_key)
    result = await client.execute_tool("whoami", {})
    await connections.close()
    assert result.content[0].text == "ok"
    return client


async def test_the_same_users_next_reply_reuses_the_connection(tool_server):
    agent_id, server = uuid.uuid4(), _server()

    first = await _reply(agent_id, "rider-token", server)
    second = await _reply(agent_id, "rider-token", server)

    assert second is first
    assert len(tool_server.opened) == 1


async def test_another_users_reply_never_gets_the_connection(tool_server):
    agent_id, server = uuid.uuid4(), _server()

    first = await _reply(agent_id, "rider-a", server)
    second = await _reply(agent_id, "rider-b", server)
    third = await _reply(uuid.uuid4(), "rider-a", server)

    assert len({id(first), id(second), id(third)}) == 3
    assert len(tool_server.opened) == 3


async def test_changed_server_settings_open_a_new_connection(tool_server):
    agent_id = uuid.uuid4()

    first = await _reply(agent_id, "rider-token", _server())
    second = await _reply(agent_id, "rider-token", _server(url="https://tools.example.com/v2/mcp"))

    assert second is not first
    assert len(tool_server.opened) == 2


async def test_a_connection_idle_too_long_is_closed_not_reused(tool_server, monkeypatch):
    agent_id, server = uuid.uuid4(), _server()
    first = await _reply(agent_id, "rider-token", server)

    clock = mod.time.monotonic() + 91
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock)
    second = await _reply(agent_id, "rider-token", server)

    assert second is not first
    assert first._client is None and first._retired  # closed
    assert len(tool_server.opened) == 2


async def test_a_connection_that_no_longer_answers_is_replaced(tool_server):
    agent_id, server = uuid.uuid4(), _server()
    first = await _reply(agent_id, "rider-token", server)
    first._client.ping = AsyncMock(side_effect=RuntimeError("gone"))

    second = await _reply(agent_id, "rider-token", server)

    assert second is not first
    assert first._retired
    assert len(tool_server.opened) == 2


async def test_a_connection_dropped_after_a_failure_is_not_kept(tool_server):
    agent_id, server = uuid.uuid4(), _server()
    connections = RequestMCPClients()
    broken = await connections.get(agent_id, "rider-token", _db_factory(server))
    await connections.discard(agent_id, "rider-token", broken)
    await connections.close()

    fresh = await _reply(agent_id, "rider-token", server)

    assert fresh is not broken and broken._retired
    assert len(tool_server.opened) == 2


async def test_reuse_can_be_turned_off(tool_server, monkeypatch):
    monkeypatch.setenv("MCP_USER_CLIENT_IDLE_SECONDS", "0")
    agent_id, server = uuid.uuid4(), _server()

    first = await _reply(agent_id, "rider-token", server)
    second = await _reply(agent_id, "rider-token", server)

    assert second is not first and first._retired
    assert len(tool_server.opened) == 2


async def test_over_capacity_the_oldest_idle_connection_is_closed(tool_server, monkeypatch):
    monkeypatch.setenv("MCP_MAX_IDLE_USER_CLIENTS", "1")
    agent_id, server = uuid.uuid4(), _server()

    first = await _reply(agent_id, "rider-a", server)
    second = await _reply(agent_id, "rider-b", server)

    assert first._retired and not second._retired
    assert await _reply(agent_id, "rider-b", server) is second


async def test_a_connection_without_a_user_key_is_closed_as_before():
    client = MagicMock()
    client.disconnect = AsyncMock()

    await idle_user_connections.put(client)

    client.disconnect.assert_awaited_once()


async def test_a_users_next_reply_reuses_the_connection_with_its_own_new_token(tool_server):
    """Each reply gets a new token, so the connection is kept by who the user is and signs with the current token."""
    agent_id, server = uuid.uuid4(), _server()

    first = await _reply(agent_id, "token-of-reply-1", server, user_key="widget:org:rider-a")
    assert first.user_bearer.token == "token-of-reply-1"
    second = await _reply(agent_id, "token-of-reply-2", server, user_key="widget:org:rider-a")

    assert second is first
    assert len(tool_server.opened) == 1
    assert second.user_bearer.token == "token-of-reply-2"


async def test_another_user_never_gets_the_connection_whatever_the_token(tool_server):
    agent_id, server = uuid.uuid4(), _server()

    first = await _reply(agent_id, "token-1", server, user_key="widget:org:rider-a")
    other_user = await _reply(agent_id, "token-1", server, user_key="widget:org:rider-b")
    other_org = await _reply(agent_id, "token-1", server, user_key="widget:org-2:rider-a")
    other_agent = await _reply(uuid.uuid4(), "token-1", server, user_key="widget:org:rider-a")

    assert len({id(first), id(other_user), id(other_org), id(other_agent)}) == 4
    assert len(tool_server.opened) == 4


async def test_every_request_is_signed_with_the_token_in_use_now():
    import httpx

    from src.services.mcp.mcp_client import UserBearer

    seen = []

    def handler(request):
        seen.append(request.headers.get("Authorization"))
        return httpx.Response(200)

    bearer = UserBearer("token-of-reply-1")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), auth=bearer) as http:
        await http.get("https://tools.example/mcp", headers={"Authorization": "Bearer stale"})
        bearer.token = "token-of-reply-2"
        await http.get("https://tools.example/mcp")

    assert seen == ["Bearer token-of-reply-1", "Bearer token-of-reply-2"]
