"""Unit tests for HTML input sanitisation helpers."""

from src.services.security.input_sanitizer import (
    html_escape_string,
    sanitize_dict_values,
    sanitize_html_string,
    sanitize_list_values,
    sanitize_suggestion_prompts,
)


def test_sanitize_html_string_passes_through_empty_and_non_strings():
    assert sanitize_html_string("") == ""
    assert sanitize_html_string(None) is None
    assert sanitize_html_string(42) == 42


def test_sanitize_html_string_strips_scripts_handlers_and_protocols():
    assert sanitize_html_string("Hi<script>alert(1)</script> there") == "Hi there"
    assert "onclick" not in sanitize_html_string('<b onclick="x()">bold</b>')
    assert "javascript" not in sanitize_html_string('<a href="javascript:alert(1)">x</a>')
    assert sanitize_html_string("plain text") == "plain text"


def test_sanitize_dict_values_non_dict_is_returned_unchanged():
    assert sanitize_dict_values("text") == "text"
    assert sanitize_dict_values(None) is None


def test_sanitize_dict_values_recurses_and_keeps_other_types():
    data = {
        "title": "A<script>x</script>",
        "nested": {"title": "B<script>y</script>", "count": 3},
        "items": ["C<script>z</script>", {"title": "D<script>w</script>"}, ["E<script>v</script>", 5], 7],
        "flag": True,
    }
    assert sanitize_dict_values(data) == {
        "title": "A",
        "nested": {"title": "B", "count": 3},
        "items": ["C", {"title": "D"}, ["E", 5], 7],
        "flag": True,
    }


def test_sanitize_dict_values_only_listed_keys():
    data = {"title": "A<script>x</script>", "raw": "B<script>y</script>", "child": {"raw": "<script>1</script>k"}}
    result = sanitize_dict_values(data, ["title"])
    assert result["title"] == "A"
    assert result["raw"] == "B<script>y</script>"
    assert result["child"] == {"raw": "<script>1</script>k"}


def test_sanitize_list_values_non_list_is_returned_unchanged():
    assert sanitize_list_values("text") == "text"
    assert sanitize_list_values({"a": 1}) == {"a": 1}


def test_sanitize_suggestion_prompts():
    assert sanitize_suggestion_prompts(None) == []
    assert sanitize_suggestion_prompts([]) == []
    prompts = [{"title": "T<script>x</script>", "prompt": "<iframe src='x'></iframe>Ask", "id": "<script>k</script>"}]
    result = sanitize_suggestion_prompts(prompts)
    assert result[0]["title"] == "T"
    assert result[0]["prompt"] == "Ask"
    assert result[0]["id"] == "<script>k</script>"


def test_html_escape_string():
    assert html_escape_string("") == ""
    assert html_escape_string(None) is None
    assert html_escape_string(5) == 5
    assert (
        html_escape_string("<a href=\"x\">'q' & co</a>")
        == "&lt;a href=&quot;x&quot;&gt;&#x27;q&#x27; &amp; co&lt;/a&gt;"
    )
