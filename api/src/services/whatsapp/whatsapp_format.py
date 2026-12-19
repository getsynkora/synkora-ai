"""How agent replies look on WhatsApp, and how users' taps and typed numbers map back to an option.

An agent offers choices by ending its reply with an options block:

    What would you like to do?
    <options>My Account|New Order|Order History|Support</options>

The block is taken out of the text and shown the way WhatsApp users are used to: up to 3 short options as reply
buttons, up to 10 as a list, otherwise as a numbered list. The user can tap an option, or type its number ("2",
"#2", "option 2", "٢", "2️⃣") or its name; the agent then receives the option's own text, so it never has to work
out what "2" meant.

An agent that needs the user's location ends its reply with <request_location/>: the reply is sent with a
"Send location" button, and the location the user shares reaches the agent as text (see inbound_text). Where the
button can't be shown, the user is told how to share a location instead.

An agent that shows things to pick from (vehicles, products, orders) writes them as cards:

    Scooters near you:
    <cards>
    <card image="https://cdn.example.com/s1.jpg" button="Start AB12">*Scooter AB12*
    🔋 82% · 120 m away · 5.00 + 1.50/min</card>
    <card button="Start CD34">*Scooter CD34*
    🔋 64% · 300 m away · 5.00 + 1.50/min</card>
    </cards>

Each card is sent as its own message: the picture (optional, an https link) on top, the text, and one button.
Tapping the button, or typing its number, gives the agent the button's text, exactly as for options.

Agents write Markdown, which WhatsApp does not render: replies are rewritten into WhatsApp's own formatting first
(see to_whatsapp)."""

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
MAX_CARDS = 5
IMAGE_LINK_LIMIT = 2000
MAX_OPTION_LENGTH = 100

LOCATION_PROMPT = "Please share your location."
LOCATION_HINT = "To share it: tap 📎 (or +) → Location → Send your current location."

UNSUPPORTED_TEXT = "Sorry, I can only read text, photos and locations. Please type your message."

_OPTIONS_RE = re.compile(r"<options>(.*?)</options>", re.IGNORECASE | re.DOTALL)
_CARDS_RE = re.compile(r"<cards>(.*?)</cards>", re.IGNORECASE | re.DOTALL)
_CARD_RE = re.compile(r"<card\b([^>]*)>(.*?)</card>", re.IGNORECASE | re.DOTALL)
_CARD_ATTR_RE = re.compile(r"(\w+)\s*=\s*\"([^\"]*)\"")
_LOCATION_RE = re.compile(r"<\s*request_location\s*/?\s*>(?:\s*<\s*/\s*request_location\s*>)?", re.IGNORECASE)
_ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")


# --- Markdown -> WhatsApp formatting -----------------------------------------------------------------------------
# WhatsApp formats *bold*, _italic_, ~strikethrough~, `code`, ```monospace```, "- " lists and "> " quotes. Agents write
# Markdown (**bold**, # headings, [links](url), tables), which WhatsApp shows as raw symbols ("*Vehicles*" with the
# asterisks still visible for **Vehicles**).

_FENCE_RE = re.compile(r"^\s*```")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$")
_RULE_RE = re.compile(r"^\s{0,3}([-*_])(\s*\1){2,}\s*$")
_STAR_BULLET_RE = re.compile(r"^(\s*)[*+]\s+")
_TABLE_SEPARATOR_RE = re.compile(r"^\s*\|?[\s:|-]*-[\s:|-]*$")
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_BOLD_ITALIC_RE = re.compile(r"\*\*\*(?=\S)(.+?)(?<=\S)\*\*\*")
_BOLD_RE = re.compile(r"(\*\*|__)(?=\S)(.+?)(?<=\S)\1")
_ITALIC_RE = re.compile(r"(?<![\w*])\*(?=[^\s*])([^*\n]+?)(?<=[^\s*])\*(?![\w*])")
_STRIKE_RE = re.compile(r"~~(?=\S)(.+?)(?<=\S)~~")
_BOLD_OPEN, _BOLD_CLOSE, _CODE = "\x00", "\x01", "\x02"


def _cells(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def _plain_cell(cell: str) -> str:
    return re.sub(r"\*\*|__", "", cell).strip()


def _table_lines(header: str, rows: list[str]) -> list[str]:
    """A Markdown table as a list WhatsApp can show: "- *First cell* — Column: value, Column: value"."""
    names = [_plain_cell(c) for c in _cells(header)]
    lines = []
    for row in rows:
        cells = [_inline(_plain_cell(c)) for c in _cells(row)]
        if not any(cells):
            continue
        rest = [
            f"{names[i]}: {value}" if i < len(names) and names[i] else value
            for i, value in enumerate(cells[1:], 1)
            if value
        ]
        first = f"*{cells[0]}*" if cells[0] else ""
        lines.append("- " + " — ".join(part for part in (first, ", ".join(rest)) if part))
    return lines


def _inline(text: str) -> str:
    """Inline Markdown on one line to WhatsApp: bold, italic, strikethrough and links. Code spans are left alone."""
    codes: list[str] = []

    def keep_code(m: re.Match) -> str:
        codes.append(m.group(0))
        return f"{_CODE}{len(codes) - 1}{_CODE}"

    text = _INLINE_CODE_RE.sub(keep_code, text)
    text = _IMAGE_RE.sub(lambda m: m.group(2), text)

    def link(m: re.Match) -> str:
        label, url = m.group(1).strip(), m.group(2)
        bare = re.sub(r"^(https?://)?(www\.)?", "", url).rstrip("/")
        return (
            url
            if label in (url, bare) or re.sub(r"^(https?://)?(www\.)?", "", label).rstrip("/") == bare
            else f"{label} ({url})"
        )

    text = _LINK_RE.sub(link, text)
    text = _BOLD_ITALIC_RE.sub(lambda m: f"{_BOLD_OPEN}_{m.group(1)}_{_BOLD_CLOSE}", text)
    text = _BOLD_RE.sub(lambda m: f"{_BOLD_OPEN}{m.group(2)}{_BOLD_CLOSE}", text)
    text = _ITALIC_RE.sub(lambda m: f"_{m.group(1)}_", text)
    text = _STRIKE_RE.sub(lambda m: f"~{m.group(1)}~", text)
    text = text.replace(_BOLD_OPEN, "*").replace(_BOLD_CLOSE, "*")
    return re.sub(f"{_CODE}(\\d+){_CODE}", lambda m: codes[int(m.group(1))], text)


def to_whatsapp(text: str) -> str:
    """Rewrite an agent's Markdown reply in WhatsApp's formatting, so it shows as formatted text, not symbols.

    **bold** / __bold__ -> *bold*, *italic* -> _italic_, ~~strike~~ -> ~strike~, # Heading -> *Heading*, "* item" ->
    "- item", [label](url) -> "label (url)", tables -> one list line per row, horizontal rules dropped. Code blocks
    and `code` are kept as they are (WhatsApp shows them in monospace).
    """
    lines = (text or "").split("\n")
    out: list[str] = []
    in_fence = False
    i = 0
    while i < len(lines):
        line = lines[i]
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            out.append("```" if in_fence else line.strip())  # WhatsApp has no language tag after ```
            i += 1
            continue
        if in_fence:
            out.append(line)
            i += 1
            continue
        if "|" in line and i + 1 < len(lines) and "|" in lines[i + 1] and _TABLE_SEPARATOR_RE.match(lines[i + 1]):
            rows = []
            j = i + 2
            while j < len(lines) and lines[j].strip() and "|" in lines[j]:
                rows.append(lines[j])
                j += 1
            out.extend(_table_lines(line, rows))
            i = j
            continue
        if _RULE_RE.match(line):
            out.append("")
            i += 1
            continue
        heading = _HEADING_RE.match(line)
        if heading:
            out.append(f"*{_plain_cell(heading.group(1))}*")
            i += 1
            continue
        out.append(_inline(_STAR_BULLET_RE.sub(r"\1- ", line)))
        i += 1
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def _plain_option(option: str) -> str:
    """An option title without Markdown symbols (buttons and list rows show plain text)."""
    option = re.sub(r"\*\*|__|~~|`", "", option)
    return re.sub(r"^\*(.+)\*$", r"\1", option).strip()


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
        option = _plain_option(re.sub(r"^\s*(?:\d{1,2}[.)]|[-*•])\s+", "", raw))[:MAX_OPTION_LENGTH]
        if option and option.casefold() not in seen:
            seen.add(option.casefold())
            options.append(option)
    return text, options[:MAX_OPTIONS]


def numbered_text(body: str, options: list[str], first: int = 0) -> str:
    """The options as the numbered list users reply to with a number (when buttons or a list can't be used).

    first: how many options were already shown before these (cards), so the numbers carry on from there."""
    if not options:
        return body or ""
    lines = "\n".join(f"{n}. {option}" for n, option in enumerate(options, first + 1))
    return f"{body or ''}\n\n{lines}\n\n{NUMBER_HINT}".lstrip()


def _short(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def interactive_payload(body: str, options: list[str], first: int = 0) -> dict[str, Any] | None:
    """The `interactive` object showing these options as reply buttons (up to 3 short ones) or a list (up to 10),
    or None when they can't be shown that way. The body must already fit BODY_LIMIT.

    first: how many options were already shown before these (cards); ids carry on from there."""
    if not options or len(options) > MAX_ROWS:
        return None
    body = (body or "").strip() or CHOOSE_PROMPT
    if len(body) > BODY_LIMIT:
        return None
    ids = [f"{OPTION_ID_PREFIX}{first + i}" for i in range(len(options))]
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


def split_cards(reply: str) -> tuple[str, list[dict[str, str]]]:
    """Take the cards out of an agent reply: (text without them, cards as {"body", "button", "image"}).

    A card needs text and a button; one without is left out of the cards and its text stays in the reply, so
    nothing the agent wrote is lost. Only https pictures are passed on (Meta fetches them, this server never does).
    """
    reply = reply or ""
    cards: list[dict[str, str]] = []
    kept: list[str] = []
    seen: set[str] = set()
    for block in _CARDS_RE.findall(reply):
        for attrs, inner in _CARD_RE.findall(block):
            given = {name.lower(): value.strip() for name, value in _CARD_ATTR_RE.findall(attrs)}
            body = to_whatsapp(inner.strip())
            button = _plain_option(given.get("button", ""))[:MAX_OPTION_LENGTH]
            if not body or not button or button.casefold() in seen or len(cards) >= MAX_CARDS:
                if body:
                    kept.append(inner.strip())  # as written: the reply's text is converted once, later
                continue
            seen.add(button.casefold())
            image = given.get("image", "")
            if not image.lower().startswith("https://") or len(image) > IMAGE_LINK_LIMIT or re.search(r"\s", image):
                image = ""
            cards.append({"body": _short(body, BODY_LIMIT), "button": button, "image": image})
    text = "\n\n".join([_CARDS_RE.sub("", reply).strip(), *kept]).strip()
    return text, cards


def card_payload(card: dict[str, str], index: int) -> dict[str, Any]:
    """The `interactive` object for one card: its picture on top, its text and its one button."""
    payload: dict[str, Any] = {
        "type": "button",
        "body": {"text": card["body"]},
        "action": {
            "buttons": [
                {
                    "type": "reply",
                    "reply": {"id": f"{OPTION_ID_PREFIX}{index}", "title": _short(card["button"], BUTTON_TITLE)},
                }
            ]
        },
    }
    if card["image"]:
        payload["header"] = {"type": "image", "image": {"link": card["image"]}}
    return payload


def location_request_payload(body: str) -> dict[str, Any]:
    """The `interactive` object asking the user to share their location, with WhatsApp's "Send location" button."""
    return {"type": "location_request_message", "body": {"text": body}, "action": {"name": "send_location"}}


def _location_request(text: str) -> tuple[list[dict[str, Any]], str]:
    """The messages asking for the user's location after this text: (messages, the text not yet sent)."""
    lead: list[str] = []
    body = text.strip() or LOCATION_PROMPT
    if len(body) > BODY_LIMIT:
        lead, body = chunk_text(text), LOCATION_PROMPT
    messages: list[dict[str, Any]] = [{"type": "text", "text": chunk} for chunk in lead]
    fallback = f"{'' if lead else body}\n\n{LOCATION_HINT}".lstrip()
    messages.append({"type": "interactive", "interactive": location_request_payload(body), "fallback": fallback})
    return messages, ""


def plan_reply(reply: str) -> tuple[list[dict[str, Any]], list[str]]:
    """The WhatsApp messages to send for one agent reply, and the options the user can answer by number.

    Each message is {"type": "text", "text": ...} or {"type": "interactive", "interactive": ..., "fallback": ...},
    where fallback is the text to send instead if Meta refuses the interactive message.
    """
    reply = reply or ""
    wants_location = bool(_LOCATION_RE.search(reply))
    reply, cards = split_cards(_LOCATION_RE.sub("", reply))
    text, options = split_options(reply)
    text = to_whatsapp(text)
    if cards and not wants_location:
        return _card_messages(text, cards, options)
    if cards:  # with a location request the cards are shown as text: one thing to tap at a time
        text = "\n\n".join([text, *(card["body"] for card in cards)]).strip()
    if wants_location:
        messages, _ = _location_request(text)
        if options:  # choices offered as well (e.g. "Cancel"): sent after the location button
            payload = interactive_payload(CHOOSE_PROMPT, options)
            if payload is None:
                messages.append({"type": "text", "text": numbered_text(CHOOSE_PROMPT, options)})
            else:
                messages.append({"type": "interactive", "interactive": payload, "fallback": numbered_text("", options)})
        return messages, options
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


def _card_messages(
    text: str, cards: list[dict[str, str]], options: list[str]
) -> tuple[list[dict[str, Any]], list[str]]:
    """The reply's text, then one message per card, then its other options. The cards' buttons come first in the
    options the user can answer, so "1" is the first card."""
    buttons = [card["button"] for card in cards]
    taken = {button.casefold() for button in buttons}
    others = [option for option in options if option.casefold() not in taken]
    messages: list[dict[str, Any]] = [{"type": "text", "text": chunk} for chunk in chunk_text(text)] if text else []
    for index, card in enumerate(cards):
        fallback = numbered_text(card["body"], [card["button"]], first=index)
        messages.append({"type": "interactive", "interactive": card_payload(card, index), "fallback": fallback})
    if others:
        payload = interactive_payload(CHOOSE_PROMPT, others, first=len(cards))
        numbered = numbered_text(CHOOSE_PROMPT, others, first=len(cards))
        if payload is None:
            messages.append({"type": "text", "text": numbered})
        else:
            messages.append({"type": "interactive", "interactive": payload, "fallback": numbered})
    return messages, [*buttons, *others]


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
