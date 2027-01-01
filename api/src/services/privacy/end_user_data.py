"""The chat data a workspace holds about one end user of its widgets and bots.

An end user is not an account: they are the person chatting through a widget, the mobile SDK or
a messaging channel, known to the workspace by the ID its own system gave them
(``Conversation.external_user_id``). The workspace is the data controller for these people, so it
is the workspace's admin who exports or erases their data when asked (GDPR Articles 15 and 17).

A person is named by that ID, by their phone number (a messaging-channel user who never linked an
account has nothing else), or both.

Every query is limited to conversations of the workspace's own agents: a conversation has no
tenant column, it belongs to a tenant through its agent.
"""

import asyncio
import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.agent import Agent
from src.models.agent_approval import AgentApprovalRequest
from src.models.agent_tool_call_log import AgentToolCallLog
from src.models.chart import Chart
from src.models.conversation import Conversation
from src.models.diagram import Diagram
from src.models.human_escalation import HumanEscalation
from src.models.llm_token_usage import LLMTokenUsage
from src.models.message import Message
from src.models.whatsapp_bot import WhatsAppBot, WhatsAppConversation
from src.models.widget_push_subscription import WidgetPushSubscription

logger = logging.getLogger(__name__)

# One export answers in a single response, so it is bounded. A user past these gets the newest
# conversations and `truncated: true`.
MAX_EXPORT_CONVERSATIONS = 500
MAX_EXPORT_MESSAGES = 20_000

_ID_BATCH = 500


class AmbiguousEndUser(Exception):
    """The same user ID exists under more than one organization: the caller must name one."""

    def __init__(self, organization_count: int) -> None:
        super().__init__("end user ID exists under more than one organization")
        self.organization_count = organization_count


class StoredFilesNotErased(Exception):
    """The user's uploaded files could not be deleted, so nothing was erased. Safe to retry."""


@dataclass(frozen=True)
class EndUser:
    """Who the request is about. At least one of ``external_user_id`` and ``phone``."""

    external_user_id: str | None = None
    external_org_id: str | None = None
    phone: str | None = None


@dataclass
class Erased:
    conversations: int = 0
    messages: int = 0
    files: int = 0
    conversation_ids: list[uuid.UUID] = field(default_factory=list)


def _owned_by(tenant_id: uuid.UUID, user: EndUser) -> list:
    """Conversations of this workspace's agents that belong to the person."""
    is_person = []
    if user.external_user_id:
        by_id = [Conversation.external_user_id == user.external_user_id]
        if user.external_org_id is not None:
            by_id.append(Conversation.external_org_id == user.external_org_id)
        is_person.append(and_(*by_id))
    if user.phone:
        # WhatsApp knows a number as digits only; a widget keeps it as the host page sent it.
        digits = re.sub(r"\D", "", user.phone)
        numbers = {user.phone, digits} - {""}
        is_person.append(Conversation.external_user_phone.in_(numbers))
        if digits:
            is_person.append(
                Conversation.id.in_(
                    select(WhatsAppConversation.conversation_id)
                    .join(WhatsAppBot, WhatsAppBot.id == WhatsAppConversation.whatsapp_bot_id)
                    .where(WhatsAppBot.tenant_id == tenant_id, WhatsAppConversation.whatsapp_user_id == digits)
                )
            )
    if not is_person:
        raise ValueError("an end user needs an external_user_id or a phone number")
    return [or_(*is_person), Conversation.agent_id.in_(select(Agent.id).where(Agent.tenant_id == tenant_id))]


async def _require_one_organization(db: AsyncSession, tenant_id: uuid.UUID, user: EndUser) -> None:
    """Two organizations of one workspace can each have a user with the same ID. Without an
    organization, acting on that ID would mix two different people's data."""
    if not user.external_user_id or user.external_org_id is not None:
        return
    organizations = await db.scalar(
        select(func.count(func.distinct(func.coalesce(Conversation.external_org_id, "")))).where(
            *_owned_by(tenant_id, EndUser(external_user_id=user.external_user_id))
        )
    )
    if (organizations or 0) > 1:
        raise AmbiguousEndUser(organizations)


def _delete_stored_files(tenant_id: uuid.UUID, conversation_ids: list[uuid.UUID]) -> int:
    """Delete the files uploaded to these conversations. The path is built from the workspace and
    conversation IDs, never from stored URLs, so it cannot reach another workspace's files."""
    from src.services.storage.s3_storage import get_s3_storage

    storage = get_s3_storage()
    deleted = 0
    for conversation_id in conversation_ids:
        prefix = f"tenants/{tenant_id}/chat-attachments/{conversation_id}/"
        while files := storage.list_files(prefix=prefix):
            for stored in files:
                if not storage.delete_file(stored["key"]):
                    raise StoredFilesNotErased(prefix)
                deleted += 1
    return deleted


async def export_end_user_data(db: AsyncSession, tenant_id: uuid.UUID, user: EndUser) -> dict[str, Any]:
    """Everything the workspace's conversations hold about this end user, newest first."""
    await _require_one_organization(db, tenant_id, user)

    rows = (
        (
            await db.execute(
                select(Conversation)
                .where(*_owned_by(tenant_id, user))
                .order_by(Conversation.created_at.desc())
                .limit(MAX_EXPORT_CONVERSATIONS + 1)
            )
        )
        .scalars()
        .all()
    )
    truncated = len(rows) > MAX_EXPORT_CONVERSATIONS
    conversations = rows[:MAX_EXPORT_CONVERSATIONS]

    messages_by_conversation: dict[uuid.UUID, list[dict[str, Any]]] = {c.id: [] for c in conversations}
    if conversations:
        message_rows = (
            await db.execute(
                select(Message.conversation_id, Message.role, Message.content, Message.attachments, Message.created_at)
                .where(Message.conversation_id.in_(list(messages_by_conversation)))
                .order_by(Message.created_at.asc())
                .limit(MAX_EXPORT_MESSAGES + 1)
            )
        ).all()
        truncated = truncated or len(message_rows) > MAX_EXPORT_MESSAGES
        for conversation_id, role, content, attachments, created_at in message_rows[:MAX_EXPORT_MESSAGES]:
            messages_by_conversation[conversation_id].append(
                {
                    "role": getattr(role, "value", role),
                    "content": content,
                    "attachments": attachments or [],
                    "sent_at": created_at.isoformat() if created_at else None,
                }
            )

    return {
        "external_user_id": user.external_user_id,
        "external_org_id": user.external_org_id,
        "phone": user.phone,
        "exported_at": datetime.now(UTC).isoformat(),
        "truncated": truncated,
        "conversations": [
            {
                "id": str(c.id),
                "channel": c.source,
                "started_at": c.created_at.isoformat() if c.created_at else None,
                "last_activity_at": c.last_activity_at.isoformat() if c.last_activity_at else None,
                "user_id_on_record": c.external_user_id,
                "organization_id": c.external_org_id,
                "name_on_record": c.external_user_name,
                "email_on_record": c.external_user_email,
                "phone_on_record": c.external_user_phone,
                "summary": c.summary,
                "messages": messages_by_conversation[c.id],
            }
            for c in conversations
        ],
    }


async def erase_end_user_data(db: AsyncSession, tenant_id: uuid.UUID, user: EndUser) -> Erased:
    """Permanently delete this end user's conversations and everything recorded against them.

    Uploaded files go first: if storage refuses, nothing has been erased and the request can be
    repeated. The database work runs in the caller's transaction and is not committed here: the
    caller commits once the audit entry is written too, so data is never erased without a record
    of who asked.

    Usage figures (token counts) are kept for billing, with their link to the conversation removed.
    """
    await _require_one_organization(db, tenant_id, user)

    conversation_ids = list(
        (await db.execute(select(Conversation.id).where(*_owned_by(tenant_id, user)))).scalars().all()
    )
    erased = Erased(conversation_ids=conversation_ids)
    if not conversation_ids:
        return erased

    try:
        erased.files = await asyncio.to_thread(_delete_stored_files, tenant_id, conversation_ids)
    except StoredFilesNotErased:
        raise
    except Exception as exc:
        raise StoredFilesNotErased(str(exc)) from exc

    for start in range(0, len(conversation_ids), _ID_BATCH):
        ids = conversation_ids[start : start + _ID_BATCH]
        message_ids = select(Message.id).where(Message.conversation_id.in_(ids))

        # Rows that point at the conversation or its messages without a database cascade.
        await db.execute(delete(Chart).where(or_(Chart.conversation_id.in_(ids), Chart.message_id.in_(message_ids))))
        await db.execute(
            delete(Diagram).where(or_(Diagram.conversation_id.in_(ids), Diagram.message_id.in_(message_ids)))
        )
        for model in (AgentToolCallLog, AgentApprovalRequest, WidgetPushSubscription, HumanEscalation):
            # An escalation carries a written summary of the person's request.
            await db.execute(delete(model).where(model.tenant_id == tenant_id, model.conversation_id.in_(ids)))
        await db.execute(
            update(LLMTokenUsage)
            .where(LLMTokenUsage.tenant_id == tenant_id, LLMTokenUsage.conversation_id.in_(ids))
            .values(conversation_id=None)
        )

        messages = await db.execute(delete(Message).where(Message.conversation_id.in_(ids)))
        # Channel mappings (the WhatsApp number), shares and voice usage go with the conversation
        # (ON DELETE CASCADE).
        conversations = await db.execute(delete(Conversation).where(Conversation.id.in_(ids)))
        erased.messages += messages.rowcount or 0
        erased.conversations += conversations.rowcount or 0

    return erased
