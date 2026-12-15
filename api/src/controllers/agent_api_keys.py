"""
Agent API Keys Controller - Internal API for managing API keys.
"""

from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id, require_role
from src.models import Account, AccountRole
from src.models.agent import Agent
from src.models.agent_api_key import AgentApiKey
from src.models.agent_api_usage import AgentApiUsage
from src.schemas.agent_api import (
    ApiKeyListResponse,
    ApiKeyResponse,
    CreateApiKeyRequest,
    CreateApiKeyResponse,
    UpdateApiKeyRequest,
    UsageByEndpoint,
    UsageStats,
    UsageStatsResponse,
)
from src.services.agent_api.api_key_service import AgentApiKeyService, holds_operator_permissions
from src.services.tenant_provisioning_service import BROWSER_KEY_PERMISSIONS

router = APIRouter(prefix="/api/v1/agent-api-keys", tags=["Agent API Keys"])

# What a key restricted to browser origins may hold here: chat, in either spelling. "conversations" is a label
# the dashboard form always sends; no route accepts it, so it grants nothing.
_BROWSER_KEY_PERMISSIONS = BROWSER_KEY_PERMISSIONS | {"agent:chat", "conversations"}


def _refuse_broad_browser_key(permissions: list[str] | None, allowed_origins: list[str] | None) -> None:
    """A key with allowed_origins is meant to be shipped to browsers, where every end user can read it.

    The Origin header only binds browsers: anyone holding the key can call the API directly and forge it. So
    such a key may only chat. With read or write it would let any visitor list, read and delete every
    conversation of the agent.
    """
    if not allowed_origins:
        return
    too_broad = sorted(set(permissions or []) - _BROWSER_KEY_PERMISSIONS)
    if too_broad:
        raise HTTPException(
            status_code=400,
            detail=(
                f"A key for browsers (allowed_origins) can only chat; {too_broad} must stay on your server. "
                "Create a separate server-side key for those."
            ),
        )


@router.post("", response_model=CreateApiKeyResponse)
async def create_api_key(
    request: CreateApiKeyRequest,
    current_account: Account = Depends(get_current_account),
    tenant_id: UUID = Depends(get_current_tenant_id),
    db: AsyncSession = Depends(get_async_db),
    _: None = Depends(require_role(AccountRole.ADMIN)),
):
    """
    Create a new API key for agent integration.

    The full API key is only shown once at creation time.
    """
    # agent_id is required — the DB model has agent_id NOT NULL with FK to agents
    if not request.agent_id:
        raise HTTPException(status_code=422, detail="agent_id is required")

    _refuse_broad_browser_key(request.permissions, request.allowed_origins)

    # Verify the agent exists and belongs to this tenant
    result = await db.execute(
        select(Agent).filter(
            Agent.id == request.agent_id,
            Agent.tenant_id == tenant_id,
        )
    )
    agent = result.scalar_one_or_none()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")

    # Create API key
    api_key, plain_key = await AgentApiKeyService.create_api_key(
        db=db,
        agent_id=request.agent_id,
        tenant_id=tenant_id,
        name=request.key_name,
        permissions=request.permissions,
        rate_limit_per_minute=request.rate_limit_per_minute,
        rate_limit_per_hour=request.rate_limit_per_hour,
        rate_limit_per_day=request.rate_limit_per_day,
        allowed_ips=request.allowed_ips,
        allowed_origins=request.allowed_origins,
        expires_at=request.expires_at,
        # From the session, never from the request body
        created_by=current_account.id,
    )

    return CreateApiKeyResponse(
        id=api_key.id,
        key_name=api_key.key_name,
        api_key=plain_key,
        key_prefix=api_key.key_prefix,
        agent_id=api_key.agent_id,
        permissions=api_key.permissions,
        rate_limit_per_minute=api_key.rate_limit_per_minute,
        rate_limit_per_hour=api_key.rate_limit_per_hour,
        rate_limit_per_day=api_key.rate_limit_per_day,
        allowed_ips=api_key.allowed_ips,
        allowed_origins=api_key.allowed_origins,
        expires_at=api_key.expires_at,
        created_at=api_key.created_at,
    )


@router.get("", response_model=ApiKeyListResponse)
async def list_api_keys(
    agent_id: str | None = None,
    tenant_id: UUID = Depends(get_current_tenant_id),
    db: AsyncSession = Depends(get_async_db),
):
    """
    List all API keys for the tenant.

    Optionally filter by agent_id (UUID) or agent name.
    """
    query = select(AgentApiKey).filter(AgentApiKey.tenant_id == tenant_id, AgentApiKey.agent_id.is_not(None))

    if agent_id:
        # Try to parse as UUID first
        try:
            agent_uuid = UUID(agent_id)
            query = query.filter(AgentApiKey.agent_id == agent_uuid)
        except ValueError:
            # If not a UUID, treat as agent slug and look up the agent
            result = await db.execute(
                select(Agent).filter(
                    Agent.slug == agent_id,
                    Agent.tenant_id == tenant_id,
                )
            )
            agent = result.scalar_one_or_none()
            if agent:
                query = query.filter(AgentApiKey.agent_id == agent.id)
            else:
                # Agent not found, return empty list
                return ApiKeyListResponse(keys=[], total=0)

    result = await db.execute(query.order_by(AgentApiKey.created_at.desc()))
    api_keys = result.scalars().all()

    return ApiKeyListResponse(
        keys=[ApiKeyResponse.model_validate(key) for key in api_keys],
        total=len(api_keys),
    )


@router.get("/{key_id}", response_model=ApiKeyResponse)
async def get_api_key(
    key_id: UUID,
    tenant_id: UUID = Depends(get_current_tenant_id),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Get details of a specific API key.
    """
    result = await db.execute(
        select(AgentApiKey).filter(
            AgentApiKey.id == key_id,
            AgentApiKey.tenant_id == tenant_id,
            # platform keys are managed on the Platform keys page (owners and admins only)
            AgentApiKey.agent_id.is_not(None),
        )
    )
    api_key = result.scalar_one_or_none()

    if not api_key:
        raise HTTPException(status_code=404, detail="API key not found")

    return ApiKeyResponse.model_validate(api_key)


@router.put("/{key_id}", response_model=ApiKeyResponse)
async def update_api_key(
    key_id: UUID,
    request: UpdateApiKeyRequest,
    tenant_id: UUID = Depends(get_current_tenant_id),
    db: AsyncSession = Depends(get_async_db),
    _: None = Depends(require_role(AccountRole.ADMIN)),
):
    """
    Update an API key's settings.

    Note: The actual key value cannot be changed, only its settings.
    """
    result = await db.execute(
        select(AgentApiKey).filter(
            AgentApiKey.id == key_id,
            AgentApiKey.tenant_id == tenant_id,
            # platform keys are managed on the Platform keys page (owners and admins only)
            AgentApiKey.agent_id.is_not(None),
        )
    )
    api_key = result.scalar_one_or_none()

    if not api_key:
        raise HTTPException(status_code=404, detail="API key not found")

    # Keys with operator-only permissions (tenant management) are issued and managed only by a platform
    # operator. Regenerating or re-enabling one here would hand its powers to any member of the tenant.
    if holds_operator_permissions(api_key.permissions):
        raise HTTPException(status_code=403, detail="This key is managed by the platform operator")

    # Checked on the combination the key would end up with, so adding origins to a broad key, or permissions to
    # a browser key, is refused too. Other edits (rename, switch off, limits) stay possible on any key.
    if request.permissions is not None or request.allowed_origins is not None:
        _refuse_broad_browser_key(
            api_key.permissions if request.permissions is None else request.permissions,
            api_key.allowed_origins if request.allowed_origins is None else request.allowed_origins,
        )

    # Update fields
    if request.key_name is not None:
        api_key.key_name = request.key_name
    if request.is_active is not None:
        api_key.is_active = request.is_active
    if request.permissions is not None:
        api_key.permissions = request.permissions
    if request.rate_limit_per_minute is not None:
        api_key.rate_limit_per_minute = request.rate_limit_per_minute
    if request.rate_limit_per_hour is not None:
        api_key.rate_limit_per_hour = request.rate_limit_per_hour
    if request.rate_limit_per_day is not None:
        api_key.rate_limit_per_day = request.rate_limit_per_day
    if request.allowed_ips is not None:
        api_key.allowed_ips = request.allowed_ips
    if request.allowed_origins is not None:
        api_key.allowed_origins = request.allowed_origins
    if request.expires_at is not None:
        api_key.expires_at = request.expires_at

    api_key.updated_at = datetime.now(UTC)

    await db.commit()
    await db.refresh(api_key)

    return ApiKeyResponse.model_validate(api_key)


@router.delete("/{key_id}")
async def delete_api_key(
    key_id: UUID,
    tenant_id: UUID = Depends(get_current_tenant_id),
    db: AsyncSession = Depends(get_async_db),
    _: None = Depends(require_role(AccountRole.ADMIN)),
):
    """
    Delete an API key.

    This action cannot be undone.
    """
    result = await db.execute(
        select(AgentApiKey).filter(
            AgentApiKey.id == key_id,
            AgentApiKey.tenant_id == tenant_id,
            # platform keys are managed on the Platform keys page (owners and admins only)
            AgentApiKey.agent_id.is_not(None),
        )
    )
    api_key = result.scalar_one_or_none()

    if not api_key:
        raise HTTPException(status_code=404, detail="API key not found")

    # Keys with operator-only permissions (tenant management) are issued and managed only by a platform
    # operator. Regenerating or re-enabling one here would hand its powers to any member of the tenant.
    if holds_operator_permissions(api_key.permissions):
        raise HTTPException(status_code=403, detail="This key is managed by the platform operator")

    await db.delete(api_key)
    await db.commit()

    return {"message": "API key deleted successfully"}


@router.post("/{key_id}/regenerate", response_model=CreateApiKeyResponse)
async def regenerate_api_key(
    key_id: UUID,
    current_account: Account = Depends(get_current_account),
    tenant_id: UUID = Depends(get_current_tenant_id),
    db: AsyncSession = Depends(get_async_db),
    _: None = Depends(require_role(AccountRole.ADMIN)),
):
    """
    Regenerate an API key.

    This creates a new key value while preserving all settings.
    The old key is immediately invalidated.
    """
    result = await db.execute(
        select(AgentApiKey).filter(
            AgentApiKey.id == key_id,
            AgentApiKey.tenant_id == tenant_id,
            # platform keys are managed on the Platform keys page (owners and admins only)
            AgentApiKey.agent_id.is_not(None),
        )
    )
    api_key = result.scalar_one_or_none()

    if not api_key:
        raise HTTPException(status_code=404, detail="API key not found")

    # Keys with operator-only permissions (tenant management) are issued and managed only by a platform
    # operator. Regenerating or re-enabling one here would hand its powers to any member of the tenant.
    if holds_operator_permissions(api_key.permissions):
        raise HTTPException(status_code=403, detail="This key is managed by the platform operator")

    # Regenerate key by generating new key and updating
    plain_key, hashed_key = AgentApiKeyService.generate_api_key()
    api_key.api_key = hashed_key
    api_key.key_prefix = plain_key[:20]  # Must match the 20-char prefix used in validation
    # The new secret is known to whoever regenerated it, no longer to the original creator
    api_key.created_by = current_account.id
    api_key.updated_at = datetime.now(UTC)
    await db.commit()
    await db.refresh(api_key)

    new_key = api_key

    return CreateApiKeyResponse(
        id=new_key.id,
        key_name=new_key.key_name,
        api_key=plain_key,
        key_prefix=new_key.key_prefix,
        agent_id=new_key.agent_id,
        permissions=new_key.permissions,
        rate_limit_per_minute=new_key.rate_limit_per_minute,
        rate_limit_per_hour=new_key.rate_limit_per_hour,
        rate_limit_per_day=new_key.rate_limit_per_day,
        allowed_ips=new_key.allowed_ips,
        allowed_origins=new_key.allowed_origins,
        expires_at=new_key.expires_at,
        created_at=new_key.created_at,
    )


@router.get("/{key_id}/usage", response_model=UsageStatsResponse)
async def get_api_key_usage(
    key_id: UUID,
    days: int = 30,
    tenant_id: UUID = Depends(get_current_tenant_id),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Get usage statistics for an API key.

    Returns overall stats and breakdown by endpoint.
    """
    # Verify API key exists and belongs to tenant
    result = await db.execute(
        select(AgentApiKey).filter(
            AgentApiKey.id == key_id,
            AgentApiKey.tenant_id == tenant_id,
            # platform keys are managed on the Platform keys page (owners and admins only)
            AgentApiKey.agent_id.is_not(None),
        )
    )
    api_key = result.scalar_one_or_none()

    if not api_key:
        raise HTTPException(status_code=404, detail="API key not found")

    # Calculate date range
    from datetime import timedelta

    end_date = datetime.now(UTC)
    start_date = end_date - timedelta(days=days)

    # Get overall stats
    stats_result = await db.execute(
        select(
            func.count(AgentApiUsage.id).label("total_requests"),
            func.sum(AgentApiUsage.tokens_used).label("total_tokens"),
        ).filter(
            AgentApiUsage.api_key_id == key_id,
            AgentApiUsage.created_at >= start_date,
            AgentApiUsage.created_at <= end_date,
        )
    )
    stats = stats_result.first()

    overall = UsageStats(
        total_requests=stats.total_requests or 0,
        total_tokens=stats.total_tokens or 0,
        total_cost=0.0,  # Cost tracking not implemented in AgentApiUsage model
        period_start=start_date,
        period_end=end_date,
    )

    # Get stats by endpoint
    endpoint_result = await db.execute(
        select(
            AgentApiUsage.endpoint,
            func.count(AgentApiUsage.id).label("requests"),
            func.avg(AgentApiUsage.response_time_ms).label("avg_response_time"),
            func.sum(case((AgentApiUsage.status_code >= 400, 1), else_=0)).label("errors"),
        )
        .filter(
            AgentApiUsage.api_key_id == key_id,
            AgentApiUsage.created_at >= start_date,
            AgentApiUsage.created_at <= end_date,
        )
        .group_by(AgentApiUsage.endpoint)
    )
    endpoint_stats = endpoint_result.all()

    by_endpoint = []
    for row in endpoint_stats:
        error_rate = float(row.errors) / float(row.requests) if row.requests > 0 else 0.0
        by_endpoint.append(
            UsageByEndpoint(
                endpoint=row.endpoint,
                requests=row.requests,
                avg_response_time_ms=float(row.avg_response_time or 0),
                error_rate=error_rate,
            )
        )

    return UsageStatsResponse(overall=overall, by_endpoint=by_endpoint)
