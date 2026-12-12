"""Coverage tests for the knowledge base controller (direct endpoint-function calls with a mocked session)."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.responses import RedirectResponse, StreamingResponse

from src.controllers import knowledge_bases as mod
from src.models.data_source import DataSourceType
from src.models.document import DocumentStatus
from src.models.knowledge_base import IngestionMode, KnowledgeBaseStatus
from src.services.knowledge_base.vector_db_config_guard import VectorDBConfigError
from src.services.security.document_limits import DocumentLimitError

TENANT_ID = uuid.uuid4()
NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


def _one(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


def _many(values):
    result = MagicMock()
    result.scalars.return_value.all.return_value = values
    return result


def _kb(**overrides):
    kb = MagicMock()
    kb.id = 11
    kb.name = "KB"
    kb.description = "desc"
    kb.tenant_id = TENANT_ID
    kb.embedding_provider = "SENTENCE_TRANSFORMERS"
    kb.embedding_model = "all-MiniLM-L6-v2"
    kb.embedding_config = {}
    kb.vector_db_provider = "QDRANT"
    kb.vector_db_config = {"collection": "c"}
    kb.chunking_strategy = "SEMANTIC"
    kb.chunk_size = 1500
    kb.chunk_overlap = 150
    kb.min_chunk_size = 500
    kb.max_chunk_size = 3000
    kb.chunking_config = {}
    kb.ingestion_mode = "standard"
    kb.total_documents = 2
    kb.total_chunks = 5
    kb.status = KnowledgeBaseStatus.ACTIVE
    kb.created_at = NOW
    kb.updated_at = NOW
    for key, value in overrides.items():
        setattr(kb, key, value)
    return kb


def _doc(**overrides):
    defaults = {
        "id": uuid.uuid4(),
        "name": "report.pdf",
        "source_type": "manual",
        "external_url": None,
        "external_id": "ext-1",
        "s3_url": None,
        "mime_type": None,
        "file_size": 10,
        "has_images": False,
        "image_count": 0,
        "images": None,
        "status": DocumentStatus.COMPLETED,
        "created_at": NOW,
        "updated_at": NOW,
        "doc_metadata": None,
        "data_source_id": None,
        "content": None,
        "error": None,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


@pytest.fixture
def db():
    session = AsyncMock()
    session.add = MagicMock()
    return session


class TestGetDefaultTenant:
    async def test_returns_existing_tenant(self, db):
        tenant = SimpleNamespace(id=TENANT_ID)
        db.execute.return_value = _one(tenant)
        assert await mod.get_default_tenant(db) == TENANT_ID
        db.add.assert_not_called()

    async def test_creates_default_tenant(self, db):
        db.execute.return_value = _one(None)
        new_id = uuid.uuid4()
        db.refresh.side_effect = lambda tenant: setattr(tenant, "id", new_id)

        assert await mod.get_default_tenant(db) == new_id

        created = db.add.call_args.args[0]
        assert created.name == "Default Tenant"
        db.commit.assert_awaited_once()


class TestCreateKnowledgeBase:
    async def test_invalid_chunking_strategy(self, db):
        request = mod.CreateKnowledgeBaseRequest(name="KB", chunking_strategy="NOPE")
        with pytest.raises(HTTPException) as exc:
            await mod.create_knowledge_base(request=request, tenant_id=TENANT_ID, db=db)
        assert exc.value.status_code == 400
        assert exc.value.detail == "Invalid chunking strategy: NOPE"
        db.add.assert_not_called()

    async def test_unexpected_error_rolls_back(self, db):
        db.commit.side_effect = RuntimeError("boom")
        request = mod.CreateKnowledgeBaseRequest(name="KB", vector_db_config={"url": "https://qdrant.example.com"})
        with (
            patch.object(mod, "validate_vector_db_config", new=AsyncMock()),
            patch.object(mod, "KnowledgeBase"),
            pytest.raises(HTTPException) as exc,
        ):
            await mod.create_knowledge_base(request=request, tenant_id=TENANT_ID, db=db)
        assert exc.value.status_code == 500
        db.rollback.assert_awaited_once()


class TestListAndGet:
    async def test_list_error(self, db):
        db.execute.side_effect = RuntimeError("db down")
        with pytest.raises(HTTPException) as exc:
            await mod.list_knowledge_bases(skip=0, limit=10, tenant_id=TENANT_ID, db=db)
        assert exc.value.status_code == 500

    async def test_get_error(self, db):
        db.execute.side_effect = RuntimeError("db down")
        with pytest.raises(HTTPException) as exc:
            await mod.get_knowledge_base(kb_id=11, tenant_id=TENANT_ID, db=db)
        assert exc.value.status_code == 500


class TestUpdateKnowledgeBase:
    async def test_updates_every_field(self, db):
        kb = _kb()
        db.execute.return_value = _one(kb)
        request = mod.UpdateKnowledgeBaseRequest(
            name="Renamed",
            description="new",
            embedding_provider="OPENAI",
            embedding_model="text-embedding-3-small",
            embedding_config={"api_key": "k"},
            vector_db_provider="PINECONE",
            vector_db_config={"index": "i"},
            chunking_strategy="FIXED",
            chunk_size=1000,
            chunk_overlap=100,
            min_chunk_size=200,
            max_chunk_size=2000,
            chunking_config={"a": 1},
            ingestion_mode=IngestionMode.STANDARD.value,
        )

        with patch.object(mod, "validate_vector_db_config", new=AsyncMock()) as validate:
            response = await mod.update_knowledge_base(kb_id=11, request=request, tenant_id=TENANT_ID, db=db)

        validate.assert_awaited_once_with(db, {"index": "i"}, 11, {"collection": "c"})
        kb.set_embedding_config_encrypted.assert_called_once_with({"api_key": "k"})
        kb.set_vector_db_config_encrypted.assert_called_once_with({"index": "i"})
        assert kb.ingestion_mode == IngestionMode.STANDARD
        assert response.name == "Renamed"
        assert response.embedding_provider == "OPENAI"
        assert response.embedding_model == "text-embedding-3-small"
        assert response.vector_db_provider == "PINECONE"
        assert response.chunking_strategy == "FIXED"
        assert (response.chunk_size, response.chunk_overlap) == (1000, 100)
        assert (response.min_chunk_size, response.max_chunk_size) == (200, 2000)
        assert response.chunking_config == {"a": 1}
        db.commit.assert_awaited_once()

    async def test_rejected_vector_db_config(self, db):
        db.execute.return_value = _one(_kb())
        request = mod.UpdateKnowledgeBaseRequest(vector_db_config={"url": "http://10.0.0.1"})
        with (
            patch.object(
                mod, "validate_vector_db_config", new=AsyncMock(side_effect=VectorDBConfigError("not allowed", 403))
            ),
            pytest.raises(HTTPException) as exc,
        ):
            await mod.update_knowledge_base(kb_id=11, request=request, tenant_id=TENANT_ID, db=db)
        assert exc.value.status_code == 403
        assert exc.value.detail == "not allowed"
        db.commit.assert_not_awaited()

    async def test_invalid_ingestion_mode(self, db):
        db.execute.return_value = _one(_kb())
        request = mod.UpdateKnowledgeBaseRequest(ingestion_mode="warp")
        with pytest.raises(HTTPException) as exc:
            await mod.update_knowledge_base(kb_id=11, request=request, tenant_id=TENANT_ID, db=db)
        assert exc.value.status_code == 400
        assert exc.value.detail == "Invalid ingestion mode: warp"

    async def test_error_rolls_back(self, db):
        db.execute.return_value = _one(_kb())
        db.commit.side_effect = RuntimeError("boom")
        with pytest.raises(HTTPException) as exc:
            await mod.update_knowledge_base(
                kb_id=11, request=mod.UpdateKnowledgeBaseRequest(name="x"), tenant_id=TENANT_ID, db=db
            )
        assert exc.value.status_code == 500
        db.rollback.assert_awaited_once()


class TestDeleteStatsSearch:
    async def test_delete_error_rolls_back(self, db):
        db.execute.side_effect = [_one(_kb()), RuntimeError("fk")]
        with pytest.raises(HTTPException) as exc:
            await mod.delete_knowledge_base(kb_id=11, tenant_id=TENANT_ID, db=db)
        assert exc.value.status_code == 500
        db.rollback.assert_awaited_once()
        db.delete.assert_not_awaited()

    async def test_stats_not_found(self, db):
        db.execute.return_value = _one(None)
        with pytest.raises(HTTPException) as exc:
            await mod.get_knowledge_base_stats(kb_id=11, tenant_id=TENANT_ID, db=db)
        assert exc.value.status_code == 404

    async def test_stats_reports_latest_sync(self, db):
        older = datetime(2026, 1, 1, tzinfo=UTC)
        sources = [
            SimpleNamespace(id=1, name="a", type=DataSourceType.WEB, is_connected=True, last_sync_at=older),
            SimpleNamespace(id=2, name="b", type=DataSourceType.MANUAL, is_connected=False, last_sync_at=NOW),
            SimpleNamespace(id=3, name="c", type=DataSourceType.MANUAL, is_connected=False, last_sync_at=None),
        ]
        db.execute.side_effect = [_one(_kb()), _many(sources)]

        response = await mod.get_knowledge_base_stats(kb_id=11, tenant_id=TENANT_ID, db=db)

        assert response.last_sync == NOW.isoformat()
        assert response.document_count == 2
        assert [s["last_sync"] for s in response.data_sources] == [older.isoformat(), NOW.isoformat(), None]
        assert response.data_sources[0]["type"] == DataSourceType.WEB.value

    async def test_stats_error(self, db):
        db.execute.side_effect = RuntimeError("db down")
        with pytest.raises(HTTPException) as exc:
            await mod.get_knowledge_base_stats(kb_id=11, tenant_id=TENANT_ID, db=db)
        assert exc.value.status_code == 500

    async def test_search_error_is_masked(self, db):
        db.execute.return_value = _one(_kb())
        with (
            patch.object(mod, "EmbeddingService"),
            patch.object(mod, "RAGService") as rag,
            pytest.raises(HTTPException) as exc,
        ):
            rag.return_value.search_knowledge_base = AsyncMock(side_effect=RuntimeError("vector db down"))
            await mod.search_knowledge_base(
                kb_id=11, request=mod.SearchRequest(query="hello"), tenant_id=TENANT_ID, db=db
            )
        assert exc.value.status_code == 500
        assert exc.value.detail == "Internal server error"


class TestExtractKbText:
    def test_plain_text_is_decoded_and_truncated(self, monkeypatch):
        monkeypatch.setattr(mod, "MAX_KB_TEXT_CHARS", 5)
        assert mod._extract_kb_text(b"hello world", "txt") == "hello"
        assert mod._extract_kb_text(b"a,b\xff", "csv") == "a,b"

    def test_html_is_stripped_to_text(self):
        html = b"<html><body><h1>Title</h1><script>x()</script><p>Body</p></body></html>"
        text = mod._extract_kb_text(html, "html")
        assert "Title" in text
        assert "Body" in text
        assert "<h1>" not in text

    def test_pdf_and_docx_use_limited_parsers(self):
        with (
            patch.object(mod, "pdf_text_pymupdf", return_value="pdf text") as pdf,
            patch.object(mod, "docx_text", return_value="docx text") as docx,
        ):
            assert mod._extract_kb_text(b"%PDF", "pdf") == "pdf text"
            assert mod._extract_kb_text(b"PK", "docx") == "docx text"
        pdf.assert_called_once_with(b"%PDF", mod.MAX_KB_PDF_PAGES, mod.MAX_KB_TEXT_CHARS)
        docx.assert_called_once_with(b"PK", mod.MAX_KB_TEXT_CHARS)

    def test_unknown_type_yields_no_text(self):
        assert mod._extract_kb_text(b"data", "exe") == ""


def _upload(filename, content=b"hello"):
    file = MagicMock()
    file.filename = filename
    file.read = AsyncMock(return_value=content)
    return file


@pytest.fixture
def upload_env():
    """Patch storage, scanning, MIME sniffing and the Celery task used by the upload endpoint."""
    with (
        patch.object(mod, "S3StorageService") as s3_cls,
        patch.object(mod, "_kb_file_security") as security,
        patch.object(mod.magic, "from_buffer", return_value="text/plain") as sniff,
        patch.object(mod, "process_kb_documents") as task,
    ):
        s3_cls.return_value.upload_file.return_value = {"url": "s3://bucket/key"}
        security.validate_file.return_value = {"is_valid": True, "errors": []}
        yield SimpleNamespace(s3=s3_cls.return_value, security=security, sniff=sniff, task=task)


class TestUploadDocuments:
    async def test_kb_not_found(self, db, upload_env):
        db.execute.return_value = _one(None)
        with pytest.raises(HTTPException) as exc:
            await mod.upload_documents(kb_id=11, files=[_upload("a.txt")], tenant_id=TENANT_ID, db=db)
        assert exc.value.status_code == 404

    async def test_too_many_files(self, db, upload_env):
        db.execute.return_value = _one(_kb())
        files = [_upload(f"{i}.txt") for i in range(mod.MAX_FILES_PER_UPLOAD + 1)]
        with pytest.raises(HTTPException) as exc:
            await mod.upload_documents(kb_id=11, files=files, tenant_id=TENANT_ID, db=db)
        assert exc.value.status_code == 400
        upload_env.s3.upload_file.assert_not_called()

    async def test_successful_upload_creates_stub_and_queues_processing(self, db, upload_env):
        kb = _kb(total_documents=None)
        db.execute.side_effect = [_one(kb), _one(None)]
        db.refresh.side_effect = lambda ds: setattr(ds, "id", 77)
        upload_env.sniff.return_value = "text/x-script.python"

        response = await mod.upload_documents(
            kb_id=11, files=[_upload("../notes v1.md", b"# Title")], tenant_id=TENANT_ID, db=db
        )

        assert response.success is True
        assert response.documents_processed == 1
        assert response.failed_files == []
        assert kb.total_documents == 1

        upload_kwargs = upload_env.s3.upload_file.call_args.kwargs
        assert upload_kwargs["content_type"] == "text/markdown"
        assert upload_kwargs["key"].startswith("knowledge-bases/kb-11/uploads/")
        assert upload_kwargs["key"].endswith("_notes v1.md")
        assert "/../" not in upload_kwargs["key"]
        assert upload_kwargs["metadata"]["tenant_id"] == str(TENANT_ID)

        stub, data_source = (c.args[0] for c in db.add.call_args_list)
        assert stub.status == DocumentStatus.PENDING
        assert stub.s3_url == "s3://bucket/key"
        assert stub.content_type == "md"
        assert stub.file_size == 7
        assert data_source.name == "Manual Uploads"
        assert data_source.type == DataSourceType.MANUAL

        ds_id, tenant, docs = upload_env.task.delay.call_args.args
        assert (ds_id, tenant) == (77, str(TENANT_ID))
        assert docs[0]["text"] == "# Title"
        assert docs[0]["metadata"]["file_type"] == "md"
        assert docs[0]["metadata"]["s3_url"] == "s3://bucket/key"
        db.commit.assert_awaited_once()

    async def test_existing_manual_source_is_reused(self, db, upload_env):
        kb = _kb(total_documents=4)
        data_source = SimpleNamespace(id=5)
        db.execute.side_effect = [_one(kb), _one(data_source)]

        response = await mod.upload_documents(kb_id=11, files=[_upload("a.txt")], tenant_id=TENANT_ID, db=db)

        assert response.success is True
        assert kb.total_documents == 5
        assert db.add.call_count == 1  # only the stub document
        assert upload_env.task.delay.call_args.args[0] == 5

    async def test_unnameable_file_gets_generated_name(self, db, upload_env):
        db.execute.side_effect = [_one(_kb()), _one(SimpleNamespace(id=5))]

        await mod.upload_documents(kb_id=11, files=[_upload("@@@")], tenant_id=TENANT_ID, db=db)

        key = upload_env.s3.upload_file.call_args.kwargs["key"]
        assert "_file_" in key
        assert "@" not in key

    async def test_rejected_files_are_reported_individually(self, db, upload_env, monkeypatch):
        monkeypatch.setattr(mod, "MAX_FILE_SIZE", 10)
        db.execute.return_value = _one(_kb())

        def validate(file_content, filename, category):
            if filename == "virus.txt":
                return {"is_valid": False, "errors": ["bad magic", "macro"]}
            return {"is_valid": True, "errors": []}

        upload_env.security.validate_file.side_effect = validate
        upload_env.sniff.return_value = "application/zip"

        def extract(content, file_type):
            if content == b"huge":
                raise DocumentLimitError("Document has too many pages")
            return "text"

        upload_env.s3.upload_file.side_effect = [RuntimeError("s3://internal-bucket denied"), {"url": "s3://b/k"}]

        with patch.object(mod, "_extract_kb_text", side_effect=extract):
            response = await mod.upload_documents(
                kb_id=11,
                files=[
                    _upload("big.txt", b"x" * 11),
                    _upload("virus.txt"),
                    _upload("archive.bin"),
                    _upload("s3fail.txt"),
                    _upload("limit.txt", b"huge"),
                ],
                tenant_id=TENANT_ID,
                db=db,
            )

        assert response.success is False
        assert response.message == "No documents were successfully processed"
        errors = {f["filename"]: f["error"] for f in response.failed_files}
        assert "exceeds maximum" in errors["big.txt"]
        assert errors["virus.txt"] == "File validation failed: bad magic; macro"
        assert errors["archive.bin"] == "Unsupported file type: application/zip"
        # internal details of unexpected failures are never echoed back
        assert errors["s3fail.txt"] == "This file could not be processed"
        # our own limit messages are safe to show
        assert errors["limit.txt"] == "Document has too many pages"
        upload_env.task.delay.assert_not_called()
        db.commit.assert_not_awaited()

    async def test_unexpected_error_is_masked(self, db, upload_env):
        db.execute.side_effect = RuntimeError("db down")
        with pytest.raises(HTTPException) as exc:
            await mod.upload_documents(kb_id=11, files=[_upload("a.txt")], tenant_id=TENANT_ID, db=db)
        assert exc.value.status_code == 500


class TestAddTextContent:
    async def test_kb_not_found(self, db):
        db.execute.return_value = _one(None)
        request = mod.AddTextContentRequest(title="t", content="c")
        with pytest.raises(HTTPException) as exc:
            await mod.add_text_content(kb_id=11, request=request, tenant_id=TENANT_ID, db=db)
        assert exc.value.status_code == 404

    async def test_creates_manual_source_and_strips_reserved_metadata(self, db):
        db.execute.side_effect = [_one(_kb()), _one(None)]
        db.refresh.side_effect = lambda ds: setattr(ds, "id", 31)
        request = mod.AddTextContentRequest(
            title="Note", content="body", metadata={"author": "me", "s3_url": "s3://other/secret", "tenant_id": "x"}
        )

        with patch.object(mod, "process_kb_documents") as task:
            response = await mod.add_text_content(kb_id=11, request=request, tenant_id=TENANT_ID, db=db)

        assert response.success is True
        assert response.documents_processed == 1
        assert db.add.call_args.args[0].name == "Manual Content"
        ds_id, tenant, docs = task.delay.call_args.args
        assert (ds_id, tenant) == (31, str(TENANT_ID))
        assert docs[0]["metadata"] == {
            "author": "me",
            "title": "Note",
            "source_type": "text",
            "upload_source": "paste",
        }

    async def test_error_is_masked(self, db):
        db.execute.side_effect = RuntimeError("db down")
        request = mod.AddTextContentRequest(title="t", content="c")
        with pytest.raises(HTTPException) as exc:
            await mod.add_text_content(kb_id=11, request=request, tenant_id=TENANT_ID, db=db)
        assert exc.value.status_code == 500


class TestCrawlWebsite:
    async def _crawl(self, db, url="https://example.com/docs", **kwargs):
        request = mod.CrawlWebsiteRequest(url=url, **kwargs)
        return await mod.crawl_website(kb_id=11, request=request, tenant_id=TENANT_ID, db=db)

    async def test_kb_not_found(self, db):
        db.execute.return_value = _one(None)
        with pytest.raises(HTTPException) as exc:
            await self._crawl(db)
        assert exc.value.status_code == 404

    async def test_malformed_url(self, db):
        db.execute.return_value = _one(_kb())
        with pytest.raises(HTTPException) as exc:
            await self._crawl(db, url="not-a-url")
        assert exc.value.status_code == 400
        assert exc.value.detail == "Invalid URL format"

    async def test_ssrf_blocked_url(self, db):
        db.execute.return_value = _one(_kb())
        with (
            patch("src.services.security.url_validator.validate_url", return_value=(False, "private address")) as check,
            patch.object(mod, "crawl_and_process_kb") as task,
            pytest.raises(HTTPException) as exc,
        ):
            await self._crawl(db, url="http://10.0.0.1/admin")
        assert exc.value.status_code == 400
        assert exc.value.detail == "URL not allowed: private address"
        check.assert_called_once_with(
            "http://10.0.0.1/admin", allowed_schemes=["http", "https"], block_private_ips=True, resolve_dns=True
        )
        task.delay.assert_not_called()

    async def test_creates_web_source_and_queues_crawl(self, db):
        db.execute.side_effect = [_one(_kb()), _one(None)]
        db.refresh.side_effect = lambda ds: setattr(ds, "id", 44)
        with (
            patch("src.services.security.url_validator.validate_url", return_value=(True, None)),
            patch.object(mod, "crawl_and_process_kb") as task,
        ):
            response = await self._crawl(db, max_pages=3, include_subpages=True)

        assert response.success is True
        assert response.documents_processed == 0
        created = db.add.call_args.args[0]
        assert created.name == "Web Content"
        assert created.type == DataSourceType.WEB
        task.delay.assert_called_once_with(44, str(TENANT_ID), "https://example.com/docs", 3, True)

    async def test_existing_web_source_is_reused(self, db):
        db.execute.side_effect = [_one(_kb()), _one(SimpleNamespace(id=9))]
        with (
            patch("src.services.security.url_validator.validate_url", return_value=(True, None)),
            patch.object(mod, "crawl_and_process_kb") as task,
        ):
            await self._crawl(db)
        db.add.assert_not_called()
        assert task.delay.call_args.args[0] == 9

    async def test_error_is_masked(self, db):
        db.execute.side_effect = RuntimeError("db down")
        with pytest.raises(HTTPException) as exc:
            await self._crawl(db)
        assert exc.value.status_code == 500


async def _list_documents(db, **overrides):
    params = {
        "kb_id": 11,
        "page": 1,
        "page_size": 20,
        "search": None,
        "source_type": None,
        "has_images": None,
        "sort_by": "created_at",
        "sort_order": "desc",
        "tenant_id": TENANT_ID,
        "db": db,
    }
    params.update(overrides)
    return await mod.list_documents(**params)


class TestListDocuments:
    async def test_kb_not_found(self, db):
        db.execute.return_value = _one(None)
        with pytest.raises(HTTPException) as exc:
            await _list_documents(db)
        assert exc.value.status_code == 404

    async def test_filters_sorting_and_segment_counts(self, db):
        doc = _doc(doc_metadata={"k": "v"})
        count = MagicMock()
        count.scalar.return_value = 41
        seg_counts = MagicMock()
        seg_counts.all.return_value = [(doc.id, 6)]
        db.execute.side_effect = [_one(_kb()), count, _many([doc]), seg_counts]

        response = await _list_documents(
            db, page=2, page_size=20, search="50%_off", source_type="manual", has_images=False, sort_order="asc"
        )

        assert response.total == 41
        assert response.total_pages == 3
        assert response.page == 2
        assert response.documents[0].chunk_count == 6
        assert response.documents[0].status == "COMPLETED"
        assert response.documents[0].metadata == {"k": "v"}
        page_query = db.execute.await_args_list[2].args[0]
        compiled = page_query.compile(compile_kwargs={"literal_binds": True})
        sql = str(compiled)
        # LIKE wildcards in the search term are escaped, not interpreted
        assert "50\\%\\_off" in sql
        assert "ORDER BY documents.created_at ASC" in sql
        assert "OFFSET 20" in sql

    async def test_empty_page_skips_segment_query(self, db):
        count = MagicMock()
        count.scalar.return_value = 0
        db.execute.side_effect = [_one(_kb()), count, _many([])]
        response = await _list_documents(db)
        assert response.documents == []
        assert response.total_pages == 0
        assert db.execute.await_count == 3

    async def test_error_is_masked(self, db):
        db.execute.side_effect = RuntimeError("db down")
        with pytest.raises(HTTPException) as exc:
            await _list_documents(db)
        assert exc.value.status_code == 500


class TestGetDocumentDetails:
    async def test_kb_not_found(self, db):
        db.execute.return_value = _one(None)
        with pytest.raises(HTTPException) as exc:
            await mod.get_document_details(kb_id=11, doc_id="d", tenant_id=TENANT_ID, db=db)
        assert exc.value.detail == "Knowledge base not found"

    async def test_document_not_found(self, db):
        db.execute.side_effect = [_one(_kb()), _one(None)]
        with pytest.raises(HTTPException) as exc:
            await mod.get_document_details(kb_id=11, doc_id="d", tenant_id=TENANT_ID, db=db)
        assert exc.value.status_code == 404
        assert exc.value.detail == "Document not found"

    async def test_includes_data_source_segments_and_presigned_url(self, db):
        doc = _doc(s3_url="s3://bucket/knowledge-bases/kb-11/uploads/a.pdf", data_source_id=3, content="full text")
        data_source = SimpleNamespace(id=3, name="Manual Uploads", type=DataSourceType.MANUAL)
        segment = SimpleNamespace(id=uuid.uuid4(), position=0, content="chunk", word_count=1, tokens=2, created_at=NOW)
        db.execute.side_effect = [_one(_kb()), _one(doc), _one(data_source), _many([segment])]

        with (
            patch.object(mod, "S3StorageService") as s3_cls,
            patch.object(mod, "kb_storage_key", return_value="knowledge-bases/kb-11/uploads/a.pdf") as key,
        ):
            s3_cls.return_value.bucket_name = "bucket"
            s3_cls.return_value.generate_presigned_url.return_value = "https://signed.example.com/a.pdf"
            response = await mod.get_document_details(kb_id=11, doc_id=str(doc.id), tenant_id=TENANT_ID, db=db)

        assert response.s3_url == "https://signed.example.com/a.pdf"
        assert response.data_source == {"id": 3, "name": "Manual Uploads", "type": DataSourceType.MANUAL.value}
        assert response.chunk_count == 1
        assert response.segments[0]["content"] == "chunk"
        assert response.content == "full text"
        key.assert_called_once_with(doc.s3_url, 11, TENANT_ID, "bucket")
        s3_cls.return_value.generate_presigned_url.assert_called_once_with(
            "knowledge-bases/kb-11/uploads/a.pdf", expiration=3600
        )

    async def test_foreign_storage_reference_is_not_signed(self, db):
        doc = _doc(external_url="s3://other-bucket/tenant-b/secret.pdf", data_source_id=3)
        db.execute.side_effect = [_one(_kb()), _one(doc), _one(None), _many([])]

        with patch.object(mod, "S3StorageService") as s3_cls, patch.object(mod, "kb_storage_key", return_value=None):
            response = await mod.get_document_details(kb_id=11, doc_id=str(doc.id), tenant_id=TENANT_ID, db=db)

        assert response.s3_url is None
        assert response.source_url is None
        assert response.data_source is None
        s3_cls.return_value.generate_presigned_url.assert_not_called()

    async def test_presign_failure(self, db):
        doc = _doc(s3_url="s3://bucket/key")
        db.execute.side_effect = [_one(_kb()), _one(doc), _many([])]
        with (
            patch.object(mod, "S3StorageService", side_effect=RuntimeError("no creds")),
            pytest.raises(HTTPException) as exc,
        ):
            await mod.get_document_details(kb_id=11, doc_id=str(doc.id), tenant_id=TENANT_ID, db=db)
        assert exc.value.status_code == 500
        assert exc.value.detail == "Failed to generate presigned URL"

    async def test_error_is_masked(self, db):
        db.execute.side_effect = RuntimeError("db down")
        with pytest.raises(HTTPException) as exc:
            await mod.get_document_details(kb_id=11, doc_id="d", tenant_id=TENANT_ID, db=db)
        assert exc.value.detail == "Internal server error"


class TestDeleteDocument:
    async def test_kb_not_found(self, db):
        db.execute.return_value = _one(None)
        with pytest.raises(HTTPException) as exc:
            await mod.delete_document(kb_id=11, doc_id="d", tenant_id=TENANT_ID, db=db)
        assert exc.value.status_code == 404
        db.delete.assert_not_awaited()

    async def test_error_rolls_back(self, db):
        db.execute.side_effect = [_one(_kb()), _one(_doc())]
        db.delete.side_effect = RuntimeError("boom")
        with pytest.raises(HTTPException) as exc:
            await mod.delete_document(kb_id=11, doc_id="d", tenant_id=TENANT_ID, db=db)
        assert exc.value.status_code == 500
        db.rollback.assert_awaited_once()


class TestReprocessDocument:
    async def _call(self, db):
        return await mod.reprocess_document(kb_id=11, doc_id="d", tenant_id=TENANT_ID, db=db)

    async def test_kb_not_found(self, db):
        db.execute.return_value = _one(None)
        with pytest.raises(HTTPException) as exc:
            await self._call(db)
        assert exc.value.detail == "Knowledge base not found"

    async def test_document_not_found(self, db):
        db.execute.side_effect = [_one(_kb()), _one(None)]
        with pytest.raises(HTTPException) as exc:
            await self._call(db)
        assert exc.value.detail == "Document not found"

    async def test_completed_document_cannot_be_reprocessed(self, db):
        db.execute.side_effect = [_one(_kb()), _one(_doc(status=DocumentStatus.COMPLETED))]
        with pytest.raises(HTTPException) as exc:
            await self._call(db)
        assert exc.value.status_code == 409

    async def test_document_without_data_source(self, db):
        db.execute.side_effect = [_one(_kb()), _one(_doc(status=DocumentStatus.ERROR, data_source_id=None))]
        with pytest.raises(HTTPException) as exc:
            await self._call(db)
        assert exc.value.status_code == 422
        db.commit.assert_not_awaited()

    async def test_requeues_failed_document(self, db):
        doc = _doc(
            status=DocumentStatus.ERROR,
            error="boom",
            data_source_id=8,
            content="text",
            s3_url="s3://b/k",
            doc_metadata={"file_type": "pdf"},
        )
        db.execute.side_effect = [_one(_kb()), _one(doc)]

        with patch.object(mod, "process_kb_documents") as task:
            result = await self._call(db)

        assert result == {"message": "Document queued for reprocessing"}
        assert doc.status == DocumentStatus.PENDING
        assert doc.error is None
        db.commit.assert_awaited_once()
        task.delay.assert_called_once_with(
            8,
            str(TENANT_ID),
            [
                {
                    "id": "ext-1",
                    "text": "text",
                    "metadata": {"file_type": "pdf", "title": "report.pdf", "s3_url": "s3://b/k"},
                }
            ],
        )

    async def test_error_rolls_back(self, db):
        db.execute.side_effect = RuntimeError("db down")
        with pytest.raises(HTTPException) as exc:
            await self._call(db)
        assert exc.value.status_code == 500
        db.rollback.assert_awaited_once()


class TestCancelDocumentProcessing:
    async def _call(self, db):
        return await mod.cancel_document_processing(kb_id=11, doc_id="d", tenant_id=TENANT_ID, db=db)

    async def test_kb_not_found(self, db):
        db.execute.return_value = _one(None)
        with pytest.raises(HTTPException) as exc:
            await self._call(db)
        assert exc.value.detail == "Knowledge base not found"

    async def test_document_not_found(self, db):
        db.execute.side_effect = [_one(_kb()), _one(None)]
        with pytest.raises(HTTPException) as exc:
            await self._call(db)
        assert exc.value.detail == "Document not found"

    async def test_only_processing_documents_can_be_cancelled(self, db):
        db.execute.side_effect = [_one(_kb()), _one(_doc(status=DocumentStatus.PENDING))]
        with pytest.raises(HTTPException) as exc:
            await self._call(db)
        assert exc.value.status_code == 409
        db.commit.assert_not_awaited()

    async def test_marks_document_as_cancelled(self, db):
        doc = _doc(status=DocumentStatus.PROCESSING)
        db.execute.side_effect = [_one(_kb()), _one(doc)]
        result = await self._call(db)
        assert result == {"message": "Document processing cancelled"}
        assert doc.status == DocumentStatus.ERROR
        assert doc.error == "Cancelled by user"
        db.commit.assert_awaited_once()

    async def test_error_rolls_back(self, db):
        db.execute.side_effect = RuntimeError("db down")
        with pytest.raises(HTTPException) as exc:
            await self._call(db)
        assert exc.value.status_code == 500
        db.rollback.assert_awaited_once()


class TestBulkDeleteDocuments:
    async def test_kb_not_found(self, db):
        db.execute.return_value = _one(None)
        with pytest.raises(HTTPException) as exc:
            await mod.bulk_delete_documents(kb_id=11, document_ids=[str(uuid.uuid4())], tenant_id=TENANT_ID, db=db)
        assert exc.value.status_code == 404
        db.commit.assert_not_awaited()

    async def test_malformed_id_rolls_back(self, db):
        db.execute.return_value = _one(_kb())
        with pytest.raises(HTTPException) as exc:
            await mod.bulk_delete_documents(kb_id=11, document_ids=["not-a-uuid"], tenant_id=TENANT_ID, db=db)
        assert exc.value.status_code == 500
        db.rollback.assert_awaited_once()
        assert db.execute.await_count == 1


async def _body(response):
    return b"".join([chunk async for chunk in response.body_iterator])


class TestDownloadDocument:
    async def _call(self, db):
        return await mod.download_document(kb_id=11, doc_id="d", tenant_id=TENANT_ID, db=db)

    @pytest.fixture
    def s3(self):
        with patch.object(mod, "S3StorageService") as s3_cls, patch.object(mod, "kb_storage_key") as key:
            s3_cls.return_value.bucket_name = "bucket"
            s3_cls.return_value.download_file_content = AsyncMock(return_value=b"file-bytes")
            key.return_value = "knowledge-bases/kb-11/uploads/a.pdf"
            yield SimpleNamespace(storage=s3_cls.return_value, key=key)

    async def test_kb_not_found(self, db):
        db.execute.return_value = _one(None)
        with pytest.raises(HTTPException) as exc:
            await self._call(db)
        assert exc.value.detail == "Knowledge base not found"

    async def test_document_not_found(self, db):
        db.execute.side_effect = [_one(_kb()), _one(None)]
        with pytest.raises(HTTPException) as exc:
            await self._call(db)
        assert exc.value.detail == "Document not found"

    async def test_s3_file_with_recorded_mime_type(self, db, s3):
        doc = _doc(name="Q1 report.pdf", s3_url="s3://bucket/key", mime_type="application/pdf")
        db.execute.side_effect = [_one(_kb()), _one(doc)]

        response = await self._call(db)

        assert isinstance(response, StreamingResponse)
        assert response.media_type == "application/pdf"
        assert response.headers["content-disposition"] == "attachment; filename*=UTF-8''Q1%20report.pdf"
        assert await _body(response) == b"file-bytes"
        s3.key.assert_called_once_with("s3://bucket/key", 11, TENANT_ID, "bucket")
        s3.storage.download_file_content.assert_awaited_once_with("knowledge-bases/kb-11/uploads/a.pdf")

    @pytest.mark.parametrize(
        ("metadata", "expected"),
        [
            ({"file_type": "docx"}, "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
            ({"file_type": "weird"}, "application/octet-stream"),
            (None, "application/octet-stream"),
        ],
    )
    async def test_s3_file_mime_type_falls_back_to_metadata(self, db, s3, metadata, expected):
        doc = _doc(s3_url="s3://bucket/key", doc_metadata=metadata)
        db.execute.side_effect = [_one(_kb()), _one(doc)]
        response = await self._call(db)
        assert response.media_type == expected

    async def test_foreign_storage_reference_is_refused(self, db, s3):
        s3.key.return_value = None
        db.execute.side_effect = [_one(_kb()), _one(_doc(s3_url="s3://other/tenant-b/file"))]
        with pytest.raises(HTTPException) as exc:
            await self._call(db)
        assert exc.value.status_code == 404
        assert exc.value.detail == "Document file not available"
        s3.storage.download_file_content.assert_not_awaited()

    async def test_s3_download_failure(self, db, s3):
        s3.storage.download_file_content.side_effect = RuntimeError("timeout")
        db.execute.side_effect = [_one(_kb()), _one(_doc(s3_url="s3://bucket/key"))]
        with pytest.raises(HTTPException) as exc:
            await self._call(db)
        assert exc.value.status_code == 500
        assert exc.value.detail == "Failed to download document file"

    async def test_external_http_url_redirects(self, db):
        db.execute.side_effect = [_one(_kb()), _one(_doc(external_url="https://mail.example.com/m/1"))]
        response = await self._call(db)
        assert isinstance(response, RedirectResponse)
        assert response.headers["location"] == "https://mail.example.com/m/1"

    async def test_external_non_http_url_is_rejected(self, db):
        db.execute.side_effect = [_one(_kb()), _one(_doc(external_url="javascript:alert(1)"))]
        with pytest.raises(HTTPException) as exc:
            await self._call(db)
        assert exc.value.status_code == 400
        assert exc.value.detail == "Invalid document URL"

    async def test_inline_content_is_served_as_text(self, db):
        db.execute.side_effect = [_one(_kb()), _one(_doc(name="Notes é", content="héllo"))]
        response = await self._call(db)
        assert response.media_type == "text/plain"
        assert response.headers["content-disposition"] == "attachment; filename*=UTF-8''Notes%20%C3%A9.txt"
        assert await _body(response) == "héllo".encode()

    async def test_nothing_to_download(self, db):
        db.execute.side_effect = [_one(_kb()), _one(_doc())]
        with pytest.raises(HTTPException) as exc:
            await self._call(db)
        assert exc.value.status_code == 404
        assert exc.value.detail == "Document content not available for download"

    async def test_error_is_masked(self, db):
        db.execute.side_effect = RuntimeError("db down")
        with pytest.raises(HTTPException) as exc:
            await self._call(db)
        assert exc.value.status_code == 500
        assert exc.value.detail == "Internal server error"
