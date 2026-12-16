"""Discount code endpoints for agent pricing."""

import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id, require_role
from src.models import AccountRole
from src.models.agent import Agent
from src.models.agent_discount_code import AgentDiscountCode, DiscountType
from src.models.agent_pricing import AgentPricing
from src.services.billing.discount_code_service import DiscountCodeService

logger = logging.getLogger(__name__)

router = APIRouter()  # Auth: prefix /api/v1/agents
public_router = APIRouter()  # Public: no prefix


MAX_FLAT_DISCOUNT_CREDITS = Decimal("99999999.99")  # the column is Numeric(10, 2)
MAX_VALIDITY = timedelta(days=5 * 365)


def _parse_dt(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


class CreateDiscountCodeRequest(BaseModel):
    code: str = Field(..., min_length=1, max_length=50)
    discount_type: DiscountType
    # Never negative (a negative discount would raise the price); a percentage is at most 100.
    discount_value: Decimal = Field(..., ge=0, le=MAX_FLAT_DISCOUNT_CREDITS)
    max_uses: int | None = Field(None, ge=1, le=1_000_000_000)
    valid_from: str | None = None  # ISO datetime string
    valid_until: str | None = None

    @model_validator(mode="after")
    def _check_bounds(self):
        if not self.code.strip():
            raise ValueError("code must not be blank")
        if self.discount_type == DiscountType.PERCENTAGE and self.discount_value > 100:
            raise ValueError("A percentage discount must be between 0 and 100")
        try:
            valid_from = _parse_dt(self.valid_from) if self.valid_from else None
            valid_until = _parse_dt(self.valid_until) if self.valid_until else None
        except (ValueError, OverflowError) as e:
            raise ValueError("valid_from and valid_until must be ISO 8601 date-times") from e
        now = datetime.now(UTC)
        if valid_until is not None:
            if valid_until <= now:
                raise ValueError("valid_until must be in the future")
            if valid_from is not None and valid_until <= valid_from:
                raise ValueError("valid_until must be after valid_from")
        for value in (valid_from, valid_until):
            if value is not None and abs(value - now) > MAX_VALIDITY:
                raise ValueError("valid_from and valid_until must be within 5 years of now")
        return self


class ValidateDiscountRequest(BaseModel):
    code: str
    agent_pricing_id: UUID


# The code strings are worth money: only the role that creates and deletes them may list them
@router.get("/{agent_slug}/discount-codes", dependencies=[Depends(require_role(AccountRole.ADMIN))])
async def list_discount_codes(
    agent_slug: str,
    db: AsyncSession = Depends(get_async_db),
    account=Depends(get_current_account),
    tenant_id: UUID = Depends(get_current_tenant_id),
):
    """List discount codes for an agent."""
    agent_result = await db.execute(select(Agent).where(Agent.slug == agent_slug, Agent.tenant_id == tenant_id))
    agent = agent_result.scalar_one_or_none()
    if agent is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found")

    pricing_result = await db.execute(select(AgentPricing).where(AgentPricing.agent_id == agent.id))
    pricing = pricing_result.scalar_one_or_none()
    if pricing is None:
        return {"codes": []}

    codes_result = await db.execute(select(AgentDiscountCode).where(AgentDiscountCode.agent_pricing_id == pricing.id))
    codes = codes_result.scalars().all()
    return {"codes": [c.__dict__ for c in codes]}


@router.post("/{agent_slug}/discount-codes")
async def create_discount_code(
    agent_slug: str,
    body: CreateDiscountCodeRequest,
    db: AsyncSession = Depends(get_async_db),
    account=Depends(get_current_account),
    tenant_id: UUID = Depends(get_current_tenant_id),
    _: None = Depends(require_role(AccountRole.ADMIN)),
):
    """Create a discount code for an agent (workspace admins only)."""
    agent_result = await db.execute(select(Agent).where(Agent.slug == agent_slug, Agent.tenant_id == tenant_id))
    agent = agent_result.scalar_one_or_none()
    if agent is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found")

    pricing_result = await db.execute(select(AgentPricing).where(AgentPricing.agent_id == agent.id))
    pricing = pricing_result.scalar_one_or_none()
    if pricing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent has no pricing configuration")

    valid_from = _parse_dt(body.valid_from) if body.valid_from else None
    valid_until = _parse_dt(body.valid_until) if body.valid_until else None

    try:
        code = await DiscountCodeService.create_code(
            agent_pricing_id=pricing.id,
            tenant_id=tenant_id,
            code=body.code,
            discount_type=body.discount_type,
            discount_value=body.discount_value,
            db=db,
            max_uses=body.max_uses,
            valid_from=valid_from,
            valid_until=valid_until,
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    return {"code": code.__dict__}


@router.delete("/{agent_slug}/discount-codes/{code_id}")
async def delete_discount_code(
    agent_slug: str,
    code_id: UUID,
    db: AsyncSession = Depends(get_async_db),
    account=Depends(get_current_account),
    tenant_id: UUID = Depends(get_current_tenant_id),
    _: None = Depends(require_role(AccountRole.ADMIN)),
):
    """Deactivate a discount code (workspace admins only)."""
    # The code must belong to this agent, and the agent to the caller's workspace.
    result = await db.execute(
        select(AgentDiscountCode)
        .join(AgentPricing, AgentPricing.id == AgentDiscountCode.agent_pricing_id)
        .join(Agent, Agent.id == AgentPricing.agent_id)
        .where(
            AgentDiscountCode.id == code_id,
            AgentDiscountCode.tenant_id == tenant_id,
            Agent.slug == agent_slug,
            Agent.tenant_id == tenant_id,
        )
    )
    code = result.scalar_one_or_none()
    if code is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Discount code not found")

    code.is_active = False
    await db.commit()
    return {"deleted": True}


@public_router.post("/api/public/discount-codes/validate")
async def validate_discount_code(body: ValidateDiscountRequest, db: AsyncSession = Depends(get_async_db)):
    """Validate a discount code publicly."""
    discount = await DiscountCodeService.validate_code(body.code, body.agent_pricing_id, db)
    if discount is None:
        return {"valid": False}
    return {
        "valid": True,
        "discount_type": discount.discount_type,
        "discount_value": float(discount.discount_value),
    }
