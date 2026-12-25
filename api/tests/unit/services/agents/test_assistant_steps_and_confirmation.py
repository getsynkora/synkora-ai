"""The widget's assistant layout: the agent describes each tool call as a step, and asks before changing things."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.function_calling import STEP_ARGUMENT, FunctionCallingHandler
from src.services.agents.tool_registrations.confirmation_tools_registry import request_confirmation

TOOL = {
    "name": "block_riders",
    "description": "Block riders",
    "parameters": {"type": "object", "properties": {"rider_ids": {"type": "array"}}},
}


@pytest.fixture
def registry():
    mock = MagicMock()
    mock.list_tools.return_value = [dict(TOOL)]
    mock.execute_tool = AsyncMock(return_value="ok")
    with patch.dict("sys.modules", {"src.services.agents.adk_tools": SimpleNamespace(tool_registry=mock)}):
        yield mock


def _handler(registry, provider="OPENAI", describe_steps=True):
    client = MagicMock()
    client.provider = provider
    runtime_context = SimpleNamespace(shared_state={"describe_steps": describe_steps}, tool_registry=registry)
    with patch("src.services.agents.function_calling.LangfuseService"):
        return FunctionCallingHandler(llm_client=client, tools=["block_riders"], runtime_context=runtime_context)


def test_tools_get_a_step_argument_in_the_assistant_layout(registry):
    openai_tools = _handler(registry)._convert_to_openai_format()
    anthropic_tools = _handler(registry, provider="anthropic")._convert_to_anthropic_format()

    assert STEP_ARGUMENT in openai_tools[0]["function"]["parameters"]["properties"]
    assert STEP_ARGUMENT in anthropic_tools[0]["input_schema"]["properties"]
    # the tool's own definition is left as it was
    assert STEP_ARGUMENT not in TOOL["parameters"]["properties"]


def test_other_chats_get_no_step_argument(registry):
    tools = _handler(registry, describe_steps=False)._convert_to_openai_format()

    assert STEP_ARGUMENT not in tools[0]["function"]["parameters"]["properties"]


async def test_the_tool_never_receives_the_step_text(registry):
    handler = _handler(registry)
    handler._execute_single_tool_with_retry = AsyncMock()
    calls = [{"name": "block_riders", "arguments": {"rider_ids": [1], STEP_ARGUMENT: "Blocking 20 riders"}}]

    await handler._execute_functions(calls)

    assert handler._execute_single_tool_with_retry.await_args.args[1] == {"rider_ids": [1]}


def _context(**state):
    return {"_runtime_context": SimpleNamespace(shared_state=state)}


async def test_confirmation_card_is_prepared_for_the_widget():
    config = _context(can_confirm=True)

    reply = await request_confirmation(
        title="  Block 20 riders ",
        steps=["Set 20 riders to `Blocked`, with the reason `Fraud hold`.", "  ", "Add a review flag to each rider."],
        confirm_label="Block 20 riders",
        config=config,
    )

    assert config["_runtime_context"].shared_state["confirmation_requested"] == {
        "title": "Block 20 riders",
        "steps": ["Set 20 riders to `Blocked`, with the reason `Fraud hold`.", "Add a review flag to each rider."],
        "confirm_label": "Block 20 riders",
    }
    assert "Stop here" in reply


async def test_a_message_to_send_goes_to_the_card_as_an_editable_draft():
    config = _context(can_confirm=True)

    reply = await request_confirmation(
        title="Text 3 riders",
        steps=["Send an SMS to 3 riders."],
        message="  Hi, your ride credit is ready.\nThanks!  ",
        message_limit=160,
        config=config,
    )

    plan = config["_runtime_context"].shared_state["confirmation_requested"]
    assert plan["message"] == "Hi, your ride credit is ready.\nThanks!"
    assert plan["message_limit"] == 160
    assert "Message:" in reply


async def test_no_message_means_no_draft_and_a_bad_limit_is_dropped():
    config = _context(can_confirm=True)
    await request_confirmation(title="Block a rider", steps=["Block one rider."], config=config)
    assert "message" not in config["_runtime_context"].shared_state["confirmation_requested"]

    config = _context(can_confirm=True)
    await request_confirmation(title="Text", steps=["Send it."], message="Hi", message_limit="lots", config=config)
    plan = config["_runtime_context"].shared_state["confirmation_requested"]
    assert plan["message"] == "Hi"
    assert "message_limit" not in plan


async def test_confirm_label_defaults_to_the_title():
    config = _context(can_confirm=True)

    await request_confirmation(title="Create a task", steps=["Create one task."], config=config)

    assert config["_runtime_context"].shared_state["confirmation_requested"]["confirm_label"] == "Create a task"


async def test_without_a_card_the_agent_asks_in_words():
    config = _context()

    reply = await request_confirmation(title="Block 20 riders", steps=["Block them."], config=config)

    assert "confirmation_requested" not in config["_runtime_context"].shared_state
    assert "plain words" in reply


@pytest.mark.parametrize(
    ("title", "steps", "label", "shown"),
    [
        (
            "Take Vehicle Out of Service",
            ["Set SADIQ8 to Out of Service (service_status = OUT) and mark it unavailable for riders"],
            "Confirm",
            "service_status = OUT",
        ),
        ("Hide the vehicle", ["Set is_available=false for SADIQ8."], "Hide", "is_available=false"),
        ("Block a rider", ["Block the rider (status = BLOCKED)."], "Block", "status = BLOCKED"),
        ("Set state = BLOCKED", ["Block one rider."], "Block", "state = BLOCKED"),
        ("Block a rider", ["Block one rider."], "Set active = false", "active = false"),
    ],
)
async def test_a_card_that_shows_a_stored_field_and_value_is_sent_back(title, steps, label, shown):
    config = _context(can_confirm=True)

    reply = await request_confirmation(title=title, steps=steps, confirm_label=label, config=config)

    assert "confirmation_requested" not in config["_runtime_context"].shared_state
    assert f"'{shown}'" in reply and "names the user sees on screen" in reply


@pytest.mark.parametrize(
    "step",
    [
        "Set SADIQ8 to `Unavailable`. Riders will not be able to start a ride with it.",
        "Set 20 riders to `Blocked`, with the reason `Fraud hold`.",
        "Charge the rider. Total = 50 USD.",
        "Send the link https://example.com/pay?order_id=42&utm_source=sms to the rider.",
        "Rename the file to report_final.pdf and email it to first_last@example.com.",
        "Check that 2 + 2 == 4 holds for the invoice.",
    ],
)
async def test_plain_words_links_and_names_go_through(step):
    config = _context(can_confirm=True)

    reply = await request_confirmation(title="Do it", steps=[step], config=config)

    assert config["_runtime_context"].shared_state["confirmation_requested"]["steps"] == [step]
    assert "Stop here" in reply


async def test_a_card_is_sent_back_once_then_shown_so_the_user_is_never_left_without_one():
    config = _context(can_confirm=True)
    card = {"title": "Block a rider", "steps": ["Block the rider (status = BLOCKED)."]}

    first = await request_confirmation(**card, config=config)
    second = await request_confirmation(**card, config=config)

    assert "request_confirmation again" in first
    assert "Stop here" in second
    assert config["_runtime_context"].shared_state["confirmation_requested"]["steps"] == card["steps"]


async def test_the_message_to_send_is_the_users_text_and_is_not_checked():
    config = _context(can_confirm=True)

    reply = await request_confirmation(
        title="Text the rider", steps=["Send one SMS."], message="Your code: promo_code = SAVE10", config=config
    )

    assert config["_runtime_context"].shared_state["confirmation_requested"]["message"] == (
        "Your code: promo_code = SAVE10"
    )
    assert "Stop here" in reply


async def test_a_plan_without_steps_is_sent_back():
    config = _context(can_confirm=True)

    reply = await request_confirmation(title="Block riders", steps=["  "], config=config)

    assert "confirmation_requested" not in config["_runtime_context"].shared_state
    assert "at least one step" in reply


async def test_nothing_else_runs_once_the_user_is_asked_to_confirm(registry):
    handler = _handler(registry)
    handler.runtime_context.shared_state["can_confirm"] = True
    handler._execute_single_tool_with_retry = AsyncMock(
        side_effect=lambda name, args, trace: SimpleNamespace(name=name, success=True, result="shown")
    )
    calls = [
        {"name": "request_confirmation", "arguments": {"title": "Block 20 riders", "steps": ["Block them."]}},
        {"name": "block_riders", "arguments": {"rider_ids": [1]}},
    ]

    results = await handler._execute_functions(calls)

    assert [c.args[0] for c in handler._execute_single_tool_with_retry.await_args_list] == ["request_confirmation"]
    assert results[1].success is False
    assert "asked to confirm" in results[1].error
