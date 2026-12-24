"""A tool result's "display" block becomes a chart the chat can draw."""

import pytest

from src.services.agents.tool_display import (
    MAX_BLOCKS,
    MAX_BLOCKS_BYTES,
    MAX_POINTS,
    MAX_SERIES,
    blocks_from_display,
    chart_from_display,
    merge_blocks,
)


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


def _blocks(*blocks):
    return blocks_from_display({"display": {"blocks": list(blocks)}})


ROUTE = [[52.52, 13.405], [52.521, 13.409], [52.5235, 13.411]]


class TestBlocksFromDisplay:
    def test_each_known_part_is_rebuilt_from_its_own_fields(self):
        blocks = _blocks(
            {
                "type": "card",
                "title": "Trip #1",
                "subtitle": "Apr 20",
                "value": 15,
                "icon": "scooter",
                "highlight": True,
            },
            {
                "type": "carousel",
                "title": "Recent trips",
                "items": [
                    {
                        "title": "Trip #1",
                        "value": "$15.00",
                        "badge": "15 min",
                        "map": {"route": ROUTE},
                        "action": {"label": "Select this trip", "reply": "Trip #1"},
                    }
                ],
            },
            {
                "type": "map",
                "route": ROUTE,
                "markers": [{"lat": 52.52, "lng": 13.405, "label": "Start", "kind": "start"}],
            },
            {
                "type": "details",
                "title": "Trip log",
                "rows": [{"icon": "clock", "label": "Ride started", "value": "8:45pm", "tone": "warning"}],
                "note": "5 minutes were billed.",
                "link": {"label": "Receipt", "href": "/receipts/1"},
            },
            {
                "type": "progress",
                "title": "Reviewing",
                "done_label": "Review complete",
                "steps": [{"label": "Trip log retrieved", "state": "done"}, {"label": "Decision", "state": "odd"}],
            },
            {
                "type": "summary",
                "rows": [{"label": "Final fare", "value": "$10.00", "old_value": "$15.00", "note_tone": "positive"}],
                "total": {"label": "Refund due", "value": "$5.00"},
            },
            {
                "type": "choices",
                "title": "A photo?",
                "items": [
                    {"label": "Take photo", "icon": "camera", "action": "photo"},
                    {"label": "Skip", "reply": "I have no photo"},
                ],
            },
        )

        assert [b["type"] for b in blocks] == ["card", "carousel", "map", "details", "progress", "summary", "choices"]
        card, carousel, route_map, details, progress, summary, choices = blocks
        assert card == {
            "type": "card",
            "title": "Trip #1",
            "subtitle": "Apr 20",
            "value": 15,
            "icon": "scooter",
            "highlight": True,
        }
        assert carousel["items"][0]["map"] == {"route": ROUTE, "markers": []}
        assert carousel["items"][0]["action"] == {"label": "Select this trip", "reply": "Trip #1"}
        assert route_map["markers"] == [{"lat": 52.52, "lng": 13.405, "label": "Start", "kind": "start"}]
        assert details["rows"] == [{"label": "Ride started", "value": "8:45pm", "icon": "clock", "tone": "warning"}]
        assert details["link"] == {"label": "Receipt", "href": "/receipts/1"}
        # a state that is not known is a step that has not started
        assert [step["state"] for step in progress["steps"]] == ["done", "pending"]
        assert summary["total"] == {"label": "Refund due", "value": "$5.00"}
        assert choices["items"] == [
            {"label": "Take photo", "icon": "camera", "action": "photo"},
            {"label": "Skip", "reply": "I have no photo"},
        ]

    def test_a_field_that_is_not_known_does_not_travel(self):
        (card,) = _blocks({"type": "card", "title": "T", "html": "<b>x</b>", "onclick": "x()", "items": [1]})

        assert card == {"type": "card", "title": "T"}

    def test_an_id_and_a_place_before_the_text_are_kept(self):
        (card,) = _blocks({"type": "card", "title": "T", "id": "trip-1", "placement": "before"})
        (plain,) = _blocks({"type": "card", "title": "T", "id": "not an id!", "placement": "after"})

        assert (card["id"], card["placement"]) == ("trip-1", "before")
        assert "id" not in plain and "placement" not in plain

    def test_text_is_plain_and_cut_to_size(self):
        (card,) = _blocks({"type": "card", "title": "A\x00\nB" + "x" * 300, "subtitle": "  ", "value": "v" * 99})

        assert card["title"].startswith("A B")
        assert len(card["title"]) == 120
        assert "subtitle" not in card
        assert len(card["value"]) == 40

    @pytest.mark.parametrize(
        "url",
        [
            "http://cdn.example.test/a.png",
            "javascript:alert(1)",
            "data:image/png;base64,AAAA",
            "//cdn.example.test/a.png",
            "https://",
            "https://cdn.example.test/a b.png",
            "https://user:pw@cdn.example.test/a.png",
            "https://cdn.example.test/" + "a" * 2000,
            7,
        ],
    )
    def test_a_picture_that_is_not_a_plain_https_address_is_left_out(self, url):
        (card,) = _blocks({"type": "card", "title": "T", "image_url": url})

        assert "image_url" not in card

    def test_a_picture_at_an_https_address_is_kept(self):
        (card,) = _blocks({"type": "card", "title": "T", "image_url": "https://cdn.example.test/maps/1.png?w=600"})

        assert card["image_url"] == "https://cdn.example.test/maps/1.png?w=600"

    @pytest.mark.parametrize(
        ("href", "kept"),
        [
            ("/receipts/1", True),
            ("https://example.test/help", True),
            ("//evil.test/x", False),
            ("javascript:alert(1)", False),
            ("http://example.test", False),
            ("receipts/1", False),
            ("/a b", False),
        ],
    )
    def test_a_button_leads_to_a_path_in_the_app_or_an_https_address(self, href, kept):
        (carousel,) = _blocks(
            {"type": "carousel", "items": [{"title": "T", "action": {"label": "Open", "href": href, "reply": "said"}}]}
        )

        action = carousel["items"][0]["action"]
        assert action == ({"label": "Open", "href": href} if kept else {"label": "Open", "reply": "said"})

    def test_a_details_link_that_opens_nothing_is_left_out(self):
        (details,) = _blocks(
            {"type": "details", "rows": [{"label": "L"}], "link": {"label": "Receipt", "reply": "show the receipt"}}
        )

        assert "link" not in details

    @pytest.mark.parametrize(
        "pair", [[91, 0], [0, 181], [float("nan"), 0], [float("inf"), 0], ["52.5", 13], [True, 1], [52.5], None]
    )
    def test_a_point_that_is_not_a_coordinate_is_left_out(self, pair):
        (route_map,) = _blocks({"type": "map", "route": [ROUTE[0], pair, ROUTE[1]]})

        assert route_map["route"] == [ROUTE[0], ROUTE[1]]

    def test_a_long_route_keeps_its_shape_and_both_ends(self):
        route = [[50 + i / 10000, 13 + i / 10000] for i in range(1000)]
        (route_map,) = _blocks({"type": "map", "route": route})
        (carousel,) = _blocks({"type": "carousel", "items": [{"title": "T", "map": {"route": route}}]})

        assert len(route_map["route"]) == 400
        assert (route_map["route"][0], route_map["route"][-1]) == (route[0], [50.0999, 13.0999])
        assert len(carousel["items"][0]["map"]["route"]) == 100

    def test_counts_are_capped(self):
        many = [{"type": "card", "title": f"T{i}"} for i in range(MAX_BLOCKS + 5)]
        (carousel,) = _blocks({"type": "carousel", "items": [{"title": f"T{i}"} for i in range(30)]})
        (choices,) = _blocks({"type": "choices", "items": [{"label": f"L{i}"} for i in range(30)]})
        (details,) = _blocks({"type": "details", "rows": [{"label": f"L{i}"} for i in range(30)]})
        (route_map,) = _blocks({"type": "map", "markers": [{"lat": 1, "lng": 1} for _ in range(30)]})

        assert len(_blocks(*many)) == MAX_BLOCKS
        assert len(carousel["items"]) == 10
        assert len(choices["items"]) == 8
        assert len(details["rows"]) == 12
        assert len(route_map["markers"]) == 10

    def test_parts_too_large_to_save_are_dropped_as_a_whole(self):
        route = [[50 + i / 100000, 13 + i / 100000] for i in range(400)]
        heavy = [{"type": "details", "rows": [{"label": "L"}], "map": {"route": route}} for _ in range(MAX_BLOCKS)]
        cards = [{"title": "T" * 120, "subtitle": "S" * 240, "map": {"route": route}} for _ in range(10)]

        assert _blocks(*heavy, {"type": "carousel", "items": cards}) is None
        assert MAX_BLOCKS_BYTES == 100_000

    @pytest.mark.parametrize(
        "block",
        [
            {"type": "card"},
            {"type": "carousel", "items": []},
            {"type": "map", "route": [ROUTE[0]]},
            {"type": "details", "rows": [{"value": "no label"}]},
            {"type": "progress", "title": "T", "steps": []},
            {"type": "progress", "steps": [{"label": "L"}]},
            {"type": "summary", "rows": [{"label": "no value"}]},
            {"type": "choices", "items": [{"reply": "no label"}]},
            {"type": "iframe", "src": "https://example.test"},
            {"title": "no type"},
            "card",
            None,
        ],
    )
    def test_a_part_that_lacks_what_it_needs_is_left_out_and_the_others_show(self, block):
        blocks = _blocks(block, {"type": "card", "title": "Kept"})

        assert blocks == [{"type": "card", "title": "Kept"}]

    @pytest.mark.parametrize(
        "result",
        [
            None,
            "text",
            {},
            {"display": "x"},
            {"display": {}},
            {"display": {"blocks": {"type": "card", "title": "T"}}},
            {"display": {"blocks": []}},
            {"display": {"blocks": [{"type": "unknown"}]}},
        ],
    )
    def test_anything_else_gives_no_parts(self, result):
        assert blocks_from_display(result) is None


class TestMergeBlocks:
    def test_a_part_with_an_id_already_shown_takes_its_place(self):
        shown = [{"type": "card", "title": "A"}, {"type": "progress", "id": "review", "title": "1 of 2"}]
        new = [{"type": "progress", "id": "review", "title": "2 of 2"}, {"type": "card", "title": "B"}]

        assert merge_blocks(shown, new) == [
            {"type": "card", "title": "A"},
            {"type": "progress", "id": "review", "title": "2 of 2"},
            {"type": "card", "title": "B"},
        ]
        assert len(shown) == 2  # what was shown is not changed in place

    def test_an_answer_holds_no_more_parts_than_the_limit(self):
        shown = [{"type": "card", "title": f"T{i}"} for i in range(MAX_BLOCKS)]

        assert merge_blocks(shown, [{"type": "card", "title": "one more"}]) == shown


@pytest.mark.unit
async def test_rich_parts_are_saved_with_the_answer():
    from unittest.mock import AsyncMock, MagicMock, patch

    from src.services.agents.chat_service import ChatService

    conversation = MagicMock(message_count=3)
    db = AsyncMock()
    db.add = MagicMock()
    db.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=conversation))
    blocks = [{"type": "card", "title": "Trip #1"}]
    with patch.object(ChatService, "_append_message_to_cache"):
        with_parts = await ChatService.save_assistant_message(
            conversation_id="00000000-0000-0000-0000-000000000001", content="Here it is", blocks=blocks, db=db
        )
        without = await ChatService.save_assistant_message(
            conversation_id="00000000-0000-0000-0000-000000000001", content="Hello", blocks=[], db=db
        )

    assert with_parts.message_metadata["blocks"] == blocks
    assert "blocks" not in without.message_metadata
