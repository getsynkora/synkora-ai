"""Coverage-focused unit tests for src/services/slack/formatters.py."""

import pytest

from src.services.slack.formatters import (
    SLACK_MAX_TEXT_LENGTH,
    _apply_emoji_status,
    _auto_emoji_header,
    _chunk_code_block,
    _fmt_number,
    _is_numeric_col,
    _parse_inline_elements,
    _to_rich_text_list,
    chunk_blocks,
    convert_markdown_table_to_slack_blocks,
    create_slack_blocks,
)


class TestAutoEmojiHeader:
    def test_keyword_gets_emoji_prefix(self):
        assert _auto_emoji_header("Executive Summary") == ":bar_chart: "

    def test_first_matching_keyword_wins(self):
        assert _auto_emoji_header("Key Takeaway from the report") == ":bulb: "

    def test_heading_already_starting_with_symbol_is_untouched(self):
        assert _auto_emoji_header(":tada: Summary") == ""

    def test_unknown_heading_has_no_prefix(self):
        assert _auto_emoji_header("Miscellaneous") == ""


class TestParseInlineElements:
    def test_mixed_inline_markup(self):
        elements = _parse_inline_elements("See **bold** and *also* `code` at [docs](https://d.io) now")

        assert elements == [
            {"type": "text", "text": "See "},
            {"type": "text", "text": "bold", "style": {"bold": True}},
            {"type": "text", "text": " and "},
            {"type": "text", "text": "also", "style": {"bold": True}},
            {"type": "text", "text": " "},
            {"type": "text", "text": "code", "style": {"code": True}},
            {"type": "text", "text": " at "},
            {"type": "link", "url": "https://d.io", "text": "docs"},
            {"type": "text", "text": " now"},
        ]

    def test_plain_text_is_single_element(self):
        assert _parse_inline_elements("plain") == [{"type": "text", "text": "plain"}]

    def test_empty_text_still_returns_an_element(self):
        assert _parse_inline_elements("") == [{"type": "text", "text": ""}]


class TestRichTextList:
    def test_strips_markers_and_skips_empty_items(self):
        block = _to_rich_text_list(["- one", "* **two**", "1. three", "   ", "2) four"], "ordered")

        assert block["type"] == "rich_text"
        lst = block["elements"][0]
        assert lst["style"] == "ordered"
        assert lst["indent"] == 0
        texts = [item["elements"][0]["text"] for item in lst["elements"]]
        assert texts == ["one", "two", "three", "four"]
        assert lst["elements"][1]["elements"][0]["style"] == {"bold": True}


class TestNumericHelpers:
    def test_numeric_column_needs_eighty_percent(self):
        assert _is_numeric_col(["1", "$2,000", "3%", "4", "n/a"]) is True
        assert _is_numeric_col(["1", "x", "y"]) is False

    def test_empty_and_dash_cells_are_ignored(self):
        assert _is_numeric_col(["", "—"]) is False
        assert _is_numeric_col(["", "—", "7"]) is True

    @pytest.mark.parametrize(
        ("value", "col", "expected"),
        [
            ("$", "anything", "$"),
            ("12.345", "Growth Rate", "12.3%"),
            ("1000", "Amount", "$1,000"),
            ("0.0000123", "price", "$0.0000123"),
            ("1234.5", "Total Cost", "$1,234.50"),
            ("1234567", "count", "1,234,567"),
            ("0.00012", "qty", "0.00012000"),
            ("1234.567", "qty", "1,234.57"),
            ("3.14", "qty", "3.14"),
            ("abc", "qty", "abc"),
        ],
    )
    def test_fmt_number(self, value, col, expected):
        assert _fmt_number(value, col) == expected

    def test_status_words_get_emoji(self):
        assert _apply_emoji_status("Active") == ":large_green_circle: Active"
        assert _apply_emoji_status("failed: timeout") == ":x: failed: timeout"
        assert _apply_emoji_status("whatever") == "whatever"


class TestTableConversion:
    def test_two_column_table_becomes_fields_with_status_emoji(self):
        table = "| Key | Value |\n|---|---|\n| Status | Completed |\n| ** | ** |\n| Owner | Bob |"

        blocks = convert_markdown_table_to_slack_blocks(table)

        assert blocks == [
            {
                "type": "section",
                "fields": [
                    {"type": "mrkdwn", "text": "*Status*\n:white_check_mark: Completed"},
                    {"type": "mrkdwn", "text": "*Owner*\nBob"},
                ],
            }
        ]

    def test_long_values_are_truncated_and_keyless_rows_dropped(self):
        table = f"Key | Value\n---|---\nBig | {'v' * 400}\n|  | orphan |"

        blocks = convert_markdown_table_to_slack_blocks(table)

        fields = blocks[0]["fields"]
        assert len(fields) == 1
        value = fields[0]["text"].split("\n", 1)[1]
        assert len(value) == 298
        assert value.endswith("…")

    def test_more_than_ten_rows_split_into_sections_with_divider(self):
        rows = "\n".join(f"| k{i} | v{i} |" for i in range(12))

        blocks = convert_markdown_table_to_slack_blocks(f"| K | V |\n|---|---|\n{rows}")

        assert [b["type"] for b in blocks] == ["section", "divider", "section"]
        assert len(blocks[0]["fields"]) == 10
        assert len(blocks[2]["fields"]) == 2

    def test_header_only_table_yields_nothing(self):
        assert convert_markdown_table_to_slack_blocks("| A | B |\n|---|---|") == []
        assert convert_markdown_table_to_slack_blocks("no pipes here") == []

    def test_multi_column_table_is_monospaced_with_formatted_numbers(self):
        table = "| Name | Revenue | Done |\n|---|---|---|\n| Acme | 1234.5 | ✅ |\n| Beta | 20 |  |\n| Short |"

        blocks = convert_markdown_table_to_slack_blocks(table)

        assert len(blocks) == 1
        text = blocks[0]["text"]["text"]
        assert text.startswith("```") and text.endswith("```")
        lines = text.strip("`").split("\n")
        assert lines[0].split() == ["Name", "Revenue", "Done"]
        assert set(lines[1].replace(" ", "")) == {"─"}
        assert lines[2].split() == ["Acme", "$1,234.50", "Yes"]
        # numeric column is right-aligned; empty cells become em-dashes
        assert lines[3] == "Beta         $20  —   "
        assert lines[4].split() == ["Short", "—", "—"]

    def test_oversized_multi_column_table_is_truncated_with_row_count(self):
        rows = "\n".join(f"| row{i} | {'x' * 40} | {'y' * 40} |" for i in range(100))

        blocks = convert_markdown_table_to_slack_blocks(f"| A | B | C |\n|---|---|---|\n{rows}")

        text = blocks[0]["text"]["text"]
        assert len(text) <= SLACK_MAX_TEXT_LENGTH
        last_line = text.strip("`").split("\n")[-1]
        assert last_line.startswith("… ") and last_line.endswith(" more rows")
        shown = len(text.strip("`").split("\n")) - 3
        assert int(last_line.split()[1]) == 100 - shown


class TestChunkCodeBlock:
    def test_short_block_is_single_section(self):
        assert _chunk_code_block("```py\nx = 1\n```") == [
            {"type": "section", "text": {"type": "mrkdwn", "text": "```py\nx = 1\n```"}}
        ]

    def test_unterminated_fence_is_hard_sliced(self):
        text = "```" + "a" * 7000

        blocks = _chunk_code_block(text)

        assert [len(b["text"]["text"]) for b in blocks] == [3000, 3000, 1003]
        assert "".join(b["text"]["text"] for b in blocks) == text

    def test_long_block_is_split_on_lines_and_each_chunk_refenced(self):
        body_lines = [f"line {i:04d} " + "z" * 80 for i in range(100)]
        text = "```mermaid\n" + "\n".join(body_lines) + "\n```"

        blocks = _chunk_code_block(text)

        assert len(blocks) > 1
        recovered: list[str] = []
        for block in blocks:
            chunk = block["text"]["text"]
            assert len(chunk) <= SLACK_MAX_TEXT_LENGTH
            assert chunk.startswith("```mermaid\n") and chunk.endswith("\n```")
            recovered.extend(chunk[len("```mermaid\n") : -len("\n```")].split("\n"))
        assert recovered == body_lines

    def test_single_overlong_line_is_hard_sliced(self):
        long_line = "q" * 7000
        text = f"```\nhead\n{long_line}\ntail\n```"

        blocks = _chunk_code_block(text)

        bodies = [b["text"]["text"][len("```\n") : -len("\n```")] for b in blocks]
        assert bodies[0] == "head"
        assert all(len(b["text"]["text"]) <= SLACK_MAX_TEXT_LENGTH for b in blocks)
        assert "".join(bodies[1:]).replace("\n", "") == long_line + "tail"


class TestCreateSlackBlocks:
    def test_image_markdown_becomes_image_block(self):
        blocks = create_slack_blocks("Intro\n\n![Chart](https://x.io/c.png)\n\n![](https://x.io/d.png)")

        assert blocks[0]["type"] == "section"
        assert blocks[1] == {"type": "image", "image_url": "https://x.io/c.png", "alt_text": "Chart"}
        assert blocks[2] == {"type": "image", "image_url": "https://x.io/d.png", "alt_text": "image"}

    def test_h1_gets_divider_header_and_emoji(self):
        blocks = create_slack_blocks("Some intro\n\n# **Summary** of Q1\n\n## Details")

        assert [b["type"] for b in blocks] == ["section", "divider", "header", "header"]
        assert blocks[2]["text"] == {"type": "plain_text", "text": ":bar_chart: Summary of Q1", "emoji": True}
        assert blocks[3]["text"]["text"] == "Details"

    def test_h3_and_overlong_headings_become_bold_sections(self):
        long_heading = "T" * 160
        blocks = create_slack_blocks(f"### Minor point\n\n# {long_heading}")

        assert blocks[0] == {"type": "section", "text": {"type": "mrkdwn", "text": "*Minor point*"}}
        assert blocks[1] == {"type": "section", "text": {"type": "mrkdwn", "text": f"*{long_heading}*"}}

    def test_bare_sql_is_fenced_and_existing_fences_kept(self):
        blocks = create_slack_blocks("SELECT *\nFROM users\n\n```py\nprint(1)\n```")

        assert blocks[0]["text"]["text"] == "```sql\nSELECT *\nFROM users\n```"
        assert blocks[1]["text"]["text"] == "```py\nprint(1)\n```"

    def test_pure_bullet_and_ordered_lists_become_rich_text(self):
        blocks = create_slack_blocks("- a\n- b\n\n1. one\n2. two")

        assert [b["type"] for b in blocks] == ["rich_text", "rich_text"]
        assert blocks[0]["elements"][0]["style"] == "bullet"
        assert blocks[1]["elements"][0]["style"] == "ordered"
        assert len(blocks[1]["elements"][0]["elements"]) == 2

    def test_intro_followed_by_bullets_is_section_plus_list(self):
        blocks = create_slack_blocks("Here are the **findings**:\n- first\n- second")

        assert blocks[0] == {"type": "section", "text": {"type": "mrkdwn", "text": "Here are the *findings*:"}}
        assert blocks[1]["type"] == "rich_text"
        assert len(blocks[1]["elements"][0]["elements"]) == 2

    def test_bullets_followed_by_text_stay_a_regular_section(self):
        blocks = create_slack_blocks("Intro\n- first\nclosing words")

        assert len(blocks) == 1
        assert blocks[0]["type"] == "section"
        assert "closing words" in blocks[0]["text"]["text"]

    def test_footnote_lines_become_context_blocks(self):
        blocks = create_slack_blocks("Answer is 42.\n\nSource: internal wiki")

        assert blocks[1] == {"type": "context", "elements": [{"type": "mrkdwn", "text": "Source: internal wiki"}]}

    def test_long_text_is_split_on_sentence_boundaries(self):
        sentence = "word " * 99 + "end."
        text = " ".join([sentence] * 12)

        blocks = create_slack_blocks(text)

        assert len(blocks) > 1
        assert all(b["type"] == "section" for b in blocks)
        assert all(len(b["text"]["text"]) <= SLACK_MAX_TEXT_LENGTH for b in blocks)
        assert sum(b["text"]["text"].count("end") for b in blocks) == 12

    def test_unbreakable_long_text_is_hard_sliced(self):
        text = "Start. " + "x" * 7000

        blocks = create_slack_blocks(text)

        assert blocks[0]["text"]["text"] == "Start."
        assert [len(b["text"]["text"]) for b in blocks[1:]] == [3000, 3000, 1000]

    def test_table_is_followed_by_divider_and_trailing_or_duplicate_dividers_removed(self):
        text = "Before\n\n| K | V |\n|---|---|\n| a | b |\n\n---\n\n***\n\nAfter\n\n---"

        blocks = create_slack_blocks(text)

        assert [b["type"] for b in blocks] == ["section", "section", "divider", "section"]
        assert "fields" in blocks[1]
        assert blocks[3]["text"]["text"] == "After"

    def test_blank_input_yields_no_blocks(self):
        assert create_slack_blocks("  \n\n ") == []


class TestChunkBlocks:
    def test_small_payload_is_single_chunk(self):
        blocks = [{"type": "divider"}] * 3
        assert chunk_blocks(blocks) == [blocks]

    def test_splits_on_block_count(self):
        blocks = [{"type": "divider", "block_id": str(i)} for i in range(5)]

        chunks = chunk_blocks(blocks, max_blocks=2)

        assert [len(c) for c in chunks] == [2, 2, 1]
        assert [b for c in chunks for b in c] == blocks

    def test_splits_on_serialized_size(self):
        blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": "x" * 100}} for _ in range(4)]

        chunks = chunk_blocks(blocks, max_chars=350)

        assert [len(c) for c in chunks] == [2, 2]
