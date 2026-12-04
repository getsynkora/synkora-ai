"""Unit tests for document extraction limits (real in-memory DOCX/PDF/zip payloads)."""

import io
import zipfile
from unittest.mock import MagicMock, patch

import pytest

from src.services.security import document_limits as dl
from src.services.security.document_limits import (
    DocumentLimitError,
    check_office_archive,
    docx_text,
    pdf_text_pymupdf,
    pdf_text_pypdf,
)


def _zip(entries: dict[str, bytes], compression=zipfile.ZIP_DEFLATED) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def _docx(paragraphs: list[str]) -> bytes:
    import docx

    document = docx.Document()
    for text in paragraphs:
        document.add_paragraph(text)
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _pdf(pages: list[str]) -> bytes:
    import fitz

    document = fitz.open()
    for text in pages:
        page = document.new_page()
        if text:
            page.insert_text((72, 72), text)
    data = document.tobytes()
    document.close()
    return data


class TestCheckOfficeArchive:
    def test_accepts_small_archive(self):
        assert check_office_archive(_zip({"a.xml": b"hello"}, zipfile.ZIP_STORED)) is None

    def test_rejects_non_zip(self):
        with pytest.raises(DocumentLimitError, match="damaged or not a valid Office file"):
            check_office_archive(b"not a zip")

    def test_rejects_too_many_entries(self, monkeypatch):
        monkeypatch.setattr(dl, "MAX_ARCHIVE_ENTRIES", 2)
        with pytest.raises(DocumentLimitError, match="too many parts"):
            check_office_archive(_zip({"a": b"1", "b": b"2", "c": b"3"}))

    def test_rejects_large_unpacked_size(self):
        with pytest.raises(DocumentLimitError, match="too large when unpacked"):
            check_office_archive(_zip({"a": b"x" * 500}, zipfile.ZIP_STORED), max_unpacked=100)

    def test_rejects_high_compression_ratio(self):
        content = _zip({"a": b"\0" * 2_000_000})
        assert len(content) * dl.MAX_COMPRESSION_RATIO < 2_000_000
        with pytest.raises(DocumentLimitError, match="compressed too heavily"):
            check_office_archive(content)


class TestDocxText:
    def test_extracts_non_empty_paragraphs(self):
        assert docx_text(_docx(["First", "   ", "Second"]), max_chars=1000) == "First\n\nSecond"

    def test_stops_at_max_chars(self):
        text = docx_text(_docx(["abcdefghij", "klmnopqrst", "never read"]), max_chars=15)
        assert text == "abcdefghij\n\nklm"

    def test_checks_archive_first(self):
        with pytest.raises(DocumentLimitError):
            docx_text(b"garbage", max_chars=10)


class TestPdfTextPymupdf:
    def test_extracts_text(self):
        text = pdf_text_pymupdf(_pdf(["Hello one", "Hello two"]), max_pages=5, max_chars=1000)
        assert "Hello one" in text
        assert "Hello two" in text

    def test_rejects_too_many_pages_and_closes(self):
        document = MagicMock(page_count=3)
        with patch("fitz.open", return_value=document), pytest.raises(DocumentLimitError, match="more than 2 pages"):
            pdf_text_pymupdf(b"%PDF", max_pages=2, max_chars=10)
        document.close.assert_called_once_with()

    def test_stops_at_max_chars(self):
        pages = [MagicMock(), MagicMock(), MagicMock()]
        for page, text in zip(pages, ["aaaaa", "bbbbb", "ccccc"], strict=True):
            page.get_text.return_value = text
        document = MagicMock(page_count=3)
        document.__iter__.return_value = iter(pages)
        with patch("fitz.open", return_value=document) as opener:
            assert pdf_text_pymupdf(b"%PDF", max_pages=10, max_chars=8) == "aaaaa\nbb"
        opener.assert_called_once_with(stream=b"%PDF", filetype="pdf")
        pages[2].get_text.assert_not_called()
        document.close.assert_called_once_with()


class TestPdfTextPypdf:
    def test_extracts_real_pdf_with_page_markers(self):
        text = pdf_text_pypdf(_pdf(["Alpha", "", "Gamma"]), max_pages=5, max_chars=1000)
        assert text.startswith("--- Page 1 ---\nAlpha")
        assert "--- Page 3 ---\nGamma" in text
        assert "Page 2" not in text

    def test_rejects_too_many_pages(self):
        with pytest.raises(DocumentLimitError, match="more than 1 pages"):
            pdf_text_pypdf(_pdf(["a", "b"]), max_pages=1, max_chars=100)

    def test_skips_failing_pages_and_stops_at_cap(self):
        bad, good, more, unread = MagicMock(), MagicMock(), MagicMock(), MagicMock()
        bad.extract_text.side_effect = RuntimeError("broken page")
        good.extract_text.return_value = "x" * 30
        more.extract_text.return_value = "y" * 30
        reader = MagicMock(pages=[bad, good, more, unread])
        with patch("pypdf.PdfReader", return_value=reader):
            text = pdf_text_pypdf(b"%PDF", max_pages=10, max_chars=70)
        assert text.startswith("--- Page 2 ---\n" + "x" * 30)
        assert len(text) == 70
        assert "--- Page 3 ---" in text
        unread.extract_text.assert_not_called()
