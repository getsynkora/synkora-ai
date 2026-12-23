"""A tool result's "display" block becomes a chart the chat can draw."""

import pytest

from src.services.agents.tool_display import MAX_POINTS, MAX_SERIES, chart_from_display


def _result(**chart):
    base = {"labels": ["Jan", "Feb"], "series": [{"name": "Trips", "values": [3, 5]}]}
    return {"total": 8, "display": {"title": "Trips per month", "chart": {**base, **chart}}}


class TestChartFromDisplay:
    def test_labels_and_series_become_a_chart(self):
        chart = chart_from_display(_result(label_title="Month", suffix="%", type="line", view="table"))

        assert chart["title"] == "Trips per month"
        assert chart["chart_type"] == "line"
        assert chart["library"] == "chartjs"
        assert chart["data"] == {"labels": ["Jan", "Feb"], "datasets": [{"label": "Trips", "data": [3, 5]}]}
        assert chart["table_data"] == [{"Month": "Jan", "Trips": 3}, {"Month": "Feb", "Trips": 5}]
        assert (chart["label_title"], chart["suffix"], chart["prefix"], chart["view"]) == ("Month", "%", "", "table")
        assert chart["inline"] is True
        assert chart["id"].startswith("display_")

    def test_defaults_are_a_bar_chart_shown_as_a_chart(self):
        chart = chart_from_display(_result(type="pie", view="map"))

        assert (chart["chart_type"], chart["view"], chart["label_title"]) == ("bar", "chart", "Label")
        assert chart["summary"] is None

    def test_summary_is_kept_with_its_optional_lines(self):
        result = _result()
        result["display"]["summary"] = {"value": "57.0%", "label": "Activation rate", "period": "Dec - Nov", "x": 1}

        assert chart_from_display(result)["summary"] == {
            "value": "57.0%",
            "label": "Activation rate",
            "period": "Dec - Nov",
        }

    @pytest.mark.parametrize("value", [4210, 0, 114.75])
    def test_a_summary_figure_stays_a_number_for_the_reader_to_format(self, value):
        result = _result()
        result["display"]["summary"] = {"value": value, "label": "Trips"}

        assert chart_from_display(result)["summary"] == {"value": value, "label": "Trips"}

    @pytest.mark.parametrize("value", [True, float("nan"), float("inf"), None, ["4,210"], ""])
    def test_a_summary_figure_that_is_neither_a_number_nor_text_is_left_out(self, value):
        result = _result()
        result["display"]["summary"] = {"value": value, "label": "Trips"}

        assert chart_from_display(result)["summary"] is None

    def test_labels_that_are_days_or_months_say_so(self):
        days = chart_from_display(_result(labels=["2026-11-01", "2026-11-02"], label_format="day"))
        months = chart_from_display(_result(labels=["2025-12", "2026-01"], label_format="month"))
        text = chart_from_display(_result())

        assert (days["label_format"], months["label_format"], text["label_format"]) == ("day", "month", None)
        assert days["data"]["labels"] == ["2026-11-01", "2026-11-02"]

    @pytest.mark.parametrize(
        "labels, label_format",
        [
            (["2026-11-01", "Nov 2"], "day"),
            (["2026-02-30", "2026-03-01"], "day"),
            (["2026-1-5", "2026-1-6"], "day"),
            (["2026-13", "2026-01"], "month"),
            (["2026-11-01", "2026-11-02"], "month"),
            (["2026-11", "2026-12"], "week"),
        ],
    )
    def test_labels_that_are_not_what_they_are_said_to_be_give_no_chart(self, labels, label_format):
        assert chart_from_display(_result(labels=labels, label_format=label_format)) is None

    def test_summary_without_a_value_or_label_is_left_out(self):
        result = _result()
        result["display"]["summary"] = {"value": "", "label": "Trips"}

        assert chart_from_display(result)["summary"] is None

    def test_a_gap_stays_a_gap(self):
        chart = chart_from_display(_result(series=[{"name": "Trips", "values": [None, 5]}]))

        assert chart["data"]["datasets"][0]["data"] == [None, 5]

    def test_a_space_around_a_figure_is_kept(self):
        chart = chart_from_display(_result(prefix="EUR ", suffix=" min"))

        assert (chart["prefix"], chart["suffix"]) == ("EUR ", " min")

    def test_text_is_plain_and_cut_to_size(self):
        chart = chart_from_display(_result(labels=["a\nb\x00c", "x" * 200], label_title=7))
        result = _result()
        result["display"]["title"] = "T" * 500

        assert chart["data"]["labels"] == ["a b c", "x" * 60]
        assert chart["label_title"] == "7"
        assert len(chart_from_display(result)["title"]) == 120

    def test_two_series_with_one_name_keep_their_own_table_column(self):
        chart = chart_from_display(
            _result(series=[{"name": "Trips", "values": [1, 2]}, {"name": "Trips", "values": [3, 4]}])
        )

        assert [list(row.values()) for row in chart["table_data"]] == [["Jan", 1, 3], ["Feb", 2, 4]]

    @pytest.mark.parametrize(
        "result",
        [
            None,
            "text",
            [1, 2],
            {"total": 8},
            {"display": "chart"},
            {"display": {"summary": {"value": "1", "label": "Trips"}}},
            _result(labels=[]),
            _result(labels="Jan"),
            _result(labels=["d"] * (MAX_POINTS + 1), series=[{"name": "a", "values": [1] * (MAX_POINTS + 1)}]),
            _result(series=[]),
            _result(series=[{"name": "a", "values": [1, 2]}] * (MAX_SERIES + 1)),
            _result(series=[{"name": "a", "values": [1]}]),
            _result(series=[{"name": "a", "values": [1, "2"]}]),
            _result(series=[{"name": "a", "values": [1, True]}]),
            _result(series=[{"name": "a", "values": [1, float("nan")]}]),
            _result(series=[{"name": "a", "values": [1, float("inf")]}]),
            _result(series=["Trips"]),
        ],
    )
    def test_anything_else_gives_no_chart(self, result):
        assert chart_from_display(result) is None
