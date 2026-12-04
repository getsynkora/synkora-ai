"""Unit tests for src/services/share_card_service.py."""

from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from PIL import Image, ImageFont

from src.services import share_card_service as scs


class FakeDraw:
    """Deterministic stand-in for ImageDraw: every character is 10px wide."""

    def textlength(self, text, font=None):
        return len(text) * 10


FONT = object()


# ---------------------------------------------------------------------------
# Font loading
# ---------------------------------------------------------------------------


class TestLoadFont:
    def test_returns_first_loadable_candidate(self, monkeypatch):
        sentinel = object()
        calls = []

        def fake_truetype(path, size):
            calls.append((path, size))
            if path.endswith("missing.ttf"):
                raise OSError("no font")
            return sentinel

        monkeypatch.setattr(scs.ImageFont, "truetype", fake_truetype)

        font = scs._load_font(21, [Path("/x/missing.ttf"), Path("/x/ok.ttf"), Path("/x/never.ttf")])

        assert font is sentinel
        assert calls == [("/x/missing.ttf", 21), ("/x/ok.ttf", 21)]

    def test_falls_back_to_default_when_nothing_loads(self, monkeypatch):
        default = object()
        monkeypatch.setattr(scs.ImageFont, "truetype", MagicMock(side_effect=OSError("nope")))
        monkeypatch.setattr(scs.ImageFont, "load_default", lambda: default)

        assert scs._load_font(12, [Path("/x/a.ttf")]) is default

    def test_uses_regular_candidates_by_default(self, monkeypatch):
        seen = []

        def fake_truetype(path, size):
            seen.append(path)
            return "font"

        monkeypatch.setattr(scs.ImageFont, "truetype", fake_truetype)

        assert scs._load_font(10) == "font"
        assert seen == [str(scs._REGULAR_CANDIDATES[0])]

    def test_bold_and_display_use_their_candidate_lists(self, monkeypatch):
        seen = []

        def fake_load(size, candidates=None):
            seen.append((size, candidates))
            return "f"

        monkeypatch.setattr(scs, "_load_font", fake_load)

        assert scs._load_bold(30) == "f"
        assert scs._load_display(40) == "f"
        assert seen == [(30, scs._BOLD_CANDIDATES), (40, scs._DISPLAY_CANDIDATES)]


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------


class TestTextHelpers:
    def test_normalize_collapses_whitespace(self):
        assert scs._normalize_text("  a \n\t b   c ") == "a b c"

    def test_truncate_short_value_unchanged(self):
        assert scs._truncate("hello   world", 20) == "hello world"

    def test_truncate_long_value_gets_ellipsis(self):
        result = scs._truncate("abcdefghij klmnop", 11)
        assert result == "abcdefghij…"
        assert len(result) <= 11

    @pytest.mark.parametrize(
        ("content", "expected"),
        [
            ("You show a Growth Mindset overall", "Growth mindset"),
            ("this is a MIXED mindset", "Mixed mindset"),
            ("a fixed mindset pattern", "Fixed mindset"),
            ("nothing to see", None),
        ],
    )
    def test_extract_classification(self, content, expected):
        assert scs._extract_classification(content) == expected

    @pytest.mark.parametrize(
        ("content", "expected"),
        [
            ("Score: 72%", 72),
            ("You got 85 / 100 today", 85),
            ("crazy 150% effort", 100),
            ("Overall score: 0.62 / 1.00", 62),
            ("Overall Score — 1 / 1", 100),
            ("no numbers here", None),
        ],
    )
    def test_extract_score_percent(self, content, expected):
        assert scs._extract_score_percent(content) == expected


class TestExtractSectionBullets:
    CONTENT = (
        "### Strongest Growth-Pattern Signals\n"
        "- **Q1** — I love *feedback*\n"
        "- plain bullet\n"
        "not a bullet\n"
        "- **\n"
        "\n---\n"
        "### Strongest Fixed-Pattern Signals\n"
        "- avoids hard things\n"
    )

    def test_extracts_and_cleans_bullets(self):
        assert scs._extract_section_bullets(self.CONTENT, r"Strongest Growth-Pattern Signals") == [
            "I love feedback",
            "plain bullet",
        ]

    def test_second_section_runs_to_end(self):
        assert scs._extract_section_bullets(self.CONTENT, r"Strongest Fixed-Pattern Signals") == ["avoids hard things"]

    def test_missing_heading_returns_empty(self):
        assert scs._extract_section_bullets("nothing", r"Strongest Growth-Pattern Signals") == []

    def test_long_bullet_is_truncated(self):
        content = "Signals\n- " + "word " * 40
        (bullet,) = scs._extract_section_bullets(content, r"Signals")
        assert len(bullet) == 90
        assert bullet.endswith("…")


class TestInferDomain:
    def test_coding(self):
        assert scs._infer_domain("Software help", None, []) == "Coding"

    def test_leadership_from_agent_name(self):
        assert scs._infer_domain(None, "Leadership Coach", []) == "Leadership"

    def test_career_from_recent_messages(self):
        messages = [{"content": "I want a promotion"}]
        assert scs._infer_domain(None, None, messages) == "Career"

    def test_only_last_four_messages_considered(self):
        messages = [{"content": "programming"}] + [{"content": "hello"}] * 4
        assert scs._infer_domain(None, None, messages) == "Mindset"

    def test_default(self):
        assert scs._infer_domain(None, None, [{}]) == "Mindset"


# ---------------------------------------------------------------------------
# extract_share_card_data
# ---------------------------------------------------------------------------


class TestExtractShareCardData:
    def test_uses_structured_metadata_with_fractional_score(self):
        messages = [
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": "ignored 10%",
                "metadata": {
                    "mindset_result": {
                        "classification": "Growth mindset",
                        "score": 0.82,
                        "headline": "Custom headline",
                        "insight": "Custom insight",
                        "strengths": ["s1", "s2", "s3"],
                        "growth_edges": ["g1"],
                        "domain": "Coding",
                    }
                },
            },
        ]

        card = scs.extract_share_card_data("conv", "agent", messages)

        assert card == {
            "classification": "Growth mindset",
            "score_percent": 82,
            "headline": "Custom headline",
            "insight": "Custom insight",
            "strength": "s1",
            "growth_edge": "g1",
            "domain": "Coding",
            "tone": "growth",
        }

    def test_integer_score_percent_takes_precedence(self):
        messages = [
            {"role": "ASSISTANT", "content": "", "metadata": {"mindset_result": {"score_percent": 67, "score": 0.1}}}
        ]
        assert scs.extract_share_card_data(None, None, messages)["score_percent"] == 67

    def test_string_score_is_parsed(self):
        messages = [{"role": "assistant", "content": "", "metadata": {"mindset_result": {"score": "71%"}}}]
        assert scs.extract_share_card_data(None, None, messages)["score_percent"] == 71

    def test_score_is_clamped(self):
        messages = [{"role": "assistant", "content": "", "metadata": {"mindset_result": {"score": 250}}}]
        assert scs.extract_share_card_data(None, None, messages)["score_percent"] == 100

    def test_growth_defaults_from_content(self):
        content = (
            "You have a growth mindset. Result 90/100\n"
            "## Strongest Growth-Pattern Signals\n- **A** — seeks feedback\n"
            "## Strongest Fixed-Pattern Signals\n- avoids risk\n"
        )
        card = scs.extract_share_card_data("Chat", "Career coach", [{"role": "assistant", "content": content}])

        assert card["classification"] == "Growth mindset"
        assert card["tone"] == "growth"
        assert card["score_percent"] == 90
        assert card["domain"] == "Career"
        assert card["headline"] == "Growth is already your default in career."
        assert card["insight"].startswith("You already treat challenge in career")
        assert card["strength"] == "seeks feedback"
        assert card["growth_edge"] == "avoids risk"

    def test_fixed_defaults(self):
        messages = [{"role": "assistant", "content": "A fixed mindset. 20%", "metadata": "not-a-dict"}]
        card = scs.extract_share_card_data("Team leadership", None, messages)

        assert card["tone"] == "fixed"
        assert card["score_percent"] == 20
        assert card["domain"] == "Leadership"
        assert card["headline"] == "Your default in leadership is protection before progress."
        assert card["insight"] == "Right now, pressure in leadership makes self-protection louder than learning."

    def test_mixed_defaults_when_no_assistant_message(self):
        card = scs.extract_share_card_data(None, None, [{"role": "user", "content": "hello"}])

        assert card["classification"] == "Mixed mindset"
        assert card["tone"] == "mixed"
        assert card["score_percent"] == 44
        assert card["domain"] == "Mindset"
        assert card["headline"] == "You are closer to growth than you think in mindset."
        assert card["insight"].startswith("Pressure can still pull you back")
        assert card["strength"] == "Belief that practice, feedback, and persistence can improve capability."
        assert card["growth_edge"] == "Recover with a better strategy after setbacks."

    def test_long_fields_are_truncated(self):
        result = {
            "classification": "Growth mindset " + "x" * 50,
            "headline": "h" * 300,
            "insight": "i" * 300,
            "strengths": ["s" * 300],
            "growth_edges": ["g" * 300],
            "domain": "d" * 100,
            "score": 50,
        }
        card = scs.extract_share_card_data(
            None, None, [{"role": "assistant", "content": "", "metadata": {"mindset_result": result}}]
        )

        assert len(card["classification"]) == 32
        assert len(card["headline"]) == 112
        assert len(card["insight"]) == 220
        assert len(card["strength"]) == 168
        assert len(card["growth_edge"]) == 168
        assert len(card["domain"]) == 24


# ---------------------------------------------------------------------------
# Wrapping
# ---------------------------------------------------------------------------


class TestWrapText:
    def test_wraps_on_width(self):
        assert scs._wrap_text(FakeDraw(), "aaa bbb ccc", FONT, 70) == ["aaa bbb", "ccc"]

    def test_empty_text(self):
        assert scs._wrap_text(FakeDraw(), "", FONT, 70) == []

    def test_single_overlong_word_kept_whole(self):
        assert scs._wrap_text(FakeDraw(), "abcdefghijkl x", FONT, 50) == ["abcdefghijkl", "x"]


class TestWrapTextClamped:
    def test_fits_without_ellipsis(self):
        assert scs._wrap_text_clamped(FakeDraw(), "aaa bbb ccc", FONT, 70, 2) == ["aaa bbb", "ccc"]

    def test_overflow_adds_ellipsis_to_last_line(self):
        lines = scs._wrap_text_clamped(FakeDraw(), "aaa bbb ccc ddd eee", FONT, 80, 2)
        assert lines == ["aaa bbb", "ccc ddd…"]

    def test_last_line_trimmed_until_ellipsis_fits(self):
        assert scs._wrap_text_clamped(FakeDraw(), "abcde fghij klmno", FONT, 50, 1) == ["abcd…"]

    def test_trailing_punctuation_stripped_before_ellipsis(self):
        assert scs._wrap_text_clamped(FakeDraw(), "abc, defgh ijk", FONT, 50, 1) == ["abc…"]

    def test_line_reduced_to_bare_ellipsis(self):
        assert scs._wrap_text_clamped(FakeDraw(), "ab cd", FONT, 5, 1) == ["…"]

    def test_zero_max_lines_returns_empty(self):
        assert scs._wrap_text_clamped(FakeDraw(), "aaa bbb", FONT, 70, 0) == []

    def test_empty_text(self):
        assert scs._wrap_text_clamped(FakeDraw(), "", FONT, 70, 2) == []


# ---------------------------------------------------------------------------
# Drawing primitives
# ---------------------------------------------------------------------------


class TestDrawingPrimitives:
    def test_gradient_rect_interpolates_top_to_bottom(self):
        image = Image.new("RGBA", (20, 20), (0, 0, 0, 255))

        scs._draw_gradient_rect(image, (5, 5, 15, 15), (255, 0, 0), (0, 0, 255))

        assert image.getpixel((10, 5)) == (255, 0, 0, 255)
        assert image.getpixel((10, 14)) == (0, 0, 255, 255)
        # Outside the box nothing changes
        assert image.getpixel((1, 1)) == (0, 0, 0, 255)
        assert image.getpixel((16, 16)) == (0, 0, 0, 255)

    def test_gradient_rect_with_radius_masks_corners(self):
        image = Image.new("RGBA", (40, 40), (0, 0, 0, 255))

        scs._draw_gradient_rect(image, (0, 0, 40, 40), (255, 255, 255), (255, 255, 255), radius=12)

        assert image.getpixel((0, 0)) == (0, 0, 0, 255)  # rounded corner left untouched
        assert image.getpixel((20, 20)) == (255, 255, 255, 255)

    def test_shadow_darkens_region_under_box(self):
        image = Image.new("RGBA", (80, 80), (255, 255, 255, 255))

        scs._draw_shadow(image, (20, 20, 60, 60), 4, (0, 0, 0, 255), blur=2, offset=(0, 0))

        assert image.getpixel((40, 40))[:3] == (0, 0, 0)
        assert image.getpixel((2, 2)) == (255, 255, 255, 255)


# ---------------------------------------------------------------------------
# render_share_card_png
# ---------------------------------------------------------------------------


def _card(tone: str, score: int = 62) -> dict:
    return {
        "classification": f"{tone.title()} mindset",
        "score_percent": score,
        "headline": "You are closer to growth than you think in coding and it shows in " + "many ways " * 20,
        "insight": "Pressure can still pull you back toward comfort.",
        "strength": "Belief that practice, feedback, and persistence can improve capability. " * 4,
        "growth_edge": "Recover with a better strategy after setbacks.",
        "domain": "Coding",
        "tone": tone,
    }


class TestRenderShareCardPng:
    @pytest.fixture(autouse=True)
    def _default_font(self, monkeypatch):
        # Keep rendering independent of which font files exist on the machine.
        default = ImageFont.load_default()
        monkeypatch.setattr(scs, "_load_font", lambda size, candidates=None: default)

    @staticmethod
    def _open(data: bytes) -> Image.Image:
        assert data[:8] == b"\x89PNG\r\n\x1a\n"
        return Image.open(BytesIO(data))

    def test_renders_png_with_expected_dimensions(self):
        image = self._open(scs.render_share_card_png(_card("mixed")))

        assert image.format == "PNG"
        assert image.size == (1200, 630)
        assert image.mode == "RGBA"

    def test_tone_changes_primary_colour(self):
        growth = self._open(scs.render_share_card_png(_card("growth"))).convert("RGBA")
        fixed = self._open(scs.render_share_card_png(_card("fixed"))).convert("RGBA")

        # The score number and classification are drawn in the tone's primary colour
        # (mint for growth, pink for fixed); anti-aliasing means we match by hue, not exact value.
        region = (88, 146, 400, 280)

        def count(image, predicate):
            return sum(n for n, colour in image.crop(region).getcolors(maxcolors=100000) if predicate(colour))

        def is_mint(c):
            return c[0] < 150 and c[1] > 200

        def is_pink(c):
            return c[0] > 200 and c[1] < 150

        assert count(growth, is_mint) > 0
        assert count(growth, is_pink) == 0
        assert count(fixed, is_pink) > 0
        assert count(fixed, is_mint) == 0

    def test_score_moves_gauge_marker(self):
        low = scs.render_share_card_png(_card("mixed", score=0))
        high = scs.render_share_card_png(_card("mixed", score=100))

        assert low != high
        assert self._open(high).size == (1200, 630)
