"""Unit tests for the markdown -> Telegram HTML converter."""

from __future__ import annotations

from src.services.telegram.markdown_utils import (
    MAX_MESSAGE_LENGTH,
    _inline_to_html,
    _parse_cells,
    _table_to_pre,
    md_to_telegram_html,
    split_html_message,
)


class TestMdToTelegramHtml:
    def test_empty_input_returns_empty_string(self):
        assert md_to_telegram_html("") == ""
        assert md_to_telegram_html(None) == ""

    def test_fenced_code_block_with_language_is_escaped(self):
        text = "```python\nif a < b:\n    print('x')\n```"
        assert md_to_telegram_html(text) == (
            '<pre><code class="language-python">if a &lt; b:\n    print(&#x27;x&#x27;)</code></pre>'
        )

    def test_fenced_code_block_without_language(self):
        assert md_to_telegram_html("```\n<b>raw</b>\n```") == "<pre>&lt;b&gt;raw&lt;/b&gt;</pre>"

    def test_unterminated_code_block_consumes_rest(self):
        assert md_to_telegram_html("```\nline one\nline two") == "<pre>line one\nline two</pre>"

    def test_table_rendered_as_pre(self):
        text = "| Name | Qty |\n|------|-----|\n| apple | 3 |\n| kiwi | 12 |\nafter"
        result = md_to_telegram_html(text)
        assert result == ("<pre>Name  | Qty\n------+----\napple | 3  \nkiwi  | 12 </pre>\nafter")

    def test_headings_become_bold(self):
        assert md_to_telegram_html("# Title\n### Sub *part*") == "<b>Title</b>\n<b>Sub <i>part</i></b>"

    def test_blockquote_lines_are_grouped(self):
        assert md_to_telegram_html("> first **b**\n>second\nplain") == (
            "<blockquote>first <b>b</b>\nsecond</blockquote>\nplain"
        )

    def test_unordered_list(self):
        assert md_to_telegram_html("- one\n* two\n+ `three`") == "• one\n• two\n• <code>three</code>"

    def test_ordered_list_is_renumbered(self):
        assert md_to_telegram_html("3. a\n7. b\n9. c") == "1. a\n2. b\n3. c"

    def test_horizontal_rule(self):
        assert md_to_telegram_html("above\n\n---\n\nbelow") == "above\n\n──────────────────\n\nbelow"

    def test_blank_line_runs_collapse_and_result_is_stripped(self):
        assert md_to_telegram_html("\n\none\n\n\n\ntwo\n\n") == "one\n\ntwo"

    def test_paragraph_lines_joined_with_space(self):
        assert md_to_telegram_html("hello\nworld & co") == "hello world &amp; co"

    def test_paragraph_stops_at_block_starts(self):
        text = "intro\n# Head\ntext\n- item\nmore\n1. num\nagain\n> quote\nlast\n```\ncode\n```"
        assert md_to_telegram_html(text) == (
            "intro\n<b>Head</b>\ntext\n• item\nmore\n1. num\nagain\n<blockquote>quote</blockquote>\nlast\n<pre>code</pre>"
        )


class TestSplitHtmlMessage:
    def test_short_message_returned_unchanged(self):
        assert split_html_message("hello") == ["hello"]
        assert MAX_MESSAGE_LENGTH == 4096

    def test_splits_on_line_boundaries(self):
        parts = split_html_message("aaaa\nbbbb\ncccc", limit=9)
        assert parts == ["aaaa\nbbbb", "cccc"]
        assert all(len(p) <= 9 for p in parts)

    def test_hard_splits_oversized_block(self):
        parts = split_html_message("ab\n" + "x" * 25 + "\nend", limit=10)
        assert parts == ["ab", "x" * 10, "x" * 10, "xxxxx\nend"]

    def test_trailing_blank_chunk_is_dropped(self):
        parts = split_html_message("x" * 10 + "\n   ", limit=10)
        assert parts == ["x" * 10]


class TestHelpers:
    def test_parse_cells_strips_outer_pipes(self):
        assert _parse_cells("| a | b |") == ["a", "b"]
        assert _parse_cells("a | b") == ["a", "b"]
        assert _parse_cells("| a |  | c |") == ["a", "", "c"]

    def test_table_to_pre_pads_missing_cells_and_ignores_extras(self):
        result = _table_to_pre(["A", "B"], [["long"], ["x", "y", "extra"]])
        assert result == "<pre>A    | B\n-----+--\nlong |  \nx    | y</pre>"

    def test_table_to_pre_escapes_html(self):
        assert _table_to_pre(["<h>"], [["a&b"]]) == "<pre>&lt;h&gt;\n---\na&amp;b</pre>"

    def test_inline_empty(self):
        assert _inline_to_html("") == ""

    def test_inline_code_is_protected_from_formatting(self):
        assert _inline_to_html("use `a*b*c <x>` now") == "use <code>a*b*c &lt;x&gt;</code> now"

    def test_inline_image_with_http_source_becomes_link(self):
        assert _inline_to_html("![logo](https://x.io/a.png?a=1&b=2)") == (
            '<a href="https://x.io/a.png?a=1&amp;b=2">logo</a>'
        )

    def test_inline_image_without_alt_uses_default_label(self):
        assert _inline_to_html("![](http://x.io/a.png)") == '<a href="http://x.io/a.png">image</a>'

    def test_inline_image_with_unsafe_source_keeps_only_alt(self):
        assert _inline_to_html("![a<b](data:image/png;base64,xx)") == "a&lt;b"
        assert _inline_to_html("x ![](file:///etc/passwd) y") == "x  y"

    def test_inline_links_safe_protocols(self):
        assert _inline_to_html("[site](https://a.b)") == '<a href="https://a.b">site</a>'
        assert _inline_to_html("[mail](mailto:a@b.c)") == '<a href="mailto:a@b.c">mail</a>'
        assert _inline_to_html("[rel](/docs)") == '<a href="/docs">rel</a>'

    def test_inline_link_with_unsafe_protocol_keeps_only_label(self):
        assert _inline_to_html("[click <me>](javascript:alert(1))") == "click &lt;me&gt;)"

    def test_inline_bold_italic_strike(self):
        assert _inline_to_html("**b** __u__ *i* _j_ ~~s~~") == "<b>b</b> <b>u</b> <i>i</i> <i>j</i> <s>s</s>"

    def test_inline_plain_text_is_escaped(self):
        assert _inline_to_html("1 < 2 & 3 > 2") == "1 &lt; 2 &amp; 3 &gt; 2"
