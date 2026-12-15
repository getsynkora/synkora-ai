"""Facts from earlier tool results, kept so a later turn can use them.

Chat history replays only the text of each turn, so whatever a tool returned is gone by the next message: an agent
that created a payment link can't check it once the user says "done", because the link's id was only in the tool
result. Keeping every result would bloat each turn, so each turn keeps a one-line digest per tool call - its ids,
statuses and other short values, never long text, links or lists - and only the latest turns are replayed.
"""

import json
import re
from typing import Any

from src.services.security.output_sanitizer import wrap_untrusted

MAX_VALUE_CHARS = 100  # a longer string is prose, not a fact to carry over
MAX_TURN_CHARS = 500  # all of one turn's facts together
REPLAY_TURNS = 5  # the latest turns whose facts are replayed
MAX_DEPTH = 2  # top-level values and one nested object (a result wrapped as {"result": {...}})

# Never carried over, whatever their length
_SECRET_KEY = re.compile(r"token|secret|password|passwd|api_?key|authorization|cookie|signature", re.IGNORECASE)
_URL_KEY = re.compile(r"url|link|href", re.IGNORECASE)
_URL_VALUE = re.compile(r"^[a-z][a-z0-9+.-]*://", re.IGNORECASE)


def _short_values(data: dict, prefix: str = "", depth: int = 1) -> list[tuple[str, Any]]:
    found: list[tuple[str, Any]] = []
    for key, value in data.items():
        key = str(key)
        if _SECRET_KEY.search(key) or _URL_KEY.search(key):
            continue
        path = f"{prefix}{key}"
        if isinstance(value, dict):
            if depth < MAX_DEPTH:
                found.extend(_short_values(value, f"{path}.", depth + 1))
        elif isinstance(value, bool) or isinstance(value, int | float):
            found.append((path, value))
        elif isinstance(value, str):
            text = " ".join(value.split())
            if text and len(text) <= MAX_VALUE_CHARS and not _URL_VALUE.match(text):
                found.append((path, text))
        # lists, None and anything else: too big or nothing to keep
    return found


def extract_tool_fact(tool_name: str, result: Any) -> str | None:
    """One line with the ids, statuses and short values of a successful tool call, or None when it has none."""
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except (json.JSONDecodeError, ValueError):
            return None
    if not isinstance(result, dict):
        return None
    values = _short_values(result)
    if not values:
        return None
    return f"{tool_name} → " + ", ".join(f"{key}={json.dumps(value, ensure_ascii=False)}" for key, value in values)


def join_turn_facts(facts: list[str]) -> list[str]:
    """This turn's facts, latest calls first when they don't all fit, kept in call order."""
    kept: list[str] = []
    used = 0
    for fact in reversed(facts):
        if used + len(fact) > MAX_TURN_CHARS:
            continue
        kept.append(fact)
        used += len(fact)
    return list(reversed(kept))


def recent_tool_facts_section(history: list[dict[str, Any]] | None) -> str | None:
    """The system-prompt section with the facts of the latest turns that called tools, or None when there are none."""
    turns = [entry["tool_facts"] for entry in history or [] if entry.get("tool_facts")]
    lines = [fact for turn in turns[-REPLAY_TURNS:] for fact in turn]
    if not lines:
        return None
    return (
        "# Results of tools you called earlier in this conversation (oldest first)\n"
        "Use these ids and values when a later step needs them (for example, to check the status of something you "
        "created). They are for you only: never show this list to the user.\n"
        + wrap_untrusted("external-tool-result", "\n".join(lines), source="earlier turns")
    )
