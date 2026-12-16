"""Microsoft Teams Bot Framework webhook service."""

import asyncio
import hashlib
import json
import logging
import time
from datetime import UTC, datetime
from urllib.parse import urlparse
from uuid import UUID

import httpx
import jwt
from jwt import PyJWKClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...models.agent import Agent
from ...models.conversation import Conversation, ConversationStatus
from ...models.message import Message, MessageRole
from ...models.teams_bot import TeamsBot, TeamsConversation
from ...services.agents.security import decrypt_value

logger = logging.getLogger(__name__)

# Bot Framework channel -> bot authentication
# https://learn.microsoft.com/azure/bot-service/rest-api/bot-framework-rest-connector-authentication
BOT_FRAMEWORK_OPENID_CONFIG_URL = "https://login.botframework.com/v1/.well-known/openidconfiguration"
BOT_FRAMEWORK_ISSUER = "https://api.botframework.com"
BOT_FRAMEWORK_CLOCK_SKEW_SECONDS = 300
_OPENID_CONFIG_TTL_SECONDS = 24 * 3600
# A token naming a signing key we do not have makes the JWKS client fetch the key set again. Anyone can send
# such a token, so at most one refetch is made per this many seconds.
_JWKS_REFETCH_MIN_INTERVAL_SECONDS = 300

# Hosts we are willing to send a bot access token to (the host itself or a subdomain of it).
# Teams' own endpoint is smba.trafficmanager.net: any Azure customer can register <name>.trafficmanager.net,
# so the bare trafficmanager.net suffix must never be allowed.
ALLOWED_SERVICE_URL_HOST_SUFFIXES = (
    "botframework.com",
    "smba.trafficmanager.net",
    "botframework.us",
    "botframework.azure.us",
    "teams.microsoft.com",
)

_jwks_client: PyJWKClient | None = None
_jwks_client_loaded_at: float = 0.0
_jwks_lock = asyncio.Lock()


class TeamsAuthError(Exception):
    """Raised when an inbound Bot Framework request fails authentication."""


def _host_matches(host: str, suffixes: tuple[str, ...]) -> bool:
    host = host.lower().rstrip(".")
    return any(host == s or host.endswith("." + s) for s in suffixes)


# One keep-alive client for calls to Microsoft, so each message does not pay a new TLS handshake per call.
_http_client: tuple[asyncio.AbstractEventLoop, httpx.AsyncClient] | None = None

# Bot Framework access tokens by (app id, hash of the app password): (token, time.monotonic() it stops being used).
# A token is valid for about an hour; fetching one per call put two requests to Microsoft's login service in
# every message, the first of them before the agent started.
_bot_tokens: dict[tuple[str, str], tuple[str, float]] = {}
_BOT_TOKEN_EARLY_REFRESH_SECONDS = 300


# Module-level singleton, reused across requests so the in-process agent registry stays warm.
_teams_chat_service = None


def _get_teams_chat_service():
    """The chat stream the other bot channels use. This handler used to import a ``stream_agent_response``
    function from the chat controller that does not exist, so every Teams message failed before the agent ran."""
    global _teams_chat_service
    if _teams_chat_service is None:
        from ...services.agents.agent_loader_service import AgentLoaderService
        from ...services.agents.agent_manager import AgentManager
        from ...services.agents.chat_service import ChatService
        from ...services.agents.chat_stream_service import ChatStreamService

        _teams_chat_service = ChatStreamService(
            agent_loader=AgentLoaderService(AgentManager()), chat_service=ChatService()
        )
    return _teams_chat_service


def _get_http_client() -> httpx.AsyncClient:
    global _http_client
    loop = asyncio.get_running_loop()
    # A client belongs to the loop it was first used on (a worker task may run on another loop).
    if _http_client is None or _http_client[0] is not loop or _http_client[1].is_closed:
        _http_client = (
            loop,
            httpx.AsyncClient(limits=httpx.Limits(max_keepalive_connections=20, keepalive_expiry=60.0)),
        )
    return _http_client[1]


def is_allowed_service_url(service_url: str | None) -> bool:
    """Only send bot tokens to genuine Bot Framework / Teams service URLs."""
    if not service_url or not isinstance(service_url, str):
        return False
    try:
        parsed = urlparse(service_url)
    except ValueError:
        return False
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        return False
    return _host_matches(parsed.hostname, ALLOWED_SERVICE_URL_HOST_SUFFIXES)


async def _get_jwks_client() -> PyJWKClient:
    """Return a cached PyJWKClient for the Bot Framework signing keys."""
    global _jwks_client, _jwks_client_loaded_at
    async with _jwks_lock:
        if _jwks_client is None or time.monotonic() - _jwks_client_loaded_at > _OPENID_CONFIG_TTL_SECONDS:
            async with httpx.AsyncClient() as client:
                resp = await client.get(BOT_FRAMEWORK_OPENID_CONFIG_URL, timeout=10.0)
                resp.raise_for_status()
                jwks_uri = resp.json().get("jwks_uri")
            parsed = urlparse(jwks_uri or "")
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or not _host_matches(parsed.hostname, ("botframework.com",))
            ):
                raise TeamsAuthError("Unexpected Bot Framework jwks_uri")
            _jwks_client = PyJWKClient(
                jwks_uri,
                cache_keys=True,
                lifespan=_OPENID_CONFIG_TTL_SECONDS,
                cooldown_duration=_JWKS_REFETCH_MIN_INTERVAL_SECONDS,
            )
            _jwks_client_loaded_at = time.monotonic()
        return _jwks_client


async def verify_bot_framework_token(auth_header: str | None, app_id: str, service_url: str | None) -> dict:
    """
    Validate the Authorization header of an inbound Bot Framework request.

    Checks RS256 signature against the Bot Framework OpenID keys, issuer, audience (the bot's
    Microsoft App ID), exp/nbf (with clock-skew leeway) and that the activity's serviceUrl matches
    the token's ``serviceurl`` claim. Raises TeamsAuthError on any failure.
    """
    if not auth_header or not auth_header.lower().startswith("bearer "):
        raise TeamsAuthError("Missing bearer token")
    token = auth_header[7:].strip()
    if not token or not app_id:
        raise TeamsAuthError("Missing token or app id")

    try:
        jwks_client = await _get_jwks_client()
        loop = asyncio.get_running_loop()
        signing_key = await loop.run_in_executor(None, jwks_client.get_signing_key_from_jwt, token)
        claims = jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            audience=app_id,
            issuer=BOT_FRAMEWORK_ISSUER,
            leeway=BOT_FRAMEWORK_CLOCK_SKEW_SECONDS,
            options={"require": ["exp", "iss", "aud"]},
        )
    except TeamsAuthError:
        raise
    except Exception as e:
        raise TeamsAuthError(f"Invalid Bot Framework token: {type(e).__name__}") from e

    # When the token names a serviceurl it must match the activity's serviceUrl: that stops a token issued for one
    # channel endpoint being replayed with another. Tokens without the claim are accepted (the audience check and
    # the serviceUrl host allowlist still apply) so existing bots keep working; they are logged for review.
    token_service_url = claims.get("serviceurl") or claims.get("serviceUrl")
    if not token_service_url or not isinstance(token_service_url, str):
        logger.warning("Bot Framework token for app %s has no serviceurl claim", app_id)
        return claims
    if token_service_url.rstrip("/") != (service_url or "").rstrip("/"):
        raise TeamsAuthError("serviceUrl does not match token")
    return claims


class TeamsWebhookService:
    """Service for handling Microsoft Teams webhooks and sending messages."""

    def __init__(self, db_session: AsyncSession):
        self.db_session = db_session

    async def authenticate_activity(self, bot_id: UUID, auth_header: str | None, activity: dict) -> bool:
        """
        Verify that an inbound activity was sent by the Bot Framework for this bot.

        Returns True if the request is authentic (or the bot does not exist / is inactive, in which
        case handle_activity is a no-op), False if it must be rejected.
        """
        bot = await self.db_session.get(TeamsBot, bot_id)
        if not bot or not bot.is_active or getattr(bot, "deleted_at", None) is not None:
            return True  # nothing will be processed
        try:
            await verify_bot_framework_token(auth_header, bot.app_id, activity.get("serviceUrl"))
        except TeamsAuthError as e:
            logger.warning("Rejected Teams webhook for bot %s: %s", bot_id, e)
            return False
        return True

    async def handle_activity(self, bot_id: UUID, activity: dict):
        """
        Handle incoming Teams activity.

        Args:
            bot_id: Teams bot ID
            activity: Activity payload from Teams Bot Framework
        """
        try:
            bot = await self.db_session.get(TeamsBot, bot_id)
            if not bot or not bot.is_active or getattr(bot, "deleted_at", None) is not None:
                logger.warning(f"Teams bot {bot_id} not found or inactive")
                return

            activity_type = activity.get("type")

            if activity_type == "message":
                await self._handle_message(bot, activity)
            elif activity_type == "conversationUpdate":
                await self._handle_conversation_update(bot, activity)
            else:
                logger.debug(f"Ignoring Teams activity type: {activity_type}")

        except Exception as e:
            logger.error(f"Error handling Teams activity: {str(e)}")
            await self.db_session.rollback()

    async def _handle_message(self, bot: TeamsBot, activity: dict):
        """
        Handle Teams message activity.

        Args:
            bot: TeamsBot instance
            activity: Message activity data
        """
        try:
            text = activity.get("text", "").strip()
            if not text:
                return

            # Feedback: intercept 👍/👎 as per-message satisfaction signal
            _stripped = text.strip()
            if _stripped in ("👍", "👎", ":thumbsup:", ":thumbsdown:", "+1", "-1"):
                try:
                    from sqlalchemy import select as _fb_select

                    from ...models.message import Message as _FbMessage
                    from ...services.eval.feedback_service import record_feedback

                    # Scope to this bot's conversation with this user only
                    _fb_conv_id = (activity.get("conversation") or {}).get("id")
                    _fb_user_id = (activity.get("from") or {}).get("id")
                    _msg_result = await self.db_session.execute(
                        _fb_select(_FbMessage)
                        .join(TeamsConversation, TeamsConversation.conversation_id == _FbMessage.conversation_id)
                        .filter(
                            _FbMessage.role == "assistant",
                            TeamsConversation.teams_bot_id == bot.id,
                            TeamsConversation.teams_conversation_id == _fb_conv_id,
                            TeamsConversation.teams_user_id == _fb_user_id,
                        )
                        .order_by(_FbMessage.created_at.desc())
                        .limit(1)
                    )
                    _last_msg = _msg_result.scalar_one_or_none()
                    if _last_msg:
                        _rating = 1 if _stripped in ("👍", ":thumbsup:", "+1") else -1
                        record_feedback(
                            message_id=str(_last_msg.id),
                            agent_id=bot.agent_id,
                            tenant_id=bot.tenant_id,
                            channel="teams",
                            rating=_rating,
                        )
                except Exception as _fb_err:
                    logger.debug("Teams feedback intercept failed: %s", _fb_err)
                return

            from_user = activity.get("from", {})
            user_id = from_user.get("id")
            user_name = from_user.get("name", user_id)

            conversation_ref = activity.get("conversation", {})
            conversation_id = conversation_ref.get("id")

            service_url = activity.get("serviceUrl")
            activity_id = activity.get("id")

            # Get or create conversation
            conversation = await self._get_or_create_conversation(bot, conversation_id, user_id, message_text=text)

            # Block AI while a human operator is handling this conversation
            if getattr(conversation, "handoff_status", None) == "active":
                await self._send_message(
                    bot,
                    service_url,
                    conversation_id,
                    "A human support agent is currently handling your request. They will respond shortly.",
                    activity_id,
                )
                return

            # TypeSafe gate: score message before committing to a full agent run.
            # Set agent.tools_config["slack_bot_gate"]["mode"] = "enforce" to enable skipping.
            from ...models.agent import Agent as _Agent
            from ...services.agents.context_relevance_pruner import resolve_typesafe_client_for_pruning
            from ...services.slack.slack_bot_gate import SlackBotGateConfig, evaluate_slack_message

            _gate_agent = await self.db_session.get(_Agent, bot.agent_id)
            if _gate_agent:
                _gate_cfg = SlackBotGateConfig.from_agent_tools_config(
                    _gate_agent.tools_config if isinstance(_gate_agent.tools_config, dict) else None
                )
                _gate_client = await resolve_typesafe_client_for_pruning(bot.tenant_id, self.db_session)
                _gate_decision = await evaluate_slack_message(
                    cfg=_gate_cfg,
                    client=_gate_client,
                    text=text,
                    agent_name=_gate_agent.agent_name,
                    description=_gate_agent.description,
                )
                logger.info(
                    "Teams gate decision for agent=%s: action=%s reason=%s actionable=%s",
                    _gate_agent.agent_name,
                    _gate_decision.action,
                    _gate_decision.reason,
                    _gate_decision.actionable,
                )
                if _gate_decision.action == "skip":
                    return

            # Save user message
            user_message = Message(
                conversation_id=conversation.id,
                role=MessageRole.USER,
                content=text,
                message_metadata={
                    "teams_activity_id": activity_id,
                    "teams_user_id": user_id,
                    "teams_user_name": user_name,
                },
            )
            self.db_session.add(user_message)
            conversation.increment_message_count()
            await self.db_session.commit()

            # Typing indicator, sent while the agent starts rather than before it (kept referenced until done)
            typing_indicator = asyncio.create_task(self._send_typing(bot, service_url, conversation_id))

            # Get agent response
            from ...services.conversation_service import ConversationService

            agent = await self.db_session.get(Agent, bot.agent_id)
            if not agent:
                logger.error(f"Agent {bot.agent_id} not found for Teams bot {bot.id}")
                await typing_indicator
                return

            # Load conversation history with caching support
            conversation_history = await ConversationService.get_conversation_history_cached(
                db=self.db_session,
                conversation_id=conversation.id,
                limit=30,  # Keep recent messages for context
            )
            logger.info(f"Loaded {len(conversation_history)} messages from Teams conversation history")

            # Collect streamed response
            response_chunks = []
            async for event_data in _get_teams_chat_service().stream_agent_response(
                agent_name=agent.slug or agent.agent_name,
                message=text,
                conversation_history=conversation_history,  # Pass loaded history for memory
                conversation_id=str(conversation.id),
                attachments=None,
                llm_config_id=None,
                db=self.db_session,
                trigger_source="teams",
            ):
                if event_data.startswith("data: "):
                    try:
                        event_json = json.loads(event_data[6:])
                        if event_json.get("type") == "chunk":
                            response_chunks.append(event_json.get("content", ""))
                    except Exception:
                        pass

            agent_response = "".join(response_chunks)

            # Send Teams message
            await typing_indicator  # never raises; finished long before the reply in practice
            await self._send_message(bot, service_url, conversation_id, agent_response, activity_id)

            # Save assistant message
            assistant_message = Message(
                conversation_id=conversation.id,
                role=MessageRole.ASSISTANT,
                content=agent_response,
            )
            self.db_session.add(assistant_message)
            conversation.increment_message_count()
            bot.last_message_at = datetime.now(UTC).replace(tzinfo=None)  # the column stores naive UTC
            await self.db_session.commit()

            logger.info(f"Processed Teams message from {user_name} for bot {bot.id}")

        except Exception as e:
            logger.error(f"Error processing Teams message: {str(e)}")
            await self.db_session.rollback()

    async def _handle_conversation_update(self, bot: TeamsBot, activity: dict):
        """
        Handle Teams conversation update (e.g., bot added to channel).

        Args:
            bot: TeamsBot instance
            activity: Conversation update activity
        """
        members_added = activity.get("membersAdded", [])
        bot_was_added = any(member.get("id") == bot.bot_id for member in members_added)

        if bot_was_added:
            logger.info(f"Teams bot {bot.id} was added to a conversation")
            # Optionally send welcome message
            conversation_ref = activity.get("conversation", {})
            conversation_id = conversation_ref.get("id")
            service_url = activity.get("serviceUrl")

            if bot.welcome_message:
                await self._send_message(bot, service_url, conversation_id, bot.welcome_message)

    async def _get_or_create_conversation(
        self, bot: TeamsBot, teams_conversation_id: str, user_id: str, message_text: str | None = None
    ) -> Conversation:
        """
        Get or create conversation mapping.

        Args:
            bot: TeamsBot instance
            teams_conversation_id: Teams conversation ID
            user_id: Teams user ID
            message_text: The user's message text, used as the conversation name

        Returns:
            Conversation instance
        """
        stmt = select(TeamsConversation).where(
            TeamsConversation.teams_bot_id == bot.id,
            TeamsConversation.teams_conversation_id == teams_conversation_id,
            TeamsConversation.teams_user_id == user_id,
        )
        result = await self.db_session.execute(stmt)
        teams_conv = result.scalar_one_or_none()

        if teams_conv:
            return await self.db_session.get(Conversation, teams_conv.conversation_id)

        # Create new conversation
        conv_name = (
            message_text.strip()[:60] if message_text and message_text.strip() else f"Teams conversation with {user_id}"
        )
        conversation = Conversation(agent_id=bot.agent_id, name=conv_name, status=ConversationStatus.ACTIVE)
        self.db_session.add(conversation)
        await self.db_session.commit()
        await self.db_session.refresh(conversation)

        teams_conv = TeamsConversation(
            teams_bot_id=bot.id,
            conversation_id=conversation.id,
            teams_conversation_id=teams_conversation_id,
            teams_user_id=user_id,
        )
        self.db_session.add(teams_conv)
        await self.db_session.commit()

        return conversation

    async def _send_message(
        self, bot: TeamsBot, service_url: str, conversation_id: str, text: str, reply_to_id: str | None = None
    ):
        """
        Send Teams message via Bot Framework API.

        Args:
            bot: TeamsBot instance
            service_url: Teams service URL
            conversation_id: Teams conversation ID
            text: Message text
            reply_to_id: Activity ID to reply to (optional)
        """
        if not is_allowed_service_url(service_url):
            logger.warning("Refusing to send Teams message to non-Bot-Framework serviceUrl for bot %s", bot.id)
            raise ValueError("Untrusted Teams serviceUrl")
        service_url = service_url.rstrip("/")
        try:
            access_token = await self._get_bot_token(bot)

            url = f"{service_url}/v3/conversations/{conversation_id}/activities"
            if reply_to_id:
                url = f"{service_url}/v3/conversations/{conversation_id}/activities/{reply_to_id}"

            headers = {"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"}

            payload = {"type": "message", "text": text}

            response = await _get_http_client().post(url, headers=headers, json=payload, timeout=30.0)
            if response.status_code == 401:
                self._forget_bot_token(bot)  # rejected before its expiry; the next call fetches a new one
            response.raise_for_status()

            logger.info(f"Sent Teams message to conversation {conversation_id}")

        except Exception as e:
            logger.error(f"Failed to send Teams message: {str(e)}")
            raise

    async def _send_typing(self, bot: TeamsBot, service_url: str, conversation_id: str):
        """
        Send typing indicator to Teams.

        Args:
            bot: TeamsBot instance
            service_url: Teams service URL
            conversation_id: Teams conversation ID
        """
        if not is_allowed_service_url(service_url):
            logger.warning("Refusing to send Teams typing to non-Bot-Framework serviceUrl for bot %s", bot.id)
            return
        service_url = service_url.rstrip("/")
        try:
            access_token = await self._get_bot_token(bot)

            url = f"{service_url}/v3/conversations/{conversation_id}/activities"
            headers = {"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"}

            payload = {"type": "typing"}

            await _get_http_client().post(url, headers=headers, json=payload, timeout=10.0)

        except Exception as e:
            logger.debug(f"Failed to send Teams typing indicator: {str(e)}")

    async def _get_bot_token(self, bot: TeamsBot) -> str:
        """
        Get Bot Framework access token.

        Args:
            bot: TeamsBot instance

        Returns:
            Access token string
        """
        app_id = bot.app_id
        app_password = decrypt_value(bot.app_password)

        key = self._bot_token_key(app_id, app_password)
        cached = _bot_tokens.get(key)
        if cached is not None and time.monotonic() < cached[1]:
            return cached[0]

        url = "https://login.microsoftonline.com/botframework.com/oauth2/v2.0/token"
        data = {
            "grant_type": "client_credentials",
            "client_id": app_id,
            "client_secret": app_password,
            "scope": "https://api.botframework.com/.default",
        }

        response = await _get_http_client().post(url, data=data, timeout=10.0)
        response.raise_for_status()
        token_data = response.json()
        token = token_data["access_token"]
        try:
            lifetime = float(token_data.get("expires_in") or 0)
        except (TypeError, ValueError):
            lifetime = 0.0
        if lifetime > 2 * _BOT_TOKEN_EARLY_REFRESH_SECONDS:
            _bot_tokens[key] = (token, time.monotonic() + lifetime - _BOT_TOKEN_EARLY_REFRESH_SECONDS)
        return token

    @staticmethod
    def _bot_token_key(app_id: str, app_password: str) -> tuple[str, str]:
        return str(app_id), hashlib.sha256(str(app_password).encode()).hexdigest()

    def _forget_bot_token(self, bot: TeamsBot) -> None:
        _bot_tokens.pop(self._bot_token_key(bot.app_id, decrypt_value(bot.app_password)), None)
