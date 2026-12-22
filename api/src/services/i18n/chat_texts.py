"""Fixed text the server sends into a chat, in the chat user's language.

Two kinds of text reach a person in a chat without passing through the model:

* the step shown while the assistant works ("Checking your trips");
* the message sent in place of an answer when a limit or a block applies.

Both exist here for the languages in ``chat_texts_data``. A step in another
language is the action alone ("Wird geprüft…"): what it acts on comes from the
tool's English name and cannot be translated word by word.

The language of the chat being answered is held in ``chat_language`` for the
length of that answer, so the code that announces a step need not be handed it.
"""

from __future__ import annotations

import re
from contextvars import ContextVar
from typing import Any

from src.services.i18n.chat_texts_data import CHAT_TEXTS

# A language tag as a client sends it: "de", "de-AT", "pt_BR".
_TAG = re.compile(r"^([A-Za-z]{2,3})(?:[-_][A-Za-z0-9]{2,8}){0,3}$")

# Language of the chat being answered ("de", "pt-BR"), None when the client named none.
chat_language: ContextVar[str | None] = ContextVar("chat_language", default=None)


def _base_language(value: Any) -> str | None:
    """The language part of an untrusted tag ("de-AT" -> "de"), or None if it is not a tag."""
    if not isinstance(value, str) or len(value) > 20:
        return None
    match = _TAG.match(value.strip())
    return match.group(1).lower() if match else None


def set_chat_language(value: Any) -> None:
    """Note the language of the chat being answered (an untrusted client value; anything odd becomes None)."""
    chat_language.set(_base_language(value))


def _texts(language: str | None, group: str) -> dict[str, str] | None:
    table = CHAT_TEXTS.get(_base_language(language) or "")
    return table.get(group) if table else None


def step_text(action: str, language: str | None) -> str | None:
    """The step for an English [action] ("Checking") in [language], or None when it stays English."""
    steps = _texts(language, "steps")
    if steps is None:
        return None
    return steps.get(action) or steps.get("Working on it")


def server_text(key: str, language: str | None, **values: Any) -> str | None:
    """The server message [key] in [language] with its ``{placeholders}`` filled, or None when it stays English."""
    texts = _texts(language, "server")
    text = texts.get(key) if texts else None
    if not text:
        return None
    for name, value in values.items():
        text = text.replace("{" + name + "}", str(value))
    return text


def wait_text(seconds: int, language: str | None) -> str | None:
    """How long to wait ("5 Minuten") in [language], or None when it stays English."""
    if seconds <= 90:
        return server_text("wait_minute", language)
    if seconds < 3600:
        return server_text("wait_minutes", language, n=round(seconds / 60))
    hours = round(seconds / 3600)
    return server_text("wait_hour", language) if hours <= 1 else server_text("wait_hours", language, n=hours)
