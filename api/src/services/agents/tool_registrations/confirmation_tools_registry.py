"""
Ask the user to confirm before the agent changes anything.

Offered only where the chat can show a confirmation card (the widget's assistant layout). The agent calls
request_confirmation with a title, the steps it will take and the label of the confirm button; the card is
sent to the widget (confirmation_required event) and the agent stops for this turn. The user's answer comes
back as an ordinary message ("Confirmed: …" or "Cancelled: …").

When the change sends a message (an SMS, an email, a notification), the agent passes its text as `message`: the
widget shows it as a draft the user can edit, and a confirmed answer carries the text as the user left it.

The card is what the user agrees to, so it has to read the way their screens do. A card that shows a stored field
and value ("service_status = OUT") is sent back to the agent once to be written in plain words.
"""

import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

MAX_STEPS = 10
MAX_MESSAGE = 2000

# What a tool stores, not what the user sees: "service_status = OUT", "is_active=false", "state = BLOCKED".
# A link is left out of the check, since its query string has the same shape.
_LINK = re.compile(r"https?://\S+")
_STORED_VALUE = re.compile(
    r"\b[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+\s*=(?!=)\s*\S+"
    r"|\b[A-Za-z_][A-Za-z0-9_.]*\s*=\s*(?:[A-Z][A-Z0-9_]+|true|false|null|None)\b"
)


def _clean(text: Any, limit: int) -> str:
    return " ".join(str(text or "").split())[:limit]


def _stored_value(texts: list[str]) -> str:
    """The first piece that reads like a stored field and value, or an empty string."""
    for text in texts:
        found = _STORED_VALUE.search(_LINK.sub(" ", text))
        if found:
            return found.group(0).strip(" ().,;:'\"`")
    return ""


async def request_confirmation(
    title: str,
    steps: list[str],
    confirm_label: str = "",
    message: str = "",
    message_limit: int | None = None,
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

    plan_label = _clean(confirm_label, 40) or plan_title
    # The user checks the card before agreeing, so it has to read the way their screens do. Sent back once:
    # a second card with the same fault is shown rather than leaving the user without one.
    internal = _stored_value([plan_title, *plan_steps, plan_label])
    if internal and not shared_state.get("confirmation_reworded"):
        shared_state["confirmation_reworded"] = True
        return (
            f"The card shows a stored field and value the user cannot check: '{internal}'. Write the title, the "
            "steps and the button label with the names the user sees on screen, with no argument names, field "
            "names or codes, then call request_confirmation again."
        )

    plan: dict[str, Any] = {
        "title": plan_title,
        "steps": plan_steps,
        "confirm_label": plan_label,
    }
    # The message keeps its line breaks; only the ends are trimmed
    draft = str(message or "").strip()[:MAX_MESSAGE]
    if draft:
        plan["message"] = draft
        try:
            limit = int(message_limit) if message_limit else 0
        except (TypeError, ValueError):
            limit = 0
        if 0 < limit <= MAX_MESSAGE:
            plan["message_limit"] = limit
    shared_state["confirmation_requested"] = plan
    reply = (
        "The user now sees these steps with a confirm and a cancel button. Stop here: do not make any change "
        "and do not call another tool in this turn. When the user confirms, carry out the steps; start each tool "
        "call's step with the number of the plan step it performs, e.g. '1. Setting 20 riders to Blocked'."
    )
    if draft:
        reply += (
            " The user can edit the message before confirming. Their answer ends with the message as they left "
            "it, after the line 'Message:'; send exactly that text, not your draft."
        )
    return reply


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
                        "values in backticks, e.g. 'Set 20 riders to `Blocked`, with the reason `Fraud hold`.' "
                        "Use the names the user sees on screen, never a tool's argument name or the value it "
                        "stores: 'Mark the order as `Shipped`', not 'status = SHIPPED'."
                    ),
                },
                "confirm_label": {
                    "type": "string",
                    "description": "Label of the confirm button, e.g. 'Block 20 riders'",
                },
                "message": {
                    "type": "string",
                    "description": (
                        "Only when the change sends a message (SMS, email, push notification): the full text you "
                        "will send. The user can edit it before confirming."
                    ),
                },
                "message_limit": {
                    "type": "integer",
                    "description": "The longest the message may be, in characters, if the channel has a limit (SMS: 160)",
                },
            },
            "required": ["title", "steps"],
        },
        function=request_confirmation,
    )
