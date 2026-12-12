"""
Ask the user to confirm before the agent changes anything.

Offered only where the chat can show a confirmation card (the widget's assistant layout). The agent calls
request_confirmation with a title, the steps it will take and the label of the confirm button; the card is
sent to the widget (confirmation_required event) and the agent stops for this turn. The user's answer comes
back as an ordinary message ("Confirmed: …" or "Cancelled: …").
"""

import logging
from typing import Any

logger = logging.getLogger(__name__)

MAX_STEPS = 10


def _clean(text: Any, limit: int) -> str:
    return " ".join(str(text or "").split())[:limit]


async def request_confirmation(
    title: str,
    steps: list[str],
    confirm_label: str = "",
    config: dict[str, Any] | None = None,
) -> str:
    """Show the user what is about to change and wait for them to confirm."""
    runtime_context = (config or {}).get("_runtime_context")
    shared_state = runtime_context.shared_state if runtime_context else None
    if shared_state is None or not shared_state.get("can_confirm"):
        return (
            "A confirmation card cannot be shown here. Ask the user in plain words whether to go ahead, "
            "and wait for their answer before making the change."
        )

    plan_steps = [_clean(step, 300) for step in (steps or []) if _clean(step, 300)][:MAX_STEPS]
    plan_title = _clean(title, 120)
    if not plan_title or not plan_steps:
        return "Give a short title and at least one step, then call request_confirmation again."

    shared_state["confirmation_requested"] = {
        "title": plan_title,
        "steps": plan_steps,
        "confirm_label": _clean(confirm_label, 40) or plan_title,
    }
    return (
        "The user now sees these steps with a confirm and a cancel button. Stop here: do not make any change "
        "and do not call another tool in this turn. When the user confirms, carry out the steps; start each tool "
        "call's step with the number of the plan step it performs, e.g. '1. Setting 20 riders to Blocked'."
    )


def register_confirmation_tools(registry) -> None:
    """Register the confirmation tool."""
    registry.register_tool(
        name="request_confirmation",
        description=(
            "Ask the user to confirm before you change anything: create, update, delete, block, send, pay, "
            "assign or any other action. Call it with what will change, then stop and wait for the user's "
            "answer. Do not call it for questions or look-ups."
        ),
        parameters={
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": "What will happen, in a few words, e.g. 'Block 20 riders'",
                },
                "steps": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Each change you will make, one per item, in plain words. Write screen, status and field "
                        "values in backticks, e.g. 'Set 20 riders to `Blocked`, with the reason `Fraud hold`.'"
                    ),
                },
                "confirm_label": {
                    "type": "string",
                    "description": "Label of the confirm button, e.g. 'Block 20 riders'",
                },
            },
            "required": ["title", "steps"],
        },
        function=request_confirmation,
    )
