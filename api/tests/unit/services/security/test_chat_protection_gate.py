"""A message refused by chat protection stops before billing, quota and the model, on every channel."""

import json
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.services.agents import chat_stream_service as module
from src.services.agents.chat_stream_service import ChatStreamService
from src.services.security.chat_protection import ABUSE_PROMPT, RATE_LIMITED, Protection, Refusal

REFUSAL = Refusal(RATE_LIMITED, "Please try again in a minute.")


@pytest.fixture
def service():
    db_agent = Mock(id=uuid4(), tenant_id=uuid4(), quota_pool=None, agent_type=None, agent_metadata=None)
    loader = Mock()
    loader.load_agent = AsyncMock(return_value=Mock(error=None, db_agent=db_agent, agent=Mock(), is_workflow=False))
    chat_service = Mock(mark_message_failed=AsyncMock(), update_agent_stats=AsyncMock())
    return ChatStreamService(loader, chat_service)


async def _run(service, source, notice_due=True):
    billing = AsyncMock(return_value=None)
    with (
        patch.object(module, "_chat_paused", AsyncMock(return_value=False)),
        patch.object(module.chat_protection, "check_message", AsyncMock(return_value=REFUSAL)),
        patch.object(module.chat_protection, "notice_due", AsyncMock(return_value=notice_due)),
        patch.object(module, "_billing_refusal", billing),
        patch.object(module, "QuotaService") as quota,
    ):
        events = [
            json.loads(event[len("data: ") :])
            async for event in service.stream_agent_response(
                agent_name="support",
                message="Hello",
                conversation_history=None,
                conversation_id=None,
                attachments=None,
                llm_config_id=None,
                db=AsyncMock(spec=AsyncSession),
                trigger_source=source,
            )
            if event.startswith("data: ")
        ]
    billing.assert_not_awaited()
    quota.return_value.reserve.assert_not_called()
    return events


async def test_a_widget_or_app_user_gets_the_reason_as_an_error_with_its_code(service):
    last = (await _run(service, "chat"))[-1]
    assert (last["type"], last["error"], last["error_code"]) == ("error", REFUSAL.message, RATE_LIMITED)


async def test_a_messaging_channel_gets_the_reason_as_the_reply(service):
    events = await _run(service, "whatsapp")
    assert events[-1] == {"type": "chunk", "content": REFUSAL.message}


async def test_a_flood_on_a_messaging_channel_is_not_answered_message_by_message(service):
    events = await _run(service, "whatsapp", notice_due=False)
    assert not [e for e in events if e.get("type") in ("chunk", "error")]


def test_the_abuse_instruction_is_only_for_assistants_that_switched_it_on():
    assert Protection.of({"chat_protection": {"handle_abuse": True}}).handle_abuse is True
    assert Protection.of({"chat_protection": {"handle_abuse": "yes"}}).handle_abuse is False
    assert Protection.of(None).handle_abuse is False
    assert "handoff_to_human" in ABUSE_PROMPT and "once" in ABUSE_PROMPT


def test_settings_that_are_not_numbers_fall_back_to_the_defaults():
    settings = Protection.of(
        {"chat_protection": {"enabled": True, "per_minute": "many", "per_hour": -5, "per_day": True}}
    )
    assert (settings.per_minute, settings.per_hour, settings.per_day) == (10, 60, 200)
