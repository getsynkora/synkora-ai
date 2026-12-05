"""Extra RAGService tests: error handling, tracing failures and source formatting branches."""

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.services.knowledge_base.rag_service import RAGService, kb_owned_s3_key


@pytest.fixture
def service():
    with patch("src.services.knowledge_base.rag_service.LangfuseService"):
        return RAGService(AsyncMock(spec=AsyncSession), MagicMock())


def _agent():
    agent = MagicMock()
    agent.id = uuid4()
    agent.tenant_id = uuid4()
    agent.name = "agent"
    return agent


def _agent_kb(name="KB", retrieval_config=None):
    agent_kb = MagicMock()
    agent_kb.knowledge_base.id = uuid4()
    agent_kb.knowledge_base.name = name
    agent_kb.retrieval_config = retrieval_config
    return agent_kb


def _db_rows(service, rows):
    result = MagicMock()
    result.scalars.return_value.all.return_value = rows
    service.db.execute.return_value = result


class TestKbOwnedS3Key:
    def test_accepts_key_and_uri_under_kb_prefix(self):
        assert kb_owned_s3_key("knowledge-bases/kb-7/a.pdf", [7]) == "knowledge-bases/kb-7/a.pdf"
        assert kb_owned_s3_key("s3://bucket/knowledge-bases/kb-7/a.pdf", [7]) == "knowledge-bases/kb-7/a.pdf"

    @pytest.mark.parametrize(
        "value",
        [None, "", 5, "s3://bucket-only", "knowledge-bases/kb-7/../kb-8/a", "knowledge-bases/kb-8/a", "a\\b", "a//b"],
    )
    def test_rejects_everything_else(self, value):
        assert kb_owned_s3_key(value, [7]) is None

    def test_no_kb_ids(self):
        assert kb_owned_s3_key("knowledge-bases/kb-7/a.pdf", None) is None


class TestEmbedding:
    async def test_generate_embedding_reraises(self, service):
        embedder = MagicMock()
        embedder.embed_text.side_effect = RuntimeError("provider down")
        with (
            patch.object(service, "get_embedding_service", return_value=embedder),
            pytest.raises(RuntimeError, match="provider down"),
        ):
            await service.generate_embedding("text", MagicMock())
        embedder.embed_text.assert_called_once_with("text")


class TestEnrich:
    async def test_empty_results(self, service):
        assert await service._enrich_with_document_metadata([], tenant_id=uuid4()) == []
        service.db.execute.assert_not_awaited()

    async def test_batch_fetch_failure_returns_results_unenriched(self, service):
        service.db.execute.side_effect = RuntimeError("db down")
        results = [{"payload": {"doc_id": "d1"}, "knowledge_base_id": 1}]
        with patch("src.services.knowledge_base.rag_service.S3StorageService"):
            out = await service._enrich_with_document_metadata(results, tenant_id=uuid4())
        assert out == results
        assert "document" not in out[0]

    async def test_presign_failure_keeps_document_without_url(self, service):
        doc = MagicMock()
        doc.id = "d1"
        doc.knowledge_base_id = 1
        doc.s3_key = "knowledge-bases/kb-1/file.pdf"
        doc.created_at = None
        doc.title = "Doc"
        _db_rows(service, [doc])
        with patch("src.services.knowledge_base.rag_service.S3StorageService") as s3_cls:
            s3_cls.return_value.generate_presigned_url.side_effect = RuntimeError("no creds")
            out = await service._enrich_with_document_metadata(
                [{"payload": {"doc_id": "d1"}, "knowledge_base_id": 1}], tenant_id=uuid4()
            )
        s3_cls.return_value.generate_presigned_url.assert_called_once_with(
            key="knowledge-bases/kb-1/file.pdf", expiration=3600
        )
        assert out[0]["document"]["title"] == "Doc"
        assert out[0]["document"]["created_at"] is None
        assert "presigned_url" not in out[0]["document"]


class TestRetrieveContext:
    async def test_failed_kb_is_skipped_and_results_limited(self, service):
        good, bad = _agent_kb("good"), _agent_kb("bad")
        _db_rows(service, [good, bad])
        vector_db = MagicMock()
        vector_db.search.return_value = [{"id": "a", "score": 0.2}, {"id": "b", "score": 0.9}]

        async def fake_embedding(query, kb):
            if kb is bad.knowledge_base:
                raise RuntimeError("embedding failed")
            return [0.1]

        with (
            patch.object(service, "generate_embedding", side_effect=fake_embedding),
            patch.object(service, "get_vector_db", return_value=vector_db),
            patch("src.services.knowledge_base.rag_service.kb_collection_name", return_value="col"),
        ):
            out = await service.retrieve_context("q", _agent(), limit=1, include_document_metadata=False)

        assert [r["id"] for r in out] == ["b"]
        assert out[0]["knowledge_base_id"] == good.knowledge_base.id
        assert out[0]["knowledge_base_name"] == "good"
        vector_db.search.assert_called_once_with(
            collection_name="col",
            query_vector=[0.1],
            limit=1,
            score_threshold=0.7,
            namespace=str(good.knowledge_base.id),
        )

    async def test_tracing_records_input_and_output_spans(self, service):
        _db_rows(service, [])
        service.langfuse_service.should_trace.return_value = True
        service.langfuse_service.create_span.return_value = "span-1"
        out = await service.retrieve_context(
            "q", _agent(), include_document_metadata=False, trace_id="t1", observability_config={"trace_rag": True}
        )
        assert out == []
        calls = service.langfuse_service.create_span.call_args_list
        assert len(calls) == 2
        assert calls[0].kwargs["input_data"]["query"] == "q"
        assert calls[1].kwargs["output_data"] == {"num_results": 0, "knowledge_bases_searched": 0, "top_scores": []}
        assert calls[1].kwargs["trace_id"] == "t1"

    async def test_span_creation_failure_does_not_break_retrieval(self, service):
        _db_rows(service, [])
        service.langfuse_service.should_trace.return_value = True
        service.langfuse_service.create_span.side_effect = RuntimeError("langfuse down")
        out = await service.retrieve_context(
            "q", _agent(), include_document_metadata=False, trace_id="t1", observability_config={"trace_rag": True}
        )
        assert out == []
        # the span was never opened, so no closing update is attempted
        service.langfuse_service.create_span.assert_called_once()

    async def test_span_update_failure_does_not_break_retrieval(self, service):
        _db_rows(service, [])
        service.langfuse_service.should_trace.return_value = True
        service.langfuse_service.create_span.side_effect = ["span-1", RuntimeError("langfuse down")]
        out = await service.retrieve_context(
            "q", _agent(), include_document_metadata=False, trace_id="t1", observability_config={"trace_rag": True}
        )
        assert out == []
        assert service.langfuse_service.create_span.call_count == 2


class TestFormatting:
    def test_format_context_empty(self, service):
        assert service.format_context_for_prompt([]) == ""

    def test_format_context_stops_at_token_budget(self, service):
        docs = [
            {"payload": {"text": "a" * 40, "source": "one"}, "score": 0.9, "knowledge_base_name": "KB"},
            {"payload": {"text": "b" * 400, "source": "two"}, "score": 0.8, "knowledge_base_name": "KB"},
        ]
        context = service.format_context_for_prompt(docs, max_tokens=20)
        assert "## Source 1 (Relevance: 0.90, KB: KB)" in context
        assert "a" * 40 in context
        assert "## Source 2" not in context
        assert "b" * 400 not in context

    def test_format_sources_gmail_slack_generic_and_bare(self, service):
        docs = [
            {
                "score": 0.9,
                "payload": {"text": "t" * 300},
                "knowledge_base_name": "KB",
                "document": {
                    "id": "1",
                    "source_type": "GMAIL",
                    "external_url": "https://mail/1",
                    "metadata": {"from": "a@b.c", "subject": "Hello", "timestamp": "ts"},
                },
            },
            {
                "payload": {},
                "document": {"id": "2", "source_type": "SLACK", "external_url": "https://slack/2", "metadata": {}},
            },
            {"payload": {}, "document": {"id": "3", "source_type": "pdf", "title": "Guide", "external_url": None}},
            {"payload": {"source": "upload.txt"}},
        ]
        sources = service.format_sources_for_response(docs)
        assert [s["index"] for s in sources] == [1, 2, 3, 4]
        assert sources[0]["text_preview"] == "t" * 200
        assert sources[0]["display"] == {
            "type": "Email",
            "from": "a@b.c",
            "subject": "Hello",
            "timestamp": "ts",
            "link": "https://mail/1",
        }
        assert sources[1]["display"] == {
            "type": "Slack Message",
            "channel": "Unknown",
            "user": "Unknown",
            "timestamp": None,
            "link": "https://slack/2",
        }
        assert sources[1]["knowledge_base"] == "Unknown"
        assert sources[2]["display"] == {"type": "Pdf", "title": "Guide", "link": None}
        assert sources[2]["document_id"] == "3"
        assert sources[3]["display"] == {"type": "Document", "source": "upload.txt"}
        assert "document_id" not in sources[3]

    async def test_augment_prompt_without_context_returns_query(self, service):
        with patch.object(service, "retrieve_context", AsyncMock(return_value=[])) as retrieve:
            out = await service.augment_prompt_with_context("what?", _agent())
        retrieve.assert_awaited_once()
        assert out == {"augmented_prompt": "what?", "context": "", "num_sources": 0, "sources": []}


class TestCleanup:
    def test_cleanup_tolerates_disconnect_errors(self, service):
        failing, ok = MagicMock(), MagicMock()
        failing.disconnect.side_effect = RuntimeError("already closed")
        service._vector_db_cache = {1: failing, 2: ok}
        service.cleanup()
        failing.disconnect.assert_called_once_with()
        ok.disconnect.assert_called_once_with()
        assert service._vector_db_cache == {}
