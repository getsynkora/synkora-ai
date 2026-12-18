"""Widgets with the assistant layout get the answer format their buttons and steps are drawn from."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.chat_stream_service import (
    ASSISTANT_LAYOUT_PROMPT,
    VOICE_MODE_PROMPT,
    ChatStreamService,
)


async def _build(message="How do I add a vehicle?", **kwargs):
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
            message=message,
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


PAGES = [
    {"path": "/fleets", "title": "Fleets", "description": "Operating locations"},
    {"path": "/settings/payment", "title": "Payment `settings`"},
]


@pytest.mark.unit
async def test_the_host_apps_pages_are_listed_for_links():
    prompt = await _build(assistant_layout=True, site_pages=PAGES)

    assert "# Pages You Can Link To" in prompt
    assert "- `/fleets` Fleets: Operating locations" in prompt
    # a backtick in a title cannot break out of the list formatting
    assert "- `/settings/payment` Payment 'settings'" in prompt


@pytest.mark.unit
async def test_pages_are_not_added_outside_the_assistant_layout():
    assert "Pages You Can Link To" not in await _build(site_pages=PAGES)
    assert "Pages You Can Link To" not in await _build(assistant_layout=True, voice_mode=True, site_pages=PAGES)


@pytest.mark.unit
async def test_the_two_widget_settings_add_their_instructions_only_when_on():
    from src.services.agents.chat_stream_service import CONFIRM_CHANGES_PROMPT, SHOW_STEPS_PROMPT

    plain = await _build(assistant_layout=True)
    both = await _build(assistant_layout=True, confirm_changes=True, show_steps=True)

    assert CONFIRM_CHANGES_PROMPT not in plain and SHOW_STEPS_PROMPT not in plain
    assert CONFIRM_CHANGES_PROMPT in both and SHOW_STEPS_PROMPT in both
    assert "request_confirmation" not in ASSISTANT_LAYOUT_PROMPT


@pytest.mark.unit
async def test_the_widget_settings_need_the_assistant_layout_and_no_voice():
    from src.services.agents.chat_stream_service import CONFIRM_CHANGES_PROMPT, SHOW_STEPS_PROMPT

    other_chat = await _build(confirm_changes=True, show_steps=True)
    voice = await _build(assistant_layout=True, confirm_changes=True, show_steps=True, voice_mode=True)

    for prompt in (other_chat, voice):
        assert CONFIRM_CHANGES_PROMPT not in prompt and SHOW_STEPS_PROMPT not in prompt


@pytest.mark.unit
async def test_a_confirmed_change_is_carried_out_not_asked_again():
    """On the user's "Confirmed: …" answer the ask-first rule is replaced: with it the agent asked again, forever."""
    from src.services.agents.chat_stream_service import (
        CONFIRM_CHANGES_PROMPT,
        CONFIRMED_CHANGE_PROMPT,
        user_confirmed,
    )

    asked = await _build(message="Cancel these overdue tasks", assistant_layout=True, confirm_changes=True)
    confirmed = await _build(message="Confirmed: Cancel 3 overdue tasks", assistant_layout=True, confirm_changes=True)
    cancelled = await _build(message="Cancelled: Cancel 3 overdue tasks", assistant_layout=True, confirm_changes=True)

    assert CONFIRM_CHANGES_PROMPT in asked and CONFIRMED_CHANGE_PROMPT not in asked
    assert CONFIRMED_CHANGE_PROMPT in confirmed and CONFIRM_CHANGES_PROMPT not in confirmed
    assert CONFIRM_CHANGES_PROMPT in cancelled
    assert user_confirmed("Confirmed: Text 3 riders\n\nMessage:\nHi!")
    assert not user_confirmed("Is the change confirmed?") and not user_confirmed(None)
