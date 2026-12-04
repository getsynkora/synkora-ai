"""
Payout Tasks

Celery tasks for agent subscription expiry and creator payouts.
"""

import logging

from celery import shared_task
from sqlalchemy import select

logger = logging.getLogger(__name__)


@shared_task(name="billing.expire_agent_subscriptions", queue="billing")
def expire_agent_subscriptions() -> dict:
    """Mark expired agent_user_subscriptions as EXPIRED. Runs hourly."""
    import asyncio

    from src.core.database import create_celery_async_session

    async def _run():
        async with create_celery_async_session()() as db:
            from src.services.billing.agent_user_subscription_service import AgentUserSubscriptionService

            count = await AgentUserSubscriptionService.expire_stale_subscriptions(db)
            logger.info(f"Expired {count} stale agent subscriptions")
            return count

    count = asyncio.run(_run())
    return {"expired_count": count}


def _payouts_enabled() -> bool:
    """Creator payouts move money, so they only run when the operator switches them on.

    CREATOR_PAYOUTS_ENABLED (settings.creator_payouts_enabled) — off unless set.
    """
    import os

    from src.config.settings import settings

    value = getattr(settings, "creator_payouts_enabled", None)
    if value is None:
        value = os.getenv("CREATOR_PAYOUTS_ENABLED", "")
    return str(value).strip().lower() in ("1", "true", "yes", "on")


@shared_task(name="billing.process_monthly_payouts", queue="billing")
def process_monthly_payouts() -> dict:
    """Process creator payouts for the previous month. Runs 1st of month at 2 AM UTC.

    A no-op unless creator payouts are enabled. When enabled, each creator workspace with pending revenue and
    a completed Stripe Connect onboarding is paid through RevenueService.process_payout(tenant_id, account);
    a workspace without a connected account is skipped (its revenue stays pending — never marked paid without
    a transfer). Only payouts the service reports as successful are counted as processed.
    """
    import asyncio

    from src.core.database import create_celery_async_session

    async def _run():
        async with create_celery_async_session()() as db:
            from src.models.agent_revenue import AgentRevenue, RevenueStatus
            from src.models.creator_profile import CreatorProfile
            from src.services.billing.revenue_service import RevenueService

            # Creator workspaces with pending revenue
            result = await db.execute(
                select(AgentRevenue.tenant_id).where(AgentRevenue.status == RevenueStatus.PENDING).distinct()
            )
            tenant_ids = [tenant_id for tenant_id in result.scalars().all() if tenant_id is not None]

            counts = {"enabled": True, "processed": 0, "failed": 0, "skipped": 0}
            if not _payouts_enabled():
                logger.warning(
                    "Monthly creator payouts are NOT enabled (CREATOR_PAYOUTS_ENABLED is off): nothing was paid; "
                    f"{len(tenant_ids)} creator workspace(s) have pending revenue"
                )
                return {**counts, "enabled": False, "skipped": len(tenant_ids)}

            revenue_service = RevenueService(db)
            for tenant_id in tenant_ids:
                try:
                    profile_result = await db.execute(
                        select(CreatorProfile.stripe_account_id).where(
                            CreatorProfile.tenant_id == tenant_id,
                            CreatorProfile.stripe_onboarding_complete.is_(True),
                        )
                    )
                    stripe_account_id = profile_result.scalars().first()
                    if not stripe_account_id:
                        logger.info(f"Payout skipped for tenant {tenant_id}: no connected Stripe account")
                        counts["skipped"] += 1
                        continue

                    outcome = await revenue_service.process_payout(tenant_id, stripe_account_id=stripe_account_id)
                    if outcome.get("success"):
                        counts["processed"] += 1
                    elif "Stripe payout failed" in str(outcome.get("message")) or "processing failed" in str(
                        outcome.get("message")
                    ):
                        logger.error(f"Payout failed for tenant {tenant_id}: {outcome.get('message')}")
                        counts["failed"] += 1
                    else:
                        # Nothing pending any more, or below the minimum payout amount
                        logger.info(f"Payout skipped for tenant {tenant_id}: {outcome.get('message')}")
                        counts["skipped"] += 1
                except Exception as e:
                    logger.error(f"Payout failed for tenant {tenant_id}: {e}")
                    await db.rollback()
                    counts["failed"] += 1

            logger.info(
                f"Monthly payouts: {counts['processed']} processed, {counts['failed']} failed, "
                f"{counts['skipped']} skipped"
            )
            return counts

    result = asyncio.run(_run())
    return result
