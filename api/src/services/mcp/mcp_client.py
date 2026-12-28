"""
MCP Client Service using FastMCP

Handles communication with Model Context Protocol (MCP) servers using FastMCP library.
Supports multiple servers with a single client instance and proper authentication.
Supports both HTTP and stdio transports.
"""

import asyncio
import hashlib
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

import httpx
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models import AgentMCPServer, MCPServer
from src.services.mcp.response_validator import validate_mcp_response

logger = logging.getLogger(__name__)

# How much of a tool's own error message is passed on to the agent.
_TOOL_ERROR_MAX_CHARS = 1000


class UserBearer(httpx.Auth):
    """Signs every request on a connection with the token of the reply that is using it right now.

    A connection kept for a user's next reply would otherwise go on sending the earlier reply's token. With this
    the connection carries no identity of its own: each request names whoever the current reply verified, and the
    MCP server checks that token on every call.
    """

    def __init__(self, token: str) -> None:
        self.token = token

    def auth_flow(self, request):
        request.headers["Authorization"] = f"Bearer {self.token}"
        yield request


def _describe_bearer_token(token: str) -> str:
    """Describe authentication without decoding or logging identity claims."""
    return "bearer token present" if token else "none"


class MCPClientError(Exception):
    """Base exception for MCP client errors."""

    pass


class MCPConnectionError(MCPClientError):
    """Raised when connection to MCP server fails."""

    pass


class MCPAuthenticationError(MCPClientError):
    """Raised when authentication with MCP server fails."""

    pass


class MCPToolExecutionError(MCPClientError):
    """Raised when tool execution fails."""

    pass


class MCPClient:
    """
    Client for communicating with MCP servers using FastMCP.

    FastMCP provides:
    - Single client instance for multiple servers
    - Automatic session management via context manager
    - Built-in authentication support via headers
    - Tool discovery and execution
    - Error handling and retries
    - Compatible with Google ADK
    """

    def __init__(self, servers: list[MCPServer], timeout: int = 30, max_retries: int = 3):
        """
        Initialize MCP client using FastMCP with multiple servers.

        Args:
            servers: List of MCP server configurations
            timeout: Request timeout in seconds
            max_retries: Maximum number of retry attempts
        """
        self.servers = {server.name: server for server in servers}
        self.timeout = timeout
        self.max_retries = max_retries
        self._client_context = None
        self._client: Client | None = None
        self._tools_cache: dict[str, list[dict[str, Any]]] = {}
        self._tools_cache_times: dict[str, float] = {}
        self.config_revision = ""
        self._owner_task = None
        self._connect_lock = asyncio.Lock()
        self._close_requested = asyncio.Event()
        self._idle = asyncio.Event()
        self._idle.set()
        self._active = 0
        self._retired = False
        # Set on connections opened with one user's token, so the same user's next reply can reuse it.
        self.pool_key: tuple | None = None
        self.user_bearer: UserBearer | None = None

    async def connect(self) -> None:
        async with self._connect_lock:
            if self._retired:
                raise MCPConnectionError("MCP connection is retired; acquire a current connection")
            if self._client is not None:
                return
            await self._connect_owned()

    async def _connect_owned(self) -> None:
        """Keep transport context entry/exit in the same owning task."""
        ready = asyncio.get_running_loop().create_future()

        async def own_connection():
            try:
                await self._open_connection()
                ready.set_result(None)
                await self._close_requested.wait()
                await self._idle.wait()
            except BaseException as exc:
                if not ready.done():
                    ready.set_exception(exc)
            finally:
                await self._close_connection()

        self._owner_task = asyncio.create_task(own_connection())
        try:
            await asyncio.wait_for(asyncio.shield(ready), self.timeout)
        except BaseException:
            self._owner_task.cancel()
            await asyncio.gather(self._owner_task, return_exceptions=True)
            # Consume an exception published during cancellation to avoid orphan warnings.
            if ready.done() and not ready.cancelled():
                ready.exception()
            raise

    async def disconnect(self) -> None:
        self._retired = True
        self._close_requested.set()
        if self._owner_task:
            await asyncio.shield(self._owner_task)
        else:
            await self._close_connection()

    @asynccontextmanager
    async def _operation(self):
        if self._retired:
            raise MCPConnectionError("MCP configuration changed; acquire a current connection")
        self._active += 1
        self._idle.clear()
        try:
            yield
        finally:
            self._active -= 1
            if not self._active:
                self._idle.set()

    async def is_alive(self, timeout: float = 5.0) -> bool:
        """Whether the server still answers on this connection (a ping), before it is used again."""
        if self._retired or self._client is None:
            return False
        try:
            async with self._operation():
                await asyncio.wait_for(self._client.ping(), timeout)
            return True
        except Exception:  # noqa: BLE001 - any failure means "open a fresh connection"
            return False

    async def __aenter__(self):
        """Async context manager entry."""
        await self.connect()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Async context manager exit."""
        await self.disconnect()

    def _build_headers(self, server: MCPServer) -> dict[str, str]:
        """
        Build authentication headers for the server.

        Args:
            server: MCP server configuration

        Returns:
            Dictionary of headers
        """
        headers = httpx.Headers({"Accept": "application/json", "User-Agent": "synkora-mcp-client"})

        # Add custom headers from server config
        if server.headers:
            headers.update(server.headers)

        # Add authentication headers
        if server.auth_config:
            auth_type = server.auth_type.lower()

            if auth_type == "oauth":
                from src.services.mcp import oauth_connection

                # None until an admin has signed in, and after the server's URL changes
                token = oauth_connection.access_token(server)
                if token:
                    headers["Authorization"] = f"Bearer {token}"

            elif auth_type == "bearer":
                token = server.auth_config.get("token")
                if token:
                    headers["Authorization"] = f"Bearer {token}"

            elif auth_type == "api_key":
                api_key = server.auth_config.get("api_key")
                header_name = server.auth_config.get("header_name", "X-API-Key")
                if api_key:
                    headers[header_name] = api_key

        return dict(headers)

    def _create_transport(self, server: MCPServer):
        """
        Create appropriate transport based on server configuration.

        Args:
            server: MCP server configuration

        Returns:
            Transport instance (StreamableHttpTransport or StdioTransport)

        Raises:
            ValueError: If configuration is invalid
        """
        transport_type = getattr(server, "transport_type", "http")

        if transport_type == "stdio":
            raise MCPConnectionError(
                "Command-based MCP servers cannot run inside the API. "
                "Deploy the server in an isolated runner and configure its HTTP endpoint."
            )
        else:
            # HTTP/SSE transport (existing)
            if not server.url:
                raise ValueError(f"URL required for HTTP transport: {server.name}")

            headers = httpx.Headers(self._build_headers(server))

            # Extract auth token if present for Bearer auth
            auth = None
            if "Authorization" in headers:
                auth_header = headers.pop("Authorization")
                if auth_header.startswith("Bearer "):
                    auth = auth_header[7:]  # Remove "Bearer " prefix

            user_bearer = getattr(server, "user_bearer", None)
            if user_bearer is not None:
                auth, described = user_bearer, _describe_bearer_token(user_bearer.token)
            else:
                described = _describe_bearer_token(auth) if auth else "none"

            logger.info(f"Creating HTTP transport for {server.name}")
            logger.info(f"URL: {server.url}")
            logger.info(f"Auth: {described}")

            from src.services.mcp.http_transport import mcp_http_client_factory

            return StreamableHttpTransport(
                server.url,
                headers=dict(headers),
                auth=auth,
                httpx_client_factory=mcp_http_client_factory(server.url),
            )

    async def _open_connection(self) -> None:
        """
        Connect to all MCP servers using FastMCP Client.

        Supports both HTTP and stdio transports. For multiple servers,
        FastMCP uses a config-based approach where each server is
        identified by a unique name.

        Raises:
            MCPConnectionError: If connection fails
            MCPAuthenticationError: If authentication fails
        """
        try:
            if len(self.servers) == 1:
                # Single server mode - create transport based on type
                server = list(self.servers.values())[0]
                transport = self._create_transport(server)

                transport_type = getattr(server, "transport_type", "http")
                logger.info(f"Creating MCP client for {server.name} ({transport_type})")
                self._client_context = Client(transport)
            else:
                # Use the same guarded transport for every server; raw config URLs
                # would bypass the HTTP factory used in the single-server path.
                from fastmcp import FastMCP

                composite = FastMCP("Synkora MCP Router")
                for name, server in self.servers.items():
                    transport = self._create_transport(server)
                    proxy = FastMCP.as_proxy(Client(transport))
                    composite.mount(proxy, name)
                self._client_context = Client(composite)

            # Enter the context manager
            self._client = await self._client_context.__aenter__()

            # Test connection with ping
            try:
                await self._client.ping()
                logger.info(f"Connected to {len(self.servers)} MCP server(s)")
            except Exception as e:
                logger.warning(f"Ping failed but connection established: {str(e)}")

        except Exception as e:
            logger.warning("MCP connection failed (%s)", type(e).__name__)
            raise MCPConnectionError("MCP connection failed") from e

    async def _close_connection(self) -> None:
        """Disconnect from all MCP servers."""
        if self._client_context:
            try:
                await self._client_context.__aexit__(None, None, None)
            except Exception as e:
                logger.error(f"Error closing MCP client: {str(e)}")
            finally:
                self._client = None
                self._client_context = None
                logger.info("Disconnected from MCP servers")

    async def discover_tools(self, server_name: str | None = None, force_refresh: bool = False) -> list[dict[str, Any]]:
        """
        Discover available tools from MCP server(s).

        Args:
            server_name: Optional server name to filter tools (for multi-server setup)
            force_refresh: Force refresh of tools cache

        Returns:
            List of tool definitions

        Raises:
            MCPConnectionError: If discovery fails
        """
        cache_key = server_name or "all"
        now = asyncio.get_running_loop().time()

        if (
            cache_key in self._tools_cache
            and not force_refresh
            and now - self._tools_cache_times.get(cache_key, 0) < 300
        ):
            return self._tools_cache[cache_key]

        if not self._client:
            await self.connect()  # opened on first use; raises MCPConnectionError when it cannot be

        try:
            # One listing covers every server behind this client. Asking per server (an agent with several servers
            # asks once for each) reuses it; listing again each time cost a full round of requests per server.
            listing_is_fresh = (
                "all" in self._tools_cache and not force_refresh and now - self._tools_cache_times.get("all", 0) < 300
            )
            if listing_is_fresh:
                tools = self._tools_cache["all"]
            else:
                logger.info("Discovering tools from MCP servers")

                # FastMCP Client handles tool discovery automatically
                async with self._operation():
                    tools = await self._client.list_tools()
                logger.debug(f"MCP tools discovered: {tools}")
                self._tools_cache["all"] = tools
                self._tools_cache_times["all"] = now
            # Note: When multiple servers are configured, tool filtering by server
            # should be handled at a higher level (e.g., in adk_tools.py) using
            # the enabled_tools configuration rather than name prefixes

            if server_name and len(self.servers) > 1:

                def owner(tool):
                    name = tool.name if hasattr(tool, "name") else tool.get("name", "")
                    matches = [server for server in self.servers if name.startswith(f"{server}_")]
                    return max(matches, key=len) if matches else None

                tools = [tool for tool in tools if owner(tool) == server_name]
            self._tools_cache[cache_key] = tools
            self._tools_cache_times[cache_key] = now
            logger.info(f"Discovered {len(tools)} tools")

            return tools

        except Exception as e:
            logger.error(f"Error discovering tools: {str(e)}")
            raise MCPConnectionError(f"Failed to discover tools: {str(e)}")

    async def execute_tool(
        self, tool_name: str, arguments: dict[str, Any], server_name: str | None = None
    ) -> dict[str, Any]:
        """
        Execute a tool on an MCP server.

        Args:
            tool_name: Name of the tool to execute (use the tool name as-is from MCP server)
            arguments: Tool arguments
            server_name: Optional server name (for logging purposes only)

        Returns:
            Tool execution result

        Raises:
            MCPToolExecutionError: If tool execution fails
        """
        if not self._client:
            await self.connect()  # opened on first use; raises MCPConnectionError when it cannot be

        logger.info("Executing MCP tool %s on server %s", tool_name, server_name)

        # Per-call timeout (seconds). Keeps slow MCP tools from consuming the
        # entire outer task budget and killing the whole agent run.
        _TOOL_TIMEOUT = 120

        # A transport failure does not prove a remote write failed. Never replay here.
        try:
            async with self._operation():
                result = await asyncio.wait_for(
                    self._client.call_tool(name=tool_name, arguments=arguments), timeout=_TOOL_TIMEOUT
                )
            return validate_mcp_response(tool_name, result)
        except MCPToolExecutionError:
            raise
        except ToolError as exc:
            # The server answered and the tool itself refused (an error result, not a lost connection), so the
            # outcome is known. Pass its message on: it says why, and the agent can tell the user or fix the call.
            message = validate_mcp_response(tool_name, str(exc).strip()[:_TOOL_ERROR_MAX_CHARS])
            logger.warning("MCP tool %s returned an error result (%d chars)", tool_name, len(message))
            raise MCPToolExecutionError(f"{tool_name} returned an error: {message or 'no reason given'}") from exc
        except Exception as exc:
            logger.warning("MCP tool %s failed (%s)", tool_name, type(exc).__name__)
            raise MCPToolExecutionError(f"MCP tool {tool_name} failed; completion may be unknown") from exc

    async def get_tool_schema(self, tool_name: str, server_name: str | None = None) -> dict[str, Any] | None:
        """
        Get the schema for a specific tool.

        Args:
            tool_name: Name of the tool (use the tool name as-is from MCP server)
            server_name: Optional server name (for filtering, not used currently)

        Returns:
            Tool schema or None if not found
        """
        tools = await self.discover_tools(server_name=server_name)

        for tool in tools:
            if tool.get("name") == tool_name:
                return tool
        return None


class MCPClientManager:
    """
    Manager for MCP client instances.

    Handles:
    - Creating and caching MCP clients per agent
    - Loading agent MCP server configurations
    - Managing client lifecycle
    - Supporting multiple servers per agent with a single client
    """

    def __init__(self):
        from weakref import WeakValueDictionary

        self._clients: dict[UUID, MCPClient] = {}
        self._locks = WeakValueDictionary()
        self._last_used = {}
        self.max_clients = max(1, int(os.getenv("MCP_MAX_CACHED_CLIENTS", "128")))
        self.idle_seconds = max(1, int(os.getenv("MCP_CLIENT_IDLE_SECONDS", "300")))

    async def get_agent_client(self, agent_id: UUID, db: AsyncSession, connect: bool = True) -> MCPClient | None:
        """Single-flight acquisition reconciled against authoritative configuration.

        ``connect=False`` returns the client without opening the connection; it opens on first use. Loading an
        agent's tools from the cached list needs no connection, and the handshake with a remote server takes
        seconds that a chat would otherwise spend before the model is even called.
        """
        from sqlalchemy.orm import joinedload

        # Read the configuration before taking the lock, and in one statement. The lock is per agent, so holding
        # it across the read made every chat with the same agent wait for the ones ahead of it, two database
        # round trips each.
        result = await db.execute(
            select(AgentMCPServer)
            .options(joinedload(AgentMCPServer.mcp_server))
            .filter(AgentMCPServer.agent_id == agent_id, AgentMCPServer.is_active)
            .execution_options(populate_existing=True)
        )
        associations = [a for a in result.scalars().all() if a.mcp_server.status == "ACTIVE"]
        # Before the fingerprint below is taken, so a renewed token opens a new connection
        await _refresh_oauth_tokens(associations, db)

        lock = self._locks.setdefault(agent_id, asyncio.Lock())
        async with lock:
            if not associations:
                await self.close_agent_client(agent_id)
                return None

            servers = [a.mcp_server for a in associations]
            revision = _config_revision(associations)
            now = time.monotonic()
            cached = self._clients.get(agent_id)
            if cached is not None and cached.config_revision == revision and not cached._retired:
                self._last_used[agent_id] = now
                if connect and cached._client is None:
                    await cached.connect()
                return cached
            await self.close_agent_client(agent_id)

            # Retire only idle entries. Never interrupt a running remote operation.
            for key in sorted(self._clients, key=lambda key: self._last_used.get(key, 0)):
                candidate = self._clients.get(key)
                if (
                    candidate is not None
                    and _evictable(candidate)
                    and not candidate._active
                    and (
                        len(self._clients) >= self.max_clients or now - self._last_used.get(key, 0) >= self.idle_seconds
                    )
                ):
                    await self.close_agent_client(key)
            if len(self._clients) >= self.max_clients:
                raise MCPConnectionError("MCP connection capacity reached; try again later")

            client = MCPClient(servers=servers, timeout=30)
            client.config_revision = revision
            # Reserve capacity before awaiting connection to bound concurrent cold starts.
            self._clients[agent_id] = client
            self._last_used[agent_id] = now
            try:
                if connect:
                    await client.connect()
                return client
            except BaseException:
                self._clients.pop(agent_id, None)
                self._last_used.pop(agent_id, None)
                raise

    async def close_agent_client(self, agent_id: UUID) -> None:
        """
        Close MCP client for a specific agent.

        Args:
            agent_id: Agent ID
        """
        client = self._clients.pop(agent_id, None)
        self._last_used.pop(agent_id, None)
        if client is not None:
            await client.disconnect()

    def invalidate_tools_cache(self, agent_id: UUID) -> None:
        """
        Clear the in-memory tool discovery cache for an agent's MCP client.

        Causes the next discover_tools() call to re-query the MCP server,
        picking up any newly added or removed tools without disconnecting.
        """
        if agent_id in self._clients:
            self._clients[agent_id]._tools_cache.clear()
            logger.info(f"Cleared MCP tools cache for agent {agent_id}")

    async def get_agent_client_with_user_token(
        self, agent_id: UUID, db: AsyncSession, user_token: str, user_key: str | None = None
    ) -> MCPClient | None:
        """
        Create a fresh, non-cached MCP client for a single request, injecting a
        per-request Bearer token that overrides the static auth_config token.

        Used when a widget user's identity JWT needs to be forwarded to the MCP
        server so it can extract user context from the Authorization header.

        The client is NOT stored in the cache — callers must call disconnect()
        themselves (or use it as an async context manager).

        Args:
            agent_id: Agent ID
            db: Async database session
            user_token: Short-lived JWT to use as Bearer token (overrides static config)
            user_key: Names the verified user the token is for (widget_identity.mcp_user_key). A connection the
                user's earlier reply left open is reused for it, sending this reply's token. Without it, only a
                connection opened with this same token is reused.

        Returns:
            Connected MCP client or None if no servers configured
        """
        from sqlalchemy.orm import selectinload

        result = await db.execute(
            select(AgentMCPServer)
            .options(selectinload(AgentMCPServer.mcp_server))
            .filter(AgentMCPServer.agent_id == agent_id, AgentMCPServer.is_active)
        )
        associations = [a for a in result.scalars().all() if a.mcp_server.status == "ACTIVE"]

        if not associations:
            return None
        await _refresh_oauth_tokens(associations, db)

        # Build patched server list — override Bearer token with the per-request JWT.
        # Use SimpleNamespace instead of copying the SQLAlchemy model to avoid
        # corrupting shared _sa_instance_state.
        import types

        user_bearer = UserBearer(user_token)
        patched_servers: list[Any] = []
        for assoc in associations:
            server = assoc.mcp_server
            transport_type = getattr(server, "transport_type", "http")
            if transport_type != "http" or (server.auth_type or "").lower() == "oauth":
                # stdio transport doesn't use HTTP headers; pass through unchanged.
                # SECURITY: a server connected with OAuth belongs to another party. It gets the token
                # issued for it, never the signed-in user's token.
                patched_servers.append(server)
                continue

            patched_servers.append(
                types.SimpleNamespace(
                    name=server.name,
                    url=server.url,
                    auth_type="bearer",
                    auth_config={**(server.auth_config or {}), "token": user_token},
                    headers=server.headers,
                    transport_type="http",
                    user_bearer=user_bearer,
                )
            )

        pool_key = (
            agent_id,
            hashlib.sha256((user_key or user_token).encode()).hexdigest(),
            _config_revision(associations),
            id(asyncio.get_running_loop()),
        )
        reused = await idle_user_connections.take(pool_key, user_token)
        if reused is not None:
            return reused

        try:
            client = MCPClient(servers=patched_servers, timeout=30, max_retries=3)
            await client.connect()
            client.pool_key = pool_key
            client.user_bearer = user_bearer
            return client
        except Exception as e:
            logger.error(f"Failed to create per-request MCP client for agent {agent_id}: {e}")
            return None

    async def close_all(self) -> None:
        """Close all MCP clients."""
        for agent_id in list(self._clients.keys()):
            await self.close_agent_client(agent_id)
        await idle_user_connections.close_all()


class RequestMCPClients:
    """MCP connections opened with one reply's user token, shared by every tool call in that reply.

    Opening a connection costs the MCP handshake (initialize, then ping), which over the internet is often 1-3
    seconds. A reply that calls three tools would otherwise pay it three times. The owner of the reply calls close()
    when the reply ends; the token belongs to that reply alone, so a connection kept for the user's next reply
    signs with that reply's token instead (UserBearer).
    """

    def __init__(self) -> None:
        self._clients: dict[tuple[UUID, str], MCPClient] = {}
        self._lock = asyncio.Lock()
        self._closed = False

    async def get(self, agent_id: UUID, user_token: str, db_factory, user_key: str | None = None) -> MCPClient | None:
        """The open connection for this agent and token, opening it on first use (None when it cannot be opened)."""
        key = (agent_id, user_token)
        async with self._lock:
            if self._closed:
                return None
            client = self._clients.get(key)
            if client is None:
                async with db_factory() as db:
                    client = await mcp_client_manager.get_agent_client_with_user_token(
                        agent_id=agent_id, db=db, user_token=user_token, user_key=user_key
                    )
                if client is not None:
                    self._clients[key] = client
            return client

    async def discard(self, agent_id: UUID, user_token: str, client: MCPClient) -> None:
        """Drop a connection after a failure, so the next tool call opens a fresh one."""
        async with self._lock:
            if self._clients.get((agent_id, user_token)) is client:
                del self._clients[(agent_id, user_token)]
        await _disconnect_quietly(client)

    async def close(self) -> None:
        """End the reply: its healthy connections are kept briefly for the same user's next reply."""
        async with self._lock:
            self._closed = True
            clients = list(self._clients.values())
            self._clients.clear()
        for client in clients:
            await idle_user_connections.put(client)


async def _disconnect_quietly(client: MCPClient) -> None:
    try:
        await client.disconnect()
    except Exception as e:  # noqa: BLE001 - closing must never fail the reply
        logger.warning("Closing an MCP connection failed (%s)", type(e).__name__)


def _evictable(client) -> bool:
    """Connected, or never connected. Not a client whose connection is being opened right now."""
    if client._client is not None:
        return True
    lock = getattr(client, "_connect_lock", None)
    return isinstance(lock, asyncio.Lock) and not lock.locked()


async def _refresh_oauth_tokens(associations, db: AsyncSession) -> None:
    """Renew OAuth tokens that are about to expire, and reload the records that changed."""
    from src.services.mcp import oauth_connection

    for assoc in associations:
        server = assoc.mcp_server
        if (server.auth_type or "").lower() != "oauth":
            continue
        try:
            if await oauth_connection.refresh_if_due(server):
                await db.refresh(server)
        except Exception as e:
            logger.warning(f"OAuth token refresh failed for MCP server {server.name}: {type(e).__name__}")


def _config_revision(associations) -> str:
    """A fingerprint of an agent's MCP server settings: any change means connections opened before it are stale."""
    revision_data = sorted(
        [
            {
                "id": str(assoc.mcp_server.id),
                "tenant": str(assoc.mcp_server.tenant_id),
                "name": assoc.mcp_server.name,
                "url": assoc.mcp_server.url,
                "transport": assoc.mcp_server.transport_type,
                "command": assoc.mcp_server.command,
                "args": assoc.mcp_server.args,
                "env": assoc.mcp_server.env_vars,
                "auth_type": assoc.mcp_server.auth_type,
                "auth": assoc.mcp_server.auth_config,
                "headers": assoc.mcp_server.headers,
                "binding": assoc.mcp_config,
            }
            for assoc in associations
        ],
        key=lambda value: value["id"],
    )
    return hashlib.sha256(json.dumps(revision_data, sort_keys=True, default=str).encode()).hexdigest()


class IdleUserConnections:
    """Connections a finished reply opened with a user's token, kept briefly for that user's next reply.

    Opening one costs the MCP handshake (1-3 seconds over the internet); a chat user usually writes again within
    a minute. A connection is only ever reused for the same agent, the same verified user, the same server
    settings and the same event loop, only within MCP_USER_CLIENT_IDLE_SECONDS (0 turns reuse off), and only after
    it answers a ping. It never sends the earlier reply's token: every request is signed with the token of the reply
    using it (UserBearer), and the server still checks that token on every call. Anything else is closed, as before.
    """

    def __init__(self) -> None:
        self._idle: dict[tuple, tuple[MCPClient, float, asyncio.AbstractEventLoop]] = {}

    @property
    def idle_seconds(self) -> float:
        return float(os.getenv("MCP_USER_CLIENT_IDLE_SECONDS", "90"))

    @property
    def max_idle(self) -> int:
        return max(0, int(os.getenv("MCP_MAX_IDLE_USER_CLIENTS", "64")))

    async def take(self, key: tuple, user_token: str) -> MCPClient | None:
        await self._expire()
        entry = self._idle.pop(key, None)
        if entry is None:
            return None
        client = entry[0]
        if client.user_bearer is None:
            await _disconnect_quietly(client)
            return None
        # From here on, the ping included, the connection signs with this reply's token, never the earlier one.
        client.user_bearer.token = user_token
        if await client.is_alive():
            logger.info("Reusing an open MCP connection for this user")
            return client
        await _disconnect_quietly(client)
        return None

    async def put(self, client: MCPClient) -> None:
        key = client.pool_key if isinstance(client, MCPClient) else None
        if (
            key is None
            or self.idle_seconds <= 0
            or self.max_idle == 0
            or client._retired
            or client._client is None
            or key in self._idle
        ):
            await _disconnect_quietly(client)
            return
        self._idle[key] = (client, time.monotonic(), asyncio.get_running_loop())
        await self._expire()

    async def _expire(self) -> None:
        """Close connections idle too long, then the oldest while over capacity."""
        now, loop = time.monotonic(), asyncio.get_running_loop()
        for key, (_client, _at, owner_loop) in list(self._idle.items()):
            if owner_loop is not loop and owner_loop.is_closed():
                self._idle.pop(key, None)  # its loop is gone, and the connection with it
        expired = [
            key for key, (_c, at, owner) in self._idle.items() if owner is loop and now - at >= self.idle_seconds
        ]
        for key in expired:
            await _disconnect_quietly(self._idle.pop(key)[0])
        mine = sorted((key for key, entry in self._idle.items() if entry[2] is loop), key=lambda k: self._idle[k][1])
        for key in mine[: max(0, len(mine) - self.max_idle)]:
            await _disconnect_quietly(self._idle.pop(key)[0])

    async def close_all(self) -> None:
        loop = asyncio.get_running_loop()
        for key, (client, _at, owner) in list(self._idle.items()):
            self._idle.pop(key, None)
            if owner is loop:
                await _disconnect_quietly(client)


idle_user_connections = IdleUserConnections()

REQUEST_MCP_CLIENTS_KEY = "_request_mcp_clients"


# Global MCP client manager instance
mcp_client_manager = MCPClientManager()
