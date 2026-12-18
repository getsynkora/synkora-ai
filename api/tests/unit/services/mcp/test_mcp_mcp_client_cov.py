"""Extra MCP client tests: headers/transport building, lifecycle edges and the client manager."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.services.mcp import mcp_client as mod
from src.services.mcp.mcp_client import (
    MCPClient,
    MCPClientManager,
    MCPConnectionError,
    MCPToolExecutionError,
    _describe_bearer_token,
    _disconnect_quietly,
)


def _server(name="srv", **overrides):
    values = {
        "id": uuid4(),
        "tenant_id": uuid4(),
        "name": name,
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


def _db(servers):
    result = MagicMock()
    result.scalars.return_value.all.return_value = [SimpleNamespace(mcp_server=s, mcp_config={}) for s in servers]
    db = AsyncMock()
    db.execute.return_value = result
    return db


@pytest.fixture
def fastmcp_client():
    with patch.object(mod, "Client") as client_cls:
        instance = client_cls.return_value
        instance.__aenter__ = AsyncMock(return_value=instance)
        instance.__aexit__ = AsyncMock()
        instance.ping = AsyncMock()
        instance.list_tools = AsyncMock(return_value=[])
        instance.call_tool = AsyncMock(return_value="result")
        yield client_cls


@pytest.fixture
def transport():
    with (
        patch.object(mod, "StreamableHttpTransport") as transport_cls,
        patch("src.services.mcp.http_transport.mcp_http_client_factory", return_value="factory") as factory,
    ):
        yield SimpleNamespace(cls=transport_cls, factory=factory)


def test_describe_bearer_token():
    assert _describe_bearer_token("abc") == "bearer token present"
    assert _describe_bearer_token("") == "none"


class TestHeadersAndTransport:
    def test_custom_headers_and_bearer_token(self):
        server = _server(headers={"X-Team": "a"}, auth_type="Bearer", auth_config={"token": "tok"})
        headers = MCPClient([server])._build_headers(server)
        assert headers["x-team"] == "a"
        assert headers["authorization"] == "Bearer tok"
        assert headers["accept"] == "application/json"

    def test_bearer_without_token_adds_no_auth(self):
        server = _server(auth_type="bearer", auth_config={"other": 1})
        assert "authorization" not in MCPClient([server])._build_headers(server)

    def test_api_key_default_and_custom_header(self):
        server = _server(auth_type="api_key", auth_config={"api_key": "k1"})
        assert MCPClient([server])._build_headers(server)["x-api-key"] == "k1"
        server = _server(auth_type="api_key", auth_config={"api_key": "k2", "header_name": "X-Custom"})
        assert MCPClient([server])._build_headers(server)["x-custom"] == "k2"

    def test_api_key_missing_value(self):
        server = _server(auth_type="api_key", auth_config={"header_name": "X-Custom"})
        assert "x-custom" not in MCPClient([server])._build_headers(server)

    def test_transport_requires_url(self):
        server = _server(url=None)
        with pytest.raises(ValueError, match="URL required for HTTP transport: srv"):
            MCPClient([server])._create_transport(server)

    def test_transport_moves_bearer_token_to_auth(self, transport):
        server = _server(auth_type="bearer", auth_config={"token": "tok"})
        created = MCPClient([server])._create_transport(server)
        assert created is transport.cls.return_value
        transport.factory.assert_called_once_with(server.url)
        args, kwargs = transport.cls.call_args
        assert args == (server.url,)
        assert kwargs["auth"] == "tok"
        assert kwargs["httpx_client_factory"] == "factory"
        assert "authorization" not in {k.lower() for k in kwargs["headers"]}

    def test_transport_drops_non_bearer_authorization_header(self, transport):
        server = _server(headers={"Authorization": "Basic abc"})
        MCPClient([server])._create_transport(server)
        kwargs = transport.cls.call_args.kwargs
        assert kwargs["auth"] is None
        assert "authorization" not in {k.lower() for k in kwargs["headers"]}


class TestLifecycle:
    async def test_connect_is_idempotent_and_ping_failure_tolerated(self, fastmcp_client, transport):
        fastmcp_client.return_value.ping.side_effect = RuntimeError("no ping")
        client = MCPClient([_server()])
        await client.connect()
        await client.connect()
        assert client._client is fastmcp_client.return_value
        fastmcp_client.return_value.__aenter__.assert_awaited_once()
        await client.disconnect()
        assert client._client is None

    async def test_multiple_servers_are_mounted_on_a_composite_router(self, fastmcp_client, transport):
        with patch("fastmcp.FastMCP") as fastmcp_cls:
            client = MCPClient([_server("one"), _server("two")])
            await client.connect()
            composite = fastmcp_cls.return_value
            assert [c.args[1] for c in composite.mount.call_args_list] == ["one", "two"]
            assert fastmcp_cls.as_proxy.call_count == 2
            assert transport.cls.call_count == 2
            # the outer client wraps the composite router, not a single transport
            assert fastmcp_client.call_args.args == (composite,)
            await client.disconnect()
        assert client._client is None

    async def test_connect_after_disconnect_is_refused(self, fastmcp_client, transport):
        client = MCPClient([_server()])
        await client.disconnect()
        with pytest.raises(MCPConnectionError, match="retired"):
            await client.connect()
        fastmcp_client.assert_not_called()

    async def test_disconnect_without_owner_task_closes_context(self):
        client = MCPClient([_server()])
        context = MagicMock()
        context.__aexit__ = AsyncMock(side_effect=RuntimeError("close failed"))
        client._client_context = context
        client._client = MagicMock()
        await client.disconnect()
        context.__aexit__.assert_awaited_once_with(None, None, None)
        assert client._client is None
        assert client._client_context is None
        assert client._retired is True

    async def test_operations_refused_once_retired(self):
        client = MCPClient([_server()])
        client._client = MagicMock()
        client._client.call_tool = AsyncMock()
        client._retired = True
        with pytest.raises(MCPToolExecutionError, match="completion may be unknown"):
            await client.execute_tool("t", {})
        client._client.call_tool.assert_not_called()

    async def test_context_manager_connects_and_disconnects(self, fastmcp_client, transport):
        async with MCPClient([_server()]) as client:
            assert client._client is fastmcp_client.return_value
        assert client._client is None
        fastmcp_client.return_value.__aexit__.assert_awaited_once()


class TestToolsApi:
    async def test_discover_tools_opens_the_connection_on_first_use(self):
        client = MCPClient([_server()])

        async def connect():
            client._client = MagicMock(list_tools=AsyncMock(return_value=[{"name": "a"}]))

        with patch.object(client, "connect", AsyncMock(side_effect=connect)) as opened:
            assert await client.discover_tools() == [{"name": "a"}]
        opened.assert_awaited_once()

    async def test_discover_tools_reports_a_connection_that_cannot_be_opened(self):
        client = MCPClient([_server()])
        with (
            patch.object(client, "connect", AsyncMock(side_effect=MCPConnectionError("MCP connection failed"))),
            pytest.raises(MCPConnectionError),
        ):
            await client.discover_tools()

    async def test_discover_tools_uses_cache_until_forced(self):
        client = MCPClient([_server()])
        client._client = MagicMock()
        client._client.list_tools = AsyncMock(side_effect=[[{"name": "a"}], [{"name": "b"}]])
        assert await client.discover_tools() == [{"name": "a"}]
        assert await client.discover_tools() == [{"name": "a"}]
        assert client._client.list_tools.await_count == 1
        assert await client.discover_tools(force_refresh=True) == [{"name": "b"}]

    async def test_discover_tools_filters_by_longest_server_prefix(self):
        client = MCPClient([_server("git"), _server("git_hub")])
        client._client = MagicMock()
        tools = [{"name": "git_status"}, SimpleNamespace(name="git_hub_issues"), {"name": "other"}]
        client._client.list_tools = AsyncMock(return_value=tools)
        assert await client.discover_tools(server_name="git") == [tools[0]]
        assert await client.discover_tools(server_name="git_hub") == [tools[1]]
        # One listing serves every server: asking per server must not list them all again each time.
        assert client._client.list_tools.await_count == 1

    async def test_discover_tools_failure_wrapped(self):
        client = MCPClient([_server()])
        client._client = MagicMock()
        client._client.list_tools = AsyncMock(side_effect=RuntimeError("boom"))
        with pytest.raises(MCPConnectionError, match="Failed to discover tools: boom"):
            await client.discover_tools()
        assert client._active == 0
        assert client._idle.is_set()

    async def test_execute_tool_reports_a_connection_that_cannot_be_opened(self):
        client = MCPClient([_server()])
        with (
            patch.object(client, "connect", AsyncMock(side_effect=MCPConnectionError("MCP connection failed"))),
            pytest.raises(MCPConnectionError),
        ):
            await client.execute_tool("t", {})

    async def test_execute_tool_propagates_validator_rejection(self):
        client = MCPClient([_server()])
        client._client = MagicMock()
        client._client.call_tool = AsyncMock(return_value="raw")
        rejection = MCPToolExecutionError("response rejected")
        with (
            patch.object(mod, "validate_mcp_response", side_effect=rejection),
            pytest.raises(MCPToolExecutionError) as exc,
        ):
            await client.execute_tool("t", {"a": 1})
        assert exc.value is rejection
        client._client.call_tool.assert_awaited_once_with(name="t", arguments={"a": 1})

    async def test_get_tool_schema(self):
        client = MCPClient([_server()])
        client._client = MagicMock()
        client._client.list_tools = AsyncMock(return_value=[{"name": "a", "x": 1}, {"name": "b"}])
        assert await client.get_tool_schema("a") == {"name": "a", "x": 1}
        assert await client.get_tool_schema("missing") is None


class TestManager:
    async def test_no_active_servers_closes_cached_client(self):
        manager = MCPClientManager()
        stale = MagicMock()
        stale.disconnect = AsyncMock()
        manager._clients["agent"] = stale
        manager._last_used["agent"] = 1.0
        assert await manager.get_agent_client("agent", _db([_server(status="INACTIVE")])) is None
        stale.disconnect.assert_awaited_once()
        assert manager._clients == {}

    async def test_capacity_reached_when_other_clients_are_busy(self, monkeypatch):
        monkeypatch.setenv("MCP_MAX_CACHED_CLIENTS", "1")
        manager = MCPClientManager()
        busy = MagicMock()
        busy._client = MagicMock()
        busy._active = 1
        busy.disconnect = AsyncMock()
        manager._clients["other"] = busy
        with pytest.raises(MCPConnectionError, match="capacity reached"):
            await manager.get_agent_client("agent", _db([_server()]))
        busy.disconnect.assert_not_awaited()
        assert "agent" not in manager._clients

    async def test_idle_client_evicted_to_make_room(self, monkeypatch):
        monkeypatch.setenv("MCP_MAX_CACHED_CLIENTS", "1")
        manager = MCPClientManager()
        idle = MagicMock()
        idle._client = MagicMock()
        idle._active = 0
        idle.disconnect = AsyncMock()
        manager._clients["other"] = idle
        with patch.object(mod, "MCPClient") as client_cls:
            client_cls.return_value.connect = AsyncMock()
            client = await manager.get_agent_client("agent", _db([_server()]))
        idle.disconnect.assert_awaited_once()
        assert client is client_cls.return_value
        assert list(manager._clients) == ["agent"]

    async def test_failed_connect_releases_reserved_slot(self):
        manager = MCPClientManager()
        with patch.object(mod, "MCPClient") as client_cls:
            client_cls.return_value.connect = AsyncMock(side_effect=MCPConnectionError("down"))
            with pytest.raises(MCPConnectionError, match="down"):
                await manager.get_agent_client("agent", _db([_server()]))
        assert manager._clients == {}
        assert manager._last_used == {}

    def test_invalidate_tools_cache(self):
        manager = MCPClientManager()
        client = MCPClient([_server()])
        client._tools_cache["all"] = [{"name": "a"}]
        manager._clients["agent"] = client
        manager.invalidate_tools_cache("agent")
        manager.invalidate_tools_cache("unknown-agent")
        assert client._tools_cache == {}

    async def test_close_all(self):
        manager = MCPClientManager()
        first, second = MagicMock(), MagicMock()
        first.disconnect = AsyncMock()
        second.disconnect = AsyncMock()
        manager._clients.update({"a": first, "b": second})
        await manager.close_all()
        first.disconnect.assert_awaited_once()
        second.disconnect.assert_awaited_once()
        assert manager._clients == {}


class TestUserTokenClient:
    async def test_no_active_servers(self):
        manager = MCPClientManager()
        assert await manager.get_agent_client_with_user_token("agent", _db([]), "jwt") is None

    async def test_bearer_token_overridden_for_http_servers_only(self):
        http_server = _server("http-srv", auth_type="api_key", auth_config={"api_key": "k", "token": "static"})
        stdio_server = _server("stdio-srv", transport_type="stdio")
        manager = MCPClientManager()
        with patch.object(mod, "MCPClient") as client_cls:
            client_cls.return_value.connect = AsyncMock()
            client = await manager.get_agent_client_with_user_token("agent", _db([http_server, stdio_server]), "jwt")

        assert client is client_cls.return_value
        client_cls.return_value.connect.assert_awaited_once()
        kwargs = client_cls.call_args.kwargs
        assert (kwargs["timeout"], kwargs["max_retries"]) == (30, 3)
        patched, passthrough = kwargs["servers"]
        assert patched is not http_server
        assert patched.name == "http-srv"
        assert patched.auth_type == "bearer"
        assert patched.auth_config == {"api_key": "k", "token": "jwt"}
        assert passthrough is stdio_server
        # the stored configuration is never mutated and the client is not cached
        assert http_server.auth_config == {"api_key": "k", "token": "static"}
        assert manager._clients == {}

    async def test_connection_failure_returns_none(self):
        manager = MCPClientManager()
        with patch.object(mod, "MCPClient") as client_cls:
            client_cls.return_value.connect = AsyncMock(side_effect=MCPConnectionError("down"))
            assert await manager.get_agent_client_with_user_token("agent", _db([_server()]), "jwt") is None


async def test_disconnect_quietly_swallows_errors():
    client = MagicMock()
    client.disconnect = AsyncMock(side_effect=RuntimeError("boom"))
    await _disconnect_quietly(client)
    client.disconnect.assert_awaited_once()
