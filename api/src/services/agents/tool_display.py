"""A chart a tool asks the chat to show with its result.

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
"""

from __future__ import annotations

import datetime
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
