"""Unit tests for the TypeSafe playground HTML renderer."""

from src.services.agents.internal_tools.typesafe_playground_renderer import (
    MAX_PLAYGROUND_TEXT_LEN,
    _esc,
    _safe_json,
    render_playground_html,
)


def test_esc_escapes_html_and_quotes():
    assert _esc('<b a="1">&') == "&lt;b a=&quot;1&quot;&gt;&amp;"
    assert _esc(42) == "42"


def test_safe_json_neutralizes_script_close():
    assert _safe_json("</script>") == '"<\\/script>"'
    assert _safe_json({"a": 1}) == '{"a": 1}'


def test_render_playground_html_embeds_escaped_fields_and_url():
    spec = {
        "title": "Red <Flag> Checker",
        "description": 'Judge "anything"',
        "input_label": "Paste & go",
        "theme_emoji": "🚩",
    }
    html = render_playground_html("page123", spec, "https://api.example.com")

    assert html.startswith("<!doctype html>")
    assert "<title>Red &lt;Flag&gt; Checker</title>" in html
    assert "<h1>Red &lt;Flag&gt; Checker</h1>" in html
    assert "Judge &quot;anything&quot;" in html
    assert "Paste &amp; go" in html
    assert '<div class="emoji">🚩</div>' in html
    assert '"https://api.example.com/api/v1/public/typesafe-playground/page123/evaluate"' in html
    assert "<Flag>" not in html
    assert MAX_PLAYGROUND_TEXT_LEN == 4000


def test_render_playground_html_default_emoji():
    spec = {"title": "T", "description": "D", "input_label": "L"}
    html = render_playground_html("p", spec, "http://x")
    assert '<div class="emoji">🔮</div>' in html
