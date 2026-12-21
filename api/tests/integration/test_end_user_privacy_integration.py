"""An end user's chat data: export and erasure stay inside the workspace that asks."""

import uuid

import pytest
from sqlalchemy import func, select

from src.models.agent import Agent
from src.models.agent_tool_call_log import AgentToolCallLog
from src.models.conversation import Conversation
from src.models.llm_token_usage import LLMTokenUsage
from src.models.message import Message, MessageRole
from src.models.tenant import Tenant
from src.models.whatsapp_bot import WhatsAppBot, WhatsAppConversation
from src.services.privacy import end_user_data
from src.services.privacy.end_user_data import (
    AmbiguousEndUser,
    EndUser,
    StoredFilesNotErased,
    erase_end_user_data,
    export_end_user_data,
)

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def stored_files(monkeypatch):
    """File storage is not part of these tests: record what erasure asks it to delete."""
    asked = []

    def fake(tenant_id, conversation_ids):
        asked.append((tenant_id, list(conversation_ids)))
        return 3

    monkeypatch.setattr(end_user_data, "_delete_stored_files", fake)
    return asked


async def _workspace(db) -> tuple[uuid.UUID, uuid.UUID]:
    tenant = Tenant(name=f"Workspace {uuid.uuid4().hex[:8]}")
    db.add(tenant)
    await db.flush()
    agent = Agent(
        tenant_id=tenant.id,
        agent_name=f"agent-{uuid.uuid4().hex[:8]}",
        agent_type="LLM",
        llm_config={"provider": "test", "model": "test"},
    )
    db.add(agent)
    await db.flush()
    return tenant.id, agent.id


async def _conversation(db, agent_id, user_id, org_id=None, text="Where is my refund?") -> uuid.UUID:
    conversation = Conversation(
        agent_id=agent_id,
        name="Chat",
        source="widget",
        external_user_id=user_id,
        external_org_id=org_id,
        external_user_email="rider@example.test",
    )
    db.add(conversation)
    await db.flush()
    db.add(Message(conversation_id=conversation.id, role=MessageRole.USER, content=text))
    db.add(Message(conversation_id=conversation.id, role=MessageRole.ASSISTANT, content="Let me check."))
    await db.flush()
    return conversation.id


async def _count(db, model, *where) -> int:
    return await db.scalar(select(func.count()).select_from(model).where(*where))


@pytest.mark.asyncio
async def test_export_holds_only_the_asking_workspaces_conversations(async_db_session):
    db = async_db_session
    user_id = f"rider-{uuid.uuid4().hex}"
    tenant_a, agent_a = await _workspace(db)
    _, agent_b = await _workspace(db)
    own = await _conversation(db, agent_a, user_id, text="Mine")
    # Another workspace happens to have a user with the same ID.
    await _conversation(db, agent_b, user_id, text="Somebody else's")
    await _conversation(db, agent_a, f"other-{uuid.uuid4().hex}", text="Another rider")

    export = await export_end_user_data(db, tenant_a, EndUser(external_user_id=user_id))

    assert [c["id"] for c in export["conversations"]] == [str(own)]
    assert [m["content"] for m in export["conversations"][0]["messages"]] == ["Mine", "Let me check."]
    assert export["conversations"][0]["email_on_record"] == "rider@example.test"
    assert export["truncated"] is False


@pytest.mark.asyncio
async def test_erasure_removes_the_user_and_nothing_else(async_db_session, stored_files):
    db = async_db_session
    user_id = f"rider-{uuid.uuid4().hex}"
    tenant_a, agent_a = await _workspace(db)
    tenant_b, agent_b = await _workspace(db)
    mine = await _conversation(db, agent_a, user_id)
    other_workspace = await _conversation(db, agent_b, user_id)
    other_rider = await _conversation(db, agent_a, f"other-{uuid.uuid4().hex}")
    db.add(AgentToolCallLog(tenant_id=tenant_a, agent_id=agent_a, conversation_id=mine, tool_name="get_trip"))
    db.add(LLMTokenUsage(tenant_id=tenant_a, conversation_id=mine, provider="test", model_name="test"))
    await db.flush()

    erased = await erase_end_user_data(db, tenant_a, EndUser(external_user_id=user_id))
    await db.flush()

    assert (erased.conversations, erased.messages, erased.files) == (1, 2, 3)
    assert stored_files == [(tenant_a, [mine])]
    assert await _count(db, Conversation, Conversation.id == mine) == 0
    assert await _count(db, Message, Message.conversation_id == mine) == 0
    assert await _count(db, AgentToolCallLog, AgentToolCallLog.conversation_id == mine) == 0
    # billing figures stay, no longer tied to the conversation
    assert await _count(db, LLMTokenUsage, LLMTokenUsage.tenant_id == tenant_a) == 1
    assert await _count(db, LLMTokenUsage, LLMTokenUsage.conversation_id == mine) == 0
    # another workspace's user with the same ID, and another rider, are untouched
    assert await _count(db, Message, Message.conversation_id == other_workspace) == 2
    assert await _count(db, Message, Message.conversation_id == other_rider) == 2

    # the other workspace cannot erase it either way round
    assert (
        await erase_end_user_data(db, tenant_b, EndUser(external_user_id=f"nobody-{uuid.uuid4().hex}"))
    ).conversations == 0


@pytest.mark.asyncio
async def test_a_user_id_shared_by_two_organizations_needs_the_organization(async_db_session):
    db = async_db_session
    user_id = f"rider-{uuid.uuid4().hex}"
    tenant, agent = await _workspace(db)
    in_org_one = await _conversation(db, agent, user_id, org_id="org-1")
    in_org_two = await _conversation(db, agent, user_id, org_id="org-2")

    with pytest.raises(AmbiguousEndUser):
        await export_end_user_data(db, tenant, EndUser(external_user_id=user_id))
    with pytest.raises(AmbiguousEndUser):
        await erase_end_user_data(db, tenant, EndUser(external_user_id=user_id))

    erased = await erase_end_user_data(db, tenant, EndUser(external_user_id=user_id, external_org_id="org-1"))
    await db.flush()

    assert erased.conversations == 1
    assert await _count(db, Conversation, Conversation.id == in_org_one) == 0
    assert await _count(db, Conversation, Conversation.id == in_org_two) == 1


async def _whatsapp_chat(db, tenant_id, agent_id, number, *, old_chats=0) -> list[uuid.UUID]:
    """A number's chats as the webhook leaves them: the mapping row points at the newest only."""
    bot = WhatsAppBot(
        tenant_id=tenant_id,
        agent_id=agent_id,
        bot_name=f"bot-{uuid.uuid4().hex[:8]}",
        phone_number_id=uuid.uuid4().hex[:15],
        access_token="x",
        verify_token="x",
    )
    db.add(bot)
    await db.flush()
    ids = []
    for _ in range(old_chats + 1):
        conversation = Conversation(agent_id=agent_id, name="Hi", source="whatsapp", external_user_phone=number)
        db.add(conversation)
        await db.flush()
        db.add(Message(conversation_id=conversation.id, role=MessageRole.USER, content="Hi"))
        ids.append(conversation.id)
    db.add(WhatsAppConversation(whatsapp_bot_id=bot.id, conversation_id=ids[-1], whatsapp_user_id=number))
    await db.flush()
    return ids


@pytest.mark.asyncio
async def test_a_whatsapp_user_is_erased_by_phone_number_in_one_workspace_only(async_db_session):
    db = async_db_session
    number = "88017" + uuid.uuid4().int.__str__()[:8]
    tenant_a, agent_a = await _workspace(db)
    tenant_b, agent_b = await _workspace(db)
    mine = await _whatsapp_chat(db, tenant_a, agent_a, number, old_chats=2)
    # the same person also wrote to another business
    elsewhere = await _whatsapp_chat(db, tenant_b, agent_b, number)

    export = await export_end_user_data(db, tenant_a, EndUser(phone=f"+{number}"))
    assert {c["id"] for c in export["conversations"]} == {str(i) for i in mine}

    erased = await erase_end_user_data(db, tenant_a, EndUser(phone=f"+{number}"))
    await db.flush()

    assert erased.conversations == 3
    assert await _count(db, Conversation, Conversation.id.in_(mine)) == 0
    assert await _count(db, WhatsAppConversation, WhatsAppConversation.conversation_id.in_(mine)) == 0
    assert await _count(db, Conversation, Conversation.id.in_(elsewhere)) == 1
    assert await _count(db, WhatsAppConversation, WhatsAppConversation.conversation_id.in_(elsewhere)) == 1


@pytest.mark.asyncio
async def test_nothing_is_erased_when_the_files_cannot_be_deleted(async_db_session, monkeypatch):
    db = async_db_session
    user_id = f"rider-{uuid.uuid4().hex}"
    tenant, agent = await _workspace(db)
    conversation = await _conversation(db, agent, user_id)

    def storage_down(tenant_id, conversation_ids):
        raise RuntimeError("storage unreachable")

    monkeypatch.setattr(end_user_data, "_delete_stored_files", storage_down)

    with pytest.raises(StoredFilesNotErased):
        await erase_end_user_data(db, tenant, EndUser(external_user_id=user_id))

    assert await _count(db, Message, Message.conversation_id == conversation) == 2
