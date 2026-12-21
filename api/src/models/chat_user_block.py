"""A person who may not chat with an assistant for a time."""

import uuid
from datetime import UTC, datetime

from sqlalchemy import Column, DateTime, Index, String, Text
from sqlalchemy.dialects.postgresql import UUID

from src.core.database import Base


class ChatUserBlock(Base):
    """
    One block of one person, by one of the ways a chat knows them (their user id, their phone number, ...).

    A block is in force from ``created_at`` until ``expires_at`` (never, when null) or until someone lifts it.
    The row stays afterwards as the record of who was blocked, when and why.
    """

    __tablename__ = "chat_user_blocks"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), nullable=False)
    agent_id = Column(UUID(as_uuid=True), nullable=False, comment="Assistant the person may not chat with")
    conversation_id = Column(UUID(as_uuid=True), nullable=True, comment="Conversation the block was made from")

    subject_kind = Column(String(20), nullable=False, comment="user, phone, slack, telegram, teams or session")
    subject_value = Column(String(255), nullable=False, comment="The id of that kind, as the chat channel gives it")
    subject_key = Column(String(64), nullable=False, comment="Hash of kind and value; what a chat is checked by")
    display_name = Column(String(255), nullable=True)

    reason = Column(String(20), nullable=False, comment="operator (blocked by a person) or rate_limit (automatic)")
    note = Column(Text, nullable=True)
    blocked_by = Column(String(255), nullable=True, comment="Account or API key that blocked; null when automatic")
    expires_at = Column(DateTime(timezone=True), nullable=True, comment="Null: until lifted")
    lifted_at = Column(DateTime(timezone=True), nullable=True)
    lifted_by = Column(String(255), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC))

    __table_args__ = (Index("ix_chat_user_blocks_agent_subject", "agent_id", "subject_key"),)
