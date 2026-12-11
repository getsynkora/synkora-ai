"""Widgets with the assistant layout get the answer format their buttons and steps are drawn from."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.chat_stream_service import (
    ASSISTANT_LAYOUT_PROMPT,
    VOICE_MODE_PROMPT,
    ChatStreamService,
)


async def _build(**kwargs):
    service = ChatStreamService.__new__(ChatStreamService)
    builder = MagicMock()
    builder.build_enhanced_prompt = AsyncMock(return_value="BASE PROMPT")
    db_agent = SimpleNamespace(agent_metadata={}, id="a1", tenant_id="t1")
    with patch("src.services.agents.prompt_builder.SystemPromptBuilder", return_value=builder):
        prompt, _history = await service._build_prompt(
            db=AsyncMock(),
            db_agent=db_agent,
            conversation_history=None,
            attachment_context="",
            context_text="",
            message="How do I add a vehicle?",
            perf_config={},
            **kwargs,
        )
    return prompt


@pytest.mark.unit
async def test_assistant_layout_adds_the_answer_format_after_the_agent_prompt():
    prompt = await _build(assistant_layout=True)

    assert prompt.index("BASE PROMPT") < prompt.index(ASSISTANT_LAYOUT_PROMPT)
    assert "(#ask)" in ASSISTANT_LAYOUT_PROMPT
    assert "numbered list" in ASSISTANT_LAYOUT_PROMPT


@pytest.mark.unit
async def test_other_chats_are_unchanged():
    prompt = await _build()

    assert ASSISTANT_LAYOUT_PROMPT not in prompt


@pytest.mark.unit
async def test_voice_replies_stay_plain_speech():
    prompt = await _build(assistant_layout=True, voice_mode=True)

    assert VOICE_MODE_PROMPT in prompt
    assert ASSISTANT_LAYOUT_PROMPT not in prompt
