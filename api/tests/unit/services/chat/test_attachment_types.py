"""Which files a chat attachment may be: documents and pictures by name AND content, nothing that runs."""

import io
import sys
import zipfile
from unittest.mock import MagicMock, patch
from uuid import uuid4

import docx
import openpyxl
import pytest

import src.services.chat.attachment_service as mod
from src.services.chat.attachment_service import DOCX_TYPE, XLSX_TYPE, AttachmentService, attachment_type
from src.services.security import document_limits
from src.services.security.document_limits import DocumentLimitError, xlsx_text

pytestmark = pytest.mark.unit

PDF = b"%PDF-1.4\n%%EOF"


def _xlsx(rows=(("id", "rider"), (1, "Asha")), title="Trips", extra_part=None, sheets=()) -> bytes:
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = title
    for row in rows:
        sheet.append(list(row))
    for name, more in sheets:
        other = workbook.create_sheet(name)
        for row in more:
            other.append(list(row))
    out = io.BytesIO()
    workbook.save(out)
    if extra_part:
        with zipfile.ZipFile(out, "a") as archive:
            archive.writestr(extra_part, b"x")
    return out.getvalue()


def _docx(extra_part=None) -> bytes:
    document = docx.Document()
    document.add_paragraph("hello")
    out = io.BytesIO()
    document.save(out)
    if extra_part:
        with zipfile.ZipFile(out, "a") as archive:
            archive.writestr(extra_part, b"x")
    return out.getvalue()


@pytest.fixture
def detected(monkeypatch):
    """What the content detector reports; set ``detected.from_buffer.return_value`` per case."""
    fake = MagicMock()
    fake.from_buffer.return_value = "text/plain"
    # only this one entry: replacing the whole module table would un-load whatever a test imports first
    monkeypatch.setitem(sys.modules, "magic", fake)
    return fake


def _type(detected, name, content, reported):
    detected.from_buffer.return_value = reported
    return attachment_type(name, content)


class TestAcceptedFiles:
    @pytest.mark.parametrize(
        ("name", "content", "reported", "expected"),
        [
            ("notes.md", b"# Title\n", "text/plain", "text/markdown"),
            ("NOTES.MD", b"# Title\n", "text/plain", "text/markdown"),
            ("notes.markdown", b"# Title\n", "text/plain", "text/markdown"),
            ("readme.txt", b"hello\n", "text/plain", "text/plain"),
            ("trips.csv", b"a,b\n1,2\n", "text/csv", "text/csv"),
            ("trips.csv", b"a,b\n1,2\n", "application/csv", "text/csv"),
            ("trips.csv", b"a,b\n1,2\n", "text/plain", "text/csv"),
            # the detector guesses a text file's flavour from its first lines; a note is still a note
            ("how-to.md", b"#!/bin/bash\necho hi\n", "text/x-shellscript", "text/markdown"),
            ("snippet.md", b'{"a": 1}', "application/json", "text/markdown"),
            ("report.pdf", PDF, "application/pdf", "application/pdf"),
            ("a.exe.pdf", PDF, "application/pdf", "application/pdf"),
            ("photo.jpg", b"\xff\xd8\xff", "image/jpeg", "image/jpeg"),
            ("photo.JPEG", b"\xff\xd8\xff", "image/jpeg", "image/jpeg"),
            ("shot.png", b"\x89PNG", "image/png", "image/png"),
            ("anim.gif", b"GIF89a", "image/gif", "image/gif"),
            ("pic.webp", b"RIFF", "image/webp", "image/webp"),
        ],
    )
    def test_a_file_whose_name_and_content_agree_is_accepted(self, detected, name, content, reported, expected):
        assert _type(detected, name, content, reported) == expected

    @pytest.mark.parametrize("reported", [XLSX_TYPE, "application/zip", "application/octet-stream"])
    def test_an_excel_workbook_is_accepted(self, detected, reported):
        assert _type(detected, "trips.xlsx", _xlsx(), reported) == XLSX_TYPE

    @pytest.mark.parametrize("reported", [DOCX_TYPE, "application/zip", "application/octet-stream"])
    def test_a_word_document_is_accepted(self, detected, reported):
        assert _type(detected, "letter.docx", _docx(), reported) == DOCX_TYPE


class TestRefusedByName:
    @pytest.mark.parametrize(
        "name",
        [
            "run.exe",
            "run.sh",
            "run.bat",
            "script.py",
            "app.js",
            "page.html",
            "page.htm",
            "logo.svg",
            "data.json",
            "data.xml",
            "style.css",
            "macro.xlsm",
            "macro.docm",
            "old.xls",
            "old.doc",
            "slides.pptx",
            "archive.zip",
            "report.pdf.exe",
            "noextension",
            ".md.",
            "",
        ],
    )
    def test_a_name_that_is_not_an_accepted_kind_is_refused_whatever_the_content(self, detected, name):
        # even when the content is harmless text
        with pytest.raises(ValueError, match="not supported. Supported files: PDF"):
            _type(detected, name, b"hello", "text/plain")
        detected.from_buffer.assert_not_called()


class TestRefusedByContent:
    @pytest.mark.parametrize(
        ("name", "reported"),
        [
            ("notes.md", "application/x-dosexec"),
            ("notes.txt", "application/x-executable"),
            ("notes.md", "application/x-mach-binary"),
            ("trips.csv", "application/octet-stream"),
            ("notes.md", "image/svg+xml"),
            ("notes.md", "application/pdf"),
            ("report.pdf", "text/plain"),
            ("report.pdf", "application/x-dosexec"),
            ("photo.png", "image/svg+xml"),
            ("photo.png", "image/jpeg"),
            ("photo.jpg", "image/png"),
            ("photo.gif", "text/html"),
            ("trips.xlsx", "application/x-dosexec"),
            ("letter.docx", "text/plain"),
        ],
    )
    def test_content_that_is_not_what_the_name_says_is_refused(self, detected, name, reported):
        with pytest.raises(ValueError, match="content is not a"):
            _type(detected, name, b"MZ\x90\x00binary", reported)

    def test_text_with_binary_bytes_is_refused_even_when_reported_as_text(self, detected):
        with pytest.raises(ValueError, match="content is not a .txt"):
            _type(detected, "notes.txt", b"hello\x00world", "text/plain")

    def test_an_empty_file_is_refused(self, detected):
        with pytest.raises(ValueError, match="empty"):
            _type(detected, "notes.md", b"", "application/x-empty")

    def test_a_word_document_named_as_a_workbook_is_refused(self, detected):
        with pytest.raises(ValueError, match="content is not a .xlsx"):
            _type(detected, "trips.xlsx", _docx(), "application/zip")

    def test_a_workbook_named_as_a_word_document_is_refused(self, detected):
        with pytest.raises(ValueError, match="content is not a .docx"):
            _type(detected, "letter.docx", _xlsx(), "application/zip")

    def test_a_plain_zip_named_as_a_workbook_is_refused(self, detected):
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as archive:
            archive.writestr("run.exe", b"MZ")
        with pytest.raises(ValueError, match="content is not a .xlsx"):
            _type(detected, "trips.xlsx", out.getvalue(), "application/zip")

    def test_a_damaged_office_file_is_refused(self, detected):
        with pytest.raises(DocumentLimitError, match="damaged"):
            _type(detected, "letter.docx", b"PK\x03\x04junk", "application/zip")

    def test_an_office_file_that_unpacks_to_too_much_is_refused(self, detected, monkeypatch):
        monkeypatch.setattr(mod, "MAX_ATTACHMENT_UNPACKED_BYTES", 10)
        with pytest.raises(DocumentLimitError, match="too large when unpacked"):
            _type(detected, "trips.xlsx", _xlsx(), XLSX_TYPE)

    @pytest.mark.parametrize("part", ["xl/vbaProject.bin", "xl/VBAPROJECT.BIN", "xl/activeX/activeX1.bin"])
    def test_a_workbook_with_macros_or_activex_is_refused(self, detected, part):
        with pytest.raises(ValueError, match="macros or ActiveX"):
            _type(detected, "trips.xlsx", _xlsx(extra_part=part), XLSX_TYPE)

    @pytest.mark.parametrize("part", ["word/vbaProject.bin", "word/activeX/activeX1.xml"])
    def test_a_word_document_with_macros_or_activex_is_refused(self, detected, part):
        with pytest.raises(ValueError, match="macros or ActiveX"):
            _type(detected, "letter.docx", _docx(extra_part=part), DOCX_TYPE)


class TestUpload:
    @pytest.fixture
    def s3(self):
        with patch.object(mod, "S3StorageService") as cls:
            cls.return_value.upload_file.return_value = {"url": "http://s3/file"}
            cls.return_value.generate_presigned_url.return_value = "http://presigned/file"
            yield cls.return_value

    async def test_the_type_the_client_sends_is_never_used(self, detected, s3):
        result = await AttachmentService().upload_attachment(
            b"# Title\n", "notes.md", "application/x-msdownload", uuid4(), uuid4()
        )
        assert result["file_type"] == "text/markdown"
        assert result["extracted_text"] == "# Title\n"

    async def test_a_refused_file_is_never_stored(self, detected, s3):
        detected.from_buffer.return_value = "application/x-dosexec"
        with pytest.raises(ValueError):
            await AttachmentService().upload_attachment(b"MZ", "notes.md", "text/markdown", uuid4(), uuid4())
        with pytest.raises(ValueError):
            await AttachmentService().upload_attachment(b"MZ", "run.exe", "text/markdown", uuid4(), uuid4())
        s3.upload_file.assert_not_called()

    async def test_a_workbooks_text_reaches_the_chat(self, detected, s3):
        detected.from_buffer.return_value = XLSX_TYPE
        result = await AttachmentService().upload_attachment(_xlsx(), "trips.xlsx", "x", uuid4(), uuid4())

        assert result["file_type"] == XLSX_TYPE
        assert result["extracted_text"] == "--- Sheet: Trips ---\nid | rider\n1 | Asha"
        assert s3.upload_file.call_args.kwargs["content_type"] == XLSX_TYPE

    async def test_a_file_over_the_size_limit_is_refused_before_it_is_looked_at(self, detected, s3, monkeypatch):
        monkeypatch.setattr(mod, "MAX_FILE_SIZE", 4)
        with pytest.raises(ValueError, match="exceeds maximum"):
            await AttachmentService().upload_attachment(b"12345", "notes.md", "x", uuid4(), uuid4())
        detected.from_buffer.assert_not_called()


class TestTextOfATextFile:
    @pytest.mark.parametrize(
        ("content", "expected"),
        [
            ("café".encode(), "café"),
            (b"\xef\xbb\xbfa,b", "a,b"),  # the mark a spreadsheet program puts first is not part of the text
            ("café".encode("utf-16"), "café"),
            ("café".encode("cp1252"), "café"),
        ],
    )
    def test_common_encodings_are_read(self, content, expected):
        assert mod._text_of(content) == expected

    def test_extraction_uses_it(self):
        service = AttachmentService.__new__(AttachmentService)
        assert service._extract_text_sync("prix;café".encode("cp1252"), "text/csv") == "prix;café"


class TestWorkbookText:
    def test_every_sheet_is_read_with_its_name(self):
        content = _xlsx(sheets=[("Fares", [("zone", "fare"), ("A", 2.5)])])
        assert (
            xlsx_text(content, 1000)
            == "--- Sheet: Trips ---\nid | rider\n1 | Asha\n--- Sheet: Fares ---\nzone | fare\nA | 2.5"
        )

    def test_empty_rows_and_trailing_empty_cells_are_left_out(self):
        content = _xlsx(rows=[("a", None, None), (None, None, None), (None, "b", None)])
        assert xlsx_text(content, 1000) == "--- Sheet: Trips ---\na\n | b"

    def test_a_formula_is_not_evaluated(self):
        # no value was saved with it, so there is nothing to show; the formula's text is never run or returned
        text = xlsx_text(_xlsx(rows=[("total", "=1+1")]), 1000)
        assert text == "--- Sheet: Trips ---\ntotal"

    def test_the_text_stops_at_the_limit(self):
        content = _xlsx(rows=[("x" * 50,)] * 100)
        assert len(xlsx_text(content, 120)) == 120

    def test_reading_stops_after_the_row_limit(self, monkeypatch):
        monkeypatch.setattr(document_limits, "MAX_SHEET_ROWS", 3)
        content = _xlsx(rows=[(n,) for n in range(10)], sheets=[("Later", [("never read",)])])
        assert xlsx_text(content, 1000) == "--- Sheet: Trips ---\n0\n1\n2"

    def test_an_archive_that_unpacks_to_too_much_is_refused_before_it_is_opened(self):
        with patch("openpyxl.load_workbook") as load, pytest.raises(DocumentLimitError):
            xlsx_text(_xlsx(), 1000, max_unpacked=10)
        load.assert_not_called()

    def test_something_that_is_not_a_workbook_is_refused(self):
        with pytest.raises(DocumentLimitError, match="damaged"):
            xlsx_text(b"not a zip", 1000)
