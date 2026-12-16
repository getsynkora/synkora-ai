"""
Live Lab Controller — Agent execution observation endpoints.

Provides real-time and historical views of agent executions across all trigger sources.
"""

import asyncio
import json
import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.models import AccountRole
from src.models.agent import Agent
from src.models.tenant import Account
from src.services.agents.execution_registry import execution_registry

logger = logging.getLogger(__name__)

router = APIRouter()


async def _visible_agent_ids(account: Account, tenant_id: uuid.UUID, db: AsyncSession) -> set[str] | None:
    """
    Agents whose executions this account may watch; None means every agent of the tenant.

    An execution carries what users and customers wrote and every tool call. Like the conversation and Lens
    session routes, that is for tenant admins and the agent's creator: another member must not read here the
    conversations those routes refuse them.
    """
    from src.services.auth_service import AuthService

    if await AuthService.check_permission(db, account.id, tenant_id, AccountRole.ADMIN):
        return None
    result = await db.execute(select(Agent.id).where(Agent.tenant_id == tenant_id, Agent.created_by == account.id))
    return {str(agent_id) for agent_id in result.scalars().all()}


def _can_see(execution: dict, visible_agent_ids: set[str] | None) -> bool:
    return visible_agent_ids is None or str(execution.get("agent_id") or "") in visible_agent_ids


async def _get_visible_execution(execution_id: str, account: Account, tenant_id: uuid.UUID, db: AsyncSession) -> dict:
    """The execution, or 404 when it does not exist or belongs to an agent the caller may not watch."""
    data = await execution_registry.get_execution(tenant_id, execution_id)
    if not data or not _can_see(data, await _visible_agent_ids(account, tenant_id, db)):
        raise HTTPException(status_code=404, detail="Execution not found")
    return data


@router.get("/live-lab/executions")
async def list_executions(
    status: str = Query("all", pattern="^(all|active|recent)$"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    current_account: Account = Depends(get_current_account),
    db: AsyncSession = Depends(get_async_db),
):
    """List active and/or recent executions the caller may watch."""
    visible = await _visible_agent_ids(current_account, tenant_id, db)
    result = {}

    if status in ("all", "active"):
        active = await execution_registry.list_active(tenant_id)
        result["active"] = [e for e in active if _can_see(e, visible)]

    if status in ("all", "recent"):
        recent = await execution_registry.list_recent(tenant_id, limit=limit, offset=offset)
        result["recent"] = [e for e in recent if _can_see(e, visible)]

    return result


@router.get("/live-lab/executions/{execution_id}")
async def get_execution(
    execution_id: str,
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    current_account: Account = Depends(get_current_account),
    db: AsyncSession = Depends(get_async_db),
):
    """Get execution details including full event history."""
    data = await _get_visible_execution(execution_id, current_account, tenant_id, db)

    events = await execution_registry.get_events(execution_id)
    data["events"] = events
    return data


@router.get("/live-lab/executions/{execution_id}/stream")
async def stream_execution(
    execution_id: str,
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    current_account: Account = Depends(get_current_account),
    db: AsyncSession = Depends(get_async_db),
):
    """
    SSE stream for observing a specific execution in real-time.

    For running executions: polls Redis events and streams them as they arrive.
    For completed executions: replays all stored events then closes.
    """
    data = await _get_visible_execution(execution_id, current_account, tenant_id, db)

    async def event_stream():
        last_index = 0
        is_running = data.get("status") == "running"

        while True:
            events = await execution_registry.get_events(execution_id)
            new_events = events[last_index:]
            last_index = len(events)

            for event in new_events:
                yield f"data: {json.dumps(event)}\n\n"

            if not is_running:
                # Completed execution: replay all events and close
                yield f"data: {json.dumps({'type': 'stream_end'})}\n\n"
                return

            # Check if execution completed since we started
            current = await execution_registry.get_execution(tenant_id, execution_id)
            if not current or current.get("status") != "running":
                # Flush remaining events
                final_events = await execution_registry.get_events(execution_id)
                for event in final_events[last_index:]:
                    yield f"data: {json.dumps(event)}\n\n"
                yield f"data: {json.dumps({'type': 'stream_end'})}\n\n"
                return

            await asyncio.sleep(0.3)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
