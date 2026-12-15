"""Account resolution shared by the SAML and OIDC sign-in flows.

SECURITY: an IdP is configured by a tenant admin, so its assertions are only
trusted for that tenant. Just-in-time provisioning may create a brand-new
account, but must never attach an existing account (which may belong to other
tenants, or be a platform admin) to the IdP's tenant — otherwise any tenant
admin could assert someone else's email and receive that person's session.
"""

from __future__ import annotations

import logging
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

NOT_A_MEMBER_MESSAGE = (
    "An account with this email already exists but is not a member of this workspace. "
    "Ask a workspace admin to invite you, then sign in with SSO again."
)


UNPROVEN_DOMAIN_MESSAGE = (
    "Accounts can only be created automatically for email addresses on a domain where an owner "
    "or admin of this workspace has a verified address. Invite this person to the workspace instead."
)


async def tenant_vouches_for_email(db: AsyncSession, tenant_id: uuid.UUID, email: str) -> bool:
    """
    May ``tenant_id`` create a brand-new account for ``email`` (SCIM / SSO just-in-time)?

    SECURITY: an account's email is a global login identity. If any workspace could create
    accounts for arbitrary addresses, a free sign-up could occupy other people's addresses and
    block their own registration. A workspace is therefore only trusted for a non-public domain
    on which one of its owners or admins has proven an address of their own; everyone else
    joins by invitation, which makes them prove their address themselves.
    """
    from src.models.tenant import Account, AccountRole, TenantAccountJoin
    from src.services.auth_service import email_domain, is_public_email_domain, verified_email_on_domain

    domain = email_domain(email)
    if not domain or is_public_email_domain(domain):
        return False
    result = await db.execute(
        select(Account)
        .join(TenantAccountJoin, TenantAccountJoin.account_id == Account.id)
        .where(
            TenantAccountJoin.tenant_id == tenant_id,
            TenantAccountJoin.role.in_([AccountRole.OWNER, AccountRole.ADMIN]),
        )
    )
    return any(verified_email_on_domain(member, domain) for member in result.scalars().all())


async def enforce_seat_limit(db: AsyncSession, tenant_id: uuid.UUID) -> None:
    """Provisioning adds members like an invitation does, so the plan's seat limit applies too."""
    from src.services.billing import PlanRestrictionError, PlanRestrictionService

    try:
        await PlanRestrictionService(db).enforce_team_member_limit(tenant_id)
    except PlanRestrictionError as exc:
        raise ValueError(str(exc)) from exc


async def resolve_sso_account(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    email: str,
    name: str,
    *,
    jit: bool,
    provider: str,
):
    """Return the account allowed to sign in to ``tenant_id`` for ``email``.

    - An existing account may sign in only if it is already a member of the tenant.
    - A missing account is created (and joined to the tenant) only when JIT is enabled.

    Raises:
        ValueError: with a user-facing message when sign-in must be refused.
    """
    from sqlalchemy import func

    from src.models.tenant import Account, AccountRole, AccountStatus, TenantAccountJoin

    email = email.lower().strip()
    # Case-insensitive, so a differently-cased existing address is never duplicated by JIT
    result = await db.execute(
        select(Account).where(func.lower(Account.email) == email).order_by(Account.created_at).limit(1)
    )
    account = result.scalar_one_or_none()

    if account is None:
        if not jit:
            raise ValueError(f"Account {email!r} not found and auto-provisioning is disabled for this tenant")
        if not await tenant_vouches_for_email(db, tenant_id, email):
            logger.warning(
                "%s JIT: refused to create an account outside tenant %s's proven domains", provider, tenant_id
            )
            raise ValueError(UNPROVEN_DOMAIN_MESSAGE)
        await enforce_seat_limit(db, tenant_id)
        from src.services.team.team_service import system_role_id_for

        account = Account(
            name=name,
            email=email,
            password_hash="",  # No password for SSO-only accounts
            status=AccountStatus.ACTIVE,
        )
        db.add(account)
        await db.flush()
        db.add(
            TenantAccountJoin(
                tenant_id=tenant_id,
                account_id=account.id,
                role=AccountRole.NORMAL,
                role_id=await system_role_id_for(db, AccountRole.NORMAL),
            )
        )
        await db.flush()
        logger.info("%s JIT: created account %s in tenant %s", provider, account.id, tenant_id)
        return account

    result = await db.execute(
        select(TenantAccountJoin).where(
            TenantAccountJoin.account_id == account.id,
            TenantAccountJoin.tenant_id == tenant_id,
        )
    )
    if result.scalar_one_or_none() is None:
        if not jit:
            raise ValueError(f"Account {email!r} is not a member of this tenant and auto-provisioning is disabled")
        logger.warning(
            "%s SSO: refused sign-in of existing account %s into tenant %s (not a member)",
            provider,
            account.id,
            tenant_id,
        )
        raise ValueError(NOT_A_MEMBER_MESSAGE)

    return account
