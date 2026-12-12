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


async def test_confirm_label_defaults_to_the_title():
    config = _context(can_confirm=True)

    await request_confirmation(title="Create a task", steps=["Create one task."], config=config)

    assert config["_runtime_context"].shared_state["confirmation_requested"]["confirm_label"] == "Create a task"


async def test_without_a_card_the_agent_asks_in_words():
    config = _context()

    reply = await request_confirmation(title="Block 20 riders", steps=["Block them."], config=config)

    assert "confirmation_requested" not in config["_runtime_context"].shared_state
    assert "plain words" in reply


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
