"""What a tool asks the chat to show with its result: a chart, or rich parts such as cards and a map.

A tool result, from an MCP server or a built-in tool, may carry a ``display`` object::

    "display": {
        "title": "Trips per month",
        "summary": {"value": 4210, "label": "Trips", "detail": "+12% on the period before",
                    "period": "2025-12-01/2026-11-30"},
        "chart": {
            "type": "bar",                # or "line"
            "label_title": "Month",       # heading of the label column when shown as a table
            "labels": ["2025-12", "2026-01"],
            "label_format": "month",      # or "day" for "2026-01-31"; leave out when labels are plain text
            "series": [{"name": "Trips", "values": [310, 402]}],
            "prefix": "", "suffix": "",   # around each figure, e.g. "%" or "EUR "
            "view": "chart"               # or "table": open as a table first
        }
    }

Numbers and dates are sent as data and written out where they are read, in the reader's own format: a
``summary.value`` that is a number, labels declared as days or months, and a ``summary.period`` of two days
with a slash between them. Text is shown as it is.

It becomes the chat's ordinary chart event, so the figures on screen are the tool's own: the model does not
retype them. The model still receives the whole result and writes the answer around it.

Whatever a tool sends is checked here and never trusted: sizes are capped, figures must be finite numbers and
text is plain text. A display that does not fit is dropped and the result goes on without a chart.

Rich parts
----------

``display`` may also carry ``blocks``, a list of parts the chat draws with the answer (the Flutter chat package
draws them; clients that do not know them ignore them)::

    "display": {
        "blocks": [
            {"type": "card", "title": "Trip #455654", "subtitle": "Apr 20 · 8:45pm", "value": "$15",
             "icon": "scooter", "image_url": "https://…", "highlight": true},
            {"type": "carousel", "title": "Your recent trips", "items": [
                {"title": "Trip #455654", "subtitle": "Yesterday · 8:45pm", "value": "$15.00", "badge": "15 min",
                 "map": {"route": [[52.52, 13.405], [52.5235, 13.411]], "markers": []},
                 "action": {"label": "Select this trip", "reply": "Trip #455654"}}]},
            {"type": "map", "route": [[lat, lng], …],
             "markers": [{"lat": 52.52, "lng": 13.405, "label": "Start · 8:45pm", "kind": "start"}]},
            {"type": "details", "title": "What the trip log shows", "map": {…},
             "rows": [{"icon": "clock", "label": "Ride started", "value": "8:45pm", "tone": "warning"}],
             "note": "…", "link": {"label": "View full receipt", "href": "/receipts/455654"}},
            {"type": "progress", "id": "review", "title": "Reviewing your request", "subtitle": "…",
             "done_label": "Review complete", "steps": [{"label": "Trip log retrieved", "state": "done"}]},
            {"type": "summary", "rows": [{"label": "Final fare", "value": "$10.00", "old_value": "$15.00",
             "note": "Reduced by $5.00", "note_tone": "positive"}], "total": {"label": "Refund due", "value": "$5.00"}},
            {"type": "choices", "title": "Do you have a photo?", "subtitle": "…", "items": [
                {"label": "Take photo", "icon": "camera", "action": "photo"},
                {"label": "Skip", "icon": "skip", "reply": "I have no photo"}]}
        ]
    }

Any part may carry an ``id`` (a later part with the same id in the same answer replaces the earlier one) and
``"placement": "before"`` (drawn above the answer's text instead of below it). The same rule holds as for charts:
every part is rebuilt here from the fields listed above, text is plain text, links are https or a path in the app,
pictures are https, coordinates are real coordinates, and counts are capped. A part that does not fit is left out
and the others still show. The model receives the whole tool result as before; a tool that shows parts should say
so in its own description, so the model does not write the same list out again.
"""

from __future__ import annotations

import datetime
import json
import logging
import math
import re
import uuid
from typing import Any

logger = logging.getLogger(__name__)

MAX_POINTS = 366  # a year of days
MAX_SERIES = 4
_TITLE_CHARS = 120
_LABEL_CHARS = 60
_AFFIX_CHARS = 12
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")
_TYPES = ("bar", "line")
_VIEWS = ("chart", "table")
_LABEL_FORMATS = {"day": "%Y-%m-%d", "month": "%Y-%m"}

# Rich parts: the same limits the clients apply when they read them
MAX_BLOCKS = 12
MAX_BLOCKS_BYTES = 100_000  # of one answer's parts as JSON; they are saved with the message
_MAX_CARDS = 10
_MAX_ROWS = 12
_MAX_CHOICES = 8
_MAX_ROUTE_POINTS = 400
_MAX_CARD_ROUTE_POINTS = 100  # the small map on a carousel card
_MAX_MARKERS = 10
_TEXT_CHARS = 240
_VALUE_CHARS = 40
_CHOICE_CHARS = 80
_REPLY_CHARS = 500
_URL_CHARS = 2000
_BLOCK_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_ICON = re.compile(r"^[a-z0-9_]{1,32}$")
# A path in the host app (the pages the client was given decide whether it opens), or an https address
_APP_PATH = re.compile(r"^/(?!/)[^\s<>()\[\]`\\]{0,199}$")
_HTTPS_URL = re.compile(r"^https://[A-Za-z0-9.-]+(?::\d{1,5})?(?:[/?#][^\s<>\"`\\]*)?$")
_TONES = ("warning", "positive", "negative")
_STEP_STATES = ("done", "running", "failed", "pending")
_MARKER_KINDS = ("start", "end")
_CHOICE_ACTIONS = ("photo", "upload")


def _text(value: Any, limit: int) -> str:
    """Plain one-line text, cut to ``limit``; "" for anything that is not text or a number."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return ""
    return _CONTROL.sub(" ", str(value)).strip()[:limit]


def _affix(value: Any) -> str:
    # unlike other text, the space of "EUR " or " min" is part of it
    if not isinstance(value, str):
        return ""
    return _CONTROL.sub(" ", value)[:_AFFIX_CHARS]


def _number(value: Any) -> int | float | None:
    """A finite figure, or None for a gap. Raises ValueError for anything else."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("a value is not a finite number")
    return value


def _summary(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    value: Any = raw.get("value")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if not math.isfinite(value):
            return None
    else:
        value = _text(value, 40)
    label = _text(raw.get("label"), _TITLE_CHARS)
    if value == "" or not label:
        return None
    summary = {"value": value, "label": label}
    for key in ("detail", "period"):
        text = _text(raw.get(key), 160)
        if text:
            summary[key] = text
    return summary


def chart_from_display(result: Any) -> dict[str, Any] | None:
    """The chart a tool result asks for, as a chart event's ``chart``; None when it asks for none."""
    display = result.get("display") if isinstance(result, dict) else None
    if not isinstance(display, dict):
        return None
    chart = display.get("chart")
    if not isinstance(chart, dict):
        return None
    try:
        labels_raw = chart.get("labels")
        series_raw = chart.get("series")
        if not isinstance(labels_raw, list) or not 0 < len(labels_raw) <= MAX_POINTS:
            raise ValueError(f"labels must be a list of 1 to {MAX_POINTS}")
        if not isinstance(series_raw, list) or not 0 < len(series_raw) <= MAX_SERIES:
            raise ValueError(f"series must be a list of 1 to {MAX_SERIES}")
        labels = [_text(label, _LABEL_CHARS) for label in labels_raw]
        label_format = chart.get("label_format")
        if label_format is not None:
            if label_format not in _LABEL_FORMATS:
                raise ValueError("label_format must be day or month")
            for label in labels:
                # strptime alone would let "2026-1-5" through
                if len(label) != (10 if label_format == "day" else 7):
                    raise ValueError(f"a label is not a {label_format}")
                datetime.datetime.strptime(label, _LABEL_FORMATS[label_format])
        series: list[dict[str, Any]] = []
        for index, one in enumerate(series_raw):
            values = one.get("values") if isinstance(one, dict) else None
            if not isinstance(values, list) or len(values) != len(labels):
                raise ValueError("each series needs one value per label")
            name = _text(one.get("name"), _LABEL_CHARS) or f"Series {index + 1}"
            series.append({"label": name, "data": [_number(value) for value in values]})
    except ValueError as error:
        logger.warning("A tool's display was dropped: %s", error)
        return None

    label_title = _text(chart.get("label_title"), _LABEL_CHARS) or "Label"
    chart_type = chart.get("type") if chart.get("type") in _TYPES else "bar"
    view = chart.get("view") if chart.get("view") in _VIEWS else "chart"
    # two series with one name would share a table column
    names: list[str] = []
    for one in series:
        name = one["label"]
        while name in names or name == label_title:
            name += " "
        names.append(name)
    table = [
        {label_title: label, **{names[i]: one["data"][row] for i, one in enumerate(series)}}
        for row, label in enumerate(labels)
    ]
    return {
        "id": f"display_{uuid.uuid4().hex[:8]}",
        "title": _text(display.get("title"), _TITLE_CHARS) or series[0]["label"],
        "description": "",
        "chart_type": chart_type,
        "library": "chartjs",
        "config": {},
        "data": {"labels": labels, "datasets": series},
        "table_data": table,
        "summary": _summary(display.get("summary")),
        "label_title": label_title,
        "label_format": label_format,
        "prefix": _affix(chart.get("prefix")),
        "suffix": _affix(chart.get("suffix")),
        "view": view,
        "created_at": datetime.datetime.now().isoformat(),
        "inline": True,
    }


def _plain(value: Any, limit: int) -> str | None:
    """A line of plain text of at most ``limit`` characters; None when there is none."""
    if not isinstance(value, str):
        return None
    return _CONTROL.sub(" ", value).strip()[:limit].strip() or None


def _shown_value(value: Any) -> str | int | float | None:
    """A figure or a short text, as it will be shown."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return value if math.isfinite(value) else None
    return _plain(value, _VALUE_CHARS)


def _https_url(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) > _URL_CHARS:
        return None
    return value if _HTTPS_URL.match(value) else None


def _link(value: Any) -> str | None:
    """Where a button may lead: a path in the host app, or an https address."""
    if isinstance(value, str) and _APP_PATH.match(value):
        return value
    return _https_url(value)


def _with(part: dict[str, Any], **fields: Any) -> dict[str, Any]:
    """``part`` with the fields that have a value."""
    part.update({key: value for key, value in fields.items() if value is not None and value is not False})
    return part


def _action(raw: Any) -> dict[str, Any] | None:
    """A button: it opens a link, or says something for the user."""
    if not isinstance(raw, dict):
        return None
    label = _plain(raw.get("label"), _CHOICE_CHARS)
    if not label:
        return None
    href = _link(raw.get("href"))
    if href:
        return {"label": label, "href": href}
    return _with({"label": label}, reply=_plain(raw.get("reply"), _REPLY_CHARS))


def _point(lat: Any, lng: Any) -> list[float] | None:
    for value in (lat, lng):
        if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
            return None
    if abs(lat) > 90 or abs(lng) > 180:
        return None
    return [round(float(lat), 6), round(float(lng), 6)]


def _map(raw: Any, max_points: int = _MAX_ROUTE_POINTS) -> dict[str, Any] | None:
    """A route and markers; None when neither is there."""
    if not isinstance(raw, dict):
        return None
    route: list[list[float]] = []
    pairs = raw.get("route")
    for pair in pairs if isinstance(pairs, list) else []:
        point = _point(pair[0], pair[1]) if isinstance(pair, list | tuple) and len(pair) >= 2 else None
        if point:
            route.append(point)
    if len(route) > max_points:
        # keep the shape, and both ends
        step = (len(route) - 1) / (max_points - 1)
        route = [route[round(i * step)] for i in range(max_points)]
    if len(route) < 2:
        route = []
    markers: list[dict[str, Any]] = []
    entries = raw.get("markers")
    for entry in entries if isinstance(entries, list) else []:
        if len(markers) == _MAX_MARKERS:
            break
        point = _point(entry.get("lat"), entry.get("lng")) if isinstance(entry, dict) else None
        if not point:
            continue
        markers.append(
            _with(
                {"lat": point[0], "lng": point[1]},
                label=_plain(entry.get("label"), _VALUE_CHARS),
                kind=entry.get("kind") if entry.get("kind") in _MARKER_KINDS else None,
            )
        )
    if not route and not markers:
        return None
    return {"route": route, "markers": markers}


def _card(raw: dict[str, Any]) -> dict[str, Any] | None:
    title = _plain(raw.get("title"), _TITLE_CHARS)
    if not title:
        return None
    return _with(
        {"type": "card", "title": title},
        subtitle=_plain(raw.get("subtitle"), _TEXT_CHARS),
        value=_shown_value(raw.get("value")),
        image_url=_https_url(raw.get("image_url")),
        icon=raw.get("icon") if isinstance(raw.get("icon"), str) and _ICON.match(raw["icon"]) else None,
        highlight=raw.get("highlight") is True,
    )


def _carousel(raw: dict[str, Any]) -> dict[str, Any] | None:
    items: list[dict[str, Any]] = []
    entries = raw.get("items")
    for entry in entries if isinstance(entries, list) else []:
        if len(items) == _MAX_CARDS:
            break
        title = _plain(entry.get("title"), _TITLE_CHARS) if isinstance(entry, dict) else None
        if not title:
            continue
        items.append(
            _with(
                {"title": title},
                subtitle=_plain(entry.get("subtitle"), _TEXT_CHARS),
                value=_shown_value(entry.get("value")),
                badge=_plain(entry.get("badge"), _VALUE_CHARS),
                image_url=_https_url(entry.get("image_url")),
                map=_map(entry.get("map"), _MAX_CARD_ROUTE_POINTS),
                action=_action(entry.get("action")),
            )
        )
    if not items:
        return None
    return _with({"type": "carousel", "items": items}, title=_plain(raw.get("title"), _TITLE_CHARS))


def _details(raw: dict[str, Any]) -> dict[str, Any] | None:
    rows: list[dict[str, Any]] = []
    entries = raw.get("rows")
    for entry in entries if isinstance(entries, list) else []:
        if len(rows) == _MAX_ROWS:
            break
        label = _plain(entry.get("label"), _TITLE_CHARS) if isinstance(entry, dict) else None
        if not label:
            continue
        icon = entry.get("icon")
        rows.append(
            _with(
                {"label": label},
                value=_shown_value(entry.get("value")),
                icon=icon if isinstance(icon, str) and _ICON.match(icon) else None,
                tone=entry.get("tone") if entry.get("tone") in _TONES else None,
            )
        )
    route_map = _map(raw.get("map"))
    if not rows and not route_map:
        return None
    link = _action(raw.get("link"))
    return _with(
        {"type": "details", "rows": rows},
        title=_plain(raw.get("title"), _TITLE_CHARS),
        map=route_map,
        note=_plain(raw.get("note"), _TEXT_CHARS),
        # a details link opens something; one that only says a reply is not a link
        link=link if link and "href" in link else None,
    )


def _progress(raw: dict[str, Any]) -> dict[str, Any] | None:
    title = _plain(raw.get("title"), _TITLE_CHARS)
    steps: list[dict[str, Any]] = []
    entries = raw.get("steps")
    for entry in entries if isinstance(entries, list) else []:
        if len(steps) == _MAX_ROWS:
            break
        label = _plain(entry.get("label"), _TITLE_CHARS) if isinstance(entry, dict) else None
        if not label:
            continue
        state = entry.get("state")
        steps.append({"label": label, "state": state if state in _STEP_STATES else "pending"})
    if not title or not steps:
        return None
    return _with(
        {"type": "progress", "title": title, "steps": steps},
        subtitle=_plain(raw.get("subtitle"), _TEXT_CHARS),
        done_label=_plain(raw.get("done_label"), _TITLE_CHARS),
    )


def _summary_row(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    label = _plain(raw.get("label"), _TITLE_CHARS)
    value = _shown_value(raw.get("value"))
    if not label or value is None:
        return None
    return _with(
        {"label": label, "value": value},
        old_value=_shown_value(raw.get("old_value")),
        note=_plain(raw.get("note"), _TITLE_CHARS),
        note_tone=raw.get("note_tone") if raw.get("note_tone") in _TONES else None,
    )


def _amounts(raw: dict[str, Any]) -> dict[str, Any] | None:
    rows: list[dict[str, Any]] = []
    entries = raw.get("rows")
    for entry in entries if isinstance(entries, list) else []:
        if len(rows) == _MAX_ROWS:
            break
        row = _summary_row(entry)
        if row:
            rows.append(row)
    total = _summary_row(raw.get("total"))
    if not rows and not total:
        return None
    return _with({"type": "summary", "rows": rows}, total=total)


def _choices(raw: dict[str, Any]) -> dict[str, Any] | None:
    items: list[dict[str, Any]] = []
    entries = raw.get("items")
    for entry in entries if isinstance(entries, list) else []:
        if len(items) == _MAX_CHOICES:
            break
        label = _plain(entry.get("label"), _CHOICE_CHARS) if isinstance(entry, dict) else None
        if not label:
            continue
        icon = entry.get("icon")
        items.append(
            _with(
                {"label": label},
                icon=icon if isinstance(icon, str) and _ICON.match(icon) else None,
                reply=_plain(entry.get("reply"), _REPLY_CHARS),
                action=entry.get("action") if entry.get("action") in _CHOICE_ACTIONS else None,
            )
        )
    if not items:
        return None
    return _with(
        {"type": "choices", "items": items},
        title=_plain(raw.get("title"), _TITLE_CHARS),
        subtitle=_plain(raw.get("subtitle"), _TEXT_CHARS),
    )


def _map_block(raw: dict[str, Any]) -> dict[str, Any] | None:
    route_map = _map(raw)
    return {"type": "map", **route_map} if route_map else None


_BLOCK_BUILDERS = {
    "card": _card,
    "carousel": _carousel,
    "map": _map_block,
    "details": _details,
    "progress": _progress,
    "summary": _amounts,
    "choices": _choices,
}


def blocks_from_display(result: Any) -> list[dict[str, Any]] | None:
    """The rich parts a tool result asks the chat to show, rebuilt from the known fields; None when there are none."""
    display = result.get("display") if isinstance(result, dict) else None
    raw_blocks = display.get("blocks") if isinstance(display, dict) else None
    if not isinstance(raw_blocks, list):
        return None
    blocks: list[dict[str, Any]] = []
    for raw in raw_blocks:
        if len(blocks) == MAX_BLOCKS:
            break
        build = _BLOCK_BUILDERS.get(raw.get("type")) if isinstance(raw, dict) else None
        block = build(raw) if build else None
        if not block:
            logger.warning("A part of a tool's display was left out: it is not a known part, or lacks what it needs")
            continue
        block_id = raw.get("id")
        if isinstance(block_id, str) and _BLOCK_ID.match(block_id):
            block["id"] = block_id
        if raw.get("placement") == "before":
            block["placement"] = "before"
        blocks.append(block)
    if not blocks:
        return None
    if len(json.dumps(blocks, ensure_ascii=False).encode()) > MAX_BLOCKS_BYTES:
        logger.warning("A tool's display was dropped: its parts are larger than %d bytes", MAX_BLOCKS_BYTES)
        return None
    return blocks


def merge_blocks(shown: list[dict[str, Any]], new: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The parts of one answer after ``new`` arrived: a part with an id already shown takes that part's place."""
    merged = list(shown)
    for block in new:
        block_id = block.get("id")
        at = next((i for i, one in enumerate(merged) if block_id and one.get("id") == block_id), None)
        if at is not None:
            merged[at] = block
        elif len(merged) < MAX_BLOCKS:
            merged.append(block)
    return merged
