"""
Agent Compute Controller.

Provides CRUD endpoints for assigning and managing compute targets
(isolated platform workspace or remote SSH server) for agents.

Routes are prefixed with /api/v1/agents/{agent_id}/compute.
"""

import asyncio
import logging
import time
import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel as PydanticModel
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_tenant_id, require_role
from src.models import AccountRole
from src.models.agent import Agent
from src.models.agent_compute import AgentCompute, ComputeStatus, ComputeType

logger = logging.getLogger(__name__)

router = APIRouter()


# ---------------------------------------------------------------------------
# Request / Response schemas
# ---------------------------------------------------------------------------


class ComputeAssignRequest(PydanticModel):
    """Body for POST /agents/{id}/compute."""

    compute_type: str = Field(
        default="platform_managed",
        description="Compute type: 'platform_managed' (default) or 'remote_server'; legacy 'local' uses isolation",
    )
    remote_host: str | None = Field(
        default=None,
        description="Hostname or IP of the remote server",
    )
    remote_port: int | None = Field(
        default=22,
        ge=1,
        le=65535,
        description="SSH port (default 22)",
    )
    remote_user: str | None = Field(
        default="root",
        description="SSH username",
    )
    remote_auth_type: str | None = Field(
        default="key",
        description="SSH auth method: 'key' (private key) or 'password'",
    )
    remote_credentials: str | None = Field(
        default=None,
        description=("SSH private key (PEM format) or password. Stored encrypted at rest. Send only on create/update."),
    )
    remote_base_path: str | None = Field(
        default="/tmp/agent_workspace",
        description="Working directory on the remote host",
    )
    timeout_seconds: int = Field(
        default=300,
        ge=10,
        le=3600,
        description="Per-command timeout in seconds",
    )
    max_output_chars: int = Field(
        default=8000,
        ge=1000,
        le=100000,
        description="Max stdout characters returned per command",
    )
    allowed_commands_override: list[str] | None = Field(
        default=None,
        description=(
            "Restrict to these command names only (e.g. ['git', 'ls', 'cat']). "
            "Null = use the global SAFE_COMMANDS default."
        ),
    )


class ComputeUpdateRequest(PydanticModel):
    """Body for PUT /agents/{id}/compute — all fields optional."""

    remote_host: str | None = None
    remote_port: int | None = Field(default=None, ge=1, le=65535)
    remote_user: str | None = None
    remote_auth_type: str | None = None
    remote_credentials: str | None = Field(
        default=None,
        description="Provide only when updating credentials",
    )
    remote_base_path: str | None = None
    timeout_seconds: int | None = Field(default=None, ge=10, le=3600)
    max_output_chars: int | None = Field(default=None, ge=1000, le=100000)
    allowed_commands_override: list[str] | None = None
    reset_host_key: bool | None = Field(
        default=None,
        description="Forget the pinned SSH host key (use after the server was legitimately re-keyed)",
    )


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get("/{agent_id}/compute")
async def get_compute(
    agent_id: uuid.UUID,
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    db: AsyncSession = Depends(get_async_db),
):
    """Get the compute configuration for an agent."""
    await _get_agent_or_404(agent_id, tenant_id, db)

    result = await db.execute(select(AgentCompute).where(AgentCompute.agent_id == agent_id))
    compute = result.scalar_one_or_none()

    if compute is None:
        return {
            "configured": False,
            "compute_type": "platform_managed",
            "message": "Agent uses an isolated platform workspace",
        }

    return _serialize(compute)


@router.post("/{agent_id}/compute", status_code=status.HTTP_201_CREATED)
async def assign_compute(
    agent_id: uuid.UUID,
    body: ComputeAssignRequest,
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    db: AsyncSession = Depends(get_async_db),
    _: None = Depends(require_role(AccountRole.ADMIN)),
):
    """
    Assign or replace the compute target for an agent.

    - Use compute_type='platform_managed' for an isolated platform workspace.
      Legacy 'local' configurations use the same isolated backend.
    - Use compute_type='remote_server' and provide SSH credentials to route
      command and file-system tools to a remote host.
    """
    await _get_agent_or_404(agent_id, tenant_id, db)

    # Validate compute_type
    try:
        ComputeType(body.compute_type)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid compute_type '{body.compute_type}'. Use 'platform_managed', 'remote_server', or 'local'.",
        )

    # Validate remote fields when type is remote_server
    if body.compute_type == ComputeType.REMOTE_SERVER.value and not body.remote_host:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="remote_host is required when compute_type is 'remote_server'",
        )
    if body.compute_type == ComputeType.REMOTE_SERVER.value:
        await _validate_remote_target(body.remote_host, body.remote_port)

    # platform_managed requires no extra fields — the platform handles everything
    # based on the tenant's TenantComputeConfig (see /api/v1/tenant/compute-config)

    # Remove existing compute record if any
    existing_result = await db.execute(select(AgentCompute).where(AgentCompute.agent_id == agent_id))
    existing = existing_result.scalar_one_or_none()
    if existing:
        await db.delete(existing)
        await db.flush()

    compute = AgentCompute(
        agent_id=agent_id,
        tenant_id=tenant_id,
        compute_type=body.compute_type,
        status=ComputeStatus.ACTIVE,
        remote_host=body.remote_host,
        remote_port=body.remote_port,
        remote_user=body.remote_user,
        remote_auth_type=body.remote_auth_type,
        remote_base_path=body.remote_base_path,
        timeout_seconds=body.timeout_seconds,
        max_output_chars=body.max_output_chars,
        allowed_commands_override=body.allowed_commands_override,
    )

    if body.remote_credentials:
        compute.set_credentials(body.remote_credentials)

    db.add(compute)
    await db.commit()
    await db.refresh(compute)

    logger.info(f"Compute assigned to agent {agent_id}: type={body.compute_type}")
    return _serialize(compute)


@router.put("/{agent_id}/compute")
async def update_compute(
    agent_id: uuid.UUID,
    body: ComputeUpdateRequest,
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    db: AsyncSession = Depends(get_async_db),
    _: None = Depends(require_role(AccountRole.ADMIN)),
):
    """Update compute configuration fields for an agent."""
    await _get_agent_or_404(agent_id, tenant_id, db)

    result = await db.execute(select(AgentCompute).where(AgentCompute.agent_id == agent_id))
    compute = result.scalar_one_or_none()
    if compute is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No compute assigned to this agent. Use POST to assign one first.",
        )

    update_data = body.model_dump(exclude_none=True)
    credentials = update_data.pop("remote_credentials", None)
    reset_host_key = bool(update_data.pop("reset_host_key", False))

    new_host = update_data.get("remote_host", compute.remote_host)
    new_port = update_data.get("remote_port", compute.remote_port)
    target_changed = (new_host, new_port) != (compute.remote_host, compute.remote_port)
    if compute.compute_type == ComputeType.REMOTE_SERVER.value and (target_changed or "remote_host" in update_data):
        await _validate_remote_target(new_host, new_port)

    for field, value in update_data.items():
        setattr(compute, field, value)

    # The pinned host key lives with the encrypted credentials: keep it across credential
    # rotation, drop it when the target changes or a reset is requested.
    from src.services.compute.remote_backend import pack_ssh_credentials, unpack_ssh_credentials

    old_credential, pinned_host_key = unpack_ssh_credentials(compute.get_credentials())
    if target_changed or reset_host_key:
        pinned_host_key = None
    if credentials or target_changed or reset_host_key:
        new_credential = credentials or old_credential
        if pinned_host_key:
            compute.set_credentials(pack_ssh_credentials(new_credential, pinned_host_key))
        elif new_credential:
            compute.set_credentials(new_credential)
        else:
            compute.remote_credentials_encrypted = None

    compute.updated_at = datetime.now(UTC)
    await db.commit()
    await db.refresh(compute)

    return _serialize(compute)


@router.delete("/{agent_id}/compute", status_code=status.HTTP_204_NO_CONTENT)
async def remove_compute(
    agent_id: uuid.UUID,
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    db: AsyncSession = Depends(get_async_db),
    _: None = Depends(require_role(AccountRole.ADMIN)),
):
    """
    Remove the compute assignment for an agent.

    The agent will revert to the default isolated platform workspace.
    """
    await _get_agent_or_404(agent_id, tenant_id, db)

    result = await db.execute(select(AgentCompute).where(AgentCompute.agent_id == agent_id))
    compute = result.scalar_one_or_none()
    if compute:
        await db.delete(compute)
        await db.commit()
        logger.info(f"Compute removed from agent {agent_id}")


@router.post("/{agent_id}/compute/test")
async def test_compute(
    agent_id: uuid.UUID,
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    db: AsyncSession = Depends(get_async_db),
    _: None = Depends(require_role(AccountRole.ADMIN)),
):
    """
    Test connectivity to the assigned compute target.

    Runs `echo hello` in the configured isolated platform or remote SSH backend.
    Updates `last_connected_at` and `status` in the DB based on the result.
    """
    await _get_agent_or_404(agent_id, tenant_id, db)

    from src.services.compute.resolver import build_compute_session_for_agent

    try:
        session = await build_compute_session_for_agent(str(agent_id), db, tenant_id=tenant_id)
    except Exception as e:
        logger.warning(f"Compute test for agent {agent_id} could not build a session: {e}")
        session = None

    if session is None:
        return {
            "success": False,
            "message": "Isolated compute is unavailable",
            "output": "",
            "error": "",
            "latency_ms": 0,
        }

    t0 = time.monotonic()
    try:
        result = await session.exec_command(["echo", "hello"])
    except Exception as e:
        logger.warning(f"Compute test for agent {agent_id} failed: {e}")
        result = {"success": False, "output": "", "error": ""}
    finally:
        await session.close()
    latency_ms = round((time.monotonic() - t0) * 1000)
    if not result["success"]:
        # Never echo transport errors: they turn this endpoint into a host/port probe.
        logger.info(f"Compute test for agent {agent_id} failed: {result.get('error', '')!r}")

    # Persist connection status
    r = await db.execute(select(AgentCompute).where(AgentCompute.agent_id == agent_id))
    compute = r.scalar_one_or_none()
    if compute:
        if result["success"]:
            compute.last_connected_at = datetime.now(UTC)
            compute.status = ComputeStatus.ACTIVE
            compute.error_message = None
        else:
            compute.status = ComputeStatus.ERROR
            compute.error_message = "Connection failed"
        await db.commit()

    return {
        "success": result["success"],
        "message": "Connection successful" if result["success"] else "Connection failed",
        "output": result.get("output", "") if result["success"] else "",
        "error": "" if result["success"] else "Connection failed",
        "latency_ms": latency_ms if result["success"] else 0,
    }


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------


def _serialize(compute: AgentCompute) -> dict:
    """to_dict plus credential/pin flags derived from the encrypted credential envelope."""
    from src.services.compute.remote_backend import unpack_ssh_credentials

    data = {**compute.to_dict(), "configured": True}
    try:
        credential, host_key = unpack_ssh_credentials(compute.get_credentials())
        data["has_credentials"] = bool(credential)
        data["host_key_pinned"] = bool(host_key)
    except Exception:
        data["host_key_pinned"] = False
    return data


async def _validate_remote_target(host: str | None, port: int | None) -> None:
    """Reject SSH targets on private/metadata/platform addresses without revealing what resolved."""
    from src.services.security.url_validator import check_network_target

    error = await asyncio.get_event_loop().run_in_executor(None, check_network_target, host or "", port or 22)
    if error:
        logger.warning(f"Rejected compute remote target {host!r}:{port}: {error}")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="remote_host is not an allowed target")


async def _get_agent_or_404(
    agent_id: uuid.UUID,
    tenant_id: uuid.UUID,
    db: AsyncSession,
) -> Agent:
    result = await db.execute(
        select(Agent).where(
            Agent.id == agent_id,
            Agent.tenant_id == tenant_id,
        )
    )
    agent = result.scalar_one_or_none()
    if agent is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found")
    return agent
