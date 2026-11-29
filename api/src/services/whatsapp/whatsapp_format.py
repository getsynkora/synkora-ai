"""How agent replies look on WhatsApp, and how users' taps and typed numbers map back to an option.

An agent offers choices by ending its reply with an options block:

    What would you like to do?
    <options>My Account|New Order|Order History|Support</options>

The block is taken out of the text and shown the way WhatsApp users are used to: up to 3 short options as reply
buttons, up to 10 as a list, otherwise as a numbered list. The user can tap an option, or type its number ("2",
"#2", "option 2", "٢", "2️⃣") or its name; the agent then receives the option's own text, so it never has to work
out what "2" meant."""

import re
from typing import Any

# Meta Cloud API limits for interactive messages.
MAX_BUTTONS = 3
MAX_ROWS = 10
BUTTON_TITLE = 20
ROW_TITLE = 24
ROW_DESCRIPTION = 72
BODY_LIMIT = 1024
TEXT_LIMIT = 4000  # Meta allows 4096 characters per text message; leave room
LIST_BUTTON = "Choose"
CHOOSE_PROMPT = "Choose an option:"
NUMBER_HINT = "(Reply with the number to select an option)"
OPTION_ID_PREFIX = "opt_"
MAX_OPTIONS = 20
MAX_OPTION_LENGTH = 100

UNSUPPORTED_TEXT = "Sorry, I can only read text, photos and locations. Please type your message."

_OPTIONS_RE = re.compile(r"<options>(.*?)</options>", re.IGNORECASE | re.DOTALL)
_ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")


def split_options(reply: str) -> tuple[str, list[str]]:
    """Take the options block out of an agent reply: (text without the block, options). The last block wins."""
    reply = reply or ""
    blocks = _OPTIONS_RE.findall(reply)
    text = _OPTIONS_RE.sub("", reply).strip()
    if not blocks:
        return text, []
    options: list[str] = []
    seen: set[str] = set()
    for raw in re.split(r"[|\n]", blocks[-1]):
        option = re.sub(r"^\s*(?:\d{1,2}[.)]|[-*•])\s+", "", raw).strip()[:MAX_OPTION_LENGTH]
        if option and option.casefold() not in seen:
            seen.add(option.casefold())
            options.append(option)
    return text, options[:MAX_OPTIONS]


def numbered_text(body: str, options: list[str]) -> str:
    """The options as the numbered list users reply to with a number (when buttons or a list can't be used)."""
    if not options:
        return body or ""
    lines = "\n".join(f"{n}. {option}" for n, option in enumerate(options, 1))
    return f"{body or ''}\n\n{lines}\n\n{NUMBER_HINT}".lstrip()


def _short(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def interactive_payload(body: str, options: list[str]) -> dict[str, Any] | None:
    """The `interactive` object showing these options as reply buttons (up to 3 short ones) or a list (up to 10),
    or None when they can't be shown that way. The body must already fit BODY_LIMIT."""
    if not options or len(options) > MAX_ROWS:
        return None
    body = (body or "").strip() or CHOOSE_PROMPT
    if len(body) > BODY_LIMIT:
        return None
    ids = [f"{OPTION_ID_PREFIX}{i}" for i in range(len(options))]
    if len(options) <= MAX_BUTTONS and all(len(o) <= BUTTON_TITLE for o in options):
        return {
            "type": "button",
            "body": {"text": body},
            "action": {
                "buttons": [
                    {"type": "reply", "reply": {"id": i, "title": o}} for i, o in zip(ids, options, strict=True)
                ]
            },
        }
    rows = []
    for i, option in zip(ids, options, strict=True):
        row = {"id": i, "title": _short(option, ROW_TITLE)}
        if len(option) > ROW_TITLE:
            row["description"] = _short(option, ROW_DESCRIPTION)
        rows.append(row)
    if len({r["title"].casefold() for r in rows}) != len(rows):  # Meta needs unique row titles
        return None
    return {
        "type": "list",
        "body": {"text": body},
        "action": {"button": LIST_BUTTON, "sections": [{"title": "Options", "rows": rows}]},
    }


def chunk_text(text: str, limit: int = TEXT_LIMIT) -> list[str]:
    """Split a long reply into messages under the limit, at a paragraph, line or word break when there is one."""
    text = (text or "").strip()
    chunks: list[str] = []
    while len(text) > limit:
        cut = max(text.rfind("\n\n", 0, limit), text.rfind("\n", 0, limit))
        if cut < limit // 2:
            cut = text.rfind(" ", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    if text:
        chunks.append(text)
    return chunks


def plan_reply(reply: str) -> tuple[list[dict[str, Any]], list[str]]:
    """The WhatsApp messages to send for one agent reply, and the options the user can answer by number.

    Each message is {"type": "text", "text": ...} or {"type": "interactive", "interactive": ..., "fallback": ...},
    where fallback is the numbered text to send instead if Meta refuses the interactive message.
    """
    text, options = split_options(reply)
    if not options:
        return [{"type": "text", "text": chunk} for chunk in chunk_text(text)], []
    lead_chunks: list[str] = []
    body = text
    if len(body) > BODY_LIMIT:
        lead_chunks, body = chunk_text(text), CHOOSE_PROMPT
    payload = interactive_payload(body, options)
    if payload is None:
        return [{"type": "text", "text": chunk} for chunk in chunk_text(numbered_text(text, options))], options
    messages: list[dict[str, Any]] = [{"type": "text", "text": chunk} for chunk in lead_chunks]
    fallback = numbered_text("" if lead_chunks else body, options)
    messages.append({"type": "interactive", "interactive": payload, "fallback": fallback})
    return messages, options


def choice_index(message: str, options: list[str]) -> int | None:
    """Which offered option did the user mean? Accepts '2', ' 2 ', '2.', '2)', '#2', 'option 2', Arabic or Persian
    digits, emoji digits, or the option's own name. Returns a 0-based index, or None."""
    if not options or not message:
        return None
    m = message.strip().translate(_ARABIC_DIGITS)
    m = re.sub(r"[️⃣]", "", m)  # emoji keycaps: 2️⃣ -> 2
    m = re.sub(r"(?i)^(option|choice|no\.?|number|#)\s*", "", m).rstrip(".)").strip()
    if m.isdigit() and len(m) <= 2:
        n = int(m)
        return n - 1 if 1 <= n <= len(options) else None

    def plain(t: str) -> str:
        return re.sub(r"[^\w ]", "", t, flags=re.U).strip().lower()

    wanted = plain(message)
    if wanted:
        for i, option in enumerate(options):
            if plain(option) == wanted:
                return i
    return None


def option_from_reply_id(reply_id: str, options: list[str]) -> str | None:
    """The option a tapped button or list row stands for, from its id (opt_<n>)."""
    if not reply_id or not reply_id.startswith(OPTION_ID_PREFIX):
        return None
    index = reply_id[len(OPTION_ID_PREFIX) :]
    if not index.isdigit() or int(index) >= len(options):
        return None
    return options[int(index)]


def inbound_text(message: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """What a WhatsApp message says, as text for the agent, plus details to keep with it.

    Returns ("", {...}) for message types the channel cannot read.
    """
    kind = message.get("type")
    meta: dict[str, Any] = {"message_type": kind}
    if kind == "text":
        return (message.get("text") or {}).get("body", "") or "", meta
    if kind == "interactive":
        interactive = message.get("interactive") or {}
        reply = interactive.get("button_reply") or interactive.get("list_reply") or {}
        meta["reply_id"] = reply.get("id")
        return reply.get("title", "") or "", meta
    if kind == "button":  # a tapped template button
        button = message.get("button") or {}
        meta["reply_id"] = button.get("payload")
        return button.get("text", "") or button.get("payload", "") or "", meta
    if kind == "location":
        loc = message.get("location") or {}
        lat, lng = loc.get("latitude"), loc.get("longitude")
        if lat is None or lng is None:
            return "", meta
        meta["location"] = {"latitude": lat, "longitude": lng}
        place = ", ".join(str(p) for p in (loc.get("name"), loc.get("address")) if p)
        return f"[Shared location: latitude {lat}, longitude {lng}{' (' + place + ')' if place else ''}]", meta
    if kind == "image":
        image = message.get("image") or {}
        meta["media_id"] = image.get("id")
        caption = (image.get("caption") or "").strip()
        meta["caption"] = caption
        note = "[Photo received. The image itself is not available to you.]"
        return f"{caption}\n{note}" if caption else note, meta
    return "", meta
