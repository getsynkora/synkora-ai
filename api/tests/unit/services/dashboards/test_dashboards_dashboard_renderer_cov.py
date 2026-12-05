"""Additional dashboard renderer tests: aggregation edge cases and remaining chart types."""

import json

import pytest

import src.services.dashboards.dashboard_renderer as mod
from src.services.dashboards.dashboard_renderer import (
    _aggregate,
    _aggregate_for_chart,
    _format_number,
    _render_chart,
    render_dashboard,
)

DATA = [
    {"region": "North", "revenue": 10.0},
    {"region": "South", "revenue": 5.0},
    {"region": "North", "revenue": 2.5},
]


def _trace(html: str) -> dict:
    raw = html.split("var t=", 1)[1].split(";var l=", 1)[0]
    return json.loads(raw.replace("<\\/", "</"))


class TestAggregateEdgeCases:
    def test_unknown_aggregation_returns_none(self):
        assert _aggregate(DATA, "revenue", "median") is None

    def test_arithmetic_error_returns_none(self, monkeypatch):
        def explode(_values):
            raise ZeroDivisionError

        monkeypatch.setitem(mod._AGG_FUNCS, "boom", explode)
        assert _aggregate(DATA, "revenue", "boom") is None

    def test_first_and_last(self):
        assert _aggregate(DATA, "revenue", "first") == 10.0
        assert _aggregate(DATA, "revenue", "last") == 2.5


class TestFormatNumber:
    @pytest.mark.parametrize(
        ("value", "expected"), [(1234.5, "1,234.50"), (0.126, "0.13"), (1500.0, "1,500"), (None, "—")]
    )
    def test_format(self, value, expected):
        assert _format_number(value) == expected


class TestAggregateForChart:
    def test_non_numeric_and_missing_values_are_ignored(self):
        data = [
            {"k": "a", "v": "3"},
            {"k": "a", "v": "n/a"},
            {"k": "a", "v": None},
            {"k": "b", "v": "oops"},
        ]
        assert _aggregate_for_chart(data, "k", "v", "sum") == (["a", "b"], [3.0, 0])

    def test_unknown_agg_falls_back_to_sum(self):
        assert _aggregate_for_chart(DATA, "region", "revenue", "weird") == (["North", "South"], [12.5, 5.0])


class TestRenderChart:
    def test_list_columns_use_first_element(self):
        html = _render_chart({"chart_type": "bar", "x": ["region", "x2"], "y": ["revenue"], "agg": "sum"}, 0, DATA)
        trace = _trace(html)
        assert trace["x"] == ["North", "South"]
        assert trace["y"] == [12.5, 5.0]
        assert 'xCol:"region",yCol:"revenue"' in html

    def test_empty_list_columns_do_not_crash(self):
        trace = _trace(_render_chart({"chart_type": "bar", "x": [], "y": []}, 3, DATA))
        assert trace["x"] == [None, None, None]
        assert trace["y"] == [None, None, None]

    def test_pie(self):
        html = _render_chart({"chart_type": "pie", "x": "region", "y": "revenue", "agg": "sum"}, 1, DATA)
        trace = _trace(html)
        assert trace["type"] == "pie"
        assert trace["labels"] == ["North", "South"]
        assert trace["values"] == [12.5, 5.0]
        assert 'id="chart_1"' in html

    def test_scatter_uses_raw_rows(self):
        trace = _trace(_render_chart({"chart_type": "scatter", "x": "region", "y": "revenue", "agg": "sum"}, 0, DATA))
        assert trace["mode"] == "markers"
        assert trace["x"] == ["North", "South", "North"]
        assert trace["y"] == [10.0, 5.0, 2.5]

    def test_heatmap(self):
        trace = _trace(_render_chart({"chart_type": "heatmap", "x": "region", "y": "revenue", "agg": "max"}, 0, DATA))
        assert trace["type"] == "heatmap"
        assert trace["x"] == ["North", "South"]
        assert trace["y"] == ["revenue"]
        assert trace["z"] == [[10.0, 5.0]]

    def test_unknown_type_falls_back_to_bar(self):
        trace = _trace(_render_chart({"chart_type": "sankey", "x": "region", "y": "revenue", "agg": "min"}, 0, DATA))
        assert trace["type"] == "bar"
        assert trace["y"] == [2.5, 5.0]

    def test_script_breakout_in_data_is_escaped(self):
        data = [{"region": "</script><script>alert(1)</script>", "revenue": 1}]
        html = _render_chart({"chart_type": "bar", "x": "region", "y": "revenue"}, 0, data)
        assert "</script><script>alert(1)" not in html
        assert _trace(html)["x"] == ["</script><script>alert(1)</script>"]


class TestRenderDashboard:
    def test_section_render_error_becomes_warning(self):
        sections = [
            {"type": "table", "title": "T", "page_size": "not-a-number"},
            {"type": "text", "heading": "Still rendered"},
        ]
        html, warnings = render_dashboard("Dash", sections, DATA)

        assert len(warnings) == 1
        assert warnings[0].startswith("Section 'table' render error:")
        assert warnings[0].endswith("— skipped")
        assert "Still rendered" in html
