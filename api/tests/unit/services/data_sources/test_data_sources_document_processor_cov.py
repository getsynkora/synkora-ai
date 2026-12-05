"""Additional unit tests for DocumentProcessor (upserts, error recovery, image extraction)."""

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.data_source import DataSource, DataSourceDocument, DataSourceType
from src.models.document import Document, DocumentStatus
from src.models.knowledge_base import EmbeddingProvider, KnowledgeBase, VectorDBProvider
from src.services.data_sources.document_processor import DocumentProcessor

MODULE = "src.services.data_sources.document_processor"
KB_OBJECT = "s3://bucket/knowledge-bases/kb-456/uploads/file.pdf"
FOREIGN_OBJECT = "s3://bucket/knowledge-bases/kb-999/uploads/file.pdf"


def _scalar(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


def _all(values):
    result = MagicMock()
    result.scalars.return_value.all.return_value = values
    return result


def _count(value):
    result = MagicMock()
    result.scalar_one.return_value = value
    return result


@pytest.fixture
def db():
    return AsyncMock(spec=AsyncSession)


@pytest.fixture
def processor(db):
    with (
        patch(f"{MODULE}.TextProcessor") as text_processor,
        patch(f"{MODULE}.S3StorageService") as s3,
        patch(f"{MODULE}.ImageExtractor") as image_extractor,
    ):
        proc = DocumentProcessor(db)
    proc.text_processor = text_processor.return_value
    proc.s3_storage = s3.return_value
    proc.s3_storage.bucket_name = "bucket"
    proc.image_extractor = image_extractor.return_value
    proc.text_processor.chunk_text.return_value = [{"text": "chunk one", "metadata": {}}]
    return proc


@pytest.fixture
def tenant_id():
    return uuid4()


@pytest.fixture
def data_source(tenant_id):
    ds = MagicMock(spec=DataSource)
    ds.id = 123
    ds.tenant_id = tenant_id
    ds.name = "Test Source"
    ds.knowledge_base_id = 456
    ds.type = DataSourceType.CUSTOM
    return ds


@pytest.fixture
def kb(tenant_id):
    kb = MagicMock(spec=KnowledgeBase)
    kb.id = 456
    kb.name = "KB"
    kb.tenant_id = tenant_id
    kb.embedding_provider = EmbeddingProvider.OPENAI
    kb.embedding_model = "text-embedding-3-small"
    kb.vector_db_provider = VectorDBProvider.PINECONE
    kb.chunk_size = 1000
    kb.chunk_overlap = 200
    kb.chunking_strategy = MagicMock(value="recursive")
    kb.min_chunk_size = 100
    kb.max_chunk_size = 2000
    kb.chunking_config = {}
    kb.get_embedding_config_decrypted.return_value = {"api_key": "test-key"}
    kb.get_vector_db_config_decrypted.return_value = {"index_name": "test-index"}
    kb.vector_db_config = {"index_name": "test-index"}
    return kb


@pytest.fixture
def pipeline():
    """Patch the embedding service, vector DB factory and the entity-extraction task."""
    with (
        patch(f"{MODULE}.EmbeddingService") as embedding_cls,
        patch(f"{MODULE}.VectorDBProviderFactory") as factory,
        patch(f"{MODULE}.kb_collection_name", return_value="test-index"),
        patch("src.tasks.company_brain_tasks.kb_extract_entities_task") as task,
    ):
        embedding = embedding_cls.return_value
        embedding.embed_texts.return_value = [[0.1, 0.2]]
        vector_db = factory.create.return_value
        vector_db.collection_exists.return_value = True
        vector_db.add_vectors.return_value = ["vec-1"]
        yield MagicMock(embedding=embedding, vector_db=vector_db, factory=factory, task=task)


class TestStoreDocumentsOnly:
    async def test_bad_documents_are_skipped(self, processor, db, data_source):
        db.execute.return_value = _scalar(None)
        documents = [{"text": "no id"}, {"id": "ok", "text": "fine", "metadata": {"title": "T", "url": "http://x"}}]

        result = await processor._store_documents_only(data_source, documents)

        assert result == {"success": True, "documents_processed": 1, "documents_embedded": 0}
        db.add.assert_called_once()
        stored = db.add.call_args.args[0]
        assert isinstance(stored, DataSourceDocument)
        assert (stored.external_id, stored.title, stored.external_url, stored.is_embedded) == (
            "ok",
            "T",
            "http://x",
            False,
        )
        db.commit.assert_awaited_once()


class TestProcessAndEmbed:
    async def test_updates_existing_records_and_removes_duplicates(self, processor, db, data_source, kb, pipeline):
        kb.vector_db_provider = MagicMock()  # already an enum-like object, not a string
        ds_doc = MagicMock(spec=DataSourceDocument, id=9, external_url=KB_OBJECT)
        canonical = MagicMock(spec=Document, id=uuid4(), s3_url="s3://old", file_size=10, mime_type="text/plain")
        duplicate = MagicMock(spec=Document)
        db.execute.side_effect = [_scalar(ds_doc), _all([canonical, duplicate]), _count(1)]
        processor._extract_and_store_images = AsyncMock()
        metadata = {"subject": "Weekly sync", "s3_url": FOREIGN_OBJECT, "image_count": 2, "has_images": True}
        documents = [{"id": "doc1", "text": "two words", "metadata": metadata}]

        result = await processor._process_and_embed(data_source, kb, documents)

        assert result == {"success": True, "documents_processed": 1, "documents_embedded": 1, "total_chunks": 1}
        pipeline.factory.create.assert_called_once_with(
            provider_type=kb.vector_db_provider, config={"index_name": "test-index"}
        )
        assert ds_doc.content == "two words"
        assert ds_doc.doc_metadata == metadata
        assert ds_doc.is_embedded is True
        assert ds_doc.embedding_id == "vec-1"
        processor._extract_and_store_images.assert_awaited_once_with(ds_doc, kb)
        db.delete.assert_awaited_once_with(duplicate)
        assert canonical.name == "Weekly sync"
        assert canonical.data_source_id == 123
        assert (canonical.word_count, canonical.char_count) == (2, 9)
        assert (canonical.has_images, canonical.image_count) == (True, 2)
        # s3_url pointing at another knowledge base must be ignored; existing values are kept
        assert canonical.s3_url == "s3://old"
        assert (canonical.file_size, canonical.mime_type) == (10, "text/plain")
        assert canonical.status == DocumentStatus.COMPLETED
        assert kb.total_documents == 1
        assert kb.total_chunks == 1
        assert pipeline.task.delay.call_args.kwargs["doc_ids"] == [9]
        added_types = {type(c.args[0]).__name__ for c in db.add.call_args_list}
        assert added_types == {"DocumentSegment"}

    async def test_owned_s3_url_is_kept(self, processor, db, data_source, kb, pipeline):
        ds_doc = MagicMock(spec=DataSourceDocument, id=9, external_url=None)
        canonical = MagicMock(spec=Document, id=uuid4(), s3_url=None, file_size=None, mime_type=None)
        db.execute.side_effect = [_scalar(ds_doc), _all([canonical]), _count(1)]
        metadata = {"s3_url": KB_OBJECT, "file_size": 77, "mime_type": "application/pdf"}

        await processor._process_and_embed(data_source, kb, [{"id": "doc1", "text": "t", "metadata": metadata}])

        assert canonical.s3_url == KB_OBJECT
        assert (canonical.file_size, canonical.mime_type) == (77, "application/pdf")
        assert canonical.name == "Test Source - doc1"
        db.delete.assert_not_awaited()

    async def test_documents_without_chunks_are_not_embedded(self, processor, db, data_source, kb, pipeline):
        processor.text_processor.chunk_text.return_value = []
        db.execute.side_effect = [_scalar(None), _count(0)]

        result = await processor._process_and_embed(data_source, kb, [{"id": "doc1", "text": ""}])

        assert result["success"] is True
        assert result["documents_processed"] == 0
        pipeline.embedding.embed_texts.assert_not_called()
        pipeline.vector_db.add_vectors.assert_not_called()
        pipeline.task.delay.assert_not_called()
        pipeline.vector_db.disconnect.assert_called_once()

    async def test_oversized_pinecone_metadata_is_reported_but_stored(self, processor, db, data_source, kb, pipeline):
        db.execute.side_effect = [_scalar(None), _all([]), _count(1)]
        metadata = {"title": "Big", "blob": "x" * 50_000, "empty": None}

        with patch(f"{MODULE}.logger") as logger:
            result = await processor._process_and_embed(
                data_source, kb, [{"id": "doc1", "text": "content", "metadata": metadata}]
            )

        assert result["documents_processed"] == 1
        warnings = [c.args[0] for c in logger.warning.call_args_list]
        assert "Metadata exceeds Pinecone limit!" in warnings
        assert any(w.startswith("     - blob:") for w in warnings)
        vectors = pipeline.vector_db.add_vectors.call_args.kwargs["vectors"]
        assert pipeline.vector_db.add_vectors.call_args.kwargs["namespace"] == "456"
        payload = vectors[0]["payload"]
        assert vectors[0]["vector"] == [0.1, 0.2]
        assert payload["blob"] == "x" * 50_000
        assert payload["text"] == "chunk one"
        assert payload["external_id"] == "doc1"
        assert "empty" not in payload

    async def test_failed_document_is_marked_error_and_processing_continues(
        self, processor, db, data_source, kb, pipeline
    ):
        pipeline.embedding.embed_texts.side_effect = RuntimeError("embedding quota")
        stub = MagicMock(spec=Document, status=DocumentStatus.PROCESSING, doc_metadata={"keep": 1})
        db.execute.side_effect = [_scalar(None), _scalar(stub), _count(1)]

        result = await processor._process_and_embed(data_source, kb, [{"id": "doc1", "text": "content"}])

        assert result == {"success": True, "documents_processed": 0, "documents_embedded": 0, "total_chunks": 0}
        db.rollback.assert_awaited_once()
        assert [c.args[0] for c in db.refresh.await_args_list] == [kb, data_source]
        assert stub.status == DocumentStatus.ERROR
        assert stub.doc_metadata == {"keep": 1, "error": "embedding quota"}
        pipeline.task.delay.assert_not_called()

    async def test_completed_stub_is_left_alone_on_failure(self, processor, db, data_source, kb, pipeline):
        pipeline.embedding.embed_texts.side_effect = RuntimeError("embedding quota")
        stub = MagicMock(spec=Document, status=DocumentStatus.COMPLETED, doc_metadata={"keep": 1})
        db.execute.side_effect = [_scalar(None), _scalar(stub), _count(1)]

        await processor._process_and_embed(data_source, kb, [{"id": "doc1", "text": "content"}])

        assert stub.status == DocumentStatus.COMPLETED
        assert stub.doc_metadata == {"keep": 1}

    async def test_failure_to_mark_error_is_tolerated(self, processor, db, data_source, kb, pipeline):
        pipeline.embedding.embed_texts.side_effect = RuntimeError("embedding quota")
        db.execute.side_effect = [_scalar(None), RuntimeError("connection lost"), _count(0)]

        result = await processor._process_and_embed(data_source, kb, [{"id": "doc1", "text": "content"}])

        assert result["success"] is True
        assert result["documents_processed"] == 0
        assert db.rollback.await_count == 2

    async def test_entity_task_queue_failure_does_not_fail_ingestion(self, processor, db, data_source, kb, pipeline):
        pipeline.task.delay.side_effect = RuntimeError("broker down")
        db.execute.side_effect = [_scalar(None), _all([]), _count(1)]

        result = await processor._process_and_embed(data_source, kb, [{"id": "doc1", "text": "content"}])

        assert result["success"] is True
        assert result["documents_processed"] == 1
        pipeline.task.delay.assert_called_once()
        pipeline.vector_db.disconnect.assert_called_once()

    async def test_setup_failure_rolls_back(self, processor, db, data_source, kb, pipeline):
        kb.get_embedding_config_decrypted.side_effect = ValueError("cannot decrypt")

        result = await processor._process_and_embed(data_source, kb, [{"id": "doc1", "text": "content"}])

        assert result == {"success": False, "error": "cannot decrypt", "documents_processed": 0}
        db.rollback.assert_awaited_once()
        pipeline.factory.create.assert_not_called()


class TestExtractAndStoreImages:
    @pytest.fixture
    def ds_doc(self):
        doc = MagicMock(spec=DataSourceDocument)
        doc.id = 5
        doc.external_id = "doc1"
        doc.external_url = KB_OBJECT
        doc.content_type = "PDF"
        doc.doc_metadata = None
        return doc

    @pytest.fixture
    def storage(self, processor):
        processor.s3_storage.download_file_content = AsyncMock(return_value=b"pdf")
        processor.s3_storage.upload_file_content = AsyncMock(return_value="s3://bucket/img.png")
        processor.image_extractor.extract_images = AsyncMock(return_value=[])
        return processor.s3_storage

    async def test_unsupported_content_type(self, processor, storage, ds_doc, kb):
        ds_doc.content_type = "text"
        await processor._extract_and_store_images(ds_doc, kb)
        storage.download_file_content.assert_not_awaited()

    async def test_no_images_found(self, processor, storage, ds_doc, kb):
        await processor._extract_and_store_images(ds_doc, kb)

        processor.image_extractor.extract_images.assert_awaited_once_with(file_content=b"pdf", file_type="pdf")
        storage.upload_file_content.assert_not_awaited()
        assert ds_doc.doc_metadata is None

    async def test_failed_uploads_are_skipped(self, processor, storage, ds_doc, kb):
        processor.image_extractor.extract_images.return_value = [
            {"data": b"one", "format": "PNG", "width": 1, "height": 2},
            {"data": b"three", "format": "JPEG", "width": 3, "height": 4, "page": 2},
        ]
        storage.upload_file_content.side_effect = [RuntimeError("upload failed"), "s3://bucket/img2.jpeg"]

        await processor._extract_and_store_images(ds_doc, kb)

        assert ds_doc.doc_metadata["has_images"] is True
        assert ds_doc.doc_metadata["image_count"] == 1
        assert ds_doc.doc_metadata["images"] == [
            {
                "index": 2,
                "page": 2,
                "s3_url": "s3://bucket/img2.jpeg",
                "s3_key": "knowledge-bases/kb-456/documents/doc-5/images/image_2.jpeg",
                "width": 3,
                "height": 4,
                "format": "JPEG",
                "size_bytes": 5,
            }
        ]
        assert storage.upload_file_content.await_args.kwargs["content_type"] == "image/jpeg"

    async def test_all_uploads_failing_leaves_metadata_untouched(self, processor, storage, ds_doc, kb):
        processor.image_extractor.extract_images.return_value = [
            {"data": b"x", "format": "PNG", "width": 1, "height": 1}
        ]
        storage.upload_file_content.side_effect = RuntimeError("upload failed")

        await processor._extract_and_store_images(ds_doc, kb)

        assert ds_doc.doc_metadata is None

    async def test_download_failure_is_swallowed(self, processor, storage, ds_doc, kb):
        storage.download_file_content.side_effect = RuntimeError("no such key")

        await processor._extract_and_store_images(ds_doc, kb)

        processor.image_extractor.extract_images.assert_not_awaited()
        assert ds_doc.doc_metadata is None
