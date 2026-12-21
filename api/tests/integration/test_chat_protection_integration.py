"""Chat protection: message limits per person and per conversation, and blocks, against a real Redis."""

import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from src.models.agent import Agent
from src.models.chat_user_block import ChatUserBlock
from src.models.tenant import Tenant
from src.services.security import chat_protection as protection

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
async def redis():
    """These tests count in Redis; without one, protection lets everything through by design."""
    from src.config.redis import get_redis_async

    client = get_redis_async()
    try:
        await client.ping()
    except Exception:
        pytest.skip("Redis is not reachable")
    return client


async def _agent(db) -> tuple[uuid.UUID, uuid.UUID]:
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
    await db.commit()
    return tenant.id, agent.id


def _chat(user_id: str | None = None, **more):
    """A conversation as the chat stream sees it."""
    return SimpleNamespace(
        id=uuid.uuid4(),
        account_id=None,
        external_user_id=user_id,
        external_org_id=None,
        external_user_phone=None,
        session_id=f"s-{uuid.uuid4().hex}",
        **more,
    )


def _settings(**limits) -> dict:
    return {
        "chat_protection": {
            "enabled": True,
            "per_minute": 0,
            "per_hour": 0,
            "per_day": 0,
            "per_conversation": 0,
            "block_after": 0,
            **limits,
        }
    }


async def _send(agent_id, tenant_id, conversation, settings, source="chat", detail=None):
    return await protection.check_message(
        tenant_id=tenant_id,
        agent_id=agent_id,
        agent_metadata=settings,
        subjects=protection.subjects_of(conversation, source, detail),
        conversation_id=conversation.id,
        trigger_source=source,
    )


def test_only_end_users_are_subject_to_protection():
    member = _chat("u1")
    member.account_id = uuid.uuid4()
    assert protection.subjects_of(member) == []  # a workspace member in the console
    assert protection.subjects_of(_chat("u1"), "scheduled_task") == []
    assert protection.subjects_of(None) == []


def test_how_each_channel_knows_a_person():
    signed_in = _chat("rider-7")
    signed_in.external_org_id = "org-1"
    assert protection.subjects_of(signed_in) == [protection.Subject("user", "org-1:rider-7")]
    assert protection.subjects_of(_chat(), "whatsapp", "8801700000000") == [
        protection.Subject("phone", "8801700000000")
    ]
    visitor = _chat()
    assert protection.subjects_of(visitor) == [protection.Subject("session", visitor.session_id)]
    # A WhatsApp chat linked to an account is known both ways, so a block by either holds
    assert len(protection.subjects_of(_chat("rider-7"), "whatsapp", "8801700000000")) == 2


async def test_a_person_over_the_limit_is_refused_and_nobody_else_is(async_db_session):
    tenant_id, agent_id = await _agent(async_db_session)
    _, other_agent = await _agent(async_db_session)
    settings = _settings(per_minute=3)
    heavy, quiet = f"u-{uuid.uuid4().hex}", f"u-{uuid.uuid4().hex}"

    for _ in range(3):
        assert await _send(agent_id, tenant_id, _chat(heavy), settings) is None
    refused = await _send(agent_id, tenant_id, _chat(heavy), settings)  # a new conversation does not help
    assert refused.code == protection.RATE_LIMITED
    assert "try again in a minute" in refused.message

    assert await _send(agent_id, tenant_id, _chat(quiet), settings) is None
    assert await _send(other_agent, tenant_id, _chat(heavy), settings) is None


async def test_limits_off_means_nothing_is_counted(async_db_session):
    tenant_id, agent_id = await _agent(async_db_session)
    user = f"u-{uuid.uuid4().hex}"
    for _ in range(5):
        assert await _send(agent_id, tenant_id, _chat(user), {"chat_protection": {"per_minute": 1}}) is None
        assert await _send(agent_id, tenant_id, _chat(user), None) is None


async def test_a_conversation_has_its_own_limit(async_db_session):
    tenant_id, agent_id = await _agent(async_db_session)
    settings = _settings(per_conversation=2, conversation_message="Start a new chat, please.")
    user = f"u-{uuid.uuid4().hex}"
    long_chat = _chat(user)

    assert await _send(agent_id, tenant_id, long_chat, settings) is None
    assert await _send(agent_id, tenant_id, long_chat, settings) is None
    refused = await _send(agent_id, tenant_id, long_chat, settings)
    assert (refused.code, refused.message) == (protection.CONVERSATION_LIMIT, "Start a new chat, please.")
    assert await _send(agent_id, tenant_id, _chat(user), settings) is None  # a new conversation


async def test_a_whatsapp_chat_has_no_conversation_limit(async_db_session):
    tenant_id, agent_id = await _agent(async_db_session)
    settings = _settings(per_conversation=1)
    chat, phone = _chat(), f"88017{uuid.uuid4().int % 10**8:08d}"
    for _ in range(3):
        assert await _send(agent_id, tenant_id, chat, settings, "whatsapp", phone) is None


async def test_a_refused_message_is_not_counted(async_db_session):
    tenant_id, agent_id = await _agent(async_db_session)
    settings = _settings(per_minute=1, per_hour=50)
    user = f"u-{uuid.uuid4().hex}"
    assert await _send(agent_id, tenant_id, _chat(user), settings) is None
    for _ in range(5):
        assert (await _send(agent_id, tenant_id, _chat(user), settings)).code == protection.RATE_LIMITED
    from src.config.redis import get_redis_async

    key = protection.Subject("user", f":{user}").key
    assert int(await get_redis_async().get(f"chat:rate:{agent_id}:{key}:h")) == 1


async def test_a_blocked_person_is_refused_on_that_assistant_only(async_db_session):
    db = async_db_session
    tenant_id, agent_id = await _agent(db)
    _, other_agent = await _agent(db)
    chat = _chat(f"u-{uuid.uuid4().hex}")
    who = protection.subjects_of(chat)
    try:
        await protection.block(
            db, tenant_id=tenant_id, agent_id=agent_id, subjects=who, reason=protection.REASON_OPERATOR, duration=None
        )
        # Blocks hold whether or not the assistant has limits switched on, with the workspace's own wording
        refused = await _send(agent_id, tenant_id, chat, {"chat_protection": {"blocked_message": "Call 16000."}})
        assert (refused.code, refused.message) == (protection.USER_BLOCKED, "Call 16000.")
        assert (await _send(agent_id, tenant_id, chat, None)).message == protection.DEFAULT_BLOCKED_MESSAGE
        assert await _send(other_agent, tenant_id, chat, None) is None
    finally:
        assert await protection.unblock(db, agent_id=agent_id, subject_keys=[s.key for s in who], lifted_by="t") == 1
    assert await _send(agent_id, tenant_id, chat, None) is None
    row = await db.scalar(select(ChatUserBlock).where(ChatUserBlock.agent_id == agent_id))
    assert row.lifted_at is not None and row.lifted_by == "t"  # the record stays


async def test_a_block_survives_a_redis_restart(async_db_session, redis):
    db = async_db_session
    tenant_id, agent_id = await _agent(db)
    who = protection.subjects_of(_chat(f"u-{uuid.uuid4().hex}"))
    try:
        await protection.block(
            db,
            tenant_id=tenant_id,
            agent_id=agent_id,
            subjects=who,
            reason=protection.REASON_OPERATOR,
            duration=timedelta(hours=2),
        )
        await redis.delete(f"chat:block:{agent_id}:{who[0].key}", f"chat:blocks:synced:{agent_id}")
        assert await protection.is_blocked(agent_id, who) is True
        assert 0 < await redis.ttl(f"chat:block:{agent_id}:{who[0].key}") <= 7200  # and still ends on time
    finally:
        await protection.unblock(db, agent_id=agent_id, subject_keys=[s.key for s in who], lifted_by="t")


async def test_running_into_the_limits_again_and_again_blocks_for_an_hour(async_db_session, redis):
    db = async_db_session
    tenant_id, agent_id = await _agent(db)
    settings = _settings(per_minute=1, block_after=2)
    chat = _chat(f"u-{uuid.uuid4().hex}")
    who = protection.subjects_of(chat)
    try:
        assert await _send(agent_id, tenant_id, chat, settings) is None
        # A burst of refused messages is one run-in, not many
        for _ in range(4):
            assert (await _send(agent_id, tenant_id, chat, settings)).code == protection.RATE_LIMITED
        assert await protection.is_blocked(agent_id, who) is False
        # The next run-in (after the ten minutes a run-in covers) is the second: blocked
        await redis.delete(f"chat:strike-once:{agent_id}:{who[0].key}")
        assert (await _send(agent_id, tenant_id, chat, settings)).code == protection.USER_BLOCKED
        row = await db.scalar(select(ChatUserBlock).where(ChatUserBlock.agent_id == agent_id))
        assert row.reason == protection.REASON_RATE_LIMIT and row.blocked_by is None
        assert timedelta(minutes=59) < row.expires_at - row.created_at <= timedelta(hours=1)
    finally:
        await protection.unblock(db, agent_id=agent_id, subject_keys=[s.key for s in who], lifted_by="t")
