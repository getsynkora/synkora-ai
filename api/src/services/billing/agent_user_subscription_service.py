"""AgentUserSubscription service — paid chat/email access subscriptions."""

import hashlib
import logging
import secrets
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit
from uuid import UUID

import stripe
from sqlalchemy import and_, func, select
from sqlalchemy import update as sql_update
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.agent_pricing import AgentPricing
from src.models.agent_user_subscription import AgentUserSubscription, SubscriptionAccessStatus
from src.services.billing.credit_service import CreditService
from src.services.billing.discount_code_service import DiscountCodeService

logger = logging.getLogger(__name__)

# Tier → access duration mapping
TIER_DURATIONS: dict[str, timedelta | None] = {
    "SESSION": timedelta(hours=2),
    "DAILY": timedelta(days=1),
    "WEEKLY": timedelta(days=7),
    "MONTHLY": timedelta(days=30),
    "EMAIL_ONE_TIME": None,  # No expiry for one-time email access
    "EMAIL_MONTHLY": timedelta(days=30),
}


class PricingNotFoundError(ValueError):
    """The pricing id does not exist, is inactive, or belongs to a different agent."""


def _hash_token(token: str) -> str:
    """SHA-256 hash a guest token for storage."""
    return hashlib.sha256(token.encode()).hexdigest()


async def _get_agent_pricing(pricing_id: UUID, agent_id: UUID, db: AsyncSession) -> AgentPricing:
    """Load an active pricing row that belongs to agent_id (never another agent's cheaper price)."""
    result = await db.execute(
        select(AgentPricing).where(
            AgentPricing.id == pricing_id,
            AgentPricing.agent_id == agent_id,
            AgentPricing.is_active.is_(True),
        )
    )
    pricing = result.scalar_one_or_none()
    if pricing is None:
        raise PricingNotFoundError("Pricing configuration not found")
    return pricing


def _origin(url: str | None) -> tuple[str, str, int] | None:
    """(scheme, host, port) of an absolute http(s) URL, or None when it is not one we would redirect to."""
    if not url or not isinstance(url, str) or len(url) > 2048:
        return None
    # Browsers read "\\" as "/" and drop control characters, so a URL holding them can point somewhere else
    # than the host parsed here.
    if "\\" in url or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        return None
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        return None
    host = parsed.hostname.lower().rstrip(".")
    return parsed.scheme, host, port or (443 if parsed.scheme == "https" else 80)


async def resolve_checkout_urls(
    agent_id: UUID,
    success_url: str | None,
    cancel_url: str | None,
    db: AsyncSession,
) -> tuple[str, str]:
    """Where Stripe sends a guest after checkout.

    The guest checkout endpoint takes no sign-in, so the caller's URLs are only used when they point at the
    app's own base URL or at a verified custom domain of this agent. Anything else is replaced with the
    agent's landing page on the app (an open redirect through Stripe would otherwise carry the paid session).
    """
    from src.models.agent_domain import AgentDomain
    from src.models.agent_public_profile import AgentPublicProfile
    from src.utils.config_helper import get_app_base_url

    base_url = (await get_app_base_url(db)).rstrip("/")
    base_origin = _origin(base_url)

    allowed: set[tuple[str, str, int]] = set()
    if base_origin:
        allowed.add(base_origin)
    result = await db.execute(
        select(AgentDomain.domain).where(
            AgentDomain.agent_id == agent_id,
            AgentDomain.is_custom_domain.is_(True),
            AgentDomain.is_verified.is_(True),
            AgentDomain.domain.isnot(None),
        )
    )
    for domain in result.scalars().all():
        if domain:
            allowed.add(("https", str(domain).lower().rstrip("."), 443))

    slug_result = await db.execute(select(AgentPublicProfile.slug).where(AgentPublicProfile.agent_id == agent_id))
    slug = slug_result.scalars().first()
    default_cancel = f"{base_url}/a/{slug}" if base_origin and slug else (base_url if base_origin else None)
    default_success = f"{default_cancel}?access_token={{CHECKOUT_SESSION_ID}}" if default_cancel else None

    def pick(url: str | None, default: str | None, name: str) -> str:
        if _origin(url) in allowed and url is not None:
            return url
        if url:
            logger.warning(
                "Guest checkout for agent %s: %s is not on an allowed host; using the default", agent_id, name
            )
        if default is None:
            raise ValueError("Checkout redirect URL is not allowed")
        return default

    return pick(success_url, default_success, "success_url"), pick(cancel_url, default_cancel, "cancel_url")


class AgentUserSubscriptionService:
    """Service for managing paid agent access subscriptions."""

    @staticmethod
    async def check_access(
        agent_id: UUID,
        db: AsyncSession,
        subscriber_tenant_id: UUID | None = None,
        guest_token: str | None = None,
    ) -> bool:
        """Check if a user/guest has active access to an agent."""
        if subscriber_tenant_id is None and guest_token is None:
            return False

        stmt = select(AgentUserSubscription).where(
            AgentUserSubscription.agent_id == agent_id,
            AgentUserSubscription.status == SubscriptionAccessStatus.ACTIVE,
        )

        if subscriber_tenant_id is not None:
            stmt = stmt.where(AgentUserSubscription.subscriber_tenant_id == subscriber_tenant_id)
        elif guest_token is not None:
            token_hash = _hash_token(guest_token)
            stmt = stmt.where(AgentUserSubscription.guest_token_hash == token_hash)

        result = await db.execute(stmt)
        sub = result.scalar_one_or_none()
        if sub is None:
            return False

        # Check expiry
        if sub.expires_at and sub.expires_at < datetime.now(UTC):
            sub.status = SubscriptionAccessStatus.EXPIRED
            await db.commit()
            return False

        return True

    @staticmethod
    async def subscribe_account_user(
        agent_id: UUID,
        pricing_id: UUID,
        subscriber_tenant_id: UUID,
        tier: str,
        db: AsyncSession,
        discount_code: str | None = None,
    ) -> AgentUserSubscription:
        """Subscribe an account user using credits."""
        pricing = await _get_agent_pricing(pricing_id, agent_id, db)

        # A workspace cannot buy its own agent: it already has access, and paying itself with plan credits
        # would book creator revenue (and a payout) out of nothing.
        if pricing.tenant_id == subscriber_tenant_id:
            raise ValueError("You already have access to your own agent")

        # Determine cost
        tier_credit_map = {
            "SESSION": pricing.session_credits,
            "DAILY": pricing.daily_credits,
            "WEEKLY": pricing.weekly_credits,
            "MONTHLY": pricing.monthly_subscription_credits,
        }
        base_credits = tier_credit_map.get(tier)
        if base_credits is None or base_credits < 0:
            raise ValueError(f"No credit cost configured for tier '{tier}'")

        amount_credits = base_credits

        from src.models.agent_revenue import AgentRevenue, RevenueStatus
        from src.models.credit_transaction import TransactionType

        # One transaction: the discount use, the credit deduction, the revenue record and the subscription are
        # saved together, and all rolled back when any of them fails (a failed purchase must not burn a use).
        try:
            # Apply discount code if provided (locks the code row; no commit)
            if discount_code:
                discount = await DiscountCodeService.validate_code(discount_code, pricing_id, db)
                if discount:
                    amount_credits = await DiscountCodeService.apply_and_consume(discount.id, base_credits, db)

            # Record revenue
            creator_credits = pricing.calculate_creator_revenue(amount_credits)
            platform_credits = pricing.calculate_platform_revenue(amount_credits)
            revenue = AgentRevenue(
                agent_pricing_id=pricing_id,
                tenant_id=pricing.tenant_id,
                total_credits=amount_credits,
                creator_credits=creator_credits,
                platform_credits=platform_credits,
                revenue_share_percentage=pricing.revenue_share_percentage,
                status=RevenueStatus.PENDING,
            )
            db.add(revenue)

            # Create subscription
            duration = TIER_DURATIONS.get(tier)
            now = datetime.now(UTC)
            sub = AgentUserSubscription(
                agent_id=agent_id,
                agent_pricing_id=pricing_id,
                subscriber_tenant_id=subscriber_tenant_id,
                pricing_tier=tier,
                amount_cents=0,  # Credit-based — no cents
                status=SubscriptionAccessStatus.ACTIVE,
                started_at=now,
                expires_at=now + duration if duration else None,
            )
            db.add(sub)

            # Deduct credits last: deduct_credits commits the session, which saves everything above with it.
            # When it refuses (e.g. insufficient credits) nothing has been committed yet.
            credit_service = CreditService(db)
            await credit_service.deduct_credits(
                tenant_id=subscriber_tenant_id,
                amount=amount_credits,
                transaction_type=TransactionType.USAGE,
                description=f"Agent access subscription ({tier})",
            )
            await db.commit()  # a zero-credit purchase is not committed by deduct_credits
        except Exception:
            await db.rollback()
            raise
        await db.refresh(sub)
        return sub

    @staticmethod
    async def create_stripe_checkout_session(
        agent_id: UUID,
        pricing_id: UUID,
        tier: str,
        guest_email: str,
        success_url: str,
        cancel_url: str,
        db: AsyncSession,
    ) -> str:
        """Create a Stripe Checkout Session for guest subscription. Returns checkout URL."""
        pricing = await _get_agent_pricing(pricing_id, agent_id, db)

        # Get price in cents
        price_map = {
            "SESSION": pricing.session_credits,  # 1 credit = 1 cent for guest
            "DAILY": pricing.daily_credits,
            "WEEKLY": pricing.weekly_credits,
            "MONTHLY": pricing.monthly_subscription_credits,
            "EMAIL_ONE_TIME": pricing.email_subscription_price_cents,
            "EMAIL_MONTHLY": pricing.email_subscription_price_cents,
        }
        amount_cents = price_map.get(tier)
        if amount_cents is None or amount_cents < 0:
            raise ValueError(f"No price configured for tier '{tier}'")
        unit_amount = int(amount_cents)

        session = stripe.checkout.Session.create(
            payment_method_types=["card"],
            line_items=[
                {
                    "price_data": {
                        "currency": "usd",
                        "unit_amount": unit_amount,
                        "product_data": {
                            "name": f"Agent Access — {tier}",
                        },
                    },
                    "quantity": 1,
                }
            ],
            mode="payment",
            customer_email=guest_email,
            success_url=success_url,
            cancel_url=cancel_url,
            metadata={
                "type": "agent_access",
                "agent_id": str(agent_id),
                "pricing_id": str(pricing_id),
                "tier": tier,
                "guest_email": guest_email,
                "amount_cents": str(unit_amount),
            },
        )
        return session["url"]

    @staticmethod
    async def fulfill_guest_subscription(stripe_session_id: str, db: AsyncSession) -> tuple[str, str] | None:
        """Called after Stripe webhook checkout.session.completed.

        Returns (guest_token, guest_email), or None when the session was already fulfilled
        (webhooks are retried and may arrive on more than one endpoint).
        Raises ValueError when the session has not been paid.
        """
        session = stripe.checkout.Session.retrieve(stripe_session_id)
        payment_status = session.get("payment_status")
        # "no_payment_required" is what Stripe reports for a completed checkout that came to nothing to pay
        # (a free tier or a 100% discount); it is only accepted when the session total really is zero.
        free = payment_status == "no_payment_required" and not session.get("amount_total")
        if payment_status != "paid" and not free:
            raise ValueError(f"Checkout session {stripe_session_id} is not paid")
        metadata = session["metadata"]

        # Idempotency: serialise on the session id, then skip if a subscription already records it.
        # One-time checkouts have no Stripe subscription, so the session id is stored in stripe_subscription_id.
        await db.execute(select(func.pg_advisory_xact_lock(func.hashtext(stripe_session_id))))
        existing = await db.execute(
            select(AgentUserSubscription.id).where(AgentUserSubscription.stripe_subscription_id == stripe_session_id)
        )
        if existing.scalar_one_or_none() is not None:
            logger.info(f"Checkout session {stripe_session_id} already fulfilled; skipping")
            return None

        agent_id = UUID(metadata["agent_id"])
        pricing_id = UUID(metadata["pricing_id"])
        tier = metadata["tier"]
        guest_email = metadata["guest_email"]
        amount_cents = int(metadata["amount_cents"])

        # Generate access token
        raw_token = secrets.token_urlsafe(32)
        token_hash = _hash_token(raw_token)

        duration = TIER_DURATIONS.get(tier)
        now = datetime.now(UTC)
        sub = AgentUserSubscription(
            agent_id=agent_id,
            agent_pricing_id=pricing_id,
            subscriber_tenant_id=None,
            guest_email=guest_email,
            guest_token_hash=token_hash,
            stripe_subscription_id=stripe_session_id,
            stripe_customer_id=session.get("customer"),
            pricing_tier=tier,
            amount_cents=amount_cents,
            status=SubscriptionAccessStatus.ACTIVE,
            started_at=now,
            expires_at=now + duration if duration else None,
        )
        db.add(sub)
        await db.commit()
        return raw_token, guest_email

    @staticmethod
    async def cancel_subscription(
        sub_id: UUID,
        db: AsyncSession,
        subscriber_tenant_id: UUID | None = None,
        guest_token: str | None = None,
    ) -> AgentUserSubscription:
        """Cancel an active subscription."""
        result = await db.execute(select(AgentUserSubscription).where(AgentUserSubscription.id == sub_id))
        sub = result.scalar_one_or_none()
        if sub is None:
            raise ValueError("Subscription not found")

        # Verify ownership
        if subscriber_tenant_id and sub.subscriber_tenant_id != subscriber_tenant_id:
            raise ValueError("Access denied")
        if guest_token:
            token_hash = _hash_token(guest_token)
            if sub.guest_token_hash != token_hash:
                raise ValueError("Access denied")

        sub.status = SubscriptionAccessStatus.CANCELLED
        sub.cancelled_at = datetime.now(UTC)
        await db.commit()
        await db.refresh(sub)
        return sub

    @staticmethod
    async def expire_stale_subscriptions(db: AsyncSession) -> int:
        """Mark expired subscriptions as EXPIRED. Returns count updated."""
        now = datetime.now(UTC)
        result = await db.execute(
            sql_update(AgentUserSubscription)
            .where(
                AgentUserSubscription.status == SubscriptionAccessStatus.ACTIVE,
                AgentUserSubscription.expires_at.isnot(None),
                AgentUserSubscription.expires_at < now,
            )
            .values(status=SubscriptionAccessStatus.EXPIRED)
        )
        await db.commit()
        return result.rowcount

    @staticmethod
    async def convert_guest_to_account(
        guest_token: str,
        tenant_id: UUID,
        db: AsyncSession,
    ) -> AgentUserSubscription:
        """Transfer guest subscription to a newly registered account."""
        token_hash = _hash_token(guest_token)
        result = await db.execute(
            select(AgentUserSubscription).where(
                AgentUserSubscription.guest_token_hash == token_hash,
                AgentUserSubscription.status == SubscriptionAccessStatus.ACTIVE,
            )
        )
        sub = result.scalar_one_or_none()
        if sub is None:
            raise ValueError("No active guest subscription found for this token")

        sub.subscriber_tenant_id = tenant_id
        sub.guest_token_hash = None  # Clear guest token after conversion
        sub.guest_email = None
        await db.commit()
        await db.refresh(sub)
        return sub
