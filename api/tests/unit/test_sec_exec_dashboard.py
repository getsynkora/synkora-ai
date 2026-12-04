"""LLM-supplied dashboard fields are HTML-escaped."""

import re

import pytest

from src.services.dashboards.dashboard_renderer import render_dashboard

pytestmark = pytest.mark.unit

XSS = "<img src=x onerror=alert(1)>\"'</script>"


def test_text_fields_escaped():
    sections = [
        {"type": "text", "heading": XSS, "body": XSS},
        {"type": "kpi_row", "kpis": [{"label": XSS, "column": "v", "prefix": XSS}]},
        {"type": "chart", "title": XSS, "x": XSS, "y": "v"},
        {"type": "table", "title": XSS},
        {"type": "filter", "column": "name", "label": XSS},
    ]
    data = [{"name": XSS, "v": 1, XSS: 2}]
    html, _ = render_dashboard(XSS, sections, data)
    scripts = re.findall(r"<script>(.*?)</script>", html, flags=re.S)
    markup = re.sub(r"<script>.*?</script>", "", html, flags=re.S)
    assert "<img src=x" not in markup
    # Values inside inline scripts are JSON with "</" escaped, so they cannot close the tag.
    assert all("<img" not in s or "<\\/script>" in s for s in scripts)
    assert "&lt;img src=x onerror=alert(1)&gt;" in html
    # Client-side table rendering escapes cell values.
    assert "esc(c||'')" in html and "+esc(c)+" in html
