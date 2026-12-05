"""Unit tests for AgentContextFileProcessor error paths and text extraction."""

import io
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import docx
import pytest

from src.services.agents import context_file_processor as mod
from src.services.agents.context_file_processor import AgentContextFileProcessor

pytestmark = pytest.mark.unit

DOCX_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


@pytest.fixture
def db():
    session = MagicMock()
    result = MagicMock()
    result.one.return_value = (0, 0)
    result.scalar.return_value = 2
    session.execute = AsyncMock(return_value=result)
    session.flush = AsyncMock()
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    session.delete = AsyncMock()
    return session


@pytest.fixture
def processor(db):
    with patch.object(mod, "S3StorageService") as storage_cls:
        storage = storage_cls.return_value
        storage.upload_file_content = AsyncMock()
        storage.generate_presigned_url = AsyncMock(return_value="https://s3.test/signed")
        storage.bucket_name = "bucket"
        yield AgentContextFileProcessor(db)


@pytest.fixture
def agent():
    return MagicMock(id=uuid.uuid4(), tenant_id=uuid.uuid4(), agent_name="Agent")


def _docx_bytes() -> bytes:
    document = docx.Document()
    document.add_paragraph("First paragraph")
    document.add_paragraph("   ")
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "name"
    table.cell(0, 1).text = "value"
    table.cell(1, 0).text = "color"
    table.cell(1, 1).text = "blue"
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


class TestValidateFile:
    def test_content_type_is_guessed_from_filename(self, processor):
        assert processor.validate_file("notes.txt", 10) == (True, None)

    def test_unknown_extension_is_rejected(self, processor):
        assert processor.validate_file("file.unknownext123", 10) == (False, "Could not determine file type")


class TestProcessFile:
    async def test_guesses_content_type_and_primes_cache(self, processor, agent, db):
        cache = MagicMock()
        cache.set_context_file_content = AsyncMock()

        with patch("src.services.cache.get_agent_cache", return_value=cache):
            context_file = await processor.process_file(agent, io.BytesIO(b"a,b\n1,2\n"), "data.csv")

        assert context_file.file_type == "text/csv"
        assert context_file.extraction_status == "COMPLETED"
        assert context_file.description == "Row 1: a | b\nRow 2: 1 | 2"
        assert context_file.display_order == 2
        assert context_file.s3_bucket == "bucket"
        assert context_file.s3_key.startswith(f"agent-context/agent-{agent.id}/context-files/file-")
        assert context_file.s3_key.endswith(".csv")
        cache.set_context_file_content.assert_awaited_once_with(str(context_file.id), "Row 1: a | b\nRow 2: 1 | 2")
        db.add.assert_called_once_with(context_file)
        db.commit.assert_awaited_once()

    async def test_cache_priming_failure_does_not_fail_processing(self, processor, agent, db):
        with patch("src.services.cache.get_agent_cache", side_effect=RuntimeError("redis down")):
            context_file = await processor.process_file(agent, io.BytesIO(b"hello"), "a.txt", "text/plain")

        assert context_file.extraction_status == "COMPLETED"
        assert context_file.description == "hello"
        db.commit.assert_awaited_once()

    async def test_invalid_file_raises_before_upload(self, processor, agent):
        with pytest.raises(ValueError, match="Unsupported file type"):
            await processor.process_file(agent, io.BytesIO(b"MZ"), "tool.exe", "application/x-msdownload")

        processor.s3_storage.upload_file_content.assert_not_awaited()

    async def test_agent_limit_violation_raises_before_upload(self, processor, agent, db):
        db.execute.return_value.one.return_value = (100, 0)

        with pytest.raises(ValueError, match="Maximum of 100 files per agent"):
            await processor.process_file(agent, io.BytesIO(b"hello"), "a.txt", "text/plain")

        processor.s3_storage.upload_file_content.assert_not_awaited()

    async def test_upload_failure_rolls_back_and_reraises(self, processor, agent, db):
        processor.s3_storage.upload_file_content.side_effect = RuntimeError("s3 unavailable")

        with pytest.raises(RuntimeError, match="s3 unavailable"):
            await processor.process_file(agent, io.BytesIO(b"hello"), "a.txt", "text/plain")

        db.rollback.assert_awaited_once()
        db.add.assert_not_called()
        db.commit.assert_not_awaited()


class TestExtractText:
    async def test_dispatches_pdf(self, processor):
        page = MagicMock()
        page.extract_text.return_value = "pdf body"

        with patch.object(mod.pypdf, "PdfReader", return_value=MagicMock(pages=[page])):
            text = await processor._extract_text(b"%PDF", "application/pdf", "a.pdf")

        assert text == "--- Page 1 ---\npdf body"

    async def test_dispatches_docx_including_tables(self, processor):
        text = await processor._extract_text(_docx_bytes(), DOCX_TYPE, "a.docx")

        assert text == "First paragraph\n\nname | value\n\ncolor | blue"

    async def test_dispatches_csv_and_skips_blank_rows(self, processor):
        text = await processor._extract_text(b"a, b\n\n1,2\n", "text/csv", "a.csv")

        assert text == "Row 1: a | b\nRow 3: 1 | 2"

    async def test_unsupported_content_type_raises(self, processor):
        with pytest.raises(ValueError, match="Unsupported content type for text extraction: image/png"):
            await processor._extract_text(b"x", "image/png", "a.png")

    def test_pdf_skips_blank_and_failing_pages(self, processor):
        good, blank, broken, last = MagicMock(), MagicMock(), MagicMock(), MagicMock()
        good.extract_text.return_value = "one"
        blank.extract_text.return_value = "   "
        broken.extract_text.side_effect = RuntimeError("corrupt page")
        last.extract_text.return_value = "four"

        with patch.object(mod.pypdf, "PdfReader", return_value=MagicMock(pages=[good, blank, broken, last])):
            text = processor._extract_text_from_pdf(b"%PDF")

        assert text == "--- Page 1 ---\none\n\n--- Page 4 ---\nfour"

    def test_unreadable_pdf_raises(self, processor):
        with pytest.raises(Exception, match="."):
            processor._extract_text_from_pdf(b"this is not a pdf")

    def test_unreadable_docx_raises(self, processor):
        with pytest.raises(Exception, match="."):
            processor._extract_text_from_docx(b"this is not a docx")

    def test_csv_reader_failure_is_reraised(self, processor):
        with (
            patch.object(mod.csv, "reader", side_effect=RuntimeError("bad dialect")),
            pytest.raises(RuntimeError, match="bad dialect"),
        ):
            processor._extract_text_from_csv(b"a,b")


class TestDeleteAndDownload:
    async def test_delete_failure_rolls_back_and_reraises(self, processor, db):
        context_file = MagicMock(s3_key="k", filename="a.txt")
        processor.s3_storage.delete_file.side_effect = RuntimeError("s3 delete failed")

        with pytest.raises(RuntimeError, match="s3 delete failed"):
            await processor.delete_file(context_file)

        db.rollback.assert_awaited_once()
        db.delete.assert_not_awaited()

    async def test_download_url_is_requested_for_one_hour(self, processor):
        context_file = MagicMock(s3_key="k", filename="a.txt")

        assert await processor.get_download_url(context_file) == "https://s3.test/signed"
        processor.s3_storage.generate_presigned_url.assert_awaited_once_with(key="k", expiration=3600)

    async def test_download_url_failure_is_reraised(self, processor):
        processor.s3_storage.generate_presigned_url.side_effect = RuntimeError("no creds")

        with pytest.raises(RuntimeError, match="no creds"):
            await processor.get_download_url(MagicMock(s3_key="k", filename="a.txt"))
