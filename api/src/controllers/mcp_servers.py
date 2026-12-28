"""
MCP Server Management Controller
Handles CRUD operations for MCP servers using database
"""

import logging
import uuid

logger = logging.getLogger(__name__)

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id, require_role
from src.models import Account, AccountRole
from src.models.mcp_server import MCPServer

router = APIRouter(prefix="/api/v1/mcp", tags=["mcp"])


def _validate_transport(transport_type: str, url: str | None) -> None:
    if transport_type != "http":
        raise HTTPException(
            status_code=400,
            detail="Deploy command-based MCP servers in an isolated runner and configure an HTTP endpoint.",
        )
    from src.services.mcp.http_transport import validate_mcp_url

    try:
        validate_mcp_url(url or "")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class CreateMCPServerRequest(BaseModel):
    name: str
    url: str | None = None
    description: str
    transport_type: str = "http"  # "http" or "stdio"
    command: str | None = None
    args: list[str] | None = None
    env_vars: dict | None = None
    server_type: str = "http"
    auth_type: str = "none"
    auth_config: dict | None = None
    headers: dict | None = None
    capabilities: dict | None = None
    server_metadata: dict | None = None


class UpdateMCPServerRequest(BaseModel):
    name: str | None = None
    url: str | None = None
    description: str | None = None
    transport_type: str | None = None
    command: str | None = None
    args: list[str] | None = None
    env_vars: dict | None = None
    server_type: str | None = None
    auth_type: str | None = None
    auth_config: dict | None = None
    headers: dict | None = None
    capabilities: dict | None = None
    server_metadata: dict | None = None
    status: str | None = None


@router.get("/servers")
async def list_mcp_servers(
    status: str | None = None,
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    db: AsyncSession = Depends(get_async_db),
):
    """List all MCP servers"""
    try:
        query = select(MCPServer).filter(MCPServer.tenant_id == tenant_id)

        if status:
            query = query.filter(MCPServer.status == status)

        result = await db.execute(query)
        servers = result.scalars().all()

        return {"success": True, "data": {"servers": [server.to_dict() for server in servers], "total": len(servers)}}
    except Exception as e:
        logger.error("Failed to list MCP servers: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/servers/{server_id}")
async def get_mcp_server(
    server_id: str,
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    db: AsyncSession = Depends(get_async_db),
):
    """Get a specific MCP server"""
    try:
        result = await db.execute(
            select(MCPServer).filter(MCPServer.id == uuid.UUID(server_id), MCPServer.tenant_id == tenant_id)
        )
        server = result.scalar_one_or_none()

        if not server:
            raise HTTPException(status_code=404, detail="MCP server not found")

        return {"success": True, "data": server.to_dict()}
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid server ID format")
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to get MCP server: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/servers")
async def create_mcp_server(
    request: CreateMCPServerRequest,
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    db: AsyncSession = Depends(get_async_db),
    _: None = Depends(require_role(AccountRole.ADMIN)),
):
    """Create a new MCP server"""
    try:
        _validate_transport(request.transport_type, request.url)
        # Validate based on transport type
        if request.transport_type == "stdio":
            if not request.command:
                raise HTTPException(status_code=400, detail="Command is required for stdio transport")
        else:  # http
            if not request.url:
                raise HTTPException(status_code=400, detail="URL is required for HTTP transport")

        # Validate transport type
        if request.transport_type not in ["http", "stdio"]:
            raise HTTPException(status_code=400, detail="Transport type must be 'http' or 'stdio'")

        # Create new server — sensitive fields set via properties after construction
        # so that Fernet encryption is applied before the first db.add().
        new_server = MCPServer(
            tenant_id=tenant_id,
            name=request.name,
            url=request.url,
            description=request.description,
            transport_type=request.transport_type,
            command=request.command,
            args=request.args,
            server_type=request.server_type,
            auth_type=request.auth_type,
            capabilities=request.capabilities,
            server_metadata=request.server_metadata or {},
            status="ACTIVE",
        )
        new_server.auth_config = request.auth_config
        new_server.env_vars = request.env_vars
        new_server.headers = request.headers

        db.add(new_server)
        await db.commit()
        await db.refresh(new_server)

        return {"success": True, "message": "MCP server created successfully", "data": new_server.to_dict()}
    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        logger.error("Failed to create MCP server: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.put("/servers/{server_id}")
async def update_mcp_server(
    server_id: str,
    request: UpdateMCPServerRequest,
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    db: AsyncSession = Depends(get_async_db),
    _: None = Depends(require_role(AccountRole.ADMIN)),
):
    """Update an MCP server"""
    try:
        result = await db.execute(
            select(MCPServer).filter(MCPServer.id == uuid.UUID(server_id), MCPServer.tenant_id == tenant_id)
        )
        server = result.scalar_one_or_none()

        if not server:
            raise HTTPException(status_code=404, detail="MCP server not found")

        # Get update data
        update_data = request.model_dump(exclude_unset=True)
        _validate_transport(
            update_data.get("transport_type", server.transport_type), update_data.get("url", server.url)
        )

        # Validate transport type if being updated
        if "transport_type" in update_data:
            new_transport_type = update_data["transport_type"]
            if new_transport_type not in ["http", "stdio"]:
                raise HTTPException(status_code=400, detail="Transport type must be 'http' or 'stdio'")

            # Validate required fields for new transport type
            if new_transport_type == "stdio":
                command = update_data.get("command", server.command)
                if not command:
                    raise HTTPException(status_code=400, detail="Command is required for stdio transport")
            else:  # http
                url = update_data.get("url", server.url)
                if not url:
                    raise HTTPException(status_code=400, detail="URL is required for HTTP transport")

        # Update fields — only allow known safe attributes
        updatable = {
            "name",
            "url",
            "description",
            "transport_type",
            "command",
            "args",
            "env",
            "headers",
            "config",
            "status",
        }
        for key, value in update_data.items():
            if key in updatable:
                setattr(server, key, value)

        await db.commit()
        await db.refresh(server)

        return {"success": True, "message": "MCP server updated successfully", "data": server.to_dict()}
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid server ID format")
    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        logger.error("Failed to update MCP server: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.delete("/servers/{server_id}")
async def delete_mcp_server(
    server_id: str,
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    db: AsyncSession = Depends(get_async_db),
    _: None = Depends(require_role(AccountRole.ADMIN)),
):
    """Delete an MCP server"""
    try:
        result = await db.execute(
            select(MCPServer).filter(MCPServer.id == uuid.UUID(server_id), MCPServer.tenant_id == tenant_id)
        )
        server = result.scalar_one_or_none()

        if not server:
            raise HTTPException(status_code=404, detail="MCP server not found")

        await db.delete(server)
        await db.commit()

        return {"success": True, "message": "MCP server deleted successfully"}
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid server ID format")
    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        logger.error("Failed to delete MCP server: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/servers/{server_id}/test")
async def test_mcp_server(
    server_id: str,
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    db: AsyncSession = Depends(get_async_db),
):
    """Test connection to an MCP server"""
    try:
        result = await db.execute(
            select(MCPServer).filter(MCPServer.id == uuid.UUID(server_id), MCPServer.tenant_id == tenant_id)
        )
        server = result.scalar_one_or_none()

        if not server:
            raise HTTPException(status_code=404, detail="MCP server not found")

        import asyncio
        import time

        from src.services.mcp import oauth_connection
        from src.services.mcp.mcp_client import MCPClient, MCPClientError

        if await oauth_connection.refresh_if_due(server):
            await db.refresh(server)
        client = MCPClient([server])
        started = time.perf_counter()
        try:
            async with asyncio.timeout(30):
                async with client:
                    tools = await client.discover_tools(force_refresh=True)
        except (MCPClientError, TimeoutError):
            raise HTTPException(status_code=502, detail="MCP connection or tool discovery failed") from None

        return {
            "success": True,
            "message": "MCP server connection test successful",
            "data": {
                "server_id": str(server.id),
                "server_name": server.name,
                "status": "connected",
                "response_time_ms": round((time.perf_counter() - started) * 1000, 2),
                "tools_count": len(tools),
            },
        }
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid server ID format")
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to test MCP server: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


# ── OAuth sign-in for a remote MCP server ────────────────────────────────────


class CompleteOAuthRequest(BaseModel):
    state: str
    code: str


async def _oauth_redirect_uri(db: AsyncSession, tenant_id: uuid.UUID) -> str:
    """Where the provider sends the person back: a console page, which then calls /oauth/complete."""
    from src.utils.config_helper import get_app_base_url

    return f"{(await get_app_base_url(db, tenant_id)).rstrip('/')}/mcp-servers/oauth/callback"


async def _own_server(db: AsyncSession, server_id: str, tenant_id: uuid.UUID) -> MCPServer:
    try:
        server_uuid = uuid.UUID(server_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid server ID format") from None
    result = await db.execute(select(MCPServer).filter(MCPServer.id == server_uuid, MCPServer.tenant_id == tenant_id))
    server = result.scalar_one_or_none()
    if not server:
        raise HTTPException(status_code=404, detail="MCP server not found")
    return server


@router.post("/servers/{server_id}/oauth/start")
async def start_mcp_oauth(
    server_id: str,
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    account: Account = Depends(get_current_account),
    db: AsyncSession = Depends(get_async_db),
    _: None = Depends(require_role(AccountRole.ADMIN)),
):
    """Begin signing in to an OAuth-protected MCP server. Returns the address to open."""
    from src.services.mcp import oauth_connection

    server = await _own_server(db, server_id, tenant_id)
    try:
        url = await oauth_connection.start(
            db, server, account_id=account.id, redirect_uri=await _oauth_redirect_uri(db, tenant_id)
        )
    except oauth_connection.MCPOAuthError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"success": True, "data": {"authorization_url": url}}


@router.post("/oauth/complete")
async def complete_mcp_oauth(
    request: CompleteOAuthRequest,
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    account: Account = Depends(get_current_account),
    db: AsyncSession = Depends(get_async_db),
    _: None = Depends(require_role(AccountRole.ADMIN)),
):
    """Finish the sign-in. Only the account that started it, in the same workspace, can finish it."""
    from src.services.mcp import oauth_connection

    try:
        server = await oauth_connection.complete(
            db, state=request.state, code=request.code, tenant_id=tenant_id, account_id=account.id
        )
    except oauth_connection.MCPOAuthError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"success": True, "message": "MCP server connected", "data": server.to_dict()}


@router.post("/servers/{server_id}/oauth/disconnect")
async def disconnect_mcp_oauth(
    server_id: str,
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    db: AsyncSession = Depends(get_async_db),
    _: None = Depends(require_role(AccountRole.ADMIN)),
):
    """Forget the stored tokens for an OAuth-protected MCP server."""
    from src.services.mcp import oauth_connection

    server = await _own_server(db, server_id, tenant_id)
    await oauth_connection.disconnect(db, server)
    return {"success": True, "message": "MCP server disconnected", "data": server.to_dict()}
