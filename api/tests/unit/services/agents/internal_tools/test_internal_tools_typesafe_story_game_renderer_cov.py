"""Unit tests for the TypeSafe story game HTML renderer."""

from src.services.agents.internal_tools.typesafe_story_game_renderer import (
    MAX_STORY_MESSAGE_LEN,
    _esc,
    _safe_json,
    render_story_game_html,
)


def test_helpers():
    assert _esc("a&b") == "a&amp;b"
    assert _safe_json("</x") == '"<\\/x"'
    assert MAX_STORY_MESSAGE_LEN == 500


def test_render_story_game_html_custom_values():
    spec = {
        "title": "Talk <Out>",
        "description": "Stay & calm",
        "theme_emoji": "🚓",
        "scenario_intro": "An officer <approaches>.",
        "input_label": "What do you say?",
        "meter_label": "Trust & Calm",
        "meter_start": 40,
        "success_threshold": 90,
        "failure_threshold": 10,
        "max_turns": 5,
    }
    html = render_story_game_html("pid", spec, "https://api.example.com")

    assert "<title>Talk &lt;Out&gt;</title>" in html
    assert "Stay &amp; calm" in html
    assert "An officer &lt;approaches&gt;." in html
    assert "<span>Trust &amp; Calm</span>" in html
    assert '<b id="meterNum">40</b>' in html
    assert "Lose at 10 · Win at 90" in html
    assert 'style="left:10%"' in html
    assert 'style="left:90%"' in html
    assert "/ 5</div>" in html
    assert '<div class="emoji">🚓</div>' in html
    assert '"https://api.example.com/api/v1/public/typesafe-playground/pid/story-evaluate"' in html
    assert "var METER_START = 40;" in html
    assert "var SUCCESS_THRESHOLD = 90;" in html
    assert "var FAILURE_THRESHOLD = 10;" in html


def test_render_story_game_html_defaults():
    spec = {
        "title": "T",
        "description": "D",
        "scenario_intro": "I",
        "input_label": "L",
        "meter_label": "M",
    }
    html = render_story_game_html("pid", spec, "http://x")

    assert '<div class="emoji">🎭</div>' in html
    assert "var METER_START = 50;" in html
    assert "Lose at 15 · Win at 85" in html
    assert "/ 8</div>" in html
