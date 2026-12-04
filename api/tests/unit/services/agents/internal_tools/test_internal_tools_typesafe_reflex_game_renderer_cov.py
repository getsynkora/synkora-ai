"""Unit tests for the TypeSafe reflex game HTML renderer."""

from src.services.agents.internal_tools.typesafe_reflex_game_renderer import (
    _esc,
    _safe_json,
    render_reflex_game_html,
)


def test_helpers():
    assert _esc("<x>") == "&lt;x&gt;"
    assert _safe_json(["</script>"]) == '["<\\/script>"]'


def test_render_reflex_game_html_with_choice_question():
    spec = {
        "title": "Ick <or> No",
        "description": "Guess & win",
        "theme_emoji": "😬",
        "scenarios": ["one</script>", "two"],
        "guess_question": {"type": "choice", "question": "Which?", "options": ["a", "b"]},
        "yes_label": "Ick",
        "no_label": "Fine",
        "round_seconds": 9,
    }
    html = render_reflex_game_html("pid", spec, "https://api.example.com")

    assert "<title>Ick &lt;or&gt; No</title>" in html
    assert "Guess &amp; win" in html
    assert '<div class="emoji">😬</div>' in html
    assert '"https://api.example.com/api/v1/public/typesafe-playground/pid/reflex-evaluate"' in html
    assert 'var SCENARIOS = ["one<\\/script>", "two"];' in html
    assert 'var GUESS_TYPE = "choice";' in html
    assert 'var GUESS_OPTIONS = ["a", "b"];' in html
    assert 'var YES_LABEL = "Ick";' in html
    assert 'var NO_LABEL = "Fine";' in html
    assert "var ROUND_SECONDS = 9;" in html


def test_render_reflex_game_html_defaults():
    spec = {
        "title": "T",
        "description": "D",
        "scenarios": ["s"],
        "guess_question": {"question": "Is it?"},
    }
    html = render_reflex_game_html("pid", spec, "http://x")

    assert '<div class="emoji">⚡</div>' in html
    assert 'var GUESS_TYPE = "noul";' in html
    assert "var GUESS_OPTIONS = [];" in html
    assert 'var YES_LABEL = "Yes";' in html
    assert 'var NO_LABEL = "No";' in html
    assert "var ROUND_SECONDS = 6;" in html
