"""WhatsApp Business API webhook service."""

import asyncio
import hashlib
import hmac
import json
import logging
import time
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ...models.agent import Agent
from ...models.conversation import Conversation, ConversationStatus
from ...models.whatsapp_bot import WhatsAppBot, WhatsAppConversation
from ...services.agents.security import decrypt_value
from ...services.security import chat_protection
from . import whatsapp_format as fmt
from .whatsapp_identity import SenderIdentity, resolve_sender
from .whatsapp_media import photo_link, photo_text

logger = logging.getLogger(__name__)

WHATSAPP_API_VERSION = "v21.0"
WHATSAPP_API_URL = f"https://graph.facebook.com/{WHATSAPP_API_VERSION}"

SEEN_SECONDS = 24 * 60 * 60  # Meta retries a delivery for up to a day
OPTIONS_SECONDS = 24 * 60 * 60  # the options a user can answer with a number (the 24-hour reply window)
SENDER_LOCK_SECONDS = 180  # one reply at a time per sender, so messages are answered in order
SENDER_LOCK_WAIT_SECONDS = 120
SORRY_TEXT = "Sorry, something went wrong. Please try again."
# WhatsApp hides "typing…" after about 25 seconds, so a long turn shows it again before then.
TYPING_REFRESH_SECONDS = 20
HANDOFF_TEXT = (
    "Your message has been passed to our support team. A support agent will reply here shortly. "
    "Tap Menu or type *menu* to go back to the assistant."
)
HANDOFF_NOTICE_SECONDS = 5 * 60  # remind the user they are with a person at most this often
# Typed words that take the user from a support agent back to the assistant. A tap on any of the
# assistant's own buttons does the same.
BACK_TO_ASSISTANT_WORDS = {"menu", "main menu", "bot", "assistant"}
# A chat quiet for this long starts a new conversation, so the agent does not answer today's question
# with days-old history (and a handoff nobody picked up ends). Matches WhatsApp's 24-hour reply window.
FRESH_AFTER_SECONDS = 24 * 60 * 60

# Message types that never need an answer (a reaction to a message, Meta system notices).
_SILENT_TYPES = {"reaction", "system", "ephemeral", "unsupported", None}

# One keep-alive client for Meta's API per event loop. A client per call cost a new TCP and TLS handshake, and
# about 10 ms of event-loop time to build its TLS settings, on every read receipt, "typing…" and message sent.
_graph_client: tuple[asyncio.AbstractEventLoop, httpx.AsyncClient] | None = None


def _get_graph_client() -> httpx.AsyncClient:
    global _graph_client
    loop = asyncio.get_running_loop()
    # A client belongs to the loop it was first used on (a worker task may run on another loop).
    if _graph_client is None or _graph_client[0] is not loop or _graph_client[1].is_closed:
        _graph_client = (
            loop,
            httpx.AsyncClient(
                limits=httpx.Limits(max_connections=200, max_keepalive_connections=20, keepalive_expiry=60.0)
            ),
        )
    return _graph_client[1]


# Module-level singleton — reused across requests so the in-process agent registry stays warm.
_whatsapp_chat_service = None


def _get_whatsapp_chat_service():
    global _whatsapp_chat_service
    if _whatsapp_chat_service is None:
        from ...services.agents.agent_loader_service import AgentLoaderService
        from ...services.agents.agent_manager import AgentManager
        from ...services.agents.chat_service import ChatService
        from ...services.agents.chat_stream_service import ChatStreamService

        _whatsapp_chat_service = ChatStreamService(
            agent_loader=AgentLoaderService(AgentManager()), chat_service=ChatService()
        )
    return _whatsapp_chat_service


def _redis():
    try:
        from src.config.redis import get_redis_async

        return get_redis_async()
    except Exception as e:  # noqa: BLE001 - the bot still answers without Redis, just without its extras
        logger.warning("Redis unavailable for WhatsApp: %s", e)
        return None


def signature_valid(app_secret: str, raw_body: bytes, header: str | None) -> bool:
    """Whether X-Hub-Signature-256 is Meta's HMAC-SHA256 of the raw body with the app secret."""
    if not app_secret or not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header[len("sha256=") :])


def platform_app_secret() -> str | None:
    """Platform-wide Meta App Secret (WHATSAPP_APP_SECRET, else META_APP_SECRET), if configured."""
    try:
        from ...config.settings import settings

        return settings.whatsapp_app_secret or settings.meta_app_secret or None
    except Exception:  # noqa: BLE001
        return None


def resolve_app_secret(bot: WhatsAppBot) -> str | None:
    """The secret that signs this bot's webhooks: the bot's own app secret, else the platform one."""
    if getattr(bot, "app_secret", None):
        return decrypt_value(bot.app_secret)  # a saved secret that can't be decrypted must fail closed (raises)
    return platform_app_secret()


# Webhook calls per bot per minute accepted without a verified signature. Meta sends one call per message or
# status update, so this is far above a real bot's traffic and only stops a flood of forged calls.
UNSIGNED_WEBHOOKS_PER_MINUTE = 300


async def unsigned_webhook_allowed(bot_id) -> bool:
    """Per-bot rate limit for webhook calls that carry no signature we can check."""
    redis = _redis()
    if redis is None:
        return True  # same as the bot's other Redis extras: it still answers without Redis
    try:
        key = f"whatsapp:unsigned_rate:{bot_id}"
        count = await redis.incr(key)
        if count == 1:
            await redis.expire(key, 60)
        return int(count) <= UNSIGNED_WEBHOOKS_PER_MINUTE
    except Exception as e:  # noqa: BLE001
        logger.debug("WhatsApp unsigned rate limit unavailable: %s", e)
        return True


_unsigned_warned: set[str] = set()


def warn_unsigned_once(bot_id) -> None:
    """Log (once per bot per process) that a bot's webhooks are not signature-checked."""
    key = str(bot_id)
    if key not in _unsigned_warned:
        _unsigned_warned.add(key)
        logger.warning(
            "WhatsApp bot %s has no app secret of its own and its webhook calls are not signed with the platform "
            "one (WHATSAPP_APP_SECRET), so they are not signature-checked; HITL approvals over WhatsApp are "
            "disabled for it. Save the bot's Meta app secret to turn the check on",
            key,
        )


UNVERIFIED_APPROVAL_TEXT = (
    "For security, approvals can't be given over this WhatsApp number yet. Please approve or reject the request "
    "in the dashboard."
)


class _SenderLock:
    """Answer one sender's messages one at a time. Without Redis, or if the wait runs out, carry on unlocked."""

    def __init__(self, redis, name: str):
        self._lock = (
            redis.lock(name, timeout=SENDER_LOCK_SECONDS, blocking_timeout=SENDER_LOCK_WAIT_SECONDS) if redis else None
        )
        self._held = False

    async def __aenter__(self):
        if self._lock is not None:
            try:
                self._held = bool(await self._lock.acquire())
            except Exception as e:  # noqa: BLE001
                logger.debug("WhatsApp sender lock unavailable: %s", e)
        return self

    async def __aexit__(self, *exc):
        if self._held:
            try:
                await self._lock.release()
            except Exception as e:  # noqa: BLE001
                logger.debug("WhatsApp sender lock release failed: %s", e)
        return False


class WhatsAppWebhookService:
    """Service for handling WhatsApp webhooks and sending messages."""

    def __init__(self, db_session: AsyncSession):
        self.db_session = db_session
        # Whether the webhook call being handled carried a valid X-Hub-Signature-256.
        self.signature_verified = False

    async def verify_webhook(self, mode: str, token: str, challenge: str, bot_id: UUID) -> str | None:
        """
        Verify WhatsApp webhook.

        Args:
            mode: Verification mode (should be 'subscribe')
            token: Verification token from WhatsApp
            challenge: Challenge string to return
            bot_id: WhatsApp bot ID

        Returns:
            Challenge string if verified, None otherwise
        """
        try:
            bot = await self.db_session.get(WhatsAppBot, bot_id)
            if not bot:
                logger.warning(f"WhatsApp bot {bot_id} not found")
                return None

            # SECURITY: Use constant-time comparison to prevent timing attacks
            # An empty saved token must never match an empty one sent by a caller.
            if mode == "subscribe" and token and bot.verify_token and hmac.compare_digest(token, bot.verify_token):
                logger.info(f"WhatsApp webhook verified for bot {bot_id}")
                return challenge

            logger.warning(f"WhatsApp webhook verification failed for bot {bot_id}")
            return None

        except Exception as e:
            logger.error(f"Error verifying WhatsApp webhook: {str(e)}")
            return None

    async def handle_webhook(self, bot_id: UUID, payload: dict, signature_verified: bool = False):
        """
        Handle incoming WhatsApp webhook: every message in every entry and change.

        Args:
            bot_id: WhatsApp bot ID
            payload: Webhook payload from WhatsApp
            signature_verified: Whether the call's X-Hub-Signature-256 was checked and valid
        """
        self.signature_verified = signature_verified
        try:
            bot = await self.db_session.get(WhatsAppBot, bot_id)
            if not bot or not bot.is_active or getattr(bot, "deleted_at", None) is not None:
                logger.warning(f"WhatsApp bot {bot_id} not found or inactive")
                return

            for entry in payload.get("entry") or []:
                for change in entry.get("changes") or []:
                    value = change.get("value") or {}
                    for message in value.get("messages") or []:
                        await self._process_message(bot, message, value)

        except Exception as e:
            logger.error(f"Error handling WhatsApp webhook: {str(e)}")
            await self.db_session.rollback()

    async def _first_delivery(self, redis, bot: WhatsAppBot, message_id: str | None) -> bool:
        """False when this message was already handled (Meta delivers again when it does not hear back in time)."""
        if not message_id and not self.signature_verified:
            return False  # an unsigned call must name its message, so that it can be deduplicated
        if not message_id or redis is None:
            return True
        try:
            return bool(await redis.set(f"whatsapp:seen:{bot.id}:{message_id}", "1", nx=True, ex=SEEN_SECONDS))
        except Exception as e:  # noqa: BLE001
            logger.debug("WhatsApp dedupe unavailable: %s", e)
            return True

    @staticmethod
    def _options_key(bot: WhatsAppBot, phone: str) -> str:
        return f"whatsapp:options:{bot.id}:{phone}"

    async def _offered_options(self, redis, bot: WhatsAppBot, phone: str) -> list[str]:
        if redis is None:
            return []
        try:
            raw = await redis.get(self._options_key(bot, phone))
            options = json.loads(raw) if raw else []
            return [str(o) for o in options] if isinstance(options, list) else []
        except Exception as e:  # noqa: BLE001
            logger.debug("WhatsApp options read failed: %s", e)
            return []

    async def _remember_options(self, redis, bot: WhatsAppBot, phone: str, options: list[str]) -> None:
        if redis is None:
            return
        try:
            if options:
                await redis.set(self._options_key(bot, phone), json.dumps(options), ex=OPTIONS_SECONDS)
            else:
                await redis.delete(self._options_key(bot, phone))
        except Exception as e:  # noqa: BLE001
            logger.debug("WhatsApp options write failed: %s", e)

    @staticmethod
    def _chosen_text(text: str, meta: dict[str, Any], options: list[str]) -> str:
        """The option a tap or a typed number stands for, so the agent gets "New Order" rather than "2"."""
        if meta.get("reply_id"):
            return fmt.option_from_reply_id(meta["reply_id"], options) or text
        if meta.get("message_type") == "text":
            index = fmt.choice_index(text, options)
            if index is not None:
                return options[index]
        return text

    async def _process_message(self, bot: WhatsAppBot, message: dict, value: dict):
        """
        Process individual WhatsApp message.

        Args:
            bot: WhatsAppBot instance
            message: Message data from webhook
            value: Value object containing context
        """
        try:
            from_number = message.get("from")
            message_id = message.get("id")
            if not from_number:
                return

            redis = _redis()
            if not await self._first_delivery(redis, bot, message_id):
                logger.info(f"WhatsApp message {message_id} already handled for bot {bot.id}")
                return

            text, meta = fmt.inbound_text(message)
            if not text.strip():
                if meta.get("message_type") not in _SILENT_TYPES:
                    await self._send_message(bot, from_number, fmt.UNSUPPORTED_TEXT)
                return

            async with _SenderLock(redis, f"whatsapp:lock:{bot.id}:{from_number}"):
                await self._answer(bot, from_number, message_id, text, meta, redis)

        except Exception as e:
            logger.error(f"Error processing WhatsApp message: {str(e)}")
            await self.db_session.rollback()

    async def _answer(self, bot: WhatsAppBot, from_number: str, message_id: str | None, text: str, meta, redis):
        if meta.get("media_id"):
            # A photo: store it and give the agent a short-lived link it can pass to a tool that needs the photo.
            link = await photo_link(bot, meta["media_id"], WHATSAPP_API_URL)
            text = photo_text(meta.get("caption", ""), link)
            meta = {**meta, "photo_stored": bool(link)}
        text = self._chosen_text(text, meta, await self._offered_options(redis, bot, from_number))

        # Feedback: intercept 👍/👎 as per-message satisfaction signal
        _stripped = text.strip()
        if _stripped in ("👍", "👎", ":thumbsup:", ":thumbsdown:", "+1", "-1"):
            try:
                from src.models.message import Message
                from src.services.eval.feedback_service import record_feedback

                # Scope to conversations belonging to this bot's user, not globally
                _conv_q = select(WhatsAppConversation.conversation_id).where(
                    WhatsAppConversation.whatsapp_bot_id == bot.id,
                    WhatsAppConversation.whatsapp_user_id == from_number,
                )
                _msg_result = await self.db_session.execute(
                    select(Message)
                    .filter(
                        Message.role == "assistant",
                        Message.conversation_id.in_(_conv_q),
                    )
                    .order_by(Message.created_at.desc())
                    .limit(1)
                )
                _last_msg = _msg_result.scalar_one_or_none()
                if _last_msg:
                    _rating = 1 if _stripped in ("👍", ":thumbsup:", "+1") else -1
                    record_feedback(
                        message_id=str(_last_msg.id),
                        agent_id=bot.agent_id,
                        tenant_id=bot.tenant_id,
                        channel="whatsapp",
                        rating=_rating,
                    )
            except Exception as _fb_err:
                logger.debug("WhatsApp feedback intercept failed: %s", _fb_err)
            return

        # HITL: Check if this message is a reply to a pending approval request
        if redis is not None:
            from src.services.human_approval_service import HumanApprovalService

            _hitl_key = f"hitl:whatsapp:{bot.id}:{from_number}"
            _approval_id_str = await redis.get(_hitl_key)
            if _approval_id_str and not self.signature_verified:
                # An unsigned webhook can claim to come from any number: never accept approvals from it.
                await self._send_message(bot, from_number, UNVERIFIED_APPROVAL_TEXT)
                return
            if _approval_id_str:
                import uuid as _uuid_mod

                _approval_svc = HumanApprovalService(self.db_session)
                _decision = _approval_svc.parse_reply(text)
                if _decision != "unclear":
                    await _approval_svc.handle_reply(
                        _uuid_mod.UUID(_approval_id_str),
                        text,
                        self.db_session,
                        tenant_id=bot.tenant_id,
                        agent_id=bot.agent_id,
                    )
                    _reply = "Got it! Proceeding." if _decision == "approve" else "Got it! Action cancelled."
                    await redis.delete(_hitl_key)
                    await self._send_message(bot, from_number, _reply)
                    return
                else:
                    await self._send_message(bot, from_number, "Reply YES to proceed or NO to cancel.")
                    return

        # Get or create conversation
        conversation = await self._get_or_create_conversation(bot, from_number, message_text=text)

        # Typing "menu" is the user starting over. While a support agent has the conversation, the user's
        # messages go to them, not to the AI; a tap on one of the assistant's buttons (or "menu") is the user
        # asking for the assistant back. Either way the assistant starts a new conversation, so the old one's
        # history (and why it was handed off) does not steer its answers. So does a chat quiet for a day.
        back_to_assistant = text.strip().lower() in BACK_TO_ASSISTANT_WORDS
        in_handoff = getattr(conversation, "handoff_status", None) == "active"
        last_message_at = await self._last_message_at(conversation)
        stale = (
            last_message_at is not None
            and (datetime.now(UTC).replace(tzinfo=None) - last_message_at).total_seconds() > FRESH_AFTER_SECONDS
        )
        if in_handoff and not (back_to_assistant or meta.get("reply_id") or stale):
            # A blocked person does not reach the operator either (their messages to the assistant are refused
            # in the chat stream)
            who = chat_protection.subjects_of(conversation, "whatsapp", from_number)
            if await chat_protection.is_blocked(bot.agent_id, who):
                if await chat_protection.notice_due(bot.agent_id, who):
                    agent = await self.db_session.get(Agent, bot.agent_id)
                    protection = chat_protection.Protection.of(agent.agent_metadata if agent else None)
                    await self._send_message(
                        bot, from_number, protection.blocked_message or chat_protection.DEFAULT_BLOCKED_MESSAGE
                    )
                return
            await self._pass_to_operator(bot, conversation, from_number, text, redis)
            return
        # (a conversation with nothing in it yet is already fresh)
        if last_message_at is not None and (back_to_assistant or in_handoff or stale):
            if in_handoff:
                await self._leave_handoff(bot, conversation)
            conversation = await self._start_fresh_conversation(bot, from_number, text)

        started = time.monotonic()
        # Mark as read and show "typing…" while the agent starts, without waiting for Meta
        read_receipt = asyncio.create_task(self._mark_as_read(bot, message_id))

        agent = await self.db_session.get(Agent, bot.agent_id)
        if not agent:
            logger.error(f"Agent {bot.agent_id} not found for WhatsApp bot {bot.id}")
            return

        # Who the sender is, from the number Meta reported — never from what they typed.
        identity = await resolve_sender(
            bot, from_number, self.db_session, redis, signature_verified=self.signature_verified
        )
        await self._link_conversation(conversation, identity)

        # Give this handler's connection back before the agent runs. The agent uses its own short-lived sessions;
        # with this one still checked out, every message in progress held a connection for the whole reply and
        # waited for a second one, so a burst of messages as large as the pool stalled until the pool timed out.
        await self.db_session.commit()

        agent_started = time.monotonic()
        agent_response = await self._agent_reply(
            bot, agent, conversation, from_number, message_id, text, meta, identity
        )
        agent_seconds = time.monotonic() - agent_started

        # The read receipt went out while the agent worked; make sure it is not sent after the reply
        await read_receipt
        # Send WhatsApp message(s); the stream service has already saved both sides of the turn.
        options = await self.send_reply(bot, from_number, agent_response or SORRY_TEXT)
        await self._remember_options(redis, bot, from_number, options)

        bot.last_message_at = datetime.now(UTC).replace(tzinfo=None)  # the column stores naive UTC
        await self.db_session.commit()

        logger.info(
            "Processed WhatsApp message for bot %s in %.1fs (setup %.1fs, agent %.1fs)",
            bot.id,
            time.monotonic() - started,
            agent_started - started,
            agent_seconds,
        )

    async def _pass_to_operator(self, bot: WhatsAppBot, conversation: Conversation, from_number: str, text: str, redis):
        """Keep the user's message for the support agent and let the operator inbox know."""
        from ...core.websocket import connection_manager
        from ...models.message import Message, MessageRole, MessageStatus

        self.db_session.add(
            Message(
                conversation_id=conversation.id,
                role=MessageRole.USER,
                content=text,
                status=MessageStatus.COMPLETED,
                message_metadata={"source": "whatsapp_handoff", "whatsapp_user": from_number},
            )
        )
        conversation.increment_message_count()
        await self.db_session.commit()
        try:
            await connection_manager.broadcast(
                {"type": "handoff_user_message", "data": {"conversation_id": str(conversation.id), "content": text}},
                tenant_id=bot.tenant_id,
            )
        except Exception as e:  # noqa: BLE001 - the message is saved; the live update is a nicety
            logger.debug("WhatsApp handoff broadcast failed: %s", e)
        if await self._notice_due(redis, bot, from_number):
            await self._send_message(bot, from_number, HANDOFF_TEXT)

    async def _notice_due(self, redis, bot: WhatsAppBot, phone: str) -> bool:
        """True at most once every HANDOFF_NOTICE_SECONDS, so the notice does not answer every message."""
        if redis is None:
            return True
        try:
            return bool(
                await redis.set(f"whatsapp:handoff-notice:{bot.id}:{phone}", "1", nx=True, ex=HANDOFF_NOTICE_SECONDS)
            )
        except Exception as e:  # noqa: BLE001
            logger.debug("WhatsApp handoff notice check failed: %s", e)
            return True

    async def _last_message_at(self, conversation: Conversation) -> datetime | None:
        """When the conversation's last message was written (naive UTC), or None when it has none."""
        from ...models.message import Message

        last = (
            await self.db_session.execute(
                select(func.max(Message.created_at)).where(Message.conversation_id == conversation.id)
            )
        ).scalar()
        if last is not None and last.tzinfo is not None:
            last = last.astimezone(UTC).replace(tzinfo=None)
        return last

    async def _start_fresh_conversation(self, bot: WhatsAppBot, user_phone: str, message_text: str) -> Conversation:
        """Point this number at a new conversation; the old one stays, with its history, in the inbox."""
        conversation = Conversation(
            agent_id=bot.agent_id,
            name=(message_text.strip()[:60] or f"WhatsApp conversation with {user_phone}"),
            status=ConversationStatus.ACTIVE,
            source="whatsapp",
            # the mapping row follows the number to its newest conversation; this stays with each one
            external_user_phone=user_phone[:50],
        )
        self.db_session.add(conversation)
        await self.db_session.flush()
        wa_conv = (
            await self.db_session.execute(
                select(WhatsAppConversation).where(
                    WhatsAppConversation.whatsapp_bot_id == bot.id,
                    WhatsAppConversation.whatsapp_user_id == user_phone,
                )
            )
        ).scalar_one_or_none()
        if wa_conv is None:
            self.db_session.add(
                WhatsAppConversation(
                    whatsapp_bot_id=bot.id, conversation_id=conversation.id, whatsapp_user_id=user_phone
                )
            )
        else:
            wa_conv.conversation_id = conversation.id
        await self.db_session.commit()
        await self.db_session.refresh(conversation)
        logger.info("WhatsApp chat with bot %s starts a new conversation %s", bot.id, conversation.id)
        return conversation

    async def _leave_handoff(self, bot: WhatsAppBot, conversation: Conversation) -> None:
        """The user went back to the assistant: end the handoff and tell the operator inbox."""
        from ...core.websocket import connection_manager

        conversation.handoff_status = "resolved"
        await self.db_session.commit()
        try:
            await connection_manager.broadcast(
                {
                    "type": "handoff_resolved",
                    "data": {"conversation_id": str(conversation.id), "resolved_by": "customer"},
                },
                tenant_id=bot.tenant_id,
            )
        except Exception as e:  # noqa: BLE001
            logger.debug("WhatsApp handoff broadcast failed: %s", e)
        logger.info("WhatsApp user left the handoff for the assistant (conversation %s)", conversation.id)

    async def _link_conversation(self, conversation: Conversation, identity: SenderIdentity) -> None:
        """Record which account the conversation belongs to, as the widget does for its verified users."""
        if not identity.registered:
            return
        if (conversation.external_user_id, conversation.external_org_id) != (
            identity.user_id,
            identity.organization_id,
        ):
            conversation.external_user_id = identity.user_id
            conversation.external_org_id = identity.organization_id
            await self.db_session.commit()

    async def _agent_reply(self, bot, agent, conversation, from_number, message_id, text, meta, identity) -> str:
        shared_state = None
        if identity.mcp_user_token:
            shared_state = {"mcp_user_token": identity.mcp_user_token, "mcp_user_key": identity.mcp_user_key}
        # Tell the agent whether the sender has an account, as host-app context (not something they wrote).
        page_context = None
        if identity.configured:
            page_context = {"channel": "whatsapp", "signed_in": identity.registered}
            if identity.provisional:
                page_context["verified_number"] = True  # no account yet; tools can act for the number
        message_metadata = {
            "whatsapp_message_id": message_id,
            "whatsapp_user": from_number,
            **{k: v for k, v in meta.items() if v is not None},
        }

        chat_stream_service = _get_whatsapp_chat_service()
        # What the agent says before it uses a tool ("Let me check your trip…") goes out straight away, so the
        # user sees what is happening; the rest is the reply. "typing…" stays on until the reply is ready.
        response_chunks: list[str] = []
        typing = asyncio.create_task(self._keep_typing(bot, message_id))
        # Progress lines go out in order, one after the other, while the agent carries on: waiting here for Meta
        # would hold back the tool call that the line announces.
        progress_sent: asyncio.Task | None = None
        agent_done = False

        async def _send_after(previous: asyncio.Task | None, progress: str) -> None:
            if previous is not None:
                await previous
            # Once the reply is ready there is nothing left to show "typing…" for
            await self._send_progress(bot, from_number, message_id, progress, still_working=lambda: not agent_done)

        try:
            # db=None: the stream service loads history, saves the user and assistant messages, and holds no
            # connection while the model runs.
            async for event_data in chat_stream_service.stream_agent_response(
                agent_name=agent.slug or agent.agent_name,
                message=text,
                conversation_history=None,
                conversation_id=str(conversation.id),
                attachments=None,
                llm_config_id=None,
                db=None,
                # The sender is whoever can message the bot, not a signed-in member: no account identity.
                user_id=None,
                tenant_id=bot.tenant_id,
                trigger_source="whatsapp",
                trigger_detail=from_number,
                shared_state=shared_state,
                user_message_metadata=message_metadata,
                page_context=page_context,
            ):
                if not event_data.startswith("data: "):
                    continue
                try:
                    event_json = json.loads(event_data[6:])
                except Exception:
                    continue
                if event_json.get("type") == "chunk":
                    response_chunks.append(event_json.get("content", ""))
                elif event_json.get("type") == "tool_status" and event_json.get("status") == "started":
                    progress = "".join(response_chunks).strip()
                    response_chunks = []
                    if progress:
                        progress_sent = asyncio.create_task(_send_after(progress_sent, progress))
        finally:
            agent_done = True
            typing.cancel()
            if progress_sent is not None:
                # The reply must not overtake a progress line (``_send_progress`` never raises).
                await progress_sent
        return "".join(response_chunks).strip()

    async def _get_or_create_conversation(
        self, bot: WhatsAppBot, user_phone: str, message_text: str | None = None
    ) -> Conversation:
        """
        Get or create conversation mapping.

        Args:
            bot: WhatsAppBot instance
            user_phone: User's phone number
            message_text: The user's message text, used as the conversation name

        Returns:
            Conversation instance
        """
        stmt = select(WhatsAppConversation).where(
            WhatsAppConversation.whatsapp_bot_id == bot.id, WhatsAppConversation.whatsapp_user_id == user_phone
        )
        result = await self.db_session.execute(stmt)
        wa_conv = result.scalar_one_or_none()

        if wa_conv:
            return await self.db_session.get(Conversation, wa_conv.conversation_id)

        # Create new conversation
        conv_name = (
            message_text.strip()[:60]
            if message_text and message_text.strip()
            else f"WhatsApp conversation with {user_phone}"
        )
        conversation = Conversation(
            agent_id=bot.agent_id,
            name=conv_name,
            status=ConversationStatus.ACTIVE,
            source="whatsapp",
            # the mapping row follows the number to its newest conversation; this stays with each one
            external_user_phone=user_phone[:50],
        )
        self.db_session.add(conversation)
        await self.db_session.commit()
        await self.db_session.refresh(conversation)

        wa_conv = WhatsAppConversation(
            whatsapp_bot_id=bot.id, conversation_id=conversation.id, whatsapp_user_id=user_phone
        )
        self.db_session.add(wa_conv)
        await self.db_session.commit()

        return conversation

    async def _post(self, bot: WhatsAppBot, payload: dict, timeout: float = 30.0) -> httpx.Response:
        access_token = decrypt_value(bot.access_token)
        url = f"{WHATSAPP_API_URL}/{bot.phone_number_id}/messages"
        headers = {"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"}
        return await _get_graph_client().post(
            url, headers=headers, json={"messaging_product": "whatsapp", **payload}, timeout=timeout
        )

    async def send_reply(self, bot: WhatsAppBot, to_number: str, reply: str) -> list[str]:
        """Send an agent reply the way users expect on WhatsApp: its options as buttons, a list or numbers.

        Returns the options the user can now answer by number (empty when the reply offered none).
        """
        messages, options = fmt.plan_reply(reply)
        for message in messages:
            if message["type"] == "text":
                await self._send_message(bot, to_number, message["text"])
                continue
            try:
                response = await self._post(
                    bot, {"to": to_number, "type": "interactive", "interactive": message["interactive"]}
                )
                response.raise_for_status()
            except Exception as e:  # noqa: BLE001 - never lose a reply: fall back to the numbered text
                logger.warning(f"WhatsApp interactive message refused, sending numbered text: {e}")
                await self._send_message(bot, to_number, message["fallback"])
        logger.info(f"Sent WhatsApp reply to {to_number}")
        return options

    async def _send_message(self, bot: WhatsAppBot, to_number: str, text: str):
        """
        Send a plain WhatsApp text via Business API, split into several messages when it is too long for one.

        Args:
            bot: WhatsAppBot instance
            to_number: Recipient phone number
            text: Message text
        """
        try:
            for chunk in fmt.chunk_text(text):
                response = await self._post(bot, {"to": to_number, "type": "text", "text": {"body": chunk}})
                response.raise_for_status()

            logger.info(f"Sent WhatsApp message to {to_number}")

        except Exception as e:
            logger.error(f"Failed to send WhatsApp message: {str(e)}")
            raise

    async def _send_progress(
        self, bot: WhatsAppBot, to_number: str, message_id: str | None, text: str, still_working=lambda: True
    ) -> None:
        """Send what the agent said before a tool call, then show "typing…" again (sending hides it)."""
        try:
            await self.send_reply(bot, to_number, text)
        except Exception as e:  # noqa: BLE001 - a lost progress line must not lose the reply
            logger.warning(f"Failed to send WhatsApp progress message: {e}")
        if still_working():
            await self._mark_as_read(bot, message_id)

    async def _keep_typing(self, bot: WhatsAppBot, message_id: str | None) -> None:
        """Show "typing…" again every TYPING_REFRESH_SECONDS until cancelled (when the reply is ready)."""
        if not message_id:
            return
        while True:
            await asyncio.sleep(TYPING_REFRESH_SECONDS)
            await self._mark_as_read(bot, message_id)

    async def _mark_as_read(self, bot: WhatsAppBot, message_id: str | None):
        """
        Mark WhatsApp message as read and show the typing indicator.

        Args:
            bot: WhatsAppBot instance
            message_id: Message ID to mark as read
        """
        if not message_id:
            return
        try:
            await self._post(
                bot,
                {"status": "read", "message_id": message_id, "typing_indicator": {"type": "text"}},
                timeout=10.0,
            )
        except Exception as e:
            logger.debug(f"Failed to mark WhatsApp message as read: {str(e)}")


async def deliver_to_whatsapp(db: AsyncSession, conversation_id: UUID, text: str) -> bool:
    """Send a support agent's message to the WhatsApp user of [conversation_id], if it is a WhatsApp chat.

    Returns False when the conversation is not on WhatsApp or the bot is gone. WhatsApp only accepts free-form
    messages within 24 hours of the user's last message; a refusal is logged, the message stays saved.
    """
    row = (
        await db.execute(
            select(WhatsAppBot, WhatsAppConversation.whatsapp_user_id)
            .join(WhatsAppConversation, WhatsAppConversation.whatsapp_bot_id == WhatsAppBot.id)
            .where(WhatsAppConversation.conversation_id == conversation_id)
        )
    ).first()
    if row is None:
        return False
    bot, phone = row
    if not bot.is_active or getattr(bot, "deleted_at", None) is not None:
        return False
    try:
        await WhatsAppWebhookService(db).send_reply(bot, phone, text)
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not deliver a support message to WhatsApp (conversation %s): %s", conversation_id, e)
        return False
