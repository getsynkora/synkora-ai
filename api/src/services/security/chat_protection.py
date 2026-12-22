"""
Chat protection: message limits per person and per conversation, and blocks.

A person is known to a chat by a *subject*: their user id (signed-in widget and app users, the public agent API),
their phone number (WhatsApp), their id on Slack, Telegram or Teams, or the session of an anonymous widget visitor.

- Limits are per assistant and are set by its workspace (``agent_metadata["chat_protection"]``). They are counted in
  Redis. With Redis unavailable nothing is limited: chat keeps working.
- Blocks are per assistant too, so whoever may manage one assistant's chats cannot shut a person out of another.
  They are rows of ``chat_user_blocks``, mirrored in Redis so that a message costs no database query. The mirror is
  rebuilt from the table every ``_SYNC_SECONDS``, so a block survives a Redis restart.
- A person who keeps running into the limits is blocked for an hour, and for a day when it happens again within a
  week.
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.chat_user_block import ChatUserBlock
from src.services.i18n.chat_texts import server_text, wait_text

logger = logging.getLogger(__name__)

CONFIG_KEY = "chat_protection"

# Sources where the person on the other side is an end user of the workspace (not a member of it, not a task).
END_USER_SOURCES = frozenset({"chat", "whatsapp", "slack", "telegram", "teams"})

RATE_LIMITED = "RATE_LIMITED"
CONVERSATION_LIMIT = "CONVERSATION_LIMIT"
USER_BLOCKED = "USER_BLOCKED"

DEFAULT_BLOCKED_MESSAGE = "You can't send messages in this chat right now. If you need help, please contact support."
DEFAULT_CONVERSATION_MESSAGE = "This conversation has reached its message limit. Please start a new chat to continue."

REASON_OPERATOR = "operator"
REASON_RATE_LIMIT = "rate_limit"

_SYNC_SECONDS = 600
_STRIKE_EVERY_SECONDS = 600  # running into a limit counts once per this long, however many messages are refused
_STRIKES_KEPT_SECONDS = 86400
_FIRST_AUTO_BLOCK = timedelta(hours=1)
_REPEAT_AUTO_BLOCK = timedelta(hours=24)
_REPEAT_WITHIN = timedelta(days=7)
_CONVERSATION_COUNT_KEPT_SECONDS = 30 * 86400
_NOTICE_EVERY_SECONDS = 60

# KEYS: one counter per window. ARGV: for each key its limit, then for each key its window in seconds.
# Refuses (and counts nothing) when any counter is at its limit: returns {index of that key, seconds until it
# resets}. Otherwise counts the message in every window and returns {0, 0}.
_COUNT_SCRIPT = """
local n = #KEYS
for i = 1, n do
  local used = tonumber(redis.call('GET', KEYS[i]) or '0')
  if used >= tonumber(ARGV[i]) then
    local ttl = redis.call('TTL', KEYS[i])
    if ttl < 0 then ttl = tonumber(ARGV[n + i]) end
    return {i, ttl}
  end
end
for i = 1, n do
  if redis.call('INCR', KEYS[i]) == 1 then
    redis.call('EXPIRE', KEYS[i], tonumber(ARGV[n + i]))
  end
end
return {0, 0}
"""


@dataclass(frozen=True)
class Subject:
    """One way a chat knows a person."""

    kind: str
    value: str

    @property
    def key(self) -> str:
        return hashlib.sha256(f"{self.kind}:{self.value}".encode()).hexdigest()


@dataclass(frozen=True)
class Protection:
    """An assistant's chat protection settings. A limit of 0 is no limit."""

    enabled: bool = False
    per_minute: int = 10
    per_hour: int = 60
    per_day: int = 200
    per_conversation: int = 100
    block_after: int = 3
    handle_abuse: bool = False
    limit_message: str = ""
    conversation_message: str = ""
    blocked_message: str = ""

    @classmethod
    def of(cls, agent_metadata: dict | None) -> Protection:
        raw = (agent_metadata or {}).get(CONFIG_KEY)
        if not isinstance(raw, dict):
            return cls()
        defaults = cls()

        def number(name: str) -> int:
            value = raw.get(name)
            return (
                value
                if isinstance(value, int) and not isinstance(value, bool) and value >= 0
                else getattr(defaults, name)
            )

        def text(name: str) -> str:
            value = raw.get(name)
            return value.strip() if isinstance(value, str) else ""

        return cls(
            enabled=raw.get("enabled") is True,
            per_minute=number("per_minute"),
            per_hour=number("per_hour"),
            per_day=number("per_day"),
            per_conversation=number("per_conversation"),
            block_after=number("block_after"),
            handle_abuse=raw.get("handle_abuse") is True,
            limit_message=text("limit_message"),
            conversation_message=text("conversation_message"),
            blocked_message=text("blocked_message"),
        )


@dataclass(frozen=True)
class Refusal:
    """Why a message is not answered, and what the person is told."""

    code: str
    message: str


def subjects_of(
    conversation: Any,
    trigger_source: str | None = "chat",
    trigger_detail: str | None = None,
    message_metadata: dict | None = None,
    shared_state: dict | None = None,
) -> list[Subject]:
    """The ways this chat knows the person, the most specific first. Empty for a workspace member or a task."""
    if conversation is None or trigger_source not in END_USER_SOURCES or getattr(conversation, "account_id", None):
        return []
    metadata = message_metadata or {}
    found: list[Subject] = []

    def add(kind: str, value: Any) -> None:
        value = str(value).strip() if value is not None else ""
        if value and Subject(kind, value[:255]) not in found:
            found.append(Subject(kind, value[:255]))

    user_id = getattr(conversation, "external_user_id", None)
    if user_id:
        add("user", f"{getattr(conversation, 'external_org_id', None) or ''}:{user_id}")
    add("phone", getattr(conversation, "external_user_phone", None))
    if trigger_source == "whatsapp":
        add("phone", metadata.get("whatsapp_user") or trigger_detail)
    elif trigger_source == "slack":
        add("slack", (shared_state or {}).get("slack_user_id"))
    elif trigger_source == "telegram":
        add("telegram", metadata.get("telegram_user_id"))
    elif trigger_source == "teams":
        add("teams", metadata.get("teams_user_id"))
    if not found and trigger_source == "chat":
        add("session", getattr(conversation, "session_id", None))
    return found


def _block_key(agent_id: Any, subject_key: str) -> str:
    return f"chat:block:{agent_id}:{subject_key}"


def _wait_text(seconds: int) -> str:
    if seconds <= 90:
        return "a minute"
    if seconds < 3600:
        return f"{round(seconds / 60)} minutes"
    hours = round(seconds / 3600)
    return "an hour" if hours <= 1 else f"{hours} hours"


def _blocked_text(language: str | None) -> str:
    return server_text("blocked", language) or DEFAULT_BLOCKED_MESSAGE


def _rate_limited_text(wait_seconds: int, language: str | None) -> str:
    wait = wait_text(wait_seconds, language)
    translated = server_text("rate_limited", language, wait=wait) if wait else None
    return (
        translated or f"You've sent a lot of messages in a short time. Please try again in {_wait_text(wait_seconds)}."
    )


def _redis():
    try:
        from src.config.redis import get_redis_async

        return get_redis_async()
    except Exception as e:  # noqa: BLE001
        logger.warning("Chat protection: Redis unavailable: %s", type(e).__name__)
        return None


def _active(now: datetime):
    return [ChatUserBlock.lifted_at.is_(None), or_(ChatUserBlock.expires_at.is_(None), ChatUserBlock.expires_at > now)]


async def _mirror(redis, block: ChatUserBlock, now: datetime) -> None:
    key = _block_key(block.agent_id, block.subject_key)
    if block.expires_at is None:
        await redis.set(key, block.reason)
    else:
        seconds = int((block.expires_at - now).total_seconds())
        if seconds > 0:
            await redis.set(key, block.reason, ex=seconds)


async def _sync(redis, agent_id: Any) -> None:
    """Rebuild the assistant's blocks in Redis from the table (they are lost when Redis restarts)."""
    from src.core.database import get_async_read_session_factory

    now = datetime.now(UTC)
    async with get_async_read_session_factory()() as session:
        blocks = (
            await session.scalars(select(ChatUserBlock).where(ChatUserBlock.agent_id == agent_id, *_active(now)))
        ).all()
    for block in blocks:
        await _mirror(redis, block, now)
    await redis.set(f"chat:blocks:synced:{agent_id}", "1", ex=_SYNC_SECONDS)


async def is_blocked(agent_id: Any, subjects: list[Subject]) -> bool:
    """True when the person is blocked from this assistant. A failed lookup never blocks."""
    if not agent_id or not subjects:
        return False
    redis = _redis()
    if redis is None:
        return False
    try:
        keys = [f"chat:blocks:synced:{agent_id}", *(_block_key(agent_id, s.key) for s in subjects)]
        synced, *blocks = await redis.mget(keys)
        if synced is None:
            await _sync(redis, agent_id)
            blocks = await redis.mget(keys[1:])
        return any(value is not None for value in blocks)
    except Exception as e:  # noqa: BLE001
        logger.warning("Chat protection: block lookup failed: %s", type(e).__name__)
        return False


async def block(
    db: AsyncSession,
    *,
    tenant_id: Any,
    agent_id: Any,
    subjects: list[Subject],
    reason: str,
    duration: timedelta | None,
    conversation_id: Any = None,
    display_name: str | None = None,
    note: str | None = None,
    blocked_by: str | None = None,
) -> list[ChatUserBlock]:
    """Block a person by every way the chat knows them. A block already in force is replaced. Commits."""
    now = datetime.now(UTC)
    keys = [s.key for s in subjects]
    current = (
        await db.scalars(
            select(ChatUserBlock).where(
                ChatUserBlock.agent_id == agent_id, ChatUserBlock.subject_key.in_(keys), *_active(now)
            )
        )
    ).all()
    for old in current:
        old.lifted_at = now
        old.lifted_by = blocked_by or "replaced"
    made = [
        ChatUserBlock(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            agent_id=agent_id,
            conversation_id=conversation_id,
            subject_kind=s.kind,
            subject_value=s.value,
            subject_key=s.key,
            display_name=(display_name or None) and display_name[:255],
            reason=reason,
            note=note,
            blocked_by=blocked_by,
            expires_at=now + duration if duration else None,
            created_at=now,
        )
        for s in subjects
    ]
    db.add_all(made)
    await db.commit()
    redis = _redis()
    if redis is not None:
        try:
            for row in made:
                await _mirror(redis, row, now)
        except Exception as e:  # noqa: BLE001 - the next sync puts it there
            logger.warning("Chat protection: could not mirror a block: %s", type(e).__name__)
    return made


async def unblock(db: AsyncSession, *, agent_id: Any, subject_keys: list[str], lifted_by: str | None) -> int:
    """Lift every block in force for these subjects. Commits. Returns how many were lifted."""
    if not subject_keys:
        return 0
    now = datetime.now(UTC)
    rows = (
        await db.scalars(
            select(ChatUserBlock).where(
                ChatUserBlock.agent_id == agent_id, ChatUserBlock.subject_key.in_(subject_keys), *_active(now)
            )
        )
    ).all()
    for row in rows:
        row.lifted_at = now
        row.lifted_by = lifted_by
    await db.commit()
    redis = _redis()
    if redis is not None:
        try:
            await redis.delete(*(_block_key(agent_id, key) for key in subject_keys))
        except Exception as e:  # noqa: BLE001
            logger.error("Chat protection: a lifted block is still in force in Redis: %s", type(e).__name__)
    return len(rows)


async def _strike(redis, tenant_id: Any, agent_id: Any, subjects: list[Subject], settings: Protection) -> None:
    """Count one run-in with the limits; block the person when there have been too many today."""
    if settings.block_after <= 0:
        return
    who = subjects[0]
    if not await redis.set(f"chat:strike-once:{agent_id}:{who.key}", "1", nx=True, ex=_STRIKE_EVERY_SECONDS):
        return
    strikes_key = f"chat:strikes:{agent_id}:{who.key}"
    strikes = await redis.incr(strikes_key)
    if strikes == 1:
        await redis.expire(strikes_key, _STRIKES_KEPT_SECONDS)
    if strikes < settings.block_after:
        return
    await redis.delete(strikes_key)
    from src.core.database import get_async_session_factory

    async with get_async_session_factory()() as session:
        repeat = await session.scalar(
            select(ChatUserBlock.id)
            .where(
                ChatUserBlock.agent_id == agent_id,
                ChatUserBlock.subject_key == who.key,
                ChatUserBlock.reason == REASON_RATE_LIMIT,
                ChatUserBlock.created_at > datetime.now(UTC) - _REPEAT_WITHIN,
            )
            .limit(1)
        )
        duration = _REPEAT_AUTO_BLOCK if repeat else _FIRST_AUTO_BLOCK
        await block(
            session,
            tenant_id=tenant_id,
            agent_id=agent_id,
            subjects=subjects,
            reason=REASON_RATE_LIMIT,
            duration=duration,
            note=f"Ran into the message limits {strikes} times in a day",
        )
    logger.warning("Chat protection: blocked a person for %s after repeated limit hits (agent %s)", duration, agent_id)


async def check_message(
    *,
    tenant_id: Any,
    agent_id: Any,
    agent_metadata: dict | None,
    subjects: list[Subject],
    conversation_id: Any,
    trigger_source: str | None,
    language: str | None = None,
) -> Refusal | None:
    """
    Whether this message from an end user (``subjects_of``) may be answered: None when it may, else why not.

    A message that may be answered is counted. Errors never refuse a message. The reason is worded in the
    agent's own text where it has one, else in [language] where the chat texts exist for it, else in English.
    """
    if not subjects:
        return None
    settings = Protection.of(agent_metadata)
    if await is_blocked(agent_id, subjects):
        return Refusal(USER_BLOCKED, settings.blocked_message or _blocked_text(language))
    if not settings.enabled:
        return None
    redis = _redis()
    if redis is None:
        return None
    who = subjects[0]
    windows = [
        (f"chat:rate:{agent_id}:{who.key}:m", settings.per_minute, 60, RATE_LIMITED),
        (f"chat:rate:{agent_id}:{who.key}:h", settings.per_hour, 3600, RATE_LIMITED),
        (f"chat:rate:{agent_id}:{who.key}:d", settings.per_day, 86400, RATE_LIMITED),
    ]
    # Only where the person can start a new conversation: on the messaging channels a conversation is the person.
    if trigger_source == "chat" and conversation_id:
        windows.insert(
            0,
            (
                f"chat:rate:conversation:{conversation_id}",
                settings.per_conversation,
                _CONVERSATION_COUNT_KEPT_SECONDS,
                CONVERSATION_LIMIT,
            ),
        )
    windows = [w for w in windows if w[1] > 0]
    if not windows:
        return None
    try:
        hit, wait = await redis.eval(
            _COUNT_SCRIPT, len(windows), *(w[0] for w in windows), *(w[1] for w in windows), *(w[2] for w in windows)
        )
        if not hit:
            return None
        code = windows[int(hit) - 1][3]
        if code == CONVERSATION_LIMIT:
            return Refusal(
                code,
                settings.conversation_message
                or server_text("conversation_limit", language)
                or DEFAULT_CONVERSATION_MESSAGE,
            )
        await _strike(redis, tenant_id, agent_id, subjects, settings)
        if await is_blocked(agent_id, subjects):
            return Refusal(USER_BLOCKED, settings.blocked_message or _blocked_text(language))
        return Refusal(code, settings.limit_message or _rate_limited_text(int(wait), language))
    except Exception as e:  # noqa: BLE001
        logger.warning("Chat protection: limit check failed: %s", type(e).__name__)
        return None


async def notice_due(agent_id: Any, subjects: list[Subject]) -> bool:
    """True at most once a minute per person: on a messaging channel a refusal must not answer every message."""
    redis = _redis()
    if redis is None or not subjects:
        return True
    try:
        return bool(
            await redis.set(f"chat:notice:{agent_id}:{subjects[0].key}", "1", nx=True, ex=_NOTICE_EVERY_SECONDS)
        )
    except Exception:  # noqa: BLE001
        return True


ABUSE_PROMPT = (
    "ABUSIVE LANGUAGE: Frustration, complaints and swearing about a problem are not abuse: keep helping. When the "
    "user insults, threatens or harasses you or the team, stay calm and tell them once that you will pass the chat "
    "to the team if it continues. If it continues after that warning, call handoff_to_human with a reason that "
    "starts with 'Abusive language:' and tell the user the chat has been passed to the team. Never insult back."
)
