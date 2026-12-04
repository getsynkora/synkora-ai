"""Coverage-focused unit tests for src/services/slack/slack_chart_renderer.py.

Rendering goes through matplotlib's in-memory Agg backend (no filesystem / display).
"""

from unittest.mock import patch

import pytest

from src.services.slack import slack_chart_renderer as scr
from src.services.slack.slack_chart_renderer import (
    _compact_num,
    _render_chartjs_bar,
    _render_chartjs_line,
    _render_chartjs_pie,
    _render_from_table_data,
    render_chart_to_png,
)

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _chartjs(chart_type, labels, datasets, title="T"):
    return {
        "library": "chartjs",
        "chart_type": chart_type,
        "title": title,
        "data": {"labels": labels, "datasets": datasets},
    }


class TestCompactNum:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [(2_500_000, "2.5M"), (-1_500, "-1.5K"), (42.0, "42"), (3.14159, "3.14")],
    )
    def test_formats(self, value, expected):
        assert _compact_num(value) == expected


class TestRenderers:
    def test_multi_series_bar_with_many_groups(self):
        labels = [f"L{i}" for i in range(8)]
        datasets = [
            {"label": "A", "data": [1, 2, None, 4, 5000, 6, 7, 0]},
            {"data": [2, 3, 4, 5, 6, 7, 8, 9]},
        ]

        png = _render_chartjs_bar(_chartjs("bar", labels, datasets))

        assert png.startswith(PNG_MAGIC)

    def test_bar_reads_nested_config_data(self):
        chart = {"title": "", "config": {"data": {"labels": ["a"], "datasets": [{"data": [1]}]}}}

        assert _render_chartjs_bar(chart).startswith(PNG_MAGIC)

    @pytest.mark.parametrize("renderer", [_render_chartjs_bar, _render_chartjs_line])
    def test_bar_and_line_require_labels_and_datasets(self, renderer):
        with pytest.raises(ValueError, match="No labels or datasets"):
            renderer(_chartjs("bar", [], []))

    def test_multi_series_line_with_many_points(self):
        labels = [str(i) for i in range(8)]
        datasets = [{"label": "A", "data": list(range(8))}, {"data": [None] * 8}]

        assert _render_chartjs_line(_chartjs("line", labels, datasets)).startswith(PNG_MAGIC)

    def test_single_series_line(self):
        chart = _chartjs("line", ["a", "b"], [{"data": [1, 2]}])

        assert _render_chartjs_line(chart).startswith(PNG_MAGIC)

    @pytest.mark.parametrize("donut", [False, True])
    def test_pie_and_donut(self, donut):
        chart = _chartjs("pie", ["a", "b", "c"], [{"data": [1, None, 3]}])

        assert _render_chartjs_pie(chart, donut=donut).startswith(PNG_MAGIC)

    def test_pie_requires_datasets(self):
        with pytest.raises(ValueError, match="No datasets"):
            _render_chartjs_pie(_chartjs("pie", ["a"], []))


class TestRenderFromTableData:
    ROWS = [{"month": f"M{i}", "sales": f"{i},000", "cost": i * 10} for i in range(1, 9)]

    @pytest.mark.parametrize("chart_type", ["bar", "line", "area", None])
    def test_renders_each_chart_type(self, chart_type):
        chart = {"title": "Sales", "chart_type": chart_type, "table_data": self.ROWS}

        assert _render_from_table_data(chart).startswith(PNG_MAGIC)

    def test_numeric_only_rows_use_index_labels(self):
        chart = {"table_data": [{"v": 1}, {"v": 2}]}

        assert _render_from_table_data(chart).startswith(PNG_MAGIC)

    def test_missing_table_data_raises(self):
        with pytest.raises(ValueError, match="No table_data"):
            _render_from_table_data({"table_data": []})

    def test_no_numeric_columns_raises(self):
        with pytest.raises(ValueError, match="No numeric columns"):
            _render_from_table_data({"table_data": [{"name": "x", "other": None}]})


class TestRenderChartToPng:
    @pytest.mark.parametrize(
        ("chart_type", "target", "extra"),
        [
            ("bar", "_render_chartjs_bar", None),
            ("horizontalBar", "_render_chartjs_bar", None),
            ("line", "_render_chartjs_line", None),
            ("scatter", "_render_chartjs_line", None),
            ("pie", "_render_chartjs_pie", {"donut": False}),
            ("doughnut", "_render_chartjs_pie", {"donut": True}),
        ],
    )
    def test_chartjs_types_dispatch_to_matching_renderer(self, chart_type, target, extra):
        chart = _chartjs(chart_type, ["a"], [{"data": [1]}])
        with patch.object(scr, target, return_value=b"png") as renderer:
            assert render_chart_to_png(chart) == b"png"

        renderer.assert_called_once()
        assert renderer.call_args.args[0] == chart
        if extra:
            assert renderer.call_args.kwargs == extra

    def test_non_chartjs_library_uses_table_data(self):
        chart = {"library": "recharts", "chart_type": "area", "table_data": [{"x": "a", "y": 1}]}
        with patch.object(scr, "_render_from_table_data", return_value=b"tbl") as renderer:
            assert render_chart_to_png(chart) == b"tbl"

        renderer.assert_called_once_with(chart)

    def test_unknown_chartjs_type_without_table_falls_back_to_bar(self):
        chart = _chartjs("radar", ["a"], [{"data": [1]}])
        with patch.object(scr, "_render_chartjs_bar", return_value=b"bar") as renderer:
            assert render_chart_to_png(chart) == b"bar"

        renderer.assert_called_once_with(chart)

    def test_sse_event_shape_is_normalised_before_rendering(self):
        event = {
            "chart_id": "c1",
            "chart_config": {"type": "line", "title": "From config", "data": {"labels": ["a"], "datasets": []}},
        }
        with patch.object(scr, "_render_chartjs_line", return_value=b"line") as renderer:
            assert render_chart_to_png(event) == b"line"

        normalised = renderer.call_args.args[0]
        assert normalised["chart_type"] == "line"
        assert normalised["title"] == "From config"
        assert normalised["data"] == {"labels": ["a"], "datasets": []}

    def test_render_failure_returns_none(self):
        assert render_chart_to_png(_chartjs("bar", [], [])) is None

    def test_end_to_end_bar_render(self):
        png = render_chart_to_png(_chartjs("bar", ["a", "b"], [{"label": "S", "data": [1, 2.5]}]))

        assert png is not None
        assert png.startswith(PNG_MAGIC)
