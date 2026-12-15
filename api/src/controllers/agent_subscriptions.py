"""Agent subscription endpoints — let emails subscribe to scheduled agent reports."""

import hashlib
import hmac
import html
import logging
import time
import uuid
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, EmailStr
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id, require_role
from src.models.agent import Agent
from src.models.agent_subscription import AgentSubscription
from src.models.tenant import AccountRole

logger = logging.getLogger(__name__)

router = APIRouter()  # Auth-required routes (prefixed with /api/v1/agents)
public_router = APIRouter()  # Public routes (no prefix)


# --- Schemas ---


class SubscribeRequest(BaseModel):
    email: EmailStr


class SubscriptionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    agent_id: UUID
    email: str
    is_active: bool


# --- Auth-required endpoints ---


@router.patch("/{agent_id}/subscriptions/toggle")
async def toggle_subscriptions(
    agent_id: UUID,
    db: AsyncSession = Depends(get_async_db),
    account=Depends(get_current_account),
    tenant_id: int = Depends(get_current_tenant_id),
    _: None = Depends(require_role(AccountRole.ADMIN)),
):
    """Toggle allow_subscriptions on/off for an agent (owner only)."""
    result = await db.execute(select(Agent).filter(Agent.id == agent_id, Agent.tenant_id == tenant_id))
    agent = result.scalar_one_or_none()
    if not agent:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found")

    agent.allow_subscriptions = not agent.allow_subscriptions
    await db.commit()
    await db.refresh(agent)

    logger.info(f"Agent {agent_id} allow_subscriptions set to {agent.allow_subscriptions}")
    return {"agent_id": str(agent_id), "allow_subscriptions": agent.allow_subscriptions}


@router.get("/{agent_id}/subscribers")
async def list_subscribers(
    agent_id: UUID,
    db: AsyncSession = Depends(get_async_db),
    account=Depends(get_current_account),
    tenant_id: int = Depends(get_current_tenant_id),
    _: None = Depends(require_role(AccountRole.ADMIN)),  # subscriber e-mail addresses
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    """List subscribers for an agent (owner only, paginated)."""
    result = await db.execute(select(Agent).filter(Agent.id == agent_id, Agent.tenant_id == tenant_id))
    agent = result.scalar_one_or_none()
    if not agent:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found")

    from sqlalchemy import func

    count_result = await db.execute(
        select(func.count(AgentSubscription.id)).filter(AgentSubscription.agent_id == agent_id)
    )
    total = count_result.scalar() or 0

    result = await db.execute(
        select(AgentSubscription)
        .filter(AgentSubscription.agent_id == agent_id)
        .order_by(AgentSubscription.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    subs = result.scalars().all()
    return {
        "items": [SubscriptionResponse.model_validate(s) for s in subs],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.delete("/{agent_id}/subscribers/{subscription_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_subscriber(
    agent_id: UUID,
    subscription_id: UUID,
    db: AsyncSession = Depends(get_async_db),
    account=Depends(get_current_account),
    tenant_id: int = Depends(get_current_tenant_id),
    _: None = Depends(require_role(AccountRole.ADMIN)),
):
    """Remove a subscriber (owner only)."""
    result = await db.execute(select(Agent).filter(Agent.id == agent_id, Agent.tenant_id == tenant_id))
    agent = result.scalar_one_or_none()
    if not agent:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found")

    result = await db.execute(
        select(AgentSubscription).filter(
            AgentSubscription.id == subscription_id, AgentSubscription.agent_id == agent_id
        )
    )
    sub = result.scalar_one_or_none()
    if not sub:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Subscription not found")

    await db.delete(sub)
    await db.commit()
    logger.info(f"Deleted subscription {subscription_id} for agent {agent_id}")


# --- Public subscribe: nobody is mailed reports until the owner of the address confirms ---

# The subscribe routes take no login, so anyone can type anyone's address. An address therefore starts inactive
# and only gets one fixed confirmation mail; reports go out only after the link in that mail is used. Without
# this a tenant could add strangers and have the platform mail them content of its choosing.
CONFIRM_TOKEN_TTL_SECONDS = 48 * 3600
CONFIRM_PATH = "/api/v1/agent-subscriptions/confirm"
# Sliding one-hour windows. Each accepted request can send one mail, so they are tight.
SUBSCRIBE_PER_IP_PER_HOUR = 5
SUBSCRIBE_PER_AGENT_PER_HOUR = 30
SUBSCRIBE_PER_ADDRESS_PER_HOUR = 2
# The same answer whether the address is new, pending or already subscribed, so the route cannot be used to
# find out who subscribes to an agent.
SUBSCRIBE_ACCEPTED_MESSAGE = "Check your inbox to confirm your subscription"


def _client_ip(request: Request) -> str:
    from src.utils.ip_utils import get_client_ip

    return get_client_ip(
        direct_ip=request.client.host if request.client else "unknown",
        forwarded_for=request.headers.get("x-forwarded-for"),
        real_ip=request.headers.get("x-real-ip"),
    )


async def _within_hourly_limit(key: str, limit: int) -> bool:
    """Sliding one-hour window in Redis. Fails closed: this guards a route that sends mail to strangers."""
    from src.middleware.widget_auth import WIDGET_RATE_LIMIT_SCRIPT, _get_async_redis_rate_limiter

    try:
        redis_client = await _get_async_redis_rate_limiter()
        return bool(await redis_client.eval(WIDGET_RATE_LIMIT_SCRIPT, 1, key, limit, uuid.uuid4().hex))
    except Exception as exc:
        logger.warning(f"Subscribe rate limit unavailable: {exc}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Subscriptions are temporarily unavailable"
        ) from exc


def _confirm_signature(subscription_id: str, email: str, expires: int) -> str:
    from src.config.settings import settings

    # A key of its own, derived from the app secret, so these tokens are not valid anywhere else
    key = hmac.new(settings.secret_key.encode(), b"agent-subscription-confirm", hashlib.sha256).digest()
    return hmac.new(key, f"{subscription_id}|{email}|{expires}".encode(), hashlib.sha256).hexdigest()


def _confirm_signature_for(subscription: AgentSubscription, expires: int) -> str:
    # Signed together with the row's unsubscribe token, which is replaced when the address unsubscribes: a
    # confirmation link from before that cannot switch the reports back on.
    return _confirm_signature(f"{subscription.id}|{subscription.unsubscribe_token}", subscription.email, expires)


def make_confirm_token(subscription: AgentSubscription) -> str:
    expires = int(time.time()) + CONFIRM_TOKEN_TTL_SECONDS
    return f"{subscription.id}.{expires}.{_confirm_signature_for(subscription, expires)}"


async def _subscription_for_token(token: str, db: AsyncSession) -> AgentSubscription | None:
    """The subscription a confirmation token was issued for, or None if it is forged, expired or stale."""
    try:
        raw_id, raw_expires, signature = token.split(".")
        subscription_id = UUID(raw_id)
        expires = int(raw_expires)
    except ValueError:
        return None
    if expires < time.time():
        return None
    result = await db.execute(select(AgentSubscription).filter(AgentSubscription.id == subscription_id))
    sub = result.scalar_one_or_none()
    if sub is None:
        return None
    # Bound to the address on the row, so a token stops working if the row is ever reused for another address
    if not hmac.compare_digest(signature, _confirm_signature_for(sub, expires)):
        return None
    return sub


def _page(title: str, body_html: str, status_code: int = 200) -> HTMLResponse:
    return HTMLResponse(
        content=(
            "<html><body style='font-family:sans-serif;max-width:480px;margin:60px auto;text-align:center'>"
            f"<h2>{html.escape(title)}</h2>{body_html}</body></html>"
        ),
        status_code=status_code,
    )


async def _email_reports_are_paid(agent_id: UUID, db: AsyncSession) -> bool:
    from src.models.agent_pricing import AgentPricing

    result = await db.execute(select(AgentPricing).filter(AgentPricing.agent_id == agent_id))
    pricing = result.scalar_one_or_none()
    if pricing is None:
        return False
    model = (getattr(pricing, "email_subscription_model", None) or "FREE").upper()
    return model != "FREE" and (getattr(pricing, "email_subscription_price_cents", None) or 0) > 0


async def _platform_mail_is_configured(db: AsyncSession) -> bool:
    from src.services.integrations.integration_config_service import IntegrationConfigService

    # tenant_id=None reads the platform's own row only, never a tenant's
    return await IntegrationConfigService(db).get_active_config(None, "email") is not None


def _send_confirmation_email(agent: Agent, sub: AgentSubscription) -> None:
    from src.config.settings import settings
    from src.tasks.email_tasks import send_email_task

    base_url = settings.webhook_base_url or f"http://{settings.api_host}:{settings.api_port}"
    confirm_url = f"{base_url}{CONFIRM_PATH}?token={make_confirm_token(sub)}"
    # The agent name is written by the tenant: one line, no markup, and nothing else of theirs in this mail
    agent_name = " ".join(str(agent.agent_name or "this agent").split())[:80]
    send_email_task.delay(
        tenant_id=str(agent.tenant_id),
        # The link in this mail is the proof that the owner of the address agreed. Sent through the tenant's own
        # e-mail integration it would reach a mail server the tenant runs, and the tenant could confirm any
        # address itself and then have the platform mail it reports. So: the platform's mail account only.
        platform_only=True,
        to_email=sub.email,
        subject=f"Confirm your subscription to {agent_name}",
        html_body=(
            f"<p>Someone asked to send reports from <strong>{html.escape(agent_name)}</strong> to this address.</p>"
            f'<p><a href="{html.escape(confirm_url)}">Confirm subscription</a></p>'
            "<p>If this was not you, ignore this email: nothing will be sent.</p>"
        ),
    )


async def request_subscription(agent: Agent, email: str, http_request: Request, db: AsyncSession) -> dict:
    """Shared by every public subscribe route: record the address as unconfirmed and mail it a confirmation link."""
    if not await _within_hourly_limit(f"agent-sub:ip:{_client_ip(http_request)}", SUBSCRIBE_PER_IP_PER_HOUR):
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Too many requests. Try again later.")

    if not agent.allow_subscriptions:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Subscriptions are disabled for this agent")

    # The creator charges for these reports; signing up here for free would bypass that price
    if await _email_reports_are_paid(agent.id, db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="This agent's reports require a paid subscription"
        )

    # The confirmation mail may only leave through the platform's mail account. Without one there is no way to
    # confirm an address that the tenant cannot read, so nothing is recorded and nothing is sent. Checked before
    # the address is looked up, so the answer is the same for every address.
    if not await _platform_mail_is_configured(db):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Subscriptions are not available on this server"
        )

    result = await db.execute(
        select(AgentSubscription).filter(AgentSubscription.agent_id == agent.id, AgentSubscription.email == email)
    )
    sub = result.scalar_one_or_none()
    if sub is not None and sub.is_active:
        return {"message": SUBSCRIBE_ACCEPTED_MESSAGE}

    # Caps on confirmation mails: per agent (one agent cannot be used to mail many strangers) and per address
    # (nobody can be flooded with confirmation mails).
    address_key = hashlib.sha256(email.lower().encode()).hexdigest()[:32]
    if not await _within_hourly_limit(f"agent-sub:agent:{agent.id}", SUBSCRIBE_PER_AGENT_PER_HOUR):
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Too many requests. Try again later.")
    if not await _within_hourly_limit(f"agent-sub:addr:{address_key}", SUBSCRIBE_PER_ADDRESS_PER_HOUR):
        return {"message": SUBSCRIBE_ACCEPTED_MESSAGE}

    if sub is None:
        sub = AgentSubscription(agent_id=agent.id, email=email, is_active=False)
        db.add(sub)
        try:
            await db.commit()
        except IntegrityError:
            # The same address was added by a parallel request, which sends the mail
            await db.rollback()
            return {"message": SUBSCRIBE_ACCEPTED_MESSAGE}
        await db.refresh(sub)

    _send_confirmation_email(agent, sub)
    logger.info(f"Subscription confirmation sent for agent {agent.id}")
    return {"message": SUBSCRIBE_ACCEPTED_MESSAGE}


# --- Public endpoints ---


@public_router.post("/api/v1/agents/{agent_id}/subscribe", status_code=status.HTTP_201_CREATED)
async def subscribe(
    agent_id: UUID,
    body: SubscribeRequest,
    http_request: Request,
    db: AsyncSession = Depends(get_async_db),
):
    """Ask to subscribe an email address to an agent's scheduled reports (public). Active once confirmed by mail."""
    result = await db.execute(select(Agent).filter(Agent.id == agent_id))
    agent = result.scalar_one_or_none()
    if not agent:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found")

    return await request_subscription(agent, str(body.email), http_request, db)


@public_router.get(CONFIRM_PATH, response_class=HTMLResponse)
async def confirm_subscription_page(token: str, db: AsyncSession = Depends(get_async_db)):
    """The page the confirmation link opens. It changes nothing: mail scanners open links too."""
    sub = await _subscription_for_token(token, db)
    if sub is None:
        return _page("Link expired", "<p>This confirmation link is invalid or has expired.</p>", 400)
    return _page(
        "Confirm subscription",
        f"<p>Send agent reports to <strong>{html.escape(sub.email)}</strong>?</p>"
        f'<form method="post" action="{CONFIRM_PATH}?token={html.escape(token)}">'
        '<button type="submit" style="padding:10px 18px;font-size:15px">Confirm subscription</button></form>',
    )


@public_router.post(CONFIRM_PATH, response_class=HTMLResponse)
async def confirm_subscription(token: str, db: AsyncSession = Depends(get_async_db)):
    """Activate a subscription with the token that was mailed to its address."""
    sub = await _subscription_for_token(token, db)
    if sub is None:
        return _page("Link expired", "<p>This confirmation link is invalid or has expired.</p>", 400)
    if not sub.is_active:
        sub.is_active = True
        await db.commit()
        logger.info(f"Subscription {sub.id} confirmed for agent {sub.agent_id}")
    return _page("Subscribed", f"<p><strong>{html.escape(sub.email)}</strong> will now receive agent reports.</p>")


@public_router.get("/unsubscribe", response_class=HTMLResponse)
async def unsubscribe(token: str, db: AsyncSession = Depends(get_async_db)):
    """Unsubscribe via token link (public). Sets is_active=False."""
    try:
        token_uuid = UUID(token)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid token")

    result = await db.execute(select(AgentSubscription).filter(AgentSubscription.unsubscribe_token == token_uuid))
    sub = result.scalar_one_or_none()

    if not sub:
        return HTMLResponse(
            content="<html><body><p>Subscription not found.</p></body></html>",
            status_code=404,
        )

    sub.is_active = False
    # A new token ends every confirmation link issued so far (they are signed with the old one): only a fresh
    # confirmation by the owner of the address can subscribe it again.
    sub.unsubscribe_token = uuid.uuid4()
    await db.commit()
    logger.info(f"Unsubscribed {sub.email} from agent {sub.agent_id} via token")

    return HTMLResponse(
        content=(
            "<html><body style='font-family:sans-serif;max-width:480px;margin:60px auto;text-align:center'>"
            "<h2>Unsubscribed</h2>"
            f"<p>You have been unsubscribed from agent reports for <strong>{html.escape(sub.email)}</strong>.</p>"
            "</body></html>"
        )
    )
