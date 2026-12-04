"""Unit tests for generate_chart_from_data: Chart.js, Recharts and Plotly chart configs."""

import json

import pytest

from src.services.agents.tool_registrations import generate_chart_from_csv as module
from src.services.agents.tool_registrations.generate_chart_from_csv import _safe_label, generate_chart_from_data

SALES_CSV = "month,sales,cost\nJan,10,4\nFeb,20,8\nMar,15,5\n"


async def _chart(chart_type, data=SALES_CSV, **kwargs):
    return await generate_chart_from_data(data=data, chart_type=chart_type, title="T", **kwargs)


def _error(result):
    assert result["success"] is False
    return result["error"]


class TestSafeLabel:
    @pytest.mark.parametrize("value", ["=SUM(A1)", "+1", "-1", "@cmd"])
    def test_formula_prefixes_are_neutralised(self, value):
        assert _safe_label(value) == "'" + value

    @pytest.mark.parametrize("value", ["plain", 5, None])
    def test_other_values_are_untouched(self, value):
        assert _safe_label(value) == value


class TestInputValidation:
    @pytest.mark.parametrize("chart_type", ["", "   ", None, 5])
    async def test_chart_type_is_required(self, chart_type):
        assert _error(await _chart(chart_type)) == "Chart type is required and must be a non-empty string"

    async def test_unparseable_data_is_rejected(self):
        assert _error(await _chart("bar", data="")) == "Could not parse data. Please provide valid CSV or JSON format."

    async def test_empty_dataset_is_rejected(self):
        assert _error(await _chart("bar", data="[]")) == "No data to visualize"

    async def test_unsupported_chart_type_lists_supported_ones(self):
        error = _error(await _chart("sankey"))
        assert error.startswith("Unsupported chart type: sankey. Supported: ")
        assert "area" in error and "waterfall" in error and "bar" in error

    async def test_unexpected_failure_is_reported(self, monkeypatch):
        def boom(_df):
            raise RuntimeError("table build failed")

        monkeypatch.setattr(module, "_build_table_data", boom)
        assert _error(await _chart("bar")) == "Chart generation failed: table build failed"


class TestChartJs:
    async def test_bar_chart_from_csv(self):
        result = await _chart(" BAR ", x_column="month", y_column="sales", description="monthly")
        assert result["success"] is True
        assert result["message"] == "Chart 'T' generated successfully"
        chart = result["chart"]
        assert (chart["chart_type"], chart["library"], chart["description"]) == ("bar", "chartjs", "monthly")
        assert chart["data"]["labels"] == ["Jan", "Feb", "Mar"]
        assert chart["data"]["datasets"][0]["label"] == "sales"
        assert chart["data"]["datasets"][0]["data"] == [10, 20, 15]
        assert chart["table_data"][0] == {"month": "Jan", "sales": 10, "cost": 4}

    async def test_line_chart_from_json_escapes_formula_labels(self):
        data = json.dumps([{"k": "=HYPERLINK(1)", "v": 1}, {"k": "ok", "v": 2}])
        result = await _chart("line", data=data, x_column="k", y_column="v")
        assert result["chart"]["data"]["labels"] == ["'=HYPERLINK(1)", "ok"]
        assert result["chart"]["description"] == ""

    async def test_json_object_falls_back_to_csv_parsing(self):
        # A JSON object is not a list, so it is read as a one-line CSV header with no rows
        assert _error(await _chart("bar", data='{"a": 1}')) == "No data to visualize"

    @pytest.mark.parametrize("chart_type", ["bar", "line", "scatter"])
    async def test_axis_columns_are_required(self, chart_type):
        error = _error(await _chart(chart_type, x_column="month"))
        assert error == f"Chart type '{chart_type}' requires x_column and y_column parameters"

    async def test_unknown_x_column(self):
        error = _error(await _chart("bar", x_column="nope", y_column="sales"))
        assert error == "Column 'nope' not found. Available: ['month', 'sales', 'cost']"

    async def test_unknown_y_column(self):
        error = _error(await _chart("scatter", x_column="month", y_column="nope"))
        assert error == "Column 'nope' not found. Available: ['month', 'sales', 'cost']"

    async def test_pie_with_explicit_columns(self):
        result = await _chart("pie", x_column="month", y_column="cost")
        data = result["chart"]["data"]
        assert data["labels"] == ["Jan", "Feb", "Mar"]
        assert data["datasets"][0]["data"] == [4, 8, 5]
        assert data["datasets"][0]["backgroundColor"] == ["#6366f1", "#8b5cf6", "#06b6d4"]

    async def test_pie_with_unknown_columns(self):
        error = _error(await _chart("pie", x_column="month", y_column="nope"))
        assert error == "Columns not found. Available: ['month', 'sales', 'cost']"

    async def test_doughnut_defaults_to_first_two_columns_and_cycles_palette(self):
        rows = "\n".join(f"item{i},{i}" for i in range(9))
        result = await _chart("doughnut", data="name,qty\n" + rows)
        dataset = result["chart"]["data"]["datasets"][0]
        assert result["chart"]["data"]["labels"][0] == "item0"
        assert dataset["data"] == list(range(9))
        assert dataset["backgroundColor"][8] == dataset["backgroundColor"][0]

    async def test_pie_needs_two_columns(self):
        assert _error(await _chart("pie", data="only\n1\n2\n")) == "Need at least 2 columns for pie/doughnut chart"


class TestRecharts:
    @pytest.mark.parametrize(
        ("chart_type", "message"),
        [
            ("area", "area chart requires x_column and y_column"),
            ("radar", "radar chart requires x_column and y_column"),
            ("treemap", "treemap requires x_column (name) and y_column (size)"),
            ("funnel", "funnel requires x_column (stage) and y_column (value)"),
            ("stacked_bar", "stacked_bar requires x_column"),
        ],
    )
    async def test_required_columns(self, chart_type, message):
        assert _error(await _chart(chart_type)) == message

    @pytest.mark.parametrize("chart_type", ["area", "radar", "treemap", "funnel"])
    async def test_unknown_columns(self, chart_type):
        error = _error(await _chart(chart_type, x_column="month", y_column="nope"))
        assert error == "Columns not found. Available: ['month', 'sales', 'cost']"

    async def test_area_coerces_values_to_numbers(self):
        result = await _chart("area", data="d,v\na,1\nb,oops\n", x_column="d", y_column="v")
        chart = result["chart"]
        assert chart["library"] == "recharts"
        assert (chart["data"]["xKey"], chart["data"]["yKey"]) == ("name", "value")
        rows = chart["data"]["data"]
        assert rows[0] == {"name": "a", "value": 1.0}
        assert rows[1]["name"] == "b"
        assert rows[1]["value"] != rows[1]["value"]  # NaN: unparseable number

    async def test_stacked_bar_uses_all_numeric_series_by_default(self):
        result = await _chart("stacked_bar", x_column="month")
        data = result["chart"]["data"]
        assert data["series"] == ["sales", "cost"]
        assert data["xKey"] == "name"
        assert data["data"][0] == {"name": "Jan", "sales": 10, "cost": 4}

    async def test_stacked_bar_with_single_series(self):
        result = await _chart("stacked_bar", x_column="month", y_column="cost")
        assert result["chart"]["data"]["series"] == ["cost"]
        assert result["chart"]["data"]["data"][1] == {"name": "Feb", "cost": 8}

    async def test_stacked_bar_unknown_x_column(self):
        error = _error(await _chart("stacked_bar", x_column="nope"))
        assert error == "Column 'nope' not found. Available: ['month', 'sales', 'cost']"

    async def test_stacked_bar_needs_numeric_columns(self):
        error = _error(await _chart("stacked_bar", data="a,b\nx,y\n", x_column="a"))
        assert error == "No numeric columns found for stacking"

    async def test_radar(self):
        result = await _chart("radar", x_column="month", y_column="sales")
        data = result["chart"]["data"]
        assert (data["xKey"], data["yKey"]) == ("subject", "value")
        assert data["data"][0] == {"subject": "Jan", "value": 10}

    async def test_treemap(self):
        result = await _chart("treemap", x_column="month", y_column="sales")
        data = result["chart"]["data"]
        assert (data["xKey"], data["yKey"]) == ("name", "size")
        assert data["data"][2] == {"name": "Mar", "size": 15}

    async def test_funnel_sorts_stages_descending(self):
        result = await _chart("funnel", x_column="month", y_column="sales")
        assert result["chart"]["data"]["data"] == [
            {"name": "Feb", "value": 20},
            {"name": "Mar", "value": 15},
            {"name": "Jan", "value": 10},
        ]


class TestPlotly:
    async def test_heatmap_pivots_on_given_columns(self):
        data = "region,product,revenue\nN,a,1\nN,b,2\nS,a,3\nS,b,4\n"
        result = await _chart("heatmap", data=data, x_column="product", y_column="region")
        trace = result["chart"]["data"]["data"][0]
        assert result["chart"]["library"] == "plotly"
        assert trace["type"] == "heatmap"
        assert trace["x"] == ["a", "b"]
        assert trace["y"] == ["N", "S"]
        assert trace["z"] == [[1.0, 2.0], [3.0, 4.0]]

    async def test_heatmap_pivot_needs_a_value_column(self):
        error = _error(await _chart("heatmap", data="region,product\nN,a\n", x_column="product", y_column="region"))
        assert error == "heatmap needs a numeric value column"

    async def test_heatmap_defaults_to_correlation_matrix(self):
        result = await _chart("heatmap")
        trace = result["chart"]["data"]["data"][0]
        assert trace["x"] == ["sales", "cost"]
        assert trace["y"] == ["sales", "cost"]
        assert trace["z"][0][0] == pytest.approx(1.0)
        assert trace["z"][0][1] == pytest.approx(trace["z"][1][0])

    async def test_heatmap_needs_numeric_columns(self):
        error = _error(await _chart("heatmap", data="a,b\nx,y\n"))
        assert error == "heatmap requires numeric columns or x_column/y_column"

    async def test_box_plot_alias_for_single_column(self):
        result = await _chart("box_plot", y_column="sales")
        chart = result["chart"]
        assert chart["chart_type"] == "box"
        assert chart["data"]["data"] == [{"type": "box", "y": [10, 20, 15], "name": "sales"}]

    async def test_box_defaults_to_numeric_columns(self):
        result = await _chart("box", y_column="unknown")
        assert [t["name"] for t in result["chart"]["data"]["data"]] == ["sales", "cost"]

    async def test_violin(self):
        result = await _chart("violin")
        traces = result["chart"]["data"]["data"]
        assert [t["name"] for t in traces] == ["sales", "cost"]
        assert traces[1] == {"type": "violin", "y": [4, 8, 5], "name": "cost", "box": {"visible": True}}
        assert result["chart"]["data"]["layout"] == {"showlegend": False}

    async def test_violin_single_column(self):
        result = await _chart("violin", y_column="cost")
        assert [t["name"] for t in result["chart"]["data"]["data"]] == ["cost"]

    async def test_candlestick_requires_ohlc_columns(self):
        assert _error(await _chart("candlestick")) == "candlestick requires columns: open, high, low, close"

    async def test_candlestick_detects_the_date_column(self):
        data = "Trade_Date,Open,High,Low,Close\n2024-01-01,1,3,0,2\n2024-01-02,2,4,1,3\n"
        result = await _chart("candlestick", data=data)
        trace = result["chart"]["data"]["data"][0]
        assert trace["open"] == [1, 2]
        assert trace["high"] == [3, 4]
        assert trace["low"] == [0, 1]
        assert trace["close"] == [2, 3]
        assert trace["x"] == ["2024-01-01", "2024-01-02"]

    async def test_candlestick_with_explicit_x_column(self):
        data = "label,open,high,low,close\nd1,1,3,0,2\n"
        result = await _chart("candlestick", data=data, x_column="label")
        assert result["chart"]["data"]["data"][0]["x"] == ["d1"]

    async def test_candlestick_without_a_date_column_has_no_x(self):
        result = await _chart("candlestick", data="open,high,low,close\n1,3,0,2\n")
        assert "x" not in result["chart"]["data"]["data"][0]

    async def test_waterfall_requires_columns(self):
        assert _error(await _chart("waterfall")) == "waterfall requires x_column (labels) and y_column (values)"

    async def test_waterfall_unknown_columns(self):
        error = _error(await _chart("waterfall", x_column="month", y_column="nope"))
        assert error == "Columns not found. Available: ['month', 'sales', 'cost']"

    async def test_waterfall_treats_bad_numbers_as_zero(self):
        result = await _chart("waterfall", data="step,delta\nstart,5\nloss,n/a\n", x_column="step", y_column="delta")
        trace = result["chart"]["data"]["data"][0]
        assert trace["type"] == "waterfall"
        assert trace["x"] == ["start", "loss"]
        assert trace["y"] == [5.0, 0.0]
