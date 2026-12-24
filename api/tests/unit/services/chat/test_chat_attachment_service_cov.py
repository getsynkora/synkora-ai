"""Additional unit tests for AttachmentService: DOCX/PDF extraction, validation and context building."""

import io
import sys
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import docx
import pytest

import src.services.chat.attachment_service as mod
from src.services.chat.attachment_service import DOCX_TYPE, MAX_FILE_SIZE, AttachmentService


def _docx_bytes() -> bytes:
    document = docx.Document()
    document.add_paragraph("First paragraph")
    document.add_paragraph("   ")
    table = document.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text = "a"
    table.rows[0].cells[1].text = "b"
    buf = io.BytesIO()
    document.save(buf)
    return buf.getvalue()


@pytest.fixture
def magic_mod(monkeypatch):
    fake = MagicMock()
    fake.from_buffer.return_value = "text/plain"
    # only this one entry: replacing the whole module table would un-load whatever a test imports first
    monkeypatch.setitem(sys.modules, "magic", fake)
    return fake


@pytest.fixture
def s3():
    with patch.object(mod, "S3StorageService") as cls:
        cls.return_value.upload_file.return_value = {"url": "http://s3/file"}
        cls.return_value.generate_presigned_url.return_value = "http://presigned/file"
        yield cls.return_value


@pytest.fixture
def service(s3):
    return AttachmentService()


class TestUpload:
    async def test_docx_bytes_are_archive_checked_and_extracted(self, service, s3, magic_mod):
        magic_mod.from_buffer.return_value = DOCX_TYPE
        raw = _docx_bytes()

        with patch.object(mod, "check_office_archive", wraps=mod.check_office_archive) as check:
            result = await service.upload_attachment(raw, "résumé.docx", "application/octet-stream", uuid4(), uuid4())

        check.assert_any_call(raw, mod.MAX_ATTACHMENT_UNPACKED_BYTES)
        assert result["file_type"] == DOCX_TYPE
        assert result["extracted_text"] == "First paragraph\n\na | b"
        assert result["thumbnail_url"] is None
        # S3 keys/metadata must be ASCII-only
        key = s3.upload_file.call_args.kwargs["key"]
        assert key.endswith("_r_sum_.docx")
        assert s3.upload_file.call_args.kwargs["metadata"]["original_filename"] == "r_sum_.docx"

    async def test_a_file_object_is_read_whole_wherever_it_was_left(self, service, s3, magic_mod):
        magic_mod.from_buffer.return_value = DOCX_TYPE
        raw = _docx_bytes()
        file_obj = io.BytesIO(raw)
        file_obj.seek(10)

        result = await service.upload_attachment(file_obj, "doc.docx", DOCX_TYPE, uuid4(), uuid4())

        assert result["file_size"] == len(raw)
        assert s3.upload_file.call_args.kwargs["file_content"] == raw

    async def test_image_gets_thumbnail_and_no_text(self, service, magic_mod):
        magic_mod.from_buffer.return_value = "image/png"
        result = await service.upload_attachment(b"\x89PNG", "p.png", "image/png", uuid4(), uuid4())
        assert result["thumbnail_url"] == "http://presigned/file"
        assert result["download_url"] == "http://presigned/file"
        assert result["file_url"] == "http://s3/file"
        assert result["extracted_text"] is None

    async def test_extraction_failure_does_not_fail_upload(self, service, magic_mod):
        service._extract_text = AsyncMock(side_effect=RuntimeError("parser crashed"))
        result = await service.upload_attachment(b"hello", "a.txt", "text/plain", uuid4(), uuid4())
        assert result["extracted_text"] is None
        assert result["file_name"] == "a.txt"


class TestExtractText:
    async def test_unsupported_type_returns_none(self, service):
        assert await service._extract_text(b"\x89PNG", "image/png", "p.png") is None

    async def test_errors_return_none(self, service):
        with patch.object(service, "_extract_text_sync", side_effect=RuntimeError("parser crashed")):
            assert await service._extract_text(b"text", "text/plain", "bad.txt") is None

    def test_sync_text_is_bounded(self, service, monkeypatch):
        monkeypatch.setattr(mod, "MAX_ATTACHMENT_TEXT_CHARS", 4)
        assert service._extract_text_sync(b"abcdefgh", "text/csv") == "abcd"

    def test_sync_pdf_uses_bounded_reader(self, service):
        with patch.object(mod, "pdf_text_pypdf", return_value="pdf text") as reader:
            assert service._extract_text_sync(b"%PDF", "application/pdf") == "pdf text"
        reader.assert_called_once_with(b"%PDF", mod.MAX_ATTACHMENT_PDF_PAGES, mod.MAX_ATTACHMENT_TEXT_CHARS)

    def test_sync_docx(self, service):
        assert service._extract_text_sync(_docx_bytes(), DOCX_TYPE) == "First paragraph\n\na | b"

    def test_docx_invalid_content_raises(self, service):
        with pytest.raises(Exception, match="."):
            service._extract_text_from_docx(b"not a zip")

    def test_pdf_pages_are_labelled_and_bad_pages_skipped(self, service):
        blank = MagicMock()
        blank.extract_text.return_value = "   "
        broken = MagicMock()
        broken.extract_text.side_effect = RuntimeError("bad page")
        pages = [MagicMock(), blank, broken, MagicMock()]
        pages[0].extract_text.return_value = "one"
        pages[3].extract_text.return_value = "four"

        with patch.object(mod.pypdf, "PdfReader") as reader:
            reader.return_value.pages = pages
            text = service._extract_text_from_pdf(b"%PDF")

        assert text == "--- Page 1 ---\none\n\n--- Page 4 ---\nfour"

    def test_pdf_unreadable_raises(self, service):
        with patch.object(mod.pypdf, "PdfReader", side_effect=ValueError("not a pdf")), pytest.raises(ValueError):
            service._extract_text_from_pdf(b"junk")


class TestValidationAndContext:
    def test_total_size_limit(self, service):
        attachments = [{"file_size": MAX_FILE_SIZE * 3}, {"file_size": MAX_FILE_SIZE * 3}]
        with pytest.raises(ValueError, match="Total attachment size exceeds"):
            service.validate_attachments(attachments)

    def test_empty_context(self, service):
        assert service.get_attachment_context([]) == ""

    def test_context_includes_download_url_fallback_and_text(self, service):
        context = service.get_attachment_context(
            [
                {"file_name": "a.txt", "file_type": "text/plain", "file_size": 3, "file_url": "http://s3/a"},
                {
                    "file_name": "b.txt",
                    "download_url": "http://dl/b",
                    "file_url": "http://s3/b",
                    "extracted_text": "hi",
                },
                {},
            ]
        )
        assert context.splitlines() == [
            "The user has attached the following files:",
            "",
            "- a.txt (text/plain, 3 bytes)",
            "  Download URL: http://s3/a",
            "",
            "- b.txt (unknown, 0 bytes)",
            "  Download URL: http://dl/b",
            "  Content:",
            "  hi",
            "",
            "- unknown (unknown, 0 bytes)",
        ]
