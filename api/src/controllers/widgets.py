"""
Widget API endpoints.

Provides REST API endpoints for managing agent widgets (embedded chat interfaces).
"""

import asyncio
import hmac
import json
import logging
import re
import secrets
import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

# Import SessionLocal to create independent sessions for streams
from src.config.settings import get_settings
from src.controllers.agents.index import convert_s3_uri_to_presigned_url
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_tenant_id, require_role
from src.middleware.widget_auth import WidgetAuthMiddleware, invalidate_widget_cache
from src.models import AccountRole
from src.models.agent import Agent
from src.models.agent_widget import AgentWidget, WidgetAnalytics
from src.models.conversation import Conversation, ConversationStatus
from src.models.message import Message, MessageRole
from src.models.widget_agent_route import WidgetAgentRoute
from src.services.agents.response_language import (
    language_from_accept_header,
    normalize_language,
    translations_for,
)
from src.services.chat.widget_pictures import (
    MAX_PICTURE_BASE64_CHARS,
    MAX_PICTURES,
    PictureError,
    picture_links,
    picture_settings,
    store_pictures,
)
from src.services.security.advanced_prompt_scanner import advanced_prompt_scanner
from src.services.security.input_sanitizer import sanitize_list_values, sanitize_suggestion_prompts

logger = logging.getLogger(__name__)

# Module-level singleton — avoids rebuilding the LLM client on every widget request.
# stream_agent_response() forks tool_registry + copies self at call time, so sharing
# this instance across concurrent requests is safe.
_widget_chat_service = None


# One visitor (client IP) may use at most this share of a widget's hourly chat limit, so that somebody holding
# the public widget key cannot use up the widget for everyone else. The widget-wide limit stays the upper bound.
_VISITOR_CHAT_SHARE = 0.5
_VISITOR_CHAT_MIN_PER_HOUR = 20
# Config / history / sessions / push-register calls per visitor per hour. They are counted apart from chat
# messages, so loading the widget never eats into the chat limit.
_VISITOR_READS_PER_HOUR = 600
# Upper bound for a widget's hourly chat limit. The limit caps what the public widget key can spend, so it
# cannot be set to a value that switches it off.
MAX_WIDGET_RATE_LIMIT = 100_000


def _widget_client_ip(http_request: Request) -> str:
    from src.utils.ip_utils import get_client_ip

    return get_client_ip(
        direct_ip=http_request.client.host if http_request.client else "unknown",
        forwarded_for=http_request.headers.get("x-forwarded-for"),
        real_ip=http_request.headers.get("x-real-ip"),
    )


def _visitor_chat_limit(widget: Any) -> int:
    widget_limit = int(widget.rate_limit or 0)
    return max(1, min(widget_limit, max(_VISITOR_CHAT_MIN_PER_HOUR, int(widget_limit * _VISITOR_CHAT_SHARE))))


async def _visitor_within_limit(widget: Any, http_request: Request, bucket: str, limit: int) -> bool:
    """Sliding one-hour window per widget and visitor (client IP), next to the widget-wide limit."""
    from src.middleware.widget_auth import WIDGET_RATE_LIMIT_SCRIPT, _get_async_redis_rate_limiter

    redis_client = await _get_async_redis_rate_limiter()
    key = f"widget:rate_limit:{bucket}:{widget.id}:{_widget_client_ip(http_request)}"
    return bool(await redis_client.eval(WIDGET_RATE_LIMIT_SCRIPT, 1, key, limit, uuid.uuid4().hex))


def _require_widget_origin(widget: Any, http_request: Request) -> None:
    """The domain check of /widgets/chat: 403 unless the call comes from a domain the widget allows.

    A call with no Origin/Referer (the mobile SDK) passes only when the widget has mobile_allowed.
    """
    origin = http_request.headers.get("Origin") or http_request.headers.get("Referer")
    if not origin and getattr(widget, "mobile_allowed", False):
        return
    if not WidgetAuthMiddleware.validate_domain(widget, origin):
        logger.warning(
            f"widget request rejected: widget_id={widget.id} path={http_request.url.path} "
            f"reason=domain_not_allowed origin={origin!r}"
        )
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Domain not allowed for this widget")


async def _visitor_chat_allowed(widget: Any, http_request: Request) -> bool:
    try:
        return await _visitor_within_limit(widget, http_request, "visitor", _visitor_chat_limit(widget))
    except Exception as e:  # noqa: BLE001 - the widget-wide check that follows still fails closed without Redis
        logger.warning(f"Widget visitor rate limit unavailable: {e}")
        return True


async def _guard_widget_read(widget: Any, http_request: Request) -> None:
    """Domain and per-visitor rate checks for the widget's public non-chat endpoints."""
    _require_widget_origin(widget, http_request)
    try:
        allowed = await _visitor_within_limit(widget, http_request, "read", _VISITOR_READS_PER_HOUR)
    except Exception as e:  # noqa: BLE001 - reading config/history must keep working when Redis is down
        logger.warning(f"Widget read rate limit unavailable: {e}")
        return
    if not allowed:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Rate limit exceeded")


def _get_widget_chat_service():
    global _widget_chat_service
    if _widget_chat_service is None:
        from src.services.agents.agent_loader_service import AgentLoaderService
        from src.services.agents.agent_manager import AgentManager
        from src.services.agents.chat_service import ChatService
        from src.services.agents.chat_stream_service import ChatStreamService

        _widget_chat_service = ChatStreamService(
            agent_loader=AgentLoaderService(AgentManager()), chat_service=ChatService()
        )
    return _widget_chat_service


async def _record_analytics_bg(
    widget_id: uuid.UUID,
    session_id: str,
    domain: str | None,
    user_agent: str,
) -> None:
    """Update widget analytics off the critical path (fire-and-forget background task)."""
    try:
        from src.core.database import get_async_session_factory

        async with get_async_session_factory()() as db:
            analytics_result = await db.execute(
                select(WidgetAnalytics).filter(
                    WidgetAnalytics.widget_id == widget_id,
                    WidgetAnalytics.session_id == session_id,
                )
            )
            analytics = analytics_result.scalar_one_or_none()
            if analytics:
                analytics.messages_count += 1
            else:
                db.add(
                    WidgetAnalytics(
                        widget_id=widget_id,
                        session_id=session_id,
                        messages_count=1,
                        domain=domain,
                        user_agent=user_agent,
                    )
                )
            await db.commit()
    except Exception as e:
        logger.warning(f"Analytics background update failed: {e}")


# Create router
widgets_router = APIRouter()


# Request/Response Models
class CreateWidgetRequest(BaseModel):
    """Request model for creating a widget."""

    agent_id: str = Field(..., description="UUID of the agent")
    widget_name: str = Field(..., description="Human-readable name for the widget")
    allowed_domains: list[str] | None = Field(
        None, description="List of domains allowed to embed this widget (null = all domains)"
    )
    theme_config: dict[str, Any] | None = Field(
        None, description="JSON configuration for widget appearance and behavior"
    )
    rate_limit: int = Field(100, ge=1, le=MAX_WIDGET_RATE_LIMIT, description="Maximum requests per hour")


class UpdateWidgetRequest(BaseModel):
    """Request model for updating a widget."""

    widget_name: str | None = Field(None, description="Human-readable name for the widget")
    allowed_domains: list[str] | None = Field(None, description="List of domains allowed to embed this widget")
    theme_config: dict[str, Any] | None = Field(None, description="JSON configuration for widget appearance")
    rate_limit: int | None = Field(None, ge=1, le=MAX_WIDGET_RATE_LIMIT, description="Maximum requests per hour")
    is_active: bool | None = Field(None, description="Whether the widget is active")
    identity_verification_required: bool | None = Field(None, description="Require HMAC identity verification")
    enable_agent_routing: bool | None = Field(None, description="Enable org-based agent routing")
    mobile_allowed: bool | None = Field(None, description="Allow Flutter/mobile SDK requests without Origin header")


class WidgetResponse(BaseModel):
    """Response model for widget operations."""

    success: bool
    message: str
    data: dict[str, Any] = Field(default_factory=dict)


class WidgetUserContext(BaseModel):
    """User identity context sent from SaaS platform."""

    model_config = ConfigDict(populate_by_name=True)

    id: str = Field(..., max_length=255, description="SaaS platform's user ID")
    name: str | None = None
    email: str | None = None
    org_id: str | None = Field(None, alias="orgId", description="SaaS platform's org/workspace ID")
    org_name: str | None = Field(None, alias="orgName")


class WidgetAgentRouteSchema(BaseModel):
    """Single org → agent route mapping."""

    external_org_id: str = Field(..., max_length=255)
    agent_id: uuid.UUID


def generate_api_key() -> tuple[str, str, str]:
    """Generate a secure API key. Returns (plain_key, encrypted_key, key_prefix)."""
    from src.services.agents.security import encrypt_value

    plain_key = f"widget_{secrets.token_urlsafe(32)}"
    encrypted_key = encrypt_value(plain_key)
    key_prefix = plain_key[:20]
    return plain_key, encrypted_key, key_prefix


@widgets_router.post("/widgets", response_model=WidgetResponse, status_code=status.HTTP_201_CREATED)
async def create_widget(
    request: CreateWidgetRequest,
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    db: AsyncSession = Depends(get_async_db),
    # Admins only: a new widget hands out a working public key and identity secret for the agent
    _: None = Depends(require_role(AccountRole.ADMIN)),
):
    try:
        try:
            agent_uuid = uuid.UUID(request.agent_id)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid agent ID format")

        result = await db.execute(select(Agent).filter(Agent.id == agent_uuid, Agent.tenant_id == tenant_id))
        agent = result.scalar_one_or_none()
        if not agent:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=f"Agent with ID '{request.agent_id}' not found"
            )

        plain_key, encrypted_key, key_prefix = generate_api_key()

        # Generate HMAC identity secret (returned plaintext once, stored encrypted)
        from src.services.agents.security import encrypt_value

        plain_secret = secrets.token_urlsafe(32)
        encrypted_secret = encrypt_value(plain_secret)

        widget = AgentWidget(
            agent_id=agent_uuid,
            tenant_id=agent.tenant_id,
            widget_name=request.widget_name,
            api_key=encrypted_key,
            key_prefix=key_prefix,
            allowed_domains=request.allowed_domains,
            theme_config=request.theme_config or {},
            rate_limit=request.rate_limit,
            is_active=True,
            identity_secret=encrypted_secret,
            identity_verification_required=False,
            enable_agent_routing=False,
        )

        db.add(widget)
        await db.commit()
        await db.refresh(widget)

        return WidgetResponse(
            success=True,
            message=f"Widget '{request.widget_name}' created successfully",
            data={
                "widget_id": str(widget.id),
                "widget_name": widget.widget_name,
                "api_key": plain_key,
                "identity_secret": plain_secret,
                "agent_id": str(widget.agent_id),
                "agent_name": agent.agent_name,
                "allowed_domains": widget.allowed_domains,
                "theme_config": widget.theme_config,
                "rate_limit": widget.rate_limit,
                "is_active": widget.is_active,
                "identity_verification_required": widget.identity_verification_required,
                "enable_agent_routing": widget.enable_agent_routing,
                "created_at": widget.created_at.isoformat(),
            },
        )

    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Failed to create widget: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to create widget")


@widgets_router.get("/widgets", response_model=WidgetResponse)
async def list_widgets(
    agent_id: str | None = None,
    limit: int = 50,
    offset: int = 0,
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    db: AsyncSession = Depends(get_async_db),
):
    try:
        if agent_id:
            try:
                agent_uuid = uuid.UUID(agent_id)
                result = await db.execute(select(Agent).filter(Agent.id == agent_uuid, Agent.tenant_id == tenant_id))
                agent = result.scalar_one_or_none()
                if not agent:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND, detail=f"Agent with ID '{agent_id}' not found"
                    )
                stmt = (
                    select(AgentWidget)
                    .options(joinedload(AgentWidget.agent))
                    .filter(AgentWidget.agent_id == agent_uuid, AgentWidget.tenant_id == tenant_id)
                )
            except ValueError:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid agent ID format")
        else:
            stmt = select(AgentWidget).options(joinedload(AgentWidget.agent)).filter(AgentWidget.tenant_id == tenant_id)

        # Get total count
        count_stmt = select(func.count()).select_from(stmt.subquery())
        count_result = await db.execute(count_stmt)
        total_count = count_result.scalar() or 0

        # Get paginated results
        result = await db.execute(stmt.limit(limit).offset(offset))
        widgets = result.scalars().unique().all()

        widgets_list = []
        for widget in widgets:
            widgets_list.append(
                {
                    "widget_id": str(widget.id),
                    "widget_name": widget.widget_name,
                    "agent_id": str(widget.agent_id),
                    "agent_name": widget.agent.agent_name,
                    "allowed_domains": widget.allowed_domains,
                    "rate_limit": widget.rate_limit,
                    "is_active": widget.is_active,
                    "created_at": widget.created_at.isoformat(),
                    "updated_at": widget.updated_at.isoformat(),
                }
            )

        return WidgetResponse(
            success=True,
            message=f"Found {len(widgets_list)} widgets",
            data={"widgets": widgets_list, "total": total_count, "limit": limit, "offset": offset},
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to list widgets: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to list widgets")


_HEX_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")


def _accent_colors(value: Any) -> list[str]:
    """The assistant layout's gradient stops: only plain #rrggbb values, which end up in CSS."""
    if not isinstance(value, list):
        return []
    return [c for c in value if isinstance(c, str) and _HEX_COLOR.match(c)][:6]


def _categories(value: Any) -> list[dict[str, Any]]:
    """Topic chips for the assistant layout: [{id, label, icon, more}]. A topic with more is listed under the
    "+" until the user pins it as a chip."""
    if not isinstance(value, list):
        return []
    entries = [c for c in value if isinstance(c, dict) and c.get("id") and c.get("label")][:16]
    items = [
        {
            "id": str(c.get("id") or "")[:40],
            "label": str(c.get("label") or "")[:40],
            "icon": str(c.get("icon") or "")[:40],
        }
        for c in entries
    ]
    items = sanitize_list_values(items, ["id", "label", "icon"])
    for item, entry in zip(items, entries, strict=True):
        item["more"] = entry.get("more") is True
    return items


# Widget Public Config Endpoint
@widgets_router.get("/widgets/config")
async def get_widget_config(
    http_request: Request,
    lang: str | None = Query(None, max_length=20, description="Language to return widget text in (BCP-47)"),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Public endpoint to fetch widget + agent configuration.
    Authenticated via X-Widget-API-Key header.
    Returns agent name, avatar, description, suggestion prompts, and theme config
    so the embedded widget can render itself correctly without hardcoded values.

    Text saved for the requested language (``lang`` or the Accept-Language header) under
    ``theme_config["translations"]`` replaces the default text; anything not translated
    falls back to the default.
    """
    try:
        api_key = http_request.headers.get("X-Widget-API-Key")
        if not api_key:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Widget API key is required")

        widget = await WidgetAuthMiddleware.validate_api_key(api_key, db)
        if not widget:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or inactive widget API key")
        await _guard_widget_read(widget, http_request)

        result = await db.execute(
            select(Agent).filter(
                Agent.id == widget.agent_id,
                Agent.tenant_id == widget.tenant_id,
            )
        )
        agent = result.scalar_one_or_none()
        if not agent:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found")

        theme = widget.theme_config or {}
        language = normalize_language(lang) or language_from_accept_header(http_request.headers.get("Accept-Language"))
        text = translations_for(theme, language)

        def localized(field: str, default: Any) -> Any:
            value = text.get(field)
            return value if isinstance(value, str) and value.strip() else default

        suggestion_prompts = agent.suggestion_prompts or []
        if isinstance(text.get("suggestion_prompts"), list) and text["suggestion_prompts"]:
            suggestion_prompts = sanitize_suggestion_prompts(
                [item for item in text["suggestion_prompts"] if isinstance(item, dict)]
            )

        pre_chat = theme.get("pre_chat_form") or {}
        return {
            "widget_id": str(widget.id),
            "widget_name": widget.widget_name,
            "language": language,
            "agent_name": agent.agent_name,
            "agent_description": localized("agent_description", agent.description or ""),
            "agent_avatar": convert_s3_uri_to_presigned_url(agent.avatar or "", agent.tenant_id),
            "suggestion_prompts": suggestion_prompts,
            "theme": {
                "primary_color": theme.get("chat_primary_color") or theme.get("primaryColor") or "",
                "welcome_message": localized("welcome_message", theme.get("chat_welcome_message") or ""),
                "placeholder": localized("placeholder", theme.get("chat_placeholder") or ""),
                "title": localized("title", theme.get("chat_title") or ""),
                "privacy_policy_url": theme.get("privacy_policy_url") or "",
                "privacy_policy_text": localized("privacy_policy_text", theme.get("privacy_policy_text") or ""),
                # branding_text can be a string or False to hide the bar entirely
                "branding_text": theme.get("branding_text"),
                "branding_url": theme.get("branding_url") or "",
                # The "assistant" layout: a help panel with a greeting, starter questions grouped by
                # category, and step-by-step answers. "classic" (the default) is the original look.
                "layout": "assistant" if theme.get("layout") == "assistant" else "classic",
                # "none" hides the floating chat button; the host page opens the chat itself
                "launcher": "none" if theme.get("launcher") == "none" else "bubble",
                "assistant_name": localized("assistant_name", theme.get("assistant_name") or ""),
                "badge": localized("badge", theme.get("badge") or ""),
                "greeting": localized("greeting", theme.get("greeting") or ""),
                "subtitle": localized("subtitle", theme.get("subtitle") or ""),
                "disclaimer": localized("disclaimer", theme.get("disclaimer") or ""),
                "accent_colors": _accent_colors(theme.get("accent_colors")),
                "categories": _categories(text.get("categories") or theme.get("categories")),
            },
            # whether a message may carry pictures, and the limits the client should hold to
            "attachments": picture_settings(theme),
            "pre_chat_form": {
                "enabled": bool(pre_chat.get("enabled", False)),
                "show_name": bool(pre_chat.get("show_name", True)),
                "show_email": bool(pre_chat.get("show_email", True)),
                "show_phone": bool(pre_chat.get("show_phone", False)),
                "skippable": bool(pre_chat.get("skippable", True)),
            },
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get widget config: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to get widget config")


async def _routed_agent_id(db: AsyncSession, widget: Any, org_id: str | None) -> uuid.UUID:
    """The agent that answers this widget's chats for a user of ``org_id``: the organisation's own agent when the
    widget routes by organisation and has one for it, otherwise the widget's agent."""
    if widget.enable_agent_routing and org_id:
        route_result = await db.execute(
            select(WidgetAgentRoute).filter(
                WidgetAgentRoute.widget_id == widget.id,
                WidgetAgentRoute.external_org_id == org_id,
            )
        )
        route = route_result.scalar_one_or_none()
        if route:
            return route.agent_id
    return widget.agent_id


# The claim a host puts in a user's signed identity token to let that user see how much of the plan is used.
USAGE_CLAIM = "view_usage"


@widgets_router.get("/widgets/usage")
async def get_widget_usage(http_request: Request, db: AsyncSession = Depends(get_async_db)):
    """
    How much of the allowance this widget's chats draw on is used, for the widget to show its user.

    A widget's users are normally the workspace's customers, who are told nothing about its plan. This answers
    only for a user whose identity token, signed by the host with the widget's identity secret, carries
    ``"view_usage": true``: the host decides who that is (an account owner, say). Everyone else gets 403.

    ``usage`` is null when there is nothing to show (no active plan, or chats that are not metered).
    """
    api_key = http_request.headers.get("X-Widget-API-Key")
    if not api_key:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Widget API key is required")
    widget = await WidgetAuthMiddleware.validate_api_key(api_key, db)
    if not widget:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or inactive widget API key")
    await _guard_widget_read(widget, http_request)

    from src.services.billing.chat_billing_service import ChatBillingService
    from src.services.security.widget_identity import verify_user

    user_id = http_request.headers.get("X-Widget-User-Id")
    identity_token = http_request.headers.get("X-Widget-Identity-Token")
    # Only the signed token can carry the claim; the legacy user hash proves a user id and nothing else.
    if not user_id or not identity_token:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="A signed identity token is required")
    claims = verify_user(widget, user_id, identity_token=identity_token)
    if claims.get(USAGE_CLAIM) is not True:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This user may not see usage")

    agent_id = await _routed_agent_id(db, widget, claims.get("organization_id"))
    agent = (
        await db.execute(select(Agent.quota_pool).filter(Agent.id == agent_id, Agent.tenant_id == widget.tenant_id))
    ).first()
    if agent is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found")

    allowance = await ChatBillingService(db).chat_allowance(widget.tenant_id, agent_id, agent.quota_pool)
    if allowance is None:
        return {"usage": None}
    return {
        "usage": {
            "limit": allowance.limit,
            "used": allowance.used,
            "remaining": allowance.remaining,
            "renews_at": allowance.renews_at.isoformat() if allowance.renews_at else None,
        }
    }


@widgets_router.get("/widgets/chat/history")
async def get_widget_chat_history(
    http_request: Request,
    session_id: str | None = None,
    external_user_id: str | None = None,
    conversation_id: str | None = None,
    limit: int = Query(50, ge=1, le=100),
    db: AsyncSession = Depends(get_async_db),
):
    try:
        api_key = http_request.headers.get("X-Widget-API-Key")
        if not api_key:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Widget API key is required")

        widget = await WidgetAuthMiddleware.validate_api_key(api_key, db)
        if not widget:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or inactive widget API key")
        await _guard_widget_read(widget, http_request)

        from src.services.security.widget_identity import conversation_scope

        identity_scope = conversation_scope(widget, http_request, Conversation, external_user_id)

        if not session_id and not external_user_id and not conversation_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Either session_id, external_user_id, or conversation_id is required",
            )

        # Collect all agent IDs this widget can route to (default + all routed agents)
        # SECURITY: all routed agents must belong to the same tenant as the widget
        routes_result = await db.execute(select(WidgetAgentRoute).filter(WidgetAgentRoute.widget_id == widget.id))
        routed_agent_ids = {r.agent_id for r in routes_result.scalars().all()}
        routed_agent_ids.add(widget.agent_id)

        # Verify all agent IDs belong to the widget's tenant
        agents_result = await db.execute(
            select(Agent.id).filter(
                Agent.id.in_(routed_agent_ids),
                Agent.tenant_id == widget.tenant_id,
            )
        )
        valid_agent_ids = [row[0] for row in agents_result.all()]
        if not valid_agent_ids:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found")

        # Scope by conversation_id (direct lookup), external_user_id, or session_id
        if conversation_id:
            try:
                conv_uuid = uuid.UUID(conversation_id)
            except ValueError:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid conversation_id format")
            conversation_result = await db.execute(
                select(Conversation).filter(
                    *identity_scope,
                    Conversation.id == conv_uuid,
                    Conversation.agent_id.in_(valid_agent_ids),
                    Conversation.deleted_at.is_(None),
                )
            )
        elif external_user_id:
            conversation_result = await db.execute(
                select(Conversation)
                .filter(
                    *identity_scope,
                    Conversation.agent_id.in_(valid_agent_ids),
                    Conversation.external_user_id == external_user_id,
                    Conversation.status == ConversationStatus.ACTIVE,
                    Conversation.deleted_at.is_(None),
                )
                .order_by(Conversation.updated_at.desc())
                .limit(1)
            )
        else:
            conversation_result = await db.execute(
                select(Conversation).filter(
                    *identity_scope,
                    Conversation.agent_id.in_(valid_agent_ids),
                    Conversation.session_id == session_id,
                )
            )
        conversation = conversation_result.scalar_one_or_none()

        identifier = external_user_id or session_id
        if not conversation:
            return WidgetResponse(
                success=True, message="No chat history found", data={"identifier": identifier, "messages": []}
            )

        messages_result = await db.execute(
            select(Message)
            .filter(Message.conversation_id == conversation.id)
            .order_by(Message.created_at.desc())
            .limit(limit)
        )
        messages = messages_result.scalars().all()

        messages_list = []
        for msg in reversed(messages):
            messages_list.append(
                {
                    "id": str(msg.id),
                    "role": msg.role,
                    "content": msg.content,
                    "created_at": msg.created_at.isoformat() if msg.created_at else None,
                    "context": _page_label(msg),
                    # the user's own thumbs up (1) or down (-1) on this answer, if they gave one
                    "rating": (getattr(msg, "message_metadata", None) or {}).get("user_rating"),
                    # charts shown with this answer, so a reopened conversation shows them again
                    "charts": (getattr(msg, "message_metadata", None) or {}).get("charts") or [],
                    # and the cards, map and other rich parts
                    "blocks": (getattr(msg, "message_metadata", None) or {}).get("blocks") or [],
                    # pictures the user sent with this message, each as a short-lived link
                    "attachments": (
                        await asyncio.to_thread(picture_links, msg.attachments)
                        if getattr(msg, "attachments", None)
                        else []
                    ),
                }
            )

        return WidgetResponse(
            success=True,
            message=f"Found {len(messages_list)} messages",
            data={
                "identifier": identifier,
                "conversation_id": str(conversation.id),
                "messages": messages_list,
            },
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get chat history: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to get chat history")


# How much of a conversation's latest message its row in the list carries.
_SESSION_PREVIEW_CHARS = 160


def _page_label(message: Any) -> str | None:
    """The page a question was asked on, as the widget labelled it (page_context.label), else None."""
    metadata = getattr(message, "message_metadata", None) or {}
    page_context = metadata.get("page_context") if isinstance(metadata, dict) else None
    label = page_context.get("label") if isinstance(page_context, dict) else None
    return label[:120] if isinstance(label, str) and label.strip() else None


# NOTE: /widgets/sessions and /widgets/sessions/{id}/close MUST be defined before
# /widgets/{widget_id} so FastAPI doesn't swallow them as widget_id="sessions".


@widgets_router.get("/widgets/sessions")
async def list_widget_sessions(
    http_request: Request,
    page: int = Query(1, ge=1, le=10000),
    page_size: int = Query(20, ge=1, le=100),
    session_status: str | None = None,
    db: AsyncSession = Depends(get_async_db),
):
    """
    List sessions for an identified widget user.
    Authenticated via X-Widget-API-Key header. Requires user context (external_user_id).
    """
    from datetime import UTC, datetime

    from sqlalchemy import or_

    api_key = http_request.headers.get("X-Widget-API-Key")
    if not api_key:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Widget API key is required")

    widget = await WidgetAuthMiddleware.validate_api_key(api_key, db)
    if not widget:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or inactive widget API key")
    await _guard_widget_read(widget, http_request)

    external_user_id = http_request.headers.get("X-Widget-User-Id")
    if not external_user_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="X-Widget-User-Id header is required to list sessions",
        )

    from src.services.security.widget_identity import conversation_scope

    identity_scope = conversation_scope(widget, http_request, Conversation, external_user_id)

    # Build base filter: conversations for this user on this agent
    stmt = (
        select(Conversation)
        .filter(
            *identity_scope,
            Conversation.agent_id == widget.agent_id,
            Conversation.external_user_id == external_user_id,
            Conversation.deleted_at.is_(None),
        )
        .order_by(Conversation.last_activity_at.desc().nullslast())
    )

    if session_status == "active":
        stmt = stmt.filter(Conversation.status == ConversationStatus.ACTIVE, Conversation.closed_at.is_(None))
    elif session_status == "closed":
        stmt = stmt.filter(or_(Conversation.status != ConversationStatus.ACTIVE, Conversation.closed_at.isnot(None)))

    offset = (page - 1) * page_size
    result = await db.execute(stmt.offset(offset).limit(page_size))
    conversations = result.scalars().all()

    from src.models.message import Message

    # Batch-load the first user message for every conversation in one query
    # instead of firing N separate queries (one per conversation).
    conv_ids = [conv.id for conv in conversations]
    if conv_ids:
        first_msgs_result = await db.execute(
            select(Message)
            .distinct(Message.conversation_id)
            .filter(
                Message.conversation_id.in_(conv_ids),
                Message.role == "USER",
            )
            .order_by(Message.conversation_id, Message.created_at.asc())
        )
        first_msgs_by_conv = {msg.conversation_id: msg for msg in first_msgs_result.scalars().all()}
        # The latest thing said in each, for the list's preview line: one more query, and only the
        # start of the text.
        last_msgs_result = await db.execute(
            select(Message.conversation_id, Message.role, func.left(Message.content, _SESSION_PREVIEW_CHARS))
            .distinct(Message.conversation_id)
            .filter(
                Message.conversation_id.in_(conv_ids),
                Message.role.in_((MessageRole.USER, MessageRole.ASSISTANT, MessageRole.OPERATOR)),
            )
            .order_by(Message.conversation_id, Message.created_at.desc())
        )
        last_msgs_by_conv = {row[0]: (row[1], row[2]) for row in last_msgs_result.all()}
    else:
        first_msgs_by_conv = {}
        last_msgs_by_conv = {}

    sessions = []
    for conv in conversations:
        first_msg = first_msgs_by_conv.get(conv.id)

        # Skip conversations with no user messages (empty sessions)
        if not first_msg:
            continue

        first_message_preview = first_msg.content[:80] if first_msg.content else None

        is_closed = conv.closed_at is not None or conv.status != ConversationStatus.ACTIVE
        last_role, last_text = last_msgs_by_conv.get(conv.id, (None, None))
        sessions.append(
            {
                "id": str(conv.id),
                "first_message": first_message_preview,
                "last_message": last_text or None,
                "last_message_role": str(getattr(last_role, "value", last_role)) if last_text else None,
                "closed_at": conv.closed_at.isoformat() if conv.closed_at else None,
                "context": _page_label(first_msg),
                "last_activity_at": (
                    conv.last_activity_at.isoformat() if conv.last_activity_at else conv.created_at.isoformat()
                ),
                "status": "closed" if is_closed else "active",
                "created_at": conv.created_at.isoformat(),
            }
        )

    return WidgetResponse(
        success=True,
        message=f"Found {len(sessions)} sessions",
        data={"sessions": sessions, "page": page, "page_size": page_size},
    )


@widgets_router.delete("/widgets/sessions/{session_id}")
async def delete_widget_session(
    session_id: str,
    http_request: Request,
    db: AsyncSession = Depends(get_async_db),
):
    """
    Delete one of an identified widget user's own chats, so it leaves their recent chats.
    Authenticated via X-Widget-API-Key and the user's identity, like listing them. A soft delete
    (deleted_at is set; the row and its messages are kept).
    """
    from datetime import UTC, datetime

    try:
        session_uuid = uuid.UUID(session_id)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid session ID format")

    api_key = http_request.headers.get("X-Widget-API-Key")
    if not api_key:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Widget API key is required")
    widget = await WidgetAuthMiddleware.validate_api_key(api_key, db)
    if not widget:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or inactive widget API key")
    await _guard_widget_read(widget, http_request)

    external_user_id = http_request.headers.get("X-Widget-User-Id")
    if not external_user_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="X-Widget-User-Id header is required to delete a session",
        )

    from src.services.security.widget_identity import conversation_scope

    result = await db.execute(
        select(Conversation).filter(
            *conversation_scope(widget, http_request, Conversation, external_user_id),
            Conversation.id == session_uuid,
            Conversation.agent_id == widget.agent_id,
            Conversation.external_user_id == external_user_id,
            Conversation.deleted_at.is_(None),
        )
    )
    conversation = result.scalar_one_or_none()
    if not conversation:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")

    conversation.deleted_at = datetime.now(UTC)
    await db.commit()
    return WidgetResponse(success=True, message="Session deleted", data={"id": session_id})


@widgets_router.post("/widgets/sessions/{session_id}/close")
async def close_widget_session(
    session_id: str,
    http_request: Request,
    db: AsyncSession = Depends(get_async_db),
):
    """
    Close a widget session. Sets closed_at and archives the conversation.
    Accepts either X-Widget-API-Key (widget/Flutter clients) or Bearer token (dashboard admins).
    """
    from datetime import UTC, datetime

    try:
        session_uuid = uuid.UUID(session_id)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid session ID format")

    api_key = http_request.headers.get("X-Widget-API-Key")
    bearer = http_request.headers.get("Authorization", "")

    if api_key:
        # Widget/Flutter client path — verify API key and scope to widget's agent
        widget = await WidgetAuthMiddleware.validate_api_key(api_key, db)
        if not widget:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or inactive widget API key")
        # Same domain allow-list and per-visitor limit as the other widget-key routes
        await _guard_widget_read(widget, http_request)

        external_user_id = http_request.headers.get("X-Widget-User-Id")
        from src.services.security.widget_identity import conversation_scope

        filters = [
            *conversation_scope(widget, http_request, Conversation, external_user_id),
            Conversation.id == session_uuid,
            Conversation.agent_id == widget.agent_id,
            Conversation.deleted_at.is_(None),
        ]
        if external_user_id:
            filters.append(Conversation.external_user_id == external_user_id)

    elif bearer.startswith("Bearer "):
        # Dashboard admin path — verify JWT and scope to tenant
        from src.middleware.auth_middleware import authenticate_tenant_token
        from src.models.tenant import TenantAccountJoin

        # SECURITY: the same checks as every dashboard route — an access token only, never a
        # "2FA setup only" session, revocation, and an SSO session only for its own tenant.
        account, tenant_id = await authenticate_tenant_token(bearer[7:], db)
        account_id = account.id

        # Verify membership and admin/owner role
        membership = await db.execute(
            select(TenantAccountJoin).filter(
                TenantAccountJoin.tenant_id == tenant_id,
                TenantAccountJoin.account_id == account_id,
            )
        )
        join = membership.scalar_one_or_none()
        if not join or not join.is_admin:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Insufficient permissions")

        # Scope conversation to tenant via agent join
        from src.models.agent import Agent as AgentModel

        filters = [
            Conversation.id == session_uuid,
            Conversation.deleted_at.is_(None),
            AgentModel.tenant_id == tenant_id,
        ]
        # Rewrite to use join below
        result = await db.execute(
            select(Conversation).join(AgentModel, Conversation.agent_id == AgentModel.id).filter(*filters)
        )
        conversation = result.scalar_one_or_none()
        if not conversation:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")

        conversation.closed_at = datetime.now(UTC)
        conversation.status = ConversationStatus.ARCHIVED
        await db.commit()
        return WidgetResponse(success=True, message="Session closed", data={"id": session_id})

    else:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")

    result = await db.execute(select(Conversation).filter(*filters))
    conversation = result.scalar_one_or_none()
    if not conversation:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")

    conversation.closed_at = datetime.now(UTC)
    conversation.status = ConversationStatus.ARCHIVED
    await db.commit()

    return WidgetResponse(success=True, message="Session closed", data={"id": session_id})


async def _widget_user_conversation(session_id: str, http_request: Request, db: AsyncSession):
    """The widget and the caller's own conversation, for the widget-key routes that rate a chat."""
    try:
        session_uuid = uuid.UUID(session_id)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid session ID format")
    api_key = http_request.headers.get("X-Widget-API-Key")
    widget = await WidgetAuthMiddleware.validate_api_key(api_key, db) if api_key else None
    if not widget:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or inactive widget API key")
    await _guard_widget_read(widget, http_request)

    from src.services.security.widget_identity import conversation_scope

    result = await db.execute(
        select(Conversation)
        .join(Agent, Conversation.agent_id == Agent.id)
        .filter(
            *conversation_scope(widget, http_request, Conversation),
            Conversation.id == session_uuid,
            Conversation.deleted_at.is_(None),
            Agent.tenant_id == widget.tenant_id,
        )
    )
    conversation = result.scalar_one_or_none()
    if not conversation:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")
    return widget, conversation


class WidgetAnswerRating(BaseModel):
    message_id: uuid.UUID
    rating: Literal[-1, 1] = Field(..., description="1 for a thumbs up, -1 for a thumbs down")


@widgets_router.post("/widgets/sessions/{session_id}/answer-rating")
async def rate_widget_answer(
    session_id: str,
    body: WidgetAnswerRating,
    http_request: Request,
    db: AsyncSession = Depends(get_async_db),
):
    """The end user's thumbs up or down on one answer of their own conversation."""
    widget, conversation = await _widget_user_conversation(session_id, http_request, db)
    result = await db.execute(
        select(Message).filter(
            Message.id == body.message_id,
            Message.conversation_id == conversation.id,
            Message.role == MessageRole.ASSISTANT,
        )
    )
    answer = result.scalar_one_or_none()
    if not answer:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Answer not found")

    answer.message_metadata = {**(answer.message_metadata or {}), "user_rating": body.rating}
    await db.commit()

    from src.services.eval.feedback_service import record_feedback

    record_feedback(
        message_id=str(answer.id),
        agent_id=conversation.agent_id,
        tenant_id=widget.tenant_id,
        channel="widget",
        rating=body.rating,
    )
    return WidgetResponse(success=True, message="Rating saved", data={"message_id": str(answer.id)})


class WidgetSatisfaction(BaseModel):
    score: int = Field(..., ge=1, le=5, description="1 (very unhappy) to 5 (very happy)")


@widgets_router.post("/widgets/sessions/{session_id}/satisfaction")
async def rate_widget_session(
    session_id: str,
    body: WidgetSatisfaction,
    http_request: Request,
    db: AsyncSession = Depends(get_async_db),
):
    """The end user's answer to "How satisfied are you with the support you received?" for their own conversation."""
    widget, conversation = await _widget_user_conversation(session_id, http_request, db)

    from src.services.eval.outcome_service import record_explicit_outcome

    record_explicit_outcome(
        conversation_id=conversation.id,
        agent_id=conversation.agent_id,
        tenant_id=widget.tenant_id,
        helpful=body.score >= 4,
        score=body.score,
    )
    return WidgetResponse(success=True, message="Thank you", data={"id": session_id})


@widgets_router.get("/widgets/{widget_id}", response_model=WidgetResponse)
async def get_widget(
    widget_id: str,
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    db: AsyncSession = Depends(get_async_db),
):
    try:
        try:
            widget_uuid = uuid.UUID(widget_id)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid widget ID format")

        # Eager load agent to prevent N+1 query
        result = await db.execute(
            select(AgentWidget)
            .options(joinedload(AgentWidget.agent))
            .filter(AgentWidget.id == widget_uuid, AgentWidget.tenant_id == tenant_id)
        )
        widget = result.scalar_one_or_none()

        if not widget:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Widget with ID '{widget_id}' not found")

        return WidgetResponse(
            success=True,
            message="Widget details retrieved",
            data={
                "widget_id": str(widget.id),
                "widget_name": widget.widget_name,
                # Never the stored key value (ciphertext, or the plain key on old rows); the embed code has the key
                "key_prefix": widget.key_prefix,
                "agent_id": str(widget.agent_id),
                "agent_name": widget.agent.agent_name,
                "allowed_domains": widget.allowed_domains,
                "theme_config": widget.theme_config,
                "rate_limit": widget.rate_limit,
                "is_active": widget.is_active,
                "identity_verification_required": widget.identity_verification_required,
                "enable_agent_routing": widget.enable_agent_routing,
                "created_at": widget.created_at.isoformat(),
                "updated_at": widget.updated_at.isoformat(),
            },
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get widget: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to get widget details")


@widgets_router.put("/widgets/{widget_id}", response_model=WidgetResponse)
async def update_widget(
    widget_id: str,
    request: UpdateWidgetRequest,
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    db: AsyncSession = Depends(get_async_db),
    # Admins only: these settings decide who may use the public widget key and how much it may spend
    _: None = Depends(require_role(AccountRole.ADMIN)),
):
    try:
        try:
            widget_uuid = uuid.UUID(widget_id)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid widget ID format")

        result = await db.execute(
            select(AgentWidget).filter(AgentWidget.id == widget_uuid, AgentWidget.tenant_id == tenant_id)
        )
        widget = result.scalar_one_or_none()

        if not widget:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Widget with ID '{widget_id}' not found")

        if request.widget_name is not None:
            widget.widget_name = request.widget_name
        if request.allowed_domains is not None:
            widget.allowed_domains = request.allowed_domains
        if request.theme_config is not None:
            widget.theme_config = request.theme_config
        if request.rate_limit is not None:
            widget.rate_limit = request.rate_limit
        if request.is_active is not None:
            widget.is_active = request.is_active
        if request.identity_verification_required is not None:
            widget.identity_verification_required = request.identity_verification_required
        if request.enable_agent_routing is not None:
            widget.enable_agent_routing = request.enable_agent_routing
        if request.mobile_allowed is not None:
            widget.mobile_allowed = request.mobile_allowed

        await db.commit()
        await db.refresh(widget)
        await invalidate_widget_cache(widget.key_prefix)

        return WidgetResponse(
            success=True,
            message=f"Widget '{widget.widget_name}' updated successfully",
            data={
                "widget_id": str(widget.id),
                "widget_name": widget.widget_name,
                "allowed_domains": widget.allowed_domains,
                "theme_config": widget.theme_config,
                "rate_limit": widget.rate_limit,
                "is_active": widget.is_active,
                "identity_verification_required": widget.identity_verification_required,
                "enable_agent_routing": widget.enable_agent_routing,
                "updated_at": widget.updated_at.isoformat(),
            },
        )

    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Failed to update widget: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to update widget")


@widgets_router.delete("/widgets/{widget_id}", response_model=WidgetResponse)
async def delete_widget(
    widget_id: str,
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    db: AsyncSession = Depends(get_async_db),
    # Admins only: deleting takes a live widget (and its key) away from the whole tenant
    _: None = Depends(require_role(AccountRole.ADMIN)),
):
    try:
        try:
            widget_uuid = uuid.UUID(widget_id)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid widget ID format")

        result = await db.execute(
            select(AgentWidget).filter(AgentWidget.id == widget_uuid, AgentWidget.tenant_id == tenant_id)
        )
        widget = result.scalar_one_or_none()

        if not widget:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Widget with ID '{widget_id}' not found")

        widget_name = widget.widget_name
        key_prefix = widget.key_prefix
        await db.delete(widget)
        await db.commit()
        await invalidate_widget_cache(key_prefix)

        return WidgetResponse(success=True, message=f"Widget '{widget_name}' deleted successfully")

    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Failed to delete widget: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to delete widget")


@widgets_router.post("/widgets/{widget_id}/regenerate-key", response_model=WidgetResponse)
async def regenerate_api_key(
    widget_id: str,
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    db: AsyncSession = Depends(get_async_db),
    _: None = Depends(require_role(AccountRole.ADMIN)),
):
    try:
        try:
            widget_uuid = uuid.UUID(widget_id)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid widget ID format")

        result = await db.execute(
            select(AgentWidget).filter(AgentWidget.id == widget_uuid, AgentWidget.tenant_id == tenant_id)
        )
        widget = result.scalar_one_or_none()

        if not widget:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Widget with ID '{widget_id}' not found")

        old_key_prefix = widget.key_prefix
        plain_key, encrypted_key, key_prefix = generate_api_key()
        widget.api_key = encrypted_key
        widget.key_prefix = key_prefix
        await db.commit()
        await db.refresh(widget)
        await invalidate_widget_cache(old_key_prefix)

        return WidgetResponse(
            success=True,
            message="API key regenerated successfully",
            data={"widget_id": str(widget.id), "api_key": plain_key},
        )

    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Failed to regenerate API key: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to regenerate API key")


@widgets_router.post("/widgets/{widget_id}/regenerate-identity-secret", response_model=WidgetResponse)
async def regenerate_identity_secret(
    widget_id: str,
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    db: AsyncSession = Depends(get_async_db),
    _: None = Depends(require_role(AccountRole.ADMIN)),
):
    """Regenerate the HMAC identity secret. Returns the new plaintext secret once."""
    try:
        try:
            widget_uuid = uuid.UUID(widget_id)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid widget ID format")

        result = await db.execute(
            select(AgentWidget).filter(AgentWidget.id == widget_uuid, AgentWidget.tenant_id == tenant_id)
        )
        widget = result.scalar_one_or_none()
        if not widget:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Widget with ID '{widget_id}' not found")

        from src.services.agents.security import encrypt_value

        plain_secret = secrets.token_urlsafe(32)
        widget.identity_secret = encrypt_value(plain_secret)
        await db.commit()
        await invalidate_widget_cache(widget.key_prefix)

        return WidgetResponse(
            success=True,
            message="Identity secret regenerated successfully",
            data={"widget_id": str(widget.id), "identity_secret": plain_secret},
        )

    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Failed to regenerate identity secret: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to regenerate secret")


@widgets_router.get("/widgets/{widget_id}/routes", response_model=WidgetResponse)
async def list_widget_routes(
    widget_id: str,
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    db: AsyncSession = Depends(get_async_db),
):
    """List all org→agent routes for this widget."""
    try:
        try:
            widget_uuid = uuid.UUID(widget_id)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid widget ID format")

        result = await db.execute(
            select(AgentWidget).filter(AgentWidget.id == widget_uuid, AgentWidget.tenant_id == tenant_id)
        )
        widget = result.scalar_one_or_none()
        if not widget:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Widget with ID '{widget_id}' not found")

        routes_result = await db.execute(select(WidgetAgentRoute).filter(WidgetAgentRoute.widget_id == widget_uuid))
        routes = routes_result.scalars().all()

        return WidgetResponse(
            success=True,
            message=f"Found {len(routes)} routes",
            data={
                "widget_id": widget_id,
                "routes": [
                    {
                        "external_org_id": r.external_org_id,
                        "agent_id": str(r.agent_id),
                        "created_at": r.created_at.isoformat(),
                    }
                    for r in routes
                ],
            },
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to list routes: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to list routes")


@widgets_router.put("/widgets/{widget_id}/routes", response_model=WidgetResponse)
async def set_widget_routes(
    widget_id: str,
    routes: list[WidgetAgentRouteSchema],
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    db: AsyncSession = Depends(get_async_db),
    _: None = Depends(require_role(AccountRole.ADMIN)),
):
    """Bulk-replace all org→agent routes for this widget."""
    try:
        try:
            widget_uuid = uuid.UUID(widget_id)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid widget ID format")

        result = await db.execute(
            select(AgentWidget).filter(AgentWidget.id == widget_uuid, AgentWidget.tenant_id == tenant_id)
        )
        widget = result.scalar_one_or_none()
        if not widget:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Widget with ID '{widget_id}' not found")

        # Validate all agent IDs belong to the same tenant
        for route in routes:
            agent_result = await db.execute(
                select(Agent).filter(Agent.id == route.agent_id, Agent.tenant_id == tenant_id)
            )
            if not agent_result.scalar_one_or_none():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Agent {route.agent_id} not found or belongs to a different tenant",
                )

        # Delete existing routes with a single statement (avoids flush/ordering issues)
        await db.execute(delete(WidgetAgentRoute).where(WidgetAgentRoute.widget_id == widget_uuid))

        # Insert new routes
        for route in routes:
            db.add(
                WidgetAgentRoute(
                    widget_id=widget_uuid,
                    external_org_id=route.external_org_id,
                    agent_id=route.agent_id,
                )
            )

        await db.commit()

        return WidgetResponse(
            success=True,
            message=f"Set {len(routes)} routes",
            data={"widget_id": widget_id, "route_count": len(routes)},
        )

    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Failed to set routes: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to set routes")


@widgets_router.delete("/widgets/{widget_id}/routes/{external_org_id}", response_model=WidgetResponse)
async def delete_widget_route(
    widget_id: str,
    external_org_id: str,
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    db: AsyncSession = Depends(get_async_db),
    _: None = Depends(require_role(AccountRole.ADMIN)),
):
    """Remove a single org→agent route."""
    try:
        try:
            widget_uuid = uuid.UUID(widget_id)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid widget ID format")

        result = await db.execute(
            select(AgentWidget).filter(AgentWidget.id == widget_uuid, AgentWidget.tenant_id == tenant_id)
        )
        if not result.scalar_one_or_none():
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Widget with ID '{widget_id}' not found")

        route_result = await db.execute(
            select(WidgetAgentRoute).filter(
                WidgetAgentRoute.widget_id == widget_uuid,
                WidgetAgentRoute.external_org_id == external_org_id,
            )
        )
        route = route_result.scalar_one_or_none()
        if not route:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Route not found")

        await db.delete(route)
        await db.commit()

        return WidgetResponse(success=True, message=f"Route for org '{external_org_id}' deleted")

    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Failed to delete route: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to delete route")


@widgets_router.get("/widgets/{widget_id}/embed-code", response_model=WidgetResponse)
async def get_embed_code(
    widget_id: str,
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    db: AsyncSession = Depends(get_async_db),
):
    try:
        try:
            widget_uuid = uuid.UUID(widget_id)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid widget ID format")

        result = await db.execute(
            select(AgentWidget).filter(AgentWidget.id == widget_uuid, AgentWidget.tenant_id == tenant_id)
        )
        widget = result.scalar_one_or_none()

        if not widget:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Widget with ID '{widget_id}' not found")

        settings = get_settings()
        widget_js_url = settings.widget_js_url
        public_api_url = settings.public_api_url

        # Decrypt API key for embed code display (keys may be stored encrypted)
        from src.services.agents.security import decrypt_value

        try:
            display_api_key = decrypt_value(widget.api_key)
        except Exception:
            display_api_key = widget.api_key  # already plain (legacy)

        embed_code = f"""<!-- Synkora Agent Widget -->
<div id="synkora-widget-{widget_id}"></div>
<script src="{widget_js_url}"></script>
<script>
  SynkoraWidget.init({{
    widgetId: '{widget_id}',
    apiKey: '{display_api_key}',
    containerId: 'synkora-widget-{widget_id}',
    apiUrl: '{public_api_url}'
  }});
</script>"""

        return WidgetResponse(
            success=True, message="Embed code generated", data={"widget_id": str(widget.id), "embed_code": embed_code}
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to generate embed code: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to generate embed code")


@widgets_router.get("/widgets/{widget_id}/analytics", response_model=WidgetResponse)
async def get_widget_analytics(
    widget_id: str,
    limit: int = 100,
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    db: AsyncSession = Depends(get_async_db),
):
    try:
        try:
            widget_uuid = uuid.UUID(widget_id)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid widget ID format")

        result = await db.execute(
            select(AgentWidget).filter(AgentWidget.id == widget_uuid, AgentWidget.tenant_id == tenant_id)
        )
        widget = result.scalar_one_or_none()

        if not widget:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Widget with ID '{widget_id}' not found")

        analytics_result = await db.execute(
            select(WidgetAnalytics)
            .filter(WidgetAnalytics.widget_id == widget_uuid)
            .order_by(WidgetAnalytics.created_at.desc())
            .limit(limit)
        )
        analytics = analytics_result.scalars().all()

        analytics_list = []
        for record in analytics:
            analytics_list.append(
                {
                    "session_id": record.session_id,
                    "messages_count": record.messages_count,
                    "domain": record.domain,
                    "user_agent": record.user_agent,
                    "created_at": record.created_at.isoformat(),
                }
            )

        total_sessions = len({a.session_id for a in analytics})
        total_messages = sum(a.messages_count for a in analytics)
        unique_domains = len({a.domain for a in analytics if a.domain})

        return WidgetResponse(
            success=True,
            message=f"Found {len(analytics_list)} analytics records",
            data={
                "widget_id": str(widget.id),
                "widget_name": widget.widget_name,
                "analytics": analytics_list,
                "summary": {
                    "total_sessions": total_sessions,
                    "total_messages": total_messages,
                    "unique_domains": unique_domains,
                },
            },
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get widget analytics: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to get analytics")


_PAGE_CONTEXT_MAX_BYTES = 500


# A widget's users are the workspace's customers. Its plan, quota or credits are the workspace owner's business, so
# a chat refused for billing reasons tells them only that the assistant cannot answer now.
_END_USER_UNAVAILABLE = "The assistant can't reply right now. Please try again later."


def _end_user_error(event: dict[str, Any], sees_usage: bool = False) -> dict[str, Any] | None:
    """The error event a widget user sees in place of a billing one, or None when the event can go out unchanged.

    A user the host lets see usage (``USAGE_CLAIM``) is told when the reason is a used-up allowance, by the error
    code alone: the widget words it, and one that does not know the code shows the same neutral text as everyone.
    """
    from src.services.billing.chat_billing_service import BillingErrorCode

    code = event.get("error_code")
    if code not in {c.value for c in BillingErrorCode}:
        return None
    used_up = code in (BillingErrorCode.QUOTA_EXCEEDED.value, BillingErrorCode.INSUFFICIENT_CREDITS.value)
    return {
        "type": "error",
        "error": _END_USER_UNAVAILABLE,
        "error_code": "USAGE_LIMIT_REACHED" if sees_usage and used_up else "ASSISTANT_UNAVAILABLE",
    }


def _cap_page_context(page_context: dict[str, Any] | None) -> dict[str, Any] | None:
    """Enforce a size cap and JSON-serializability check on host-supplied page_context.

    Returns None (and logs a warning) if page_context is oversized or not JSON-serializable,
    so a misbehaving host app can't bloat prompts or crash serialization downstream.
    """
    if page_context is None:
        return None
    try:
        serialized = json.dumps(page_context)
    except (TypeError, ValueError) as e:
        logger.warning(f"Discarding non-JSON-serializable page_context: {e}")
        return None
    if len(serialized.encode("utf-8")) > _PAGE_CONTEXT_MAX_BYTES:
        logger.warning(
            f"Discarding oversized page_context ({len(serialized.encode('utf-8'))} bytes > "
            f"{_PAGE_CONTEXT_MAX_BYTES} byte cap)"
        )
        return None
    return page_context


# Widget Chat Endpoints
class WidgetPicture(BaseModel):
    """A picture sent with a widget message. Only ``data`` is used; see widget_pictures for how it is checked."""

    data: str = Field(..., min_length=1, max_length=MAX_PICTURE_BASE64_CHARS, description="The picture, as base64")
    name: str | None = Field(None, max_length=255, description="Not used: the stored picture gets its own name")
    mime_type: str | None = Field(None, max_length=100, description="Not used: the type is read from the picture")


class WidgetChatRequest(BaseModel):
    """Request model for widget chat."""

    message: str = Field(..., description="User message")
    attachments: list[WidgetPicture] | None = Field(
        None,
        max_length=MAX_PICTURES,
        description="Pictures sent with the message, where the widget allows them (allow_pictures)",
    )
    session_id: str | None = Field(None, description="Session ID for conversation continuity")
    conversation_id: str | None = Field(None, description="Conversation ID if continuing existing chat")
    user: WidgetUserContext | None = Field(None, description="Identified user context from SaaS platform")
    user_hash: str | None = Field(None, description="Legacy proof of user ID only")
    identity_token: str | None = Field(None, description="Short-lived signed user and organization assertion")
    session_token: str | None = Field(None, description="Server-issued anonymous session capability")
    source: str | None = Field(None, description="Channel source: flutter | widget | chrome (defaults to widget)")
    force_new: bool = Field(
        False, description="When true, always create a new conversation instead of resuming the latest active one"
    )
    # Pre-chat form collected fields (optional, passed on first message)
    user_email: str | None = Field(None, description="Email collected from pre-chat form")
    user_phone: str | None = Field(None, description="Phone collected from pre-chat form")
    page_context: dict[str, Any] | None = Field(
        None, description="Host-app-supplied context describing what the end user is currently looking at"
    )
    language: str | None = Field(
        None,
        max_length=20,
        description="Language of the client UI as a BCP-47 code (e.g. 'de'); the agent replies in it by default",
    )
    pages: list[dict[str, Any]] | None = Field(
        None,
        max_length=200,
        description="Pages of the host app this user can open, as {path, title, description}; the assistant "
        "layout links answers to them",
    )


_PAGE_PATH = re.compile(r"^/(?!/)[^\s<>()\[\]`]{0,199}$")
# A page of one record names the record's id as a whole path segment, for example /trips/{id}.
_PAGE_PATH_PART = re.compile(r"^(?:[^{}]*|\{[a-z][a-z0-9_]{0,30}\})$")


def _is_page_path(path: Any) -> bool:
    """An in-app path, where braces are only used for a whole-segment placeholder such as {id}."""
    if not isinstance(path, str) or not _PAGE_PATH.match(path):
        return False
    return (
        all(_PAGE_PATH_PART.match(part) for part in path.split("?")[0].split("/")) and "{" not in path.partition("?")[2]
    )


def _site_pages(pages: list[dict[str, Any]] | None) -> list[dict[str, str]]:
    """The host app's pages the agent may link to. Entries without a usable in-app path or title are dropped."""
    result: list[dict[str, str]] = []
    for page in pages or []:
        if not isinstance(page, dict):
            continue
        path = page.get("path")
        title = " ".join(str(page.get("title") or "").split())[:80]
        if not _is_page_path(path) or not title:
            continue
        description = " ".join(str(page.get("description") or "").split())[:200]
        result.append({"path": path, "title": title, "description": description})
        if len(result) == 100:
            break
    return result


class PushRegisterRequest(BaseModel):
    """Request model for registering an FCM push token."""

    fcm_token: str = Field(..., description="FCM device token")
    platform: str = Field(..., description="Platform: android | ios | web")
    conversation_id: str | None = Field(None, description="Active conversation ID to link to this token")
    user_id: str | None = Field(None, description="App-side user identifier for per-user push targeting")


@widgets_router.post("/widgets/push/register")
async def register_push_token(
    request: PushRegisterRequest, http_request: Request, db: AsyncSession = Depends(get_async_db)
):
    """
    Register an FCM device token for push notifications.
    Safe to call on every app launch — upserts on (widget_id, fcm_token).
    """
    import uuid as uuid_mod

    from src.models.widget_push_subscription import WidgetPushSubscription

    api_key = http_request.headers.get("X-Widget-API-Key")
    if not api_key:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Widget API key is required")

    widget = await WidgetAuthMiddleware.validate_api_key(api_key, db)
    if not widget:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or inactive widget API key")
    await _guard_widget_read(widget, http_request)

    if request.platform not in ("android", "ios", "web"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="platform must be android, ios, or web")

    conversation_uuid = None
    if request.conversation_id:
        try:
            conversation_uuid = uuid_mod.UUID(request.conversation_id)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid conversation_id format")

    from src.services.security.widget_identity import conversation_scope

    identity_scope = conversation_scope(widget, http_request, Conversation, request.user_id)
    if conversation_uuid:
        owned = await db.execute(
            select(Conversation).filter(
                *identity_scope,
                Conversation.id == conversation_uuid,
                Conversation.agent_id == widget.agent_id,
                Conversation.deleted_at.is_(None),
            )
        )
        if owned.scalar_one_or_none() is None:
            raise HTTPException(404, "Conversation not found")

    # Upsert: find existing by (widget_id, fcm_token) and update, or create new
    result = await db.execute(
        select(WidgetPushSubscription).filter(
            WidgetPushSubscription.widget_id == widget.id,
            WidgetPushSubscription.fcm_token == request.fcm_token,
        )
    )
    sub = result.scalar_one_or_none()

    if sub:
        sub.platform = request.platform
        if conversation_uuid:
            sub.conversation_id = conversation_uuid
        if request.user_id is not None:
            sub.external_user_id = request.user_id
    else:
        sub = WidgetPushSubscription(
            widget_id=widget.id,
            tenant_id=widget.tenant_id,
            conversation_id=conversation_uuid,
            fcm_token=request.fcm_token,
            platform=request.platform,
            external_user_id=request.user_id,
        )
        db.add(sub)

    await db.commit()

    # Subscribe token to FCM topics for bulk/user-targeted sends (fire-and-forget)
    widget_topic_id = str(widget.id).replace("-", "")
    _fire_subscribe_to_topics(request.fcm_token, widget_topic_id, request.user_id, widget)

    return {"registered": True}


def _fire_subscribe_to_topics(fcm_token: str, widget_topic_id: str, user_id: str | None, widget: Any) -> None:
    """
    Subscribe the FCM token to topics in a background thread (fire-and-forget).
    Topics:
      synkora_w_{widget_topic_id}                    — all subscribers for this widget (bulk send)
      synkora_w_{widget_topic_id}_u_{safe_user_id}   — per-user targeting (when user_id provided)
    Failure is silent — topic subscription is best-effort.
    """
    import re
    import threading

    def _subscribe() -> None:
        try:
            import firebase_admin
            from firebase_admin import credentials, messaging
            from src.utils.encryption import decrypt_value

            if not widget.fcm_server_key:
                return

            try:
                fcm_key = decrypt_value(widget.fcm_server_key)
            except Exception:
                fcm_key = widget.fcm_server_key

            app_name = f"synkora_{abs(hash(fcm_key))}"
            try:
                app = firebase_admin.get_app(app_name)
            except ValueError:
                cred = credentials.Certificate(fcm_key)
                app = firebase_admin.initialize_app(cred, name=app_name)

            # Subscribe to widget-wide topic
            bulk_topic = f"synkora_w_{widget_topic_id}"
            messaging.subscribe_to_topic([fcm_token], bulk_topic, app=app)

            # Subscribe to per-user topic if user_id provided
            if user_id:
                safe_uid = re.sub(r"[^a-zA-Z0-9_-]", "_", user_id)[:100]
                user_topic = f"synkora_w_{widget_topic_id}_u_{safe_uid}"
                messaging.subscribe_to_topic([fcm_token], user_topic, app=app)

        except Exception as e:
            logger.warning(f"FCM topic subscription failed (non-critical): {e}")

    threading.Thread(target=_subscribe, daemon=True).start()


@widgets_router.post("/widgets/chat")
async def widget_chat(request: WidgetChatRequest, http_request: Request, db: AsyncSession = Depends(get_async_db)):
    """
    Send a message to the agent via widget with advanced prompt injection protection.
    """
    try:
        # Get API key from header
        api_key = http_request.headers.get("X-Widget-API-Key")
        if not api_key:
            logger.warning("widget chat rejected: reason=missing_api_key")
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Widget API key is required")

        # Validate API key and get widget
        widget = await WidgetAuthMiddleware.validate_api_key(api_key, db)
        if not widget:
            # key_prefix only — never log the full key, even on rejection.
            logger.warning(f"widget chat rejected: reason=invalid_api_key key_prefix={api_key[:20]!r}")
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or inactive widget API key")

        # Enforce size/serializability cap on host-supplied page_context before it's used anywhere
        page_context = _cap_page_context(request.page_context)

        # Validate domain — skip check for mobile SDK requests (no Origin header) when mobile_allowed=True
        origin = http_request.headers.get("Origin") or http_request.headers.get("Referer")
        is_mobile_request = not origin
        logger.info(
            f"widget chat request: widget_id={widget.id} source={request.source} "
            f"has_user={bool(request.user)} user_id={request.user.id if request.user else None} "
            f"has_user_hash={bool(request.user_hash)} has_identity_token={bool(request.identity_token)} "
            f"origin={origin!r} is_mobile_request={is_mobile_request} "
            f"mobile_allowed={getattr(widget, 'mobile_allowed', False)}"
        )
        if not (is_mobile_request and getattr(widget, "mobile_allowed", False)):
            if not WidgetAuthMiddleware.validate_domain(widget, origin):
                logger.warning(
                    f"widget chat rejected: widget_id={widget.id} reason=domain_not_allowed "
                    f"origin={origin!r} allowed_domains={widget.allowed_domains} mobile_allowed="
                    f"{getattr(widget, 'mobile_allowed', False)} is_mobile_request={is_mobile_request}"
                )
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Domain not allowed for this widget")

        # Check rate limit: the visitor's own share first (so a visitor who is over it does not also use up
        # the widget's limit), then the widget-wide limit.
        if not await _visitor_chat_allowed(widget, http_request):
            logger.warning(f"widget chat rejected: widget_id={widget.id} reason=visitor_rate_limit")
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Rate limit exceeded for this widget"
            )
        if not await WidgetAuthMiddleware.check_rate_limit_async(widget):
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Rate limit exceeded for this widget"
            )

        # Pictures are off unless the workspace turned them on for this widget: refused before anything is decoded
        if request.attachments and not picture_settings(widget.theme_config)["enabled"]:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="Pictures are not enabled for this widget"
            )

        from src.services.security.widget_identity import (
            new_anonymous_session,
            verify_anonymous_session,
            verify_user,
        )

        verified_claims = None
        anonymous_session_token = None
        anonymous_session_id = None
        if request.user:
            verified_claims = verify_user(
                widget, request.user.id, request.user_hash, request.user.org_id, request.identity_token
            )
            # Authorization-relevant organization data comes from the signed assertion.
            request.user.org_id = verified_claims.get("organization_id")
        elif widget.identity_verification_required:
            logger.warning(f"widget chat rejected: widget_id={widget.id} reason=identity_verification_required_no_user")
            raise HTTPException(403, "Verified widget identity is required")
        elif request.session_token:
            anonymous_session_id = verify_anonymous_session(widget, request.session_token)
            anonymous_session_token = request.session_token
        elif request.conversation_id:
            raise HTTPException(403, "A session token is required to resume this conversation")
        else:
            anonymous_session_id, anonymous_session_token = new_anonymous_session(widget)

        # ── Sentry: tag/context every widget API call ──────────────────────────────
        # Tags make widget calls filterable/searchable in Sentry. The logging
        # integration (see app.py) already turns this logger.info call into a
        # breadcrumb automatically — no separate add_breadcrumb() needed.
        import sentry_sdk

        sentry_sdk.set_tag("widget_id", str(widget.id))
        sentry_sdk.set_tag("widget_source", request.source or "widget")
        sentry_sdk.set_context(
            "widget_request",
            {
                "widget_id": str(widget.id),
                "source": request.source,
                "has_user": bool(request.user),
                "user_id": request.user.id if request.user else None,
                "org_id": request.user.org_id if request.user else None,
                "org_name": request.user.org_name if request.user else None,
                "identity_verification_required": bool(widget.identity_verification_required),
            },
        )
        logger.info(f"widget chat call: source={request.source} widget_id={widget.id}")

        # ── Widget user JWT for MCP servers ───────────────────────────────────────
        # Generate a short-lived signed JWT encoding the verified user context so
        # that MCP tools can forward it as an Authorization Bearer token.  The JWT
        # is only generated when a user context is present AND the widget has an
        # identity_secret (which doubles as the signing key).
        _mcp_user_token: str | None = None
        if verified_claims is not None:
            try:
                from src.services.security.widget_identity import mcp_user_key, mint_mcp_user_token

                if request.user.org_id is None:
                    # Send as a standalone Sentry event (not just a breadcrumb) so it's
                    # visible in Sentry's Issues list without needing an accompanying error.
                    sentry_sdk.capture_message(
                        f"widget MCP JWT minted with null organization_id claim "
                        f"(source={request.source}, widget_id={widget.id}, user_id={request.user.id})",
                        level="warning",
                    )
                _mcp_user_token = mint_mcp_user_token(widget, request.user.id, request.user.org_id, verified_claims)
            except Exception as _jwt_err:
                logger.warning(f"Could not generate MCP user JWT for widget {widget.id}: {_jwt_err}")
                raise HTTPException(503, "Widget identity service is unavailable") from None

        resolved_agent_id = await _routed_agent_id(db, widget, request.user.org_id if request.user else None)

        # Get agent - SECURITY: Verify agent belongs to the same tenant as the widget
        result = await db.execute(
            select(Agent).filter(
                Agent.id == resolved_agent_id,
                Agent.tenant_id == widget.tenant_id,  # Prevent cross-tenant access
            )
        )
        agent = result.scalar_one_or_none()
        if not agent:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found")

        # Eager load any necessary agent data here if needed to avoid lazy loading in thread

        # Scan message
        client_ip = http_request.client.host if http_request.client else "unknown"
        http_request.headers.get("User-Agent", "unknown")

        scan_result = await advanced_prompt_scanner.scan_comprehensive_async(
            text=request.message, user_id=f"widget_{widget.id}", ip_address=client_ip, context="widget_chat"
        )

        # Block if threat detected
        if not scan_result["is_safe"]:
            logger.warning(
                f"SECURITY: Prompt injection blocked. Widget: {widget.id}, Risk: {scan_result['risk_score']}"
            )

            async def generate_security_block():
                security_response = {
                    "type": "error",
                    "content": "Your message has been blocked due to security policy violations.",
                    "error_type": "security_violation",
                    "violation_id": f"WVI_{uuid.uuid4().hex[:8]}",
                }
                yield f"data: {json.dumps(security_response)}\n\n"

            return StreamingResponse(
                generate_security_block(), media_type="text/event-stream", headers={"X-Security-Status": "blocked"}
            )

        # ── Conversation find-or-create ───────────────────────────────────────────
        # If conversation_id is supplied, verify ownership then use it.
        # Otherwise always create a new conversation — callers that want to resume
        # must pass conversation_id explicitly (Flutter does this via _conversationId tracking).
        resolved_conversation_id = request.conversation_id
        _widget_source = request.source if request.source in ("flutter", "widget", "chrome") else "widget"
        # Preloaded conversation object — reused for handoff check to avoid a duplicate SELECT.
        _preloaded_conversation: Conversation | None = None

        if request.user:
            if resolved_conversation_id:
                # Verify this conversation belongs to this user
                ownership_result = await db.execute(
                    select(Conversation).filter(
                        Conversation.id == uuid.UUID(resolved_conversation_id),
                        Conversation.agent_id == agent.id,
                        Conversation.external_user_id == request.user.id,
                        Conversation.external_org_id == request.user.org_id,
                    )
                )
                _preloaded_conversation = ownership_result.scalar_one_or_none()
                if not _preloaded_conversation:
                    resolved_conversation_id = None  # Strip invalid/spoofed ID

            if not resolved_conversation_id:
                # Always create a new conversation for this user
                new_conv = Conversation(
                    agent_id=agent.id,
                    external_user_id=request.user.id,
                    external_org_id=request.user.org_id,
                    external_user_name=request.user.name,
                    external_user_email=request.user_email,
                    external_user_phone=request.user_phone,
                    session_id=f"eu_{request.user.id}_{uuid.uuid4().hex[:8]}",
                    name=request.message[:60].strip()
                    if request.message
                    else f"Chat with {request.user.name or request.user.id}",
                    status=ConversationStatus.ACTIVE,
                    source=_widget_source,
                )
                db.add(new_conv)
                try:
                    await db.commit()
                    await db.refresh(new_conv)
                    resolved_conversation_id = str(new_conv.id)
                    _preloaded_conversation = new_conv
                except Exception as e:
                    await db.rollback()
                    logger.warning(f"Could not create conversation for user {request.user.id}: {e}")
                    raise HTTPException(503, "Conversation storage is unavailable") from None

        else:
            # Anonymous session — industry standard: persist conversation by session_id so
            # the dashboard can review all widget conversations, not just identified-user ones.
            _anon_session_id = anonymous_session_id

            if resolved_conversation_id:
                # Verify the supplied conversation_id belongs to this agent (anonymous = no account_id)
                anon_check = await db.execute(
                    select(Conversation).filter(
                        Conversation.id == uuid.UUID(resolved_conversation_id),
                        Conversation.agent_id == agent.id,
                        Conversation.account_id.is_(None),
                        Conversation.external_user_id.is_(None),
                        Conversation.session_id == anonymous_session_id,
                    )
                )
                _preloaded_conversation = anon_check.scalar_one_or_none()
                if not _preloaded_conversation:
                    resolved_conversation_id = None  # Strip invalid/spoofed ID

            if not resolved_conversation_id and _anon_session_id and not request.force_new:
                # Try to resume the most recent active conversation for this session
                resume_result = await db.execute(
                    select(Conversation)
                    .filter(
                        Conversation.agent_id == agent.id,
                        Conversation.session_id == _anon_session_id,
                        Conversation.status == ConversationStatus.ACTIVE,
                        Conversation.account_id.is_(None),
                        Conversation.external_user_id.is_(None),
                        Conversation.session_id == anonymous_session_id,
                    )
                    .order_by(Conversation.updated_at.desc())
                    .limit(1)
                )
                existing_conv = resume_result.scalar_one_or_none()
                if existing_conv:
                    resolved_conversation_id = str(existing_conv.id)
                    _preloaded_conversation = existing_conv

            if not resolved_conversation_id:
                # Create a new anonymous conversation tracked by session_id
                anon_conv = Conversation(
                    agent_id=agent.id,
                    session_id=_anon_session_id or str(uuid.uuid4()),
                    name=request.message[:60].strip() if request.message else "Anonymous Chat",
                    status=ConversationStatus.ACTIVE,
                    source=_widget_source,
                )
                db.add(anon_conv)
                try:
                    await db.commit()
                    await db.refresh(anon_conv)
                    resolved_conversation_id = str(anon_conv.id)
                    _preloaded_conversation = anon_conv
                except Exception as e:
                    await db.rollback()
                    logger.warning(f"Could not create anonymous conversation: {e}")
                    raise HTTPException(503, "Conversation storage is unavailable") from None

        # Pictures sent with the message: checked, drawn again and stored with the conversation (widget_pictures).
        # After the conversation is known to be this caller's, so nothing is stored for a conversation of another.
        pictures: list[dict[str, Any]] | None = None
        if request.attachments:
            if not resolved_conversation_id:
                raise HTTPException(503, "Conversation storage is unavailable")
            try:
                pictures = await store_pictures(
                    [picture.data for picture in request.attachments],
                    widget.tenant_id,
                    uuid.UUID(resolved_conversation_id),
                )
            except PictureError as picture_error:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(picture_error)) from None

        # Generate session ID if not provided
        session_id = request.session_id or str(uuid.uuid4())

        # Track analytics — fire and forget so it doesn't block time-to-first-token
        origin = http_request.headers.get("Origin") or http_request.headers.get("Referer")
        domain = None
        if origin:
            domain = origin.replace("http://", "").replace("https://", "").split(":")[0]

        asyncio.create_task(
            _record_analytics_bg(
                widget.id,
                session_id,
                domain,
                http_request.headers.get("User-Agent", "unknown"),
            )
        )

        from src.services.conversation_service import ConversationService

        # Load conversation history if conversation_id is resolved
        conversation_history = None
        if resolved_conversation_id:
            try:
                conversation_uuid = uuid.UUID(resolved_conversation_id)
                conversation_history = await ConversationService.get_conversation_history_cached(
                    db=db,
                    conversation_id=conversation_uuid,
                    limit=30,  # Keep recent messages for context
                )
                logger.info(f"📝 Loaded {len(conversation_history)} messages from widget conversation history")
            except (ValueError, Exception) as e:
                logger.warning(f"Could not load conversation history: {e}")

        # Block AI while a human operator is handling this conversation.
        # Reuse the conversation already loaded above — no extra SELECT needed.
        if resolved_conversation_id:
            try:
                if _preloaded_conversation is not None:
                    _hc = _preloaded_conversation
                else:
                    _hc_result = await db.execute(
                        select(Conversation).filter(Conversation.id == uuid.UUID(resolved_conversation_id))
                    )
                    _hc = _hc_result.scalar_one_or_none()
                if _hc and _hc.handoff_status == "active":
                    # A blocked person does not reach the operator either (their messages to the assistant are
                    # refused in the chat stream)
                    from src.services.security import chat_protection

                    if await chat_protection.is_blocked(agent.id, chat_protection.subjects_of(_hc)):
                        _blocked = {
                            "type": "error",
                            "error": chat_protection.Protection.of(agent.agent_metadata).blocked_message
                            or chat_protection.DEFAULT_BLOCKED_MESSAGE,
                            "error_code": chat_protection.USER_BLOCKED,
                        }
                        await db.close()

                        async def _blocked_stream():
                            yield f"data: {json.dumps(_blocked)}\n\n"

                        return StreamingResponse(_blocked_stream(), media_type="text/event-stream")
                    # Save the user message so the operator can see it in the thread
                    from src.models.message import Message as _Msg
                    from src.models.message import MessageRole as _MR
                    from src.models.message import MessageStatus as _MS

                    _user_msg = _Msg(
                        conversation_id=uuid.UUID(resolved_conversation_id),
                        role=_MR.USER,
                        content=request.message,
                        status=_MS.COMPLETED,
                        message_metadata={"source": "widget"},
                        attachments=pictures,
                    )
                    db.add(_user_msg)
                    _hc.increment_message_count()
                    await db.commit()
                    # Tell the workspace's webhooks, so an inbox outside Synkora updates without polling
                    from src.services.outbound_webhooks import EVENT_HANDOFF_MESSAGE, emit_event

                    await emit_event(
                        db,
                        widget.tenant_id,
                        EVENT_HANDOFF_MESSAGE,
                        {"conversation_id": resolved_conversation_id, "agent_id": str(_hc.agent_id)},
                    )
                    # Broadcast so operator inbox sees the new message in real time
                    try:
                        from src.core.websocket import connection_manager as _cm

                        await _cm.broadcast(
                            {
                                "type": "handoff_user_message",
                                "data": {
                                    "conversation_id": resolved_conversation_id,
                                    "content": request.message,
                                },
                            },
                            tenant_id=widget.tenant_id,
                        )
                    except Exception:
                        pass
                    await db.close()
                    _wait_msg = "Your message has been received. A human support agent is currently handling your request — they'll respond shortly."
                    _cid = resolved_conversation_id

                    async def _handoff_stream():
                        yield f"data: {json.dumps({'type': 'chunk', 'content': _wait_msg})}\n\n"
                        yield f"data: {json.dumps({'type': 'done', 'content': '', 'conversation_id': _cid})}\n\n"

                    return StreamingResponse(_handoff_stream(), media_type="text/event-stream")
            except Exception as _he:
                logger.warning(f"Handoff status check failed: {_he}")

        chat_stream_service = _get_widget_chat_service()
        agent_slug = agent.slug or agent.agent_name
        _widget_id = str(widget.id)
        _agent_name = agent.agent_name
        _sees_usage = bool(verified_claims) and verified_claims.get(USAGE_CLAIM) is True

        # Release request DB resources before the long SSE stream. The stream
        # service opens short sessions for its own DB work.
        await db.close()

        # Build the raw stream
        _assistant_layout = (widget.theme_config or {}).get("layout") == "assistant"
        _widget_shared_state: dict[str, Any] = {}
        if _mcp_user_token:
            _widget_shared_state["mcp_user_token"] = _mcp_user_token
            _widget_shared_state["mcp_user_key"] = mcp_user_key(widget, request.user.id, request.user.org_id)
        raw_stream = chat_stream_service.stream_agent_response(
            agent_slug,
            request.message,
            conversation_history,
            resolved_conversation_id,
            pictures,  # attachments
            None,  # llm_config_id
            db=None,
            shared_state=_widget_shared_state if _widget_shared_state else None,
            page_context=page_context,
            tenant_id=widget.tenant_id,
            language=request.language,
            # The assistant layout draws steps, chips and buttons from a set answer format
            assistant_layout=_assistant_layout,
            site_pages=_site_pages(request.pages) if _assistant_layout else None,
            # Assistant-layout widget settings, both off unless the widget turns them on
            show_steps=_assistant_layout and bool((widget.theme_config or {}).get("show_steps")),
            confirm_changes=_assistant_layout and bool((widget.theme_config or {}).get("confirm_changes")),
        )

        # Wrap stream to fire FCM push after done event

        async def stream_with_fcm():
            import json as _json

            conv_id = resolved_conversation_id
            reply_chunks: list[str] = []
            if anonymous_session_token:
                yield (
                    "data: "
                    + _json.dumps(
                        {
                            "type": "session",
                            "metadata": {
                                "session_token": anonymous_session_token,
                                "session_id": anonymous_session_id,
                                "conversation_id": conv_id,
                            },
                        }
                    )
                    + "\n\n"
                )
            async for chunk in raw_stream:
                try:
                    data_str = chunk.replace("data: ", "").strip()
                    if data_str:
                        parsed = _json.loads(data_str)
                        if parsed.get("type") == "done":
                            if anonymous_session_token:
                                parsed.setdefault("metadata", {})["session_token"] = anonymous_session_token
                                parsed["metadata"]["session_id"] = anonymous_session_id
                                chunk = "data: " + _json.dumps(parsed) + "\n\n"
                            # Inject conversation_id into done event metadata so the
                            # widget can persist chat history for identified users.
                            if conv_id and not parsed.get("metadata", {}).get("conversation_id"):
                                parsed.setdefault("metadata", {})["conversation_id"] = conv_id
                                chunk = "data: " + _json.dumps(parsed) + "\n\n"
                        elif parsed.get("type") == "chunk":
                            reply_chunks.append(parsed.get("content", ""))
                        elif (
                            parsed.get("type") == "error"
                            and (shown := _end_user_error(parsed, _sees_usage)) is not None
                        ):
                            logger.warning(
                                "widget chat refused: widget_id=%s reason=%s (users see a neutral message)",
                                _widget_id,
                                parsed.get("error_code"),
                            )
                            chunk = "data: " + _json.dumps(shown) + "\n\n"
                except Exception:
                    pass
                yield chunk
            # Stream exhausted — fire FCM push (fire-and-forget)
            if conv_id:
                try:
                    from src.tasks.notification_tasks import send_fcm_push_task

                    preview = "".join(reply_chunks)[:100]
                    send_fcm_push_task.delay(
                        widget_id=_widget_id,
                        conversation_id=conv_id,
                        agent_name=_agent_name,
                        reply_preview=preview,
                        language=request.language,
                    )
                except Exception as _fcm_err:
                    logger.warning(f"FCM push dispatch failed (non-critical): {_fcm_err}")

        return StreamingResponse(
            stream_with_fcm(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
                "X-Security-Status": "validated",
                "X-Risk-Score": str(scan_result["risk_score"]),
            },
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to process widget chat: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to process chat message")


class WidgetApprovalRespondBody(BaseModel):
    decision: str = Field(..., pattern=r"^(approved|rejected|feedback)$")
    feedback_text: str | None = None


@widgets_router.post("/widgets/chat/approvals/{approval_id}/respond")
async def widget_respond_approval(
    approval_id: uuid.UUID,
    body: WidgetApprovalRespondBody,
    http_request: Request,
    db: AsyncSession = Depends(get_async_db),
):
    """
    Allow a widget user to respond to a pending HITL approval request.
    Auth: X-Widget-API-Key header (same as /widgets/chat).
    """
    api_key = http_request.headers.get("X-Widget-API-Key")
    if not api_key:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Widget API key is required")

    widget = await WidgetAuthMiddleware.validate_api_key(api_key, db)
    if not widget:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid widget API key")
    # Approving a tool call is at least as sensitive as chatting: same domain allow-list and per-visitor limit
    await _guard_widget_read(widget, http_request)

    try:
        import hashlib
        import json as _json
        from datetime import UTC, datetime

        from src.models.agent_approval import AgentApprovalRequest, ApprovalStatus
        from src.services.human_approval_service import HumanApprovalService
        from src.services.security.widget_identity import conversation_scope

        scope = conversation_scope(widget, http_request, Conversation)
        result = await db.execute(
            select(AgentApprovalRequest)
            .join(Conversation, Conversation.id == AgentApprovalRequest.conversation_id)
            .filter(
                AgentApprovalRequest.id == approval_id,
                Conversation.agent_id == widget.agent_id,
                Conversation.deleted_at.is_(None),
                *scope,
            )
        )
        approval = result.scalar_one_or_none()
        if not approval:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Approval not found")
        if approval.status != ApprovalStatus.PENDING:
            return {"status": approval.status.value}

        if datetime.now(UTC) > approval.expires_at:
            approval.status = ApprovalStatus.EXPIRED
            await db.commit()
            return {"status": "expired"}

        if body.decision == "approved":
            approval.status = ApprovalStatus.APPROVED
            approval.responded_at = datetime.now(UTC)
            await db.commit()

            # Store one-time Redis execution token
            from src.config.redis import get_redis_async

            redis = get_redis_async()
            args_hash = hashlib.sha256(_json.dumps(approval.tool_args, sort_keys=True).encode()).hexdigest()
            conversation_id = str(approval.conversation_id) if approval.conversation_id else ""
            token_key = f"approval_token:chat:{conversation_id}:{approval.tool_name}:{args_hash}"
            await redis.set(token_key, "1", ex=600)

        elif body.decision == "rejected":
            approval.status = ApprovalStatus.REJECTED
            approval.responded_at = datetime.now(UTC)
            await db.commit()
        elif body.decision == "feedback" and body.feedback_text:
            approval.status = ApprovalStatus.REJECTED
            approval.responded_at = datetime.now(UTC)
            await db.commit()

        return {"status": body.decision, "approval_id": str(approval_id)}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Widget approval respond error: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to process approval")
