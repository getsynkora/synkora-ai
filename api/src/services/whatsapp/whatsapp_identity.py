"""Verified sender identity for WhatsApp bots, the same way the chat widget gets it.

With a widget, the business's own app gets a signed identity token for its signed-in user from the business's
server and hands it to the widget; Synkora verifies it with the widget's identity secret and mints the user's MCP
token for the agent's MCP servers. On WhatsApp there is no app session, so the bot asks the business's server for
the sender's identity token itself, then verifies it and mints the MCP token exactly as for the widget.

The phone number it asks about must be one Meta vouched for: sender identity is only used for bots that check
Meta's webhook signature (an app secret is saved), so nobody can send a message "from" someone else's number.

The identity endpoint answers {"registered": true, "user_id", "identity_token"} for a number with an account. For
a number with none it answers {"registered": false}, or {"registered": false, "user_id", "identity_token"} when the
business issues a provisional identity for the number itself, so that its tools can act for that number (for
example to sign the sender up). A provisional identity is passed to MCP servers like any other; the agent is told
the sender is not signed in.
"""

import json
import logging
import time
from dataclasses import dataclass

import httpx
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...models.agent_widget import AgentWidget
from ...models.whatsapp_bot import WhatsAppBot
from ..agents.security import decrypt_value, encrypt_value
from ..mcp.http_transport import mcp_http_client_factory
from ..security.widget_identity import mcp_user_key, mint_mcp_user_token, verify_user

logger = logging.getLogger(__name__)

IDENTITY_REQUEST_TIMEOUT_SECONDS = 10
UNREGISTERED_CACHE_SECONDS = 60  # a number that signs up in the app is recognised within a minute
REFRESH_MARGIN_SECONDS = 120  # ask again this long before the identity token runs out
MAX_CACHE_SECONDS = 3600


@dataclass
class SenderIdentity:
    """Who a WhatsApp sender is. configured=False: the bot has no identity endpoint (identity not used)."""

    configured: bool
    registered: bool = False
    user_id: str | None = None
    organization_id: str | None = None
    mcp_user_token: str | None = None
    # Names the user the token is for (see widget_identity.mcp_user_key)
    mcp_user_key: str | None = None
    # No account yet, but the business vouched for the number itself: tools may act for the number (sign-up).
    provisional: bool = False


NOT_CONFIGURED = SenderIdentity(configured=False)


def _cache_key(bot: WhatsAppBot, phone: str) -> str:
    return f"whatsapp:identity:{bot.id}:{phone}"


def identity_configured(bot: WhatsAppBot) -> bool:
    return bool(bot.identity_widget_id and bot.identity_token_url)


def identity_usable(bot: WhatsAppBot) -> bool:
    """Sender identity is set up and the sender number can be trusted (webhook calls are signature-checked)."""
    if not identity_configured(bot):
        return False
    if getattr(bot, "app_secret", None):
        return True
    from .whatsapp_webhook_service import platform_app_secret

    return bool(platform_app_secret())


async def _load_widget(bot: WhatsAppBot, db: AsyncSession) -> AgentWidget | None:
    result = await db.execute(
        select(AgentWidget).filter(
            AgentWidget.id == bot.identity_widget_id,
            AgentWidget.tenant_id == bot.tenant_id,
            AgentWidget.is_active.is_(True),
        )
    )
    return result.scalar_one_or_none()


async def _cache_get(redis, key: str) -> dict | None:
    if redis is None:
        return None
    try:
        raw = await redis.get(key)
        return json.loads(decrypt_value(raw if isinstance(raw, str) else raw.decode())) if raw else None
    except Exception as e:  # noqa: BLE001 - a cache miss must never stop the reply
        logger.debug("WhatsApp identity cache read failed: %s", e)
        return None


async def _cache_set(redis, key: str, value: dict, seconds: int) -> None:
    if redis is None or seconds <= 0:
        return
    try:
        await redis.set(key, encrypt_value(json.dumps(value)), ex=seconds)
    except Exception as e:  # noqa: BLE001
        logger.debug("WhatsApp identity cache write failed: %s", e)


async def _cache_delete(redis, key: str) -> None:
    if redis is None:
        return
    try:
        await redis.delete(key)
    except Exception as e:  # noqa: BLE001
        logger.debug("WhatsApp identity cache delete failed: %s", e)


async def _request_identity(bot: WhatsAppBot, phone: str) -> dict | None:
    """Ask the business's server for the sender's identity. None when it cannot be reached or answers wrongly."""
    headers = {"Content-Type": "application/json"}
    if bot.identity_token_headers:
        try:
            extra = json.loads(decrypt_value(bot.identity_token_headers))
            headers.update({str(k): str(v) for k, v in extra.items()})
        except Exception:  # noqa: BLE001
            logger.error("WhatsApp bot %s: identity endpoint headers cannot be read", bot.id)
            return None
    try:
        client_factory = mcp_http_client_factory(bot.identity_token_url)
        async with client_factory(headers=headers, timeout=httpx.Timeout(IDENTITY_REQUEST_TIMEOUT_SECONDS)) as client:
            response = await client.post(bot.identity_token_url, json={"phone": phone})
    except Exception as e:  # noqa: BLE001
        logger.warning("WhatsApp bot %s: identity endpoint unreachable: %s", bot.id, type(e).__name__)
        return None
    if response.status_code != 200:
        logger.warning("WhatsApp bot %s: identity endpoint answered HTTP %s", bot.id, response.status_code)
        return None
    try:
        data = response.json()
    except ValueError:
        logger.warning("WhatsApp bot %s: identity endpoint did not answer JSON", bot.id)
        return None
    return data if isinstance(data, dict) else None


def _verified(widget: AgentWidget, data: dict) -> tuple[str, str | None, int] | None:
    """(user_id, organization_id, seconds the identity stays valid) when data holds a valid identity token."""
    user_id, token = str(data.get("user_id") or ""), data.get("identity_token")
    if not user_id or not isinstance(token, str):
        return None
    try:
        claims = verify_user(widget, user_id, identity_token=token)
    except HTTPException:
        return None
    return user_id, claims.get("organization_id"), int(claims["exp"]) - int(time.time())


async def resolve_sender(
    bot: WhatsAppBot, phone: str, db: AsyncSession, redis=None, signature_verified: bool = True
) -> SenderIdentity:
    """Who the sender of a WhatsApp message is, with an MCP token for them when they have an account.

    phone must be the sender number from Meta's (signed) webhook, never text from the conversation.
    """
    if not identity_configured(bot):
        return NOT_CONFIGURED
    if not signature_verified or not identity_usable(bot):
        # Without Meta's signature the sender number could be made up: never look it up.
        logger.error("WhatsApp bot %s: sender identity needs the Meta app secret; treating sender as a guest", bot.id)
        return SenderIdentity(configured=True)
    widget = await _load_widget(bot, db)
    if widget is None or not widget.identity_secret:
        logger.error("WhatsApp bot %s: identity widget is missing, inactive or has no identity secret", bot.id)
        return SenderIdentity(configured=True)

    key = _cache_key(bot, phone)
    data = await _cache_get(redis, key)
    if data is not None and data.get("identity_token") and _verified(widget, data) is None:
        await _cache_delete(redis, key)  # a cached token that no longer verifies (e.g. secret rotated)
        data = None
    fresh = data is None
    if fresh:
        data = await _request_identity(bot, phone)
        if data is None:
            return SenderIdentity(configured=True)  # unknown this turn; ask again next message

    registered = bool(data.get("registered"))
    if not registered and not data.get("identity_token"):
        if fresh:
            await _cache_set(redis, key, {"registered": False}, UNREGISTERED_CACHE_SECONDS)
        return SenderIdentity(configured=True)

    verified = _verified(widget, data)
    if verified is None:
        logger.warning("WhatsApp bot %s: identity endpoint returned a token that does not verify", bot.id)
        return SenderIdentity(configured=True)

    user_id, organization_id, valid_for = verified
    if fresh:
        cached = {"registered": registered, "user_id": user_id, "identity_token": data["identity_token"]}
        # A provisional identity is asked for again soon, so a sender who just signed up is recognised quickly.
        ttl = min(valid_for - REFRESH_MARGIN_SECONDS, MAX_CACHE_SECONDS if registered else UNREGISTERED_CACHE_SECONDS)
        await _cache_set(redis, key, cached, ttl)
    return SenderIdentity(
        configured=True,
        registered=registered,
        provisional=not registered,
        user_id=user_id,
        organization_id=organization_id,
        mcp_user_token=mint_mcp_user_token(widget, user_id, organization_id),
        mcp_user_key=mcp_user_key(widget, user_id, organization_id),
    )
