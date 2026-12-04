"""Extra unit tests for DocumentGenerationService markdown parsing, tables and URL rewriting.

The flowable classes are replaced with small recording fakes so the tests assert on the parsed
structure and behave the same whether or not another test module has stubbed out reportlab.
"""

from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

import src.services.document_generation_service as dgs

STYLES = {key: key for key in ("h1", "h2", "h3", "body", "bullet", "quote", "code", "table_cell", "table_header")}


class _Flowable:
    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs


class Paragraph(_Flowable):
    @property
    def text(self):
        return self.args[0]

    @property
    def style(self):
        return self.args[1]


class Spacer(_Flowable):
    pass


class Preformatted(_Flowable):
    pass


class HRFlowable(_Flowable):
    pass


class Table(_Flowable):
    style_commands = None

    def setStyle(self, style):  # noqa: N802 - mirrors the reportlab API
        self.style_commands = style


@pytest.fixture
def service(monkeypatch):
    monkeypatch.setattr(dgs, "Paragraph", Paragraph)
    monkeypatch.setattr(dgs, "Spacer", Spacer)
    monkeypatch.setattr(dgs, "Preformatted", Preformatted)
    monkeypatch.setattr(dgs, "HRFlowable", HRFlowable)
    monkeypatch.setattr(dgs, "Table", Table)
    monkeypatch.setattr(dgs, "TableStyle", lambda commands: commands)
    monkeypatch.setattr(dgs, "colors", MagicMock())
    monkeypatch.setattr(dgs, "letter", (612.0, 792.0))
    with patch.object(dgs, "S3StorageService"):
        svc = dgs.DocumentGenerationService(MagicMock(), uuid4())
    svc.storage = MagicMock()
    svc.storage.upload_file.side_effect = lambda file_content, key, content_type: {"key": key}
    svc.storage.generate_presigned_url.return_value = "http://minio:9000/bucket/file?sig=1"
    return svc


def _kinds(elements):
    return [type(e).__name__ for e in elements]


class TestInlineMarkup:
    def test_escapes_xml_and_converts_html_emphasis(self, service):
        result = service._inline_markup("<strong>A & B</strong> <em>it</em> 1 < 2 > 0 <span>x</span>")
        assert result == "<b>A &amp; B</b> <i>it</i> 1  0 x"

    def test_markdown_markers(self, service):
        assert service._inline_markup("**b** *i* `a<b`") == (
            '<b>b</b> <i>i</i> <font name="Courier" fontSize="9">a&lt;b</font>'
        )


class TestBuildTable:
    def test_builds_padded_rows_with_header_style(self, service):
        table = service._build_table_element(["| Name | Qty |", "| **Apple** |"], "cell", "header")

        rows = table.args[0]
        assert [[p.text for p in row] for row in rows] == [["Name", "Qty"], ["<b>Apple</b>", ""]]
        assert [p.style for p in rows[0]] == ["header", "header"]
        assert [p.style for p in rows[1]] == ["cell", "cell"]
        assert table.kwargs == {"colWidths": [234.0, 234.0], "repeatRows": 1}
        assert table.style_commands[1] == ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold")

    def test_no_rows_returns_none(self, service):
        assert service._build_table_element([], "cell", "header") is None


class TestParseMarkdown:
    def test_headings_rule_quote_and_paragraphs(self, service):
        content = "\n".join(
            [
                "# Title",
                "## Section",
                "#### Deep **heading**",
                "---",
                "> quoted",
                "",
                "",
                "first line",
                "second line",
                "# Next",
            ]
        )
        elements = service._parse_markdown_to_elements(content, STYLES)

        paragraphs = [(e.text, e.style) for e in elements if isinstance(e, Paragraph)]
        assert paragraphs == [
            ("Title", "h1"),
            ("Section", "h2"),
            ("Deep <b>heading</b>", "h3"),
            ("<i>quoted</i>", "quote"),
            ("first line second line", "body"),
            ("Next", "h1"),
        ]
        assert _kinds(elements) == [
            "Paragraph",
            "Spacer",
            "Paragraph",
            "Spacer",
            "Paragraph",
            "Spacer",
            "HRFlowable",
            "Spacer",
            "Paragraph",
            "Spacer",  # blank lines add no extra spacer after an existing one
            "Paragraph",
            "Spacer",
            "Paragraph",
            "Spacer",
        ]

    def test_empty_content_yields_no_elements(self, service):
        assert service._parse_markdown_to_elements("", STYLES) == []

    def test_code_block(self, service):
        elements = service._parse_markdown_to_elements("```python\nx = 1\n  y = 2\n```\n```\n```", STYLES)
        assert _kinds(elements) == ["Preformatted", "Spacer"]
        assert elements[0].args == ("x = 1\n  y = 2", "code")

    def test_table_skips_separator_rows(self, service):
        content = "| A | B |\n|---|:-:|\n| 1 | 2 |\nafter"
        elements = service._parse_markdown_to_elements(content, STYLES)

        assert _kinds(elements) == ["Table", "Spacer", "Paragraph", "Spacer"]
        rows = elements[0].args[0]
        assert [[p.text for p in row] for row in rows] == [["A", "B"], ["1", "2"]]
        assert elements[2].text == "after"

    def test_separator_only_table_produces_nothing(self, service):
        assert service._parse_markdown_to_elements("|---|---|", STYLES) == []

    def test_bullet_and_numbered_lists(self, service):
        content = "- one\n* two\n1. first\n12. twelfth\ntail"
        elements = service._parse_markdown_to_elements(content, STYLES)

        assert [(e.text, e.style) for e in elements if isinstance(e, Paragraph)] == [
            ("• one", "bullet"),
            ("• two", "bullet"),
            ("1. first", "bullet"),
            ("12. twelfth", "bullet"),
            ("tail", "body"),
        ]
        assert _kinds(elements) == [
            "Paragraph",
            "Paragraph",
            "Spacer",
            "Paragraph",
            "Paragraph",
            "Spacer",
            "Paragraph",
            "Spacer",
        ]

    @pytest.mark.parametrize("stopper", ["| a |", "```", "- item", "1. item", "> quote", "---", "## head"])
    def test_paragraph_accumulation_stops_at_block_starters(self, service, stopper):
        elements = service._parse_markdown_to_elements(f"alpha\nbeta\n{stopper}", STYLES)
        assert elements[0].text == "alpha beta"
        assert elements[0].style == "body"


class TestPublicEndpointRewrite:
    async def test_pdf_download_url_uses_public_endpoint(self, service, monkeypatch):
        monkeypatch.setenv("AWS_ENDPOINT_URL", "http://minio:9000")
        monkeypatch.setenv("AWS_PUBLIC_ENDPOINT_URL", "https://files.example.com")
        with patch.object(dgs, "SimpleDocTemplate") as doc_cls:
            result = await service.generate_pdf("# Hi\n\ntext", filename="report", title="T")

        assert result["success"] is True
        assert result["download_url"] == "https://files.example.com/bucket/file?sig=1"
        assert result["file_name"] == "report.pdf"
        assert result["file_path"].endswith("/report.pdf")
        built = doc_cls.return_value.build.call_args.args[0]
        assert [e.text for e in built if isinstance(e, Paragraph)][-2:] == ["Hi", "text"]

    async def test_pptx_download_url_uses_public_endpoint(self, service, monkeypatch):
        monkeypatch.setenv("AWS_ENDPOINT_URL", "http://minio:9000")
        monkeypatch.setenv("AWS_PUBLIC_ENDPOINT_URL", "https://files.example.com")
        with patch.object(dgs, "Presentation") as prs_cls, patch.object(dgs, "Inches"), patch.object(dgs, "Pt"):
            result = await service.generate_powerpoint(
                [{"title": "One", "bullet_points": ["a", "b"]}, {"title": "Two", "content": "body"}], filename="deck"
            )

        assert result["success"] is True
        assert result["download_url"] == "https://files.example.com/bucket/file?sig=1"
        assert result["file_name"] == "deck.pptx"
        assert prs_cls.return_value.slides.add_slide.call_count == 3
