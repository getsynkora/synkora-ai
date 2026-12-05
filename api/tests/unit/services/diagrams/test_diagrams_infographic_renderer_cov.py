"""Additional unit tests for the infographic SVG renderer (section renderers + helpers)."""

import pytest

from src.services.diagrams import infographic_renderer as ir
from src.services.diagrams.icons import ICONS, get_icon_svg

X, Y, W = 32.0, 100.0, 836.0


@pytest.fixture
def dark():
    return ir.resolve_theme("aurora")


@pytest.fixture
def light():
    return ir.resolve_theme("daylight")


# ---------------------------------------------------------------------------
# icons.py
# ---------------------------------------------------------------------------


class TestIcons:
    def test_unknown_icon_returns_none(self):
        assert get_icon_svg("definitely-not-an-icon", 0, 0) is None

    def test_known_icon_is_positioned_svg(self):
        svg = get_icon_svg("openai", x=10, y=20, size=32)
        assert svg.startswith('<svg x="10" y="20" width="32" height="32"')
        assert f'viewBox="{ICONS["openai"]["viewBox"]}"' in svg
        assert svg.count("<path") == len(ICONS["openai"]["paths"])
        assert svg.endswith("</svg>")


# ---------------------------------------------------------------------------
# Theme + colour + primitive helpers
# ---------------------------------------------------------------------------


class TestThemeAndHelpers:
    def test_resolve_theme_none_and_unknown_fall_back_to_default(self):
        default = ir.PRESETS[ir.DEFAULT_PRESET]
        assert ir.resolve_theme(None) == default
        assert ir.resolve_theme("no-such-preset") == default
        assert ir.resolve_theme(42) == default

    def test_resolve_theme_dict_with_preset_and_overrides(self):
        t = ir.resolve_theme({"preset": "midnight", "palette": ["#111111"], "radius": 3})
        assert t["palette"] == ["#111111"]
        assert t["radius"] == 3
        assert t["bg"] == ir.PRESETS["midnight"]["bg"]
        assert "preset" not in t

    def test_resolve_theme_dict_without_preset_uses_default(self):
        t = ir.resolve_theme({"bg": "#ABCDEF"})
        assert t["bg"] == "#ABCDEF"
        assert t["palette"] == ir.PRESETS[ir.DEFAULT_PRESET]["palette"]

    def test_lighten(self):
        assert ir._lighten("#000000", 0.5) == "#7F7F7F"
        assert ir._lighten("#FFFFFF") == "#FFFFFF"
        assert ir._lighten("#abc") == "#abc"  # wrong length -> unchanged
        assert ir._lighten("#GGGGGG") == "#GGGGGG"  # parse failure -> unchanged

    def test_mix(self):
        assert ir._mix("#000000", "#FFFFFF", 0.5) == "#7F7F7F"
        assert ir._mix("#102030", "#FFFFFF", 0.0) == "#102030"
        assert ir._mix("#abc", "#FFFFFF") == "#abc"
        assert ir._mix("#ZZZZZZ", "#FFFFFF") == "#ZZZZZZ"

    def test_alpha(self):
        assert ir._alpha("#FF0080", 0.5) == "rgba(255,0,128,0.50)"
        assert ir._alpha("red", 0.5) == "red"
        assert ir._alpha("#GGGGGG", 0.5) == "#GGGGGG"

    def test_attrs_skips_none_and_escapes(self):
        out = ir._attrs(font_size="12", fill=None, data='a"b<c')
        assert out == 'font-size="12" data="a&quot;b&lt;c"'

    def test_text_escapes_content(self):
        assert ir._text(1, 2, "a & <b>", fill="#000") == '<text x="1.0" y="2.0" fill="#000">a &amp; &lt;b&gt;</text>'

    def test_wrap_text(self):
        assert ir._wrap_text("", 10) == [""]
        assert ir._wrap_text("aaa bbb ccc", 7) == ["aaa bbb", "ccc"]
        assert ir._wrap_text("one\n\ntwo", 10) == ["one", "", "two"]
        assert ir._wrap_text("\n\nlead", 10) == ["lead"]
        assert ir._wrap_text("supercalifragilistic", 5) == ["supercalifragilistic"]

    def test_is_light_theme(self):
        assert ir._is_light_theme({"bg": "#FFFFFF"}) is True
        assert ir._is_light_theme({"bg": "#000000"}) is False
        assert ir._is_light_theme({"bg": "#FFF"}) is False
        assert ir._is_light_theme({}) is False

    def test_num(self):
        assert ir._num("1,234.5%") == 1234.5
        assert ir._num("   ", 7.0) == 7.0
        assert ir._num("abc", 3.0) == 3.0
        assert ir._num(None, 2.0) == 2.0
        assert ir._num(5) == 5.0

    def test_normalize_icon_name(self):
        assert ir._normalize_icon_name(None) is None
        assert ir._normalize_icon_name("") is None
        assert ir._normalize_icon_name(" Book_Open ") == "book"
        assert ir._normalize_icon_name("Custom Thing") == "custom-thing"

    def test_infer_icon_name(self):
        assert ir._infer_icon_name("Drink more water") == "glass"
        assert ir._infer_icon_name(None, "Security posture") == "shield"
        assert ir._infer_icon_name("zzz", "") is None

    def test_render_named_icon_empty_and_unknown(self):
        assert ir._render_named_icon("", 0, 0, 24, "#000") == ""

    @pytest.mark.parametrize("name", sorted(set(ir._ICON_ALIASES.values())))
    def test_render_named_icon_known_names_produce_svg(self, name):
        out = ir._render_named_icon(name, 50, 50, 24, "#123456")
        assert out.startswith("<")
        assert "#123456" in out

    def test_render_icon_non_ascii_glyph_is_text(self):
        out = ir._render_icon(icon="★", icon_name=None, cx=10, cy=20, size=20, color="#ABCDEF", font_family="Inter")
        assert out.startswith("<text")
        assert "★" in out
        assert 'font-size="14"' in out

    def test_render_icon_inferred_from_title(self):
        out = ir._render_icon(
            icon="", icon_name=None, title="Hydrate daily", cx=10, cy=20, size=20, color="#ABCDEF", font_family="Inter"
        )
        assert out == ir._render_named_icon("glass", 10, 20, 20, "#ABCDEF")

    def test_render_icon_nothing_to_render(self):
        assert (
            ir._render_icon(
                icon="",
                icon_name=None,
                title="zzz",
                body="qqq",
                cx=10,
                cy=20,
                size=20,
                color="#ABCDEF",
                font_family="Inter",
            )
            == ""
        )

    def test_assessment_status_color(self, dark):
        assert ir._assessment_status_color("Critical risk", dark) == "#E8614E"
        assert ir._assessment_status_color("High", dark) == "#F18675"
        assert ir._assessment_status_color("moderate", dark) == "#F0BE48"
        assert ir._assessment_status_color("Low", dark) == "#54AE74"
        assert ir._assessment_status_color("Stable", dark) == "#5E92EA"
        assert ir._assessment_status_color("unknown", dark, "#010203") == "#010203"
        assert ir._assessment_status_color(None, dark) == dark["palette"][0]

    def test_assessment_value_text(self):
        assert ir._assessment_value_text(4.0) == "4"
        assert ir._assessment_value_text(4.25) == "4.25"
        assert ir._assessment_value_text(None) == ""
        assert ir._assessment_value_text("85%") == "85%"
        assert ir._assessment_value_text("1,200") == "1200"
        assert ir._assessment_value_text("3.50") == "3.5"
        assert ir._assessment_value_text("n/a") == "n/a"

    def test_assessment_panel_shell_has_fill_and_border_rects(self):
        out = ir._assessment_panel_shell(1, 2, 30, 40, fill="#111111", border="#222222")
        assert out.count("<rect") == 2
        assert 'fill="#111111"' in out
        assert 'stroke="#222222"' in out

    def test_should_render_global_header(self):
        assert ir._should_render_global_header({"hide_header": True}) is False
        assert ir._should_render_global_header({"sections": []}) is True
        assert ir._should_render_global_header({"sections": ["x"]}) is True
        assert ir._should_render_global_header({"sections": [{"type": "showcase_dashboard"}]}) is False
        assert ir._should_render_global_header({"sections": [{"type": "assessment_scorecard"}]}) is False
        assert (
            ir._should_render_global_header({"sections": [{"type": "assessment_scorecard", "layout": "classic"}]})
            is True
        )
        assert ir._should_render_global_header({"sections": [{"type": "kpi_row"}]}) is True


# ---------------------------------------------------------------------------
# Section renderers
# ---------------------------------------------------------------------------


class TestBasicSections:
    def test_section_title_uppercases_label(self, dark, light):
        svg, h = ir._section_title("Revenue", X, Y, W, dark)
        assert h == 42.0
        assert ">REVENUE<" in svg
        svg_light, _ = ir._section_title("Revenue", X, Y, W, light)
        assert f'fill="{ir._mix(light["muted"], light["text"], 0.18)}"' in svg_light

    def test_kpi_row_dark_with_trends(self, dark):
        section = {
            "items": [
                {"label": "Users", "value": 120, "change": "+12%", "trend": "up"},
                {"label": "Churn", "value": "3%", "change": "-1%", "trend": "down"},
                {"label": "NPS", "value": 44, "change": "flat"},
                {"label": "No change"},
            ]
        }
        svg, h = ir._render_kpi_row(section, X, Y, W, dark)
        assert h == 116.0
        assert "▲ +12%" in svg
        assert "▼ -1%" in svg
        assert ">flat<" in svg
        assert ">—<" in svg  # default value
        assert f'fill="{dark["trend_up"]}"' in svg
        assert f'fill="{dark["trend_down"]}"' in svg
        assert "url(#g_shadow)" in svg

    def test_kpi_row_light_theme_has_no_shadow(self, light):
        svg, h = ir._render_kpi_row({"items": [{"label": "A", "value": 1}]}, X, Y, W, light)
        assert h == 116.0
        assert "g_shadow" not in svg

    def test_kpi_row_empty(self, dark):
        assert ir._render_kpi_row({}, X, Y, W, dark) == ("", 116.0)

    def test_bar_chart(self, dark):
        section = {"title": "Top", "data": [{"label": "Big", "value": 100}, {"label": "Tiny", "value": 1}]}
        svg, h = ir._render_bar_chart(section, X, Y, W, dark)
        row_h = float(dark.get("bar_h", 28)) + 18.0
        assert h == 52 + 2 * row_h
        assert ">100%<" in svg
        assert ">1%<" in svg
        assert 'text-anchor="end"' in svg  # wide bar: label inside
        assert "url(#g_bar_0)" in svg and "url(#g_bar_1)" in svg
        assert ">TOP<" in svg

    def test_bar_chart_empty_data(self, dark):
        assert ir._render_bar_chart({"title": "T"}, X, Y, W, dark) == ("", 0.0)

    def test_donut(self, dark):
        section = {
            "title": "Split",
            "data": [
                {"label": "A", "value": 1500, "color": "#123123"},
                {"label": "B", "value": 500},
                {"label": "C", "value": 1},
            ],
        }
        svg, h = ir._render_donut(section, X, Y, W, dark)
        assert h == 52 + 170 + 20
        assert ">2001<" in svg
        assert ">TOTAL<" in svg
        assert "1,500  ·  75%" in svg
        assert 'fill="#123123"' in svg
        # tiny slice (<1 degree) is skipped: only two segment paths
        assert svg.count("<path") == 2

    def test_donut_empty(self, dark):
        assert ir._render_donut({}, X, Y, W, dark) == ("", 0.0)

    def test_stories(self, dark):
        section = {
            "title": "News",
            "items": [
                {"headline": "Launch", "body": "We shipped it", "channel": "#general", "author": "Ana"},
                {"headline": "Quiet", "body": ""},
            ],
        }
        svg, h = ir._render_stories(section, X, Y, W, dark)
        assert ">Launch<" in svg and ">Quiet<" in svg
        assert "#general  ·  by Ana" in svg
        # title (42+8) + two single-line cards (46+20+30 each) + 12 gap each
        assert h == 50 + 2 * (96 + 12)

    def test_heatmap(self, dark):
        section = {"title": "Activity", "data": [[0, 5, 10], [10] * 24], "row_labels": ["Mo"]}
        svg, h = ir._render_heatmap(section, X, Y, W, dark)
        assert ">Mo<" in svg
        assert 'opacity="0.06"' in svg  # floor for zero cells
        assert 'opacity="1.00"' in svg
        assert 'opacity="0.50"' in svg
        assert svg.count("url(#g_cell)") == 27
        assert h > 56

    def test_heatmap_all_zero_and_empty(self, dark):
        svg, _ = ir._render_heatmap({"data": [[0, 0]]}, X, Y, W, dark)
        assert svg.count('opacity="0.06"') == 2
        assert ">Mon<" in svg
        assert ir._render_heatmap({"title": "x"}, X, Y, W, dark) == ("", 0.0)

    def test_divider(self, dark):
        svg, h = ir._render_divider({"label": "Next"}, X, Y, W, dark)
        assert h == 36.0
        assert ">Next<" in svg and svg.count("<line") == 2
        plain, h2 = ir._render_divider({}, X, Y, W, dark)
        assert h2 == 36.0
        assert plain.count("<line") == 1 and "<text" not in plain

    def test_text_block(self, dark):
        svg, h = ir._render_text_block({"content": "line one\nline two"}, X, Y, W, dark)
        assert ">line one<" in svg and ">line two<" in svg
        assert h == 2 * 22.0 + 32 + 4


class TestAntVSections:
    def test_process_flow_wraps_rows_and_draws_arrows(self, dark):
        items = [{"title": f"Step {i}", "body": "do the thing"} for i in range(1, 6)]
        svg, h = ir._render_process_flow({"title": "Flow", "items": items}, X, Y, W, dark)
        for i in range(1, 6):
            assert f">Step {i}<" in svg
        # arrows only between cards on the same row: 3 on first row, none after the lone 5th card
        assert svg.count("<path") == 3
        assert h == 2 * 124.0 + 40 + 52 + 8

    def test_process_flow_empty(self, dark):
        assert ir._render_process_flow({"title": "x"}, X, Y, W, dark) == ("", 0.0)

    def test_circular_flow_empty(self, dark):
        svg, h = ir._render_circular_flow({"items": []}, X, Y, W, dark)
        assert svg == ""
        assert h == 0.0

    def test_staircase(self, dark):
        items = [{"label": "Seed", "value": "1M"}, {"label": "Series A"}, {"label": "IPO", "value": 0}]
        svg, h = ir._render_staircase({"title": "Growth", "items": items}, X, Y, W, dark)
        assert ">Seed<" in svg and ">Series A<" in svg and ">IPO<" in svg
        assert ">1M<" in svg
        assert h > 52
        assert ir._render_staircase({}, X, Y, W, dark) == ("", 0.0)

    def test_pyramid(self, dark):
        items = [{"label": "Vision", "body": "why"}, {"label": "Strategy"}, {"label": "Tactics", "body": "how"}]
        svg, h = ir._render_pyramid({"title": "Plan", "items": items}, X, Y, W, dark)
        assert ">Vision<" in svg and ">Tactics<" in svg
        assert ">PLAN<" in svg
        assert h > 52
        assert ir._render_pyramid({}, X, Y, W, dark) == ("", 0.0)

    def test_snake_path(self, dark):
        items = [{"label": f"Node {i}"} for i in range(9)]
        svg, h = ir._render_snake_path({"title": "Journey", "items": items}, X, Y, W, dark)
        for i in range(9):
            assert f">Node {i}<" in svg
        single, h1 = ir._render_snake_path({"items": items[:2]}, X, Y, W, dark)
        assert h > h1 > 0
        assert ir._render_snake_path({}, X, Y, W, dark) == ("", 0.0)

    def test_bubble_chain(self, dark):
        items = [{"label": "Small", "value": 10}, {"label": "Large", "value": 100}, {"label": "None"}]
        svg, h = ir._render_bubble_chain({"title": "Sizes", "items": items}, X, Y, W, dark)
        assert ">Small<" in svg and ">Large<" in svg
        assert ">100<" in svg
        assert h > 52
        assert ir._render_bubble_chain({}, X, Y, W, dark) == ("", 0.0)

    def test_timeline(self, dark):
        items = [
            {"label": "Kickoff", "date": "Jan", "body": "Project starts with the whole team"},
            {"label": "Beta", "date": "Mar"},
            {"label": "GA", "body": "Launch"},
        ]
        svg, h = ir._render_timeline({"title": "Roadmap", "items": items}, X, Y, W, dark)
        assert ">Kickoff<" in svg and ">Beta<" in svg and ">GA<" in svg
        assert ">Jan<" in svg and ">Mar<" in svg
        assert h > 52
        assert ir._render_timeline({}, X, Y, W, dark) == ("", 0.0)

    def test_venn_two_and_three_circles(self, dark):
        two = {"title": "Overlap", "center_label": "Both", "items": [{"label": "A", "items": ["a1"]}, {"label": "B"}]}
        svg2, h2 = ir._render_venn(two, X, Y, W, dark)
        assert ">A<" in svg2 and ">B<" in svg2 and ">Both<" in svg2 and "a1" in svg2
        three = {"items": [{"label": "A"}, {"label": "B"}, {"label": "C", "items": ["c1", "c2"]}, {"label": "D"}]}
        svg3, h3 = ir._render_venn(three, X, Y, W, dark)
        assert ">C<" in svg3 and ">D<" not in svg3
        assert h2 > 0 and h3 > 0

    def test_venn_needs_two_items(self, dark):
        assert ir._render_venn({"items": [{"label": "A"}]}, X, Y, W, dark) == ("", 0.0)

    def test_comparison(self, dark):
        section = {
            "title": "Versus",
            "left": {"label": "Build", "items": ["Control", "Slow"]},
            "right": {"label": "Buy", "items": ["Fast"]},
        }
        svg, h = ir._render_comparison(section, X, Y, W, dark)
        for word in ("Build", "Buy", "Control", "Slow", "Fast"):
            assert word in svg
        assert h > 52

    def test_comparison_defaults(self, dark):
        svg, h = ir._render_comparison({}, X, Y, W, dark)
        assert "Option A" in svg and "Option B" in svg
        assert h > 0

    def test_swot(self, dark):
        section = {
            "title": "SWOT",
            "quadrants": [
                {"label": "Strengths", "items": ["Brand", "Team"]},
                {"label": "Weaknesses", "items": ["Cost"]},
                {"label": "Opportunities", "items": []},
                {"items": ["Rivals"]},
            ],
        }
        svg, h = ir._render_swot(section, X, Y, W, dark)
        for word in ("Strengths", "Weaknesses", "Opportunities", "Brand", "Team", "Cost", "Rivals"):
            assert word in svg
        assert h > 52

    def test_swot_defaults(self, dark):
        svg, h = ir._render_swot({}, X, Y, W, dark)
        assert "Strengths" in svg and "Threats" in svg
        assert h > 0

    def test_matrix_2x2(self, dark):
        section = {
            "title": "Priorities",
            "x_label": "Effort",
            "y_label": "Impact",
            "cells": [
                {"label": "Quick wins", "body": "Do these first because they are cheap"},
                {"label": "Big bets", "body": "Plan"},
                {"label": "Fill-ins", "body": ""},
                {"label": "Money pits", "body": "Avoid"},
            ],
        }
        svg, h = ir._render_matrix_2x2(section, X, Y, W, dark)
        for word in ("Quick wins", "Big bets", "Fill-ins", "Money pits", "Effort", "Impact", "Avoid"):
            assert word in svg
        assert h > 52

    def test_matrix_2x2_defaults(self, dark):
        svg, h = ir._render_matrix_2x2({}, X, Y, W, dark)
        assert svg.count("<rect") >= 4
        assert h > 0

    def test_quadrant_circle(self, dark):
        section = {
            "title": "Balance",
            "center_label": "Core",
            "quadrants": [
                {"label": "North", "value": 10},
                {"label": "East", "value": "20%"},
                {"label": "South"},
                {"label": "West", "value": 0},
            ],
        }
        svg, h = ir._render_quadrant_circle(section, X, Y, W, dark)
        for word in ("North", "East", "South", "West", "Core", "20%"):
            assert word in svg
        assert h > 52

    def test_card_grid(self, dark):
        items = [{"title": f"Card {i}", "body": "Some descriptive body text here"} for i in range(5)]
        svg, h = ir._render_card_grid({"title": "Cards", "cols": 2, "items": items}, X, Y, W, dark)
        for i in range(5):
            assert f">Card {i}<" in svg
        svg1, h1 = ir._render_card_grid({"items": items[:2], "cols": 2}, X, Y, W, dark)
        assert h > h1 > 0  # 3 rows + title vs 1 row
        assert ir._render_card_grid({}, X, Y, W, dark) == ("", 0.0)

    def test_pill_list(self, dark):
        items = [{"label": "Fast", "sub": "p95 < 1s"}, {"label": "Safe"}, {"label": "Cheap", "sub": "$"}]
        svg, h = ir._render_pill_list({"title": "Values", "items": items}, X, Y, W, dark)
        assert ">Fast<" in svg and ">Safe<" in svg and "p95 &lt; 1s" in svg
        assert h > 52
        assert ir._render_pill_list({}, X, Y, W, dark) == ("", 0.0)

    def test_wheel_weighted_and_equal(self, dark):
        data = [{"label": "Eng", "value": 60, "color": "#0A0B0C"}, {"label": "Ops", "value": 30}, {"label": "GTM"}]
        svg, h = ir._render_wheel({"title": "Budget", "center_label": "Total", "data": data}, X, Y, W, dark)
        assert ">Eng<" in svg and ">Ops<" in svg and "Total" in svg
        assert 'fill="#0A0B0C"' in svg
        svg_eq, h_eq = ir._render_wheel({"equal": True, "data": data}, X, Y, W, dark)
        assert ">GTM<" in svg_eq
        assert h - h_eq == 52  # only the title block differs
        assert ir._render_wheel({}, X, Y, W, dark) == ("", 0.0)


class TestAssessmentScorecardCertificate:
    def test_defaults_to_needs_review_and_normalises_loose_inputs(self, dark):
        section = {
            "title": "Readiness Review",
            "score": "72",
            "recommendation": "Rotate the keys",
            "footer": "Reviewed by the platform team",
            "risk_items": ["not-a-dict", {"label": "Access control", "score": 4.0, "status": "High"}],
            "key_insights": ["Plain insight", {"label": "Dict insight", "body": "details"}],
        }
        svg, h = ir._render_assessment_scorecard(section, X, Y, W, dark)
        assert h > 0
        for text in ("Readiness Review", "Needs Review", "Assessment Summary", "Access control"):
            assert text in svg, text
        for text in ("Plain insight", "Dict insight", "Rotate the keys"):
            assert text in svg, text
        assert "not-a-dict" not in svg
        assert "#F18675" in svg  # "High" status colour applied to the risk item

    def test_delta_becomes_risk_label_and_summary_stats(self, light):
        section = {
            "title": "Quarterly Posture",
            "score": 55,
            "delta": "+8 pts",
            "delta_caption": "vs last quarter",
            "delta_label": "Movement",
            "percentile_value": "81st",
            "percentile_label": "Peer Rank",
        }
        svg, h = ir._render_assessment_scorecard(section, X, Y, W, light)
        assert h > 0
        for text in ("+8 pts", "Movement", "Peer Rank", "81st"):
            assert text in svg, text
        assert "Needs Review" not in svg

    def test_status_is_used_as_risk_label(self, dark):
        svg, _ = ir._render_assessment_scorecard({"score": 10, "status": "Steady"}, X, Y, W, dark)
        assert "Steady" in svg
        assert "Needs Review" not in svg


class TestShowcaseAndRender:
    def test_showcase_dashboard_empty(self, dark):
        assert ir._render_showcase_dashboard({}, X, Y, W, dark) == ("", 0.0)

    def test_showcase_dashboard_skips_unknown_variants(self, dark):
        svg, h = ir._render_showcase_dashboard({"cards": [{"variant": "nope"}, {}]}, X, Y, W, dark)
        assert svg == ""
        assert h == 688.0 + 468.0 + 322.0 + 32.0

    def test_render_skips_unknown_section_types_and_sizes_canvas(self):
        svg = ir.render_infographic(
            {
                "title": "Weekly & Report",
                "subtitle": "All the numbers",
                "date": "Dec 2026",
                "width": 700,
                "sections": [
                    {"type": "not_a_type"},
                    {"type": "divider", "label": "Section"},
                    {"type": "bar_chart", "data": []},
                ],
            }
        )
        assert svg.startswith('<svg xmlns="http://www.w3.org/2000/svg" width="700"')
        assert svg.rstrip().endswith("</svg>")
        assert "Weekly &amp; Report" in svg
        assert "All the numbers" in svg and "Dec 2026" in svg
        assert ">Section<" in svg

    def test_render_hide_header_omits_title(self):
        svg = ir.render_infographic({"title": "Hidden Title", "hide_header": True, "sections": [{"type": "divider"}]})
        assert "Hidden Title" not in svg
        # 10 (no header) + 36 divider + 36 gap + 28 pad
        assert 'height="110"' in svg

    @pytest.mark.parametrize("theme", ["aurora", "midnight", "carbon", "sunset", "emerald", "daylight"])
    def test_render_every_section_type_in_every_preset(self, theme):
        sections = [
            {"type": "kpi_row", "items": [{"label": "KPI-One", "value": 1, "change": "+1", "trend": "up"}]},
            {"type": "bar_chart", "title": "Bars", "data": [{"label": "BarLabel", "value": 3}]},
            {"type": "donut", "data": [{"label": "DonutLabel", "value": 3}]},
            {"type": "stories", "items": [{"headline": "StoryHead", "body": "b"}]},
            {"type": "heatmap", "data": [[1, 2, 3]]},
            {"type": "text", "content": "TextBlockContent"},
            {"type": "process_flow", "items": [{"title": "FlowStep", "body": "b"}]},
            {"type": "staircase", "items": [{"label": "StairLabel", "value": 2}]},
            {"type": "pyramid", "items": [{"label": "PyramidLabel"}]},
            {"type": "snake_path", "items": [{"label": "SnakeLabel"}]},
            {"type": "bubble_chain", "items": [{"label": "BubbleLabel", "value": 2}]},
            {"type": "timeline", "items": [{"label": "TimeLabel", "date": "Q1"}]},
            {"type": "venn", "items": [{"label": "VennA"}, {"label": "VennB"}]},
            {"type": "comparison", "left": {"label": "CmpL", "items": ["x"]}, "right": {"label": "CmpR", "items": []}},
            {"type": "swot", "quadrants": [{"label": "SwotS", "items": ["i"]}]},
            {"type": "matrix_2x2", "cells": [{"label": "CellA", "body": "b"}]},
            {"type": "quadrant_circle", "quadrants": [{"label": "QuadA", "value": 1}]},
            {"type": "card_grid", "items": [{"title": "GridCard", "body": "b"}]},
            {"type": "pill_list", "items": [{"label": "PillLabel"}]},
            {"type": "wheel", "data": [{"label": "WheelLabel", "value": 1}]},
        ]
        svg = ir.render_infographic(
            {"title": "All", "subtitle": "Sub", "date": "Today", "theme": theme, "sections": sections}
        )
        for marker in (
            "KPI-One",
            "BarLabel",
            "DonutLabel",
            "StoryHead",
            "TextBlockContent",
            "FlowStep",
            "StairLabel",
            "PyramidLabel",
            "SnakeLabel",
            "BubbleLabel",
            "TimeLabel",
            "VennA",
            "CmpL",
            "SwotS",
            "CellA",
            "QuadA",
            "GridCard",
            "PillLabel",
            "WheelLabel",
        ):
            assert marker in svg, marker
        assert f'fill="{ir.PRESETS[theme]["bg"]}"' in svg
