"""
Chat Billing Service - Validates billing requirements for chat and conversation operations.

This service provides a clean interface for controllers to validate billing requirements
before processing chat messages or creating conversations.
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.services.billing.credit_service import CreditService
from src.services.billing.credit_utils import get_chat_action_type
from src.services.billing.plan_restriction_service import (
    ConversationLimitExceededError,
    MessageLimitExceededError,
    PlanRestrictionService,
    SubscriptionCancelledError,
    SubscriptionExpiredError,
    SubscriptionSuspendedError,
)
from src.services.billing.quota_service import QuotaService, TenantPlans

logger = logging.getLogger(__name__)


class BillingErrorCode(StrEnum):
    """Billing error codes for API responses."""

    SUBSCRIPTION_EXPIRED = "SUBSCRIPTION_EXPIRED"
    SUBSCRIPTION_CANCELLED = "SUBSCRIPTION_CANCELLED"
    SUBSCRIPTION_SUSPENDED = "SUBSCRIPTION_SUSPENDED"
    INSUFFICIENT_CREDITS = "INSUFFICIENT_CREDITS"
    QUOTA_EXCEEDED = "QUOTA_EXCEEDED"
    QUOTA_NOT_ASSIGNED = "QUOTA_NOT_ASSIGNED"
    SUBSCRIPTION_INACTIVE = "SUBSCRIPTION_INACTIVE"
    NO_LLM_CONFIG = "NO_LLM_CONFIG"
    CONVERSATION_LIMIT_EXCEEDED = "CONVERSATION_LIMIT_EXCEEDED"
    MESSAGE_LIMIT_EXCEEDED = "MESSAGE_LIMIT_EXCEEDED"
    BILLING_UNAVAILABLE = "BILLING_UNAVAILABLE"


@dataclass
class BillingValidationError:
    """Represents a billing validation error."""

    error_code: BillingErrorCode
    message: str
    details: dict | None = None


@dataclass
class BillingValidationResult:
    """Result of billing validation."""

    is_valid: bool
    error: BillingValidationError | None = None
    # Set when credits were reserved for this chat; whoever holds it must release it or hand it to the charge.
    credit_hold_id: str | None = None


@dataclass
class ChatAllowance:
    """How many chats the allowance an agent draws on holds, and how many of them are used."""

    limit: int
    used: int
    # When the allowance starts again at zero; None when that is not known (a credit balance)
    renews_at: datetime | None

    @property
    def remaining(self) -> int:
        return max(0, self.limit - self.used)


def billing_unavailable_error() -> BillingValidationError:
    """The refusal used when credits cannot be checked or reserved: the chat is not allowed to run unchecked."""
    return BillingValidationError(
        error_code=BillingErrorCode.BILLING_UNAVAILABLE,
        message="We couldn't verify your credit balance right now, so this message was not sent. Please try again.",
    )


def _markup_of(pricing) -> int:
    from src.models.agent_pricing import PricingModel

    if pricing and pricing.pricing_model == PricingModel.PER_USE and pricing.credits_per_use:
        return max(0, int(pricing.credits_per_use))
    return 0


async def per_use_markup(db: AsyncSession, agent_id: uuid.UUID | None) -> int:
    """Extra credits an agent with per-use pricing costs on top of the base action cost (0 for any other agent)."""
    if not agent_id:
        return 0
    from src.services.billing.agent_pricing_service import AgentPricingService

    return _markup_of(await AgentPricingService.get_agent_pricing(agent_id, db))


class ChatBillingService:
    """Service for validating billing requirements for chat operations."""

    def __init__(self, db: AsyncSession):
        self.db = db
        self.restriction_service = PlanRestrictionService(db)
        self.credit_service = CreditService(db)
        self._agent_pricing: dict = {}
        self._tenant_plans: dict[uuid.UUID, TenantPlans] = {}

    async def agent_pricing(self, agent_id: uuid.UUID):
        """The agent's pricing row (or None), read once for the request this service was created for: the credit
        check and the paywall check both need it."""
        if agent_id not in self._agent_pricing:
            from src.services.billing.agent_pricing_service import AgentPricingService

            self._agent_pricing[agent_id] = await AgentPricingService.get_agent_pricing(agent_id, self.db)
        return self._agent_pricing[agent_id]

    async def tenant_plans(self, tenant_id: uuid.UUID) -> TenantPlans:
        """The tenant's subscriptions, read once for this service instance (one instance serves one chat's
        checks): the validity check and the quota check both pick from them."""
        if tenant_id not in self._tenant_plans:
            self._tenant_plans[tenant_id] = await QuotaService(self.db).load_plans(tenant_id)
        return self._tenant_plans[tenant_id]

    def known_plans(self, tenant_id: uuid.UUID) -> TenantPlans | None:
        """The subscriptions this instance already read for the tenant, if any, to hand to the next step of the
        same chat (``reuse_plans`` on that step's own instance, or ``QuotaService.reserve``)."""
        return self._tenant_plans.get(tenant_id)

    def reuse_plans(self, tenant_id: uuid.UUID, plans: TenantPlans | None) -> None:
        if isinstance(plans, TenantPlans):
            self._tenant_plans[tenant_id] = plans

    async def validate_subscription(self, tenant_id: uuid.UUID) -> BillingValidationResult:
        """
        Validate that tenant has a valid subscription.

        Args:
            tenant_id: Tenant UUID

        Returns:
            BillingValidationResult with is_valid=True if valid, or error details if not
        """
        try:
            self.restriction_service.check_subscription((await self.tenant_plans(tenant_id)).current)
            return BillingValidationResult(is_valid=True)
        except SubscriptionExpiredError:
            return BillingValidationResult(
                is_valid=False,
                error=BillingValidationError(
                    error_code=BillingErrorCode.SUBSCRIPTION_EXPIRED,
                    message="Your subscription has expired. Please renew to continue.",
                ),
            )
        except SubscriptionCancelledError:
            return BillingValidationResult(
                is_valid=False,
                error=BillingValidationError(
                    error_code=BillingErrorCode.SUBSCRIPTION_CANCELLED,
                    message="Your subscription has been cancelled. Please resubscribe to continue.",
                ),
            )
        except SubscriptionSuspendedError:
            return BillingValidationResult(
                is_valid=False,
                error=BillingValidationError(
                    error_code=BillingErrorCode.SUBSCRIPTION_SUSPENDED,
                    message="Your subscription has been suspended. Please contact support or update your payment method.",
                ),
            )

    async def chat_credit_cost(self, model_name: str, agent_id: uuid.UUID | None = None) -> int:
        """What one chat on this model and agent will be charged: base action cost plus the agent's per-use markup."""
        from src.models.credit_transaction import ActionType

        markup = _markup_of(await self.agent_pricing(agent_id)) if agent_id else 0
        return ActionType.get_credit_cost(get_chat_action_type(model_name)) + markup

    async def chat_allowance(
        self, tenant_id: uuid.UUID, agent_id: uuid.UUID, quota_pool: str | None
    ) -> ChatAllowance | None:
        """
        What the agent's chats draw on, as a number of chats: the plan's message pool for this agent, counted, or
        for a plan without pools the credit balance divided by what one chat on this agent costs, which is an
        estimate. None when there is nothing to show: no active plan, a pool the plan does not include, or chats
        that cost no credits.
        """
        plans = await self.tenant_plans(tenant_id)
        active = plans.active
        if not active:
            return None
        unassigned, pool = await QuotaService(self.db).precheck(tenant_id, quota_pool, plans=plans)
        if unassigned is not None:
            return None
        if pool is not None:
            return ChatAllowance(limit=pool.limit, used=min(pool.used, pool.limit), renews_at=pool.period_end)
        from src.models.agent_llm_config import AgentLLMConfig

        model_name = await self.db.scalar(
            select(AgentLLMConfig.model_name)
            .where(AgentLLMConfig.agent_id == agent_id, AgentLLMConfig.enabled, AgentLLMConfig.is_default)
            .limit(1)
        )
        cost = await self.chat_credit_cost(model_name or "", agent_id)
        balance = await self.credit_service.get_balance(tenant_id)
        if cost <= 0 or balance is None or (balance.total_credits or 0) < cost:
            return None
        limit = balance.total_credits // cost
        remaining = min(limit, max(0, balance.available_credits or 0) // cost)
        return ChatAllowance(limit=limit, used=limit - remaining, renews_at=None)

    async def validate_credits(
        self,
        tenant_id: uuid.UUID,
        model_name: str,
        agent_id: uuid.UUID | None = None,
        hold_id: str | None = None,
        count_holds: bool = True,
    ) -> BillingValidationResult:
        """
        Check that the tenant can pay for this chat, counting credits already reserved by chats still in flight.

        The cost is what the deduction task will charge (base cost + the agent's per-use markup); checking only the
        base cost would let a marked-up agent run for free while the balance sits below its real price.

        With ``hold_id`` the cost is also reserved atomically, so parallel chats cannot all pass on the last credit;
        the result then carries ``credit_hold_id``. Without it nothing is reserved (an early check only).

        If the reservation store is down the chat is refused: there is no unlocked fallback.

        ``count_holds=False`` (only without ``hold_id``) compares against the plain balance. It is for runs that
        are never charged, such as a sub-agent run inside a chat whose own hold already covers the last credits;
        a run that will be charged must reserve.
        """
        from src.services.billing import credit_hold_service

        required = await self.chat_credit_cost(model_name, agent_id)

        if hold_id is None and not count_holds:
            available = await self.credit_service.read_available_credits(tenant_id)
            fits = available >= required
        else:
            try:
                decision = await credit_hold_service.check_or_reserve(
                    tenant_id, required, lambda: self.credit_service.read_available_credits(tenant_id), hold_id
                )
            except credit_hold_service.CreditHoldUnavailable as e:
                logger.error("Credit reservation unavailable, refusing chat: tenant=%s reason=%s", tenant_id, e)
                return BillingValidationResult(is_valid=False, error=billing_unavailable_error())
            available = max(0, decision.available - decision.held)
            fits = decision.fits

        if fits:
            return BillingValidationResult(is_valid=True, credit_hold_id=hold_id)

        return BillingValidationResult(
            is_valid=False,
            error=BillingValidationError(
                error_code=BillingErrorCode.INSUFFICIENT_CREDITS,
                message=f"You need {required} credits for this chat but only have {available} available. Please add more credits to continue.",
                details={
                    "available_credits": available,
                    "required_credits": required,
                },
            ),
        )

    async def reserve_chat_credits(
        self,
        tenant_id: uuid.UUID,
        model_name: str,
        agent_id: uuid.UUID | None,
        quota_pool: str | None,
        hold_id: str,
    ) -> BillingValidationResult:
        """
        Reserve this chat's credits for a caller whose other billing checks already ran. Chats metered by a plan
        quota pool spend no credits and take no hold (their unit is reserved by ``QuotaService.reserve``).
        """
        if await self.validate_quota(tenant_id, quota_pool) is not None:
            return BillingValidationResult(is_valid=True)
        return await self.validate_credits(tenant_id, model_name, agent_id=agent_id, hold_id=hold_id)

    async def validate_quota(self, tenant_id: uuid.UUID, quota_pool: str | None) -> BillingValidationResult | None:
        """
        Check the agent's plan quota pool.

        Returns None when the plan does not meter this pool (caller falls back to credits),
        otherwise a result that is invalid once the pool is used up for this billing period.
        """
        quota = QuotaService(self.db)
        available, status = await quota.precheck(tenant_id, quota_pool, plans=await self.tenant_plans(tenant_id))
        if available is not None:
            wanted = quota_pool or "default"
            return BillingValidationResult(
                is_valid=False,
                error=BillingValidationError(
                    error_code=BillingErrorCode.QUOTA_NOT_ASSIGNED,
                    message=(
                        f"This agent draws from the message allowance '{wanted}', which your plan does not include. "
                        f"Assign the agent to one of: {', '.join(available)}."
                    ),
                    details={"pool": wanted, "available_pools": available},
                ),
            )
        if status is None:
            return None
        if not status.exhausted:
            return BillingValidationResult(is_valid=True)
        return BillingValidationResult(
            is_valid=False,
            error=BillingValidationError(
                error_code=BillingErrorCode.QUOTA_EXCEEDED,
                message=(
                    f"You've used all {status.limit} {status.label} included in your plan this month. "
                    f"Upgrade your plan or wait until {status.period_end:%b %d} when your allowance resets."
                ),
                details={
                    "pool": status.key,
                    "limit": status.limit,
                    "used": status.used,
                    "resets_at": status.period_end.isoformat(),
                },
            ),
        )

    async def validate_conversation_limit(self, tenant_id: uuid.UUID, account_id: uuid.UUID) -> BillingValidationResult:
        """
        Validate that user hasn't exceeded conversation limit.

        Args:
            tenant_id: Tenant UUID
            account_id: User account UUID

        Returns:
            BillingValidationResult with is_valid=True if within limit, or error details if not
        """
        try:
            await self.restriction_service.enforce_conversation_limit(tenant_id, account_id)
            return BillingValidationResult(is_valid=True)
        except ConversationLimitExceededError as e:
            limit = await self.restriction_service.get_conversation_limit(tenant_id)
            return BillingValidationResult(
                is_valid=False,
                error=BillingValidationError(
                    error_code=BillingErrorCode.CONVERSATION_LIMIT_EXCEEDED,
                    message=str(e),
                    details={"limit": limit},
                ),
            )

    async def validate_message_limit(self, tenant_id: uuid.UUID, conversation_id: uuid.UUID) -> BillingValidationResult:
        """
        Validate that conversation hasn't exceeded message limit.

        Args:
            tenant_id: Tenant UUID
            conversation_id: Conversation UUID

        Returns:
            BillingValidationResult with is_valid=True if within limit, or error details if not
        """
        # The plan was already read with the subscriptions for this chat; its features carry the limit. With no
        # active plan known, the restriction service looks the plan up itself (and falls back to the free plan).
        plans = self.known_plans(tenant_id)
        active = plans.active if plans is not None else None
        features = (active[1].features or {}) if active is not None else None
        try:
            await self.restriction_service.enforce_message_limit(tenant_id, conversation_id, features)
            return BillingValidationResult(is_valid=True)
        except MessageLimitExceededError as e:
            limit = await self.restriction_service.get_message_limit(tenant_id, features)
            return BillingValidationResult(
                is_valid=False,
                error=BillingValidationError(
                    error_code=BillingErrorCode.MESSAGE_LIMIT_EXCEEDED,
                    message=str(e),
                    details={"limit": limit},
                ),
            )

    async def validate_chat_request(
        self,
        tenant_id: uuid.UUID,
        model_name: str,
        conversation_id: uuid.UUID | None = None,
        quota_pool: str | None = None,
        agent_id: uuid.UUID | None = None,
        hold_id: str | None = None,
        count_holds: bool = True,
    ) -> BillingValidationResult:
        """
        Validate all billing requirements for a chat request.

        Performs validations in order:
        1. Subscription validity
        2. Credit availability
        3. Message limit (if conversation_id provided)

        Args:
            tenant_id: Tenant UUID
            model_name: LLM model name for credit calculation
            conversation_id: Optional conversation UUID for message limit check
            agent_id: The agent being run, so its per-use markup is part of the required credits
            hold_id: When given, the credits are reserved under this id (see ``validate_credits``); the hold is
                given back here if a later check refuses the chat
            count_holds: False only for runs that are never charged (see ``validate_credits``)

        Returns:
            BillingValidationResult with first error encountered, or is_valid=True if all pass
            (with ``credit_hold_id`` set when credits were reserved)
        """
        # 1. Check subscription validity
        result = await self.validate_subscription(tenant_id)
        if not result.is_valid:
            return result

        # 2. Check the plan's quota pool for this agent; plans without pools use shared credits
        result = await self.validate_quota(tenant_id, quota_pool)
        if result is None:
            result = await self.validate_credits(
                tenant_id, model_name, agent_id=agent_id, hold_id=hold_id, count_holds=count_holds
            )
        if not result.is_valid:
            return result
        held = result.credit_hold_id

        # 3. Check message limit if conversation_id provided
        if conversation_id:
            try:
                result = await self.validate_message_limit(tenant_id, conversation_id)
            except BaseException:
                await self._release_hold(tenant_id, held)
                raise
            if not result.is_valid:
                await self._release_hold(tenant_id, held)
                return result

        return BillingValidationResult(is_valid=True, credit_hold_id=held)

    @staticmethod
    async def _release_hold(tenant_id: uuid.UUID, hold_id: str | None) -> None:
        if hold_id:
            from src.services.billing import credit_hold_service

            await credit_hold_service.release(tenant_id, hold_id)

    async def validate_conversation_creation(
        self, tenant_id: uuid.UUID, account_id: uuid.UUID
    ) -> BillingValidationResult:
        """
        Validate all billing requirements for creating a conversation.

        Performs validations in order:
        1. Subscription validity
        2. Conversation limit

        Args:
            tenant_id: Tenant UUID
            account_id: User account UUID

        Returns:
            BillingValidationResult with first error encountered, or is_valid=True if all pass
        """
        # 1. Check subscription validity
        result = await self.validate_subscription(tenant_id)
        if not result.is_valid:
            return result

        # 2. Check conversation limit
        result = await self.validate_conversation_limit(tenant_id, account_id)
        if not result.is_valid:
            return result

        return BillingValidationResult(is_valid=True)
