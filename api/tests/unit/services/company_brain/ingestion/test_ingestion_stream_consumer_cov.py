"""Additional StreamConsumer unit tests: settings accessors, consume loop, failure paths."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.company_brain.ingestion.stream_consumer import StreamConsumer

MOD = "src.services.company_brain.ingestion.stream_consumer"
SETTINGS = "src.config.settings.get_settings"
CONTENT = "hello world this is enough content"


@pytest.fixture
def consumer():
    c = StreamConsumer()
    c._consumer_name = "host-1"
    return c


def _session_factory(kb):
    session = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = kb
    session.execute = AsyncMock(return_value=result)
    cm = AsyncMock()
    cm.__aenter__.return_value = session
    cm.__aexit__.return_value = None
    return lambda: cm


@pytest.fixture
def batch_env():
    """Patch the collaborators of _process_batch; yields (search, dedup, chunk_document mock)."""
    search = MagicMock()
    search.index_documents = AsyncMock(return_value={"indexed": 1, "failed": 0})
    dedup = MagicMock()
    dedup.filter_unseen = AsyncMock(return_value=["ext-1"])
    dedup.mark_seen_batch = AsyncMock()
    with (
        patch(f"{MOD}.create_celery_async_session", return_value=_session_factory(MagicMock(id=42))),
        patch("src.services.company_brain.search.factory.get_search_backend", return_value=search),
        patch("src.services.company_brain.ingestion.dedup.get_dedup_backend", return_value=dedup),
        patch("src.services.company_brain.ingestion.chunker.chunk_document") as chunk,
    ):
        chunk.return_value = [{"id": "ext-1", "chunk_index": 0, "chunk_content": CONTENT}]
        yield search, dedup, chunk


class TestAccessors:
    async def test_get_redis(self, consumer):
        sentinel = object()
        with patch("src.config.redis.get_redis_async", return_value=sentinel):
            assert await consumer._get_redis() is sentinel

    def test_batch_size_and_min_tokens_from_settings(self, consumer):
        settings = SimpleNamespace(company_brain_batch_size=7, company_brain_min_content_tokens=3)
        with patch(SETTINGS, return_value=settings):
            assert consumer._batch_size() == 7
            assert consumer._min_tokens() == 3

    def test_defaults(self, consumer):
        with patch(SETTINGS, return_value=SimpleNamespace()):
            assert consumer._batch_size() == 100
            assert consumer._min_tokens() == 10

    async def test_ensure_group_ignores_busygroup(self, consumer):
        r = MagicMock()
        r.xgroup_create = AsyncMock(side_effect=RuntimeError("BUSYGROUP"))
        await consumer._ensure_group(r, "k")
        r.xgroup_create.assert_awaited_once_with("k", "kb_embedder", id="0", mkstream=True)


class TestConsume:
    def _redis(self, messages):
        r = MagicMock()
        r.xgroup_create = AsyncMock()
        r.xreadgroup = AsyncMock(return_value=messages)
        r.xack = AsyncMock()
        return r

    async def _consume(self, consumer, r, stats=None):
        process = AsyncMock(return_value=stats or {"indexed": 2, "skipped": 0, "failed": 0})
        with (
            patch.object(consumer, "_get_redis", AsyncMock(return_value=r)),
            patch.object(consumer, "_process_batch", process),
            patch(SETTINGS, return_value=SimpleNamespace(company_brain_batch_size=5)),
        ):
            return await consumer.consume(kb_id=1, tenant_id="t", source_type="Slack", block_ms=1), process

    async def test_no_messages(self, consumer):
        r = self._redis([])
        out, process = await self._consume(consumer, r)
        assert out == {"read": 0, "indexed": 0, "skipped": 0, "failed": 0}
        process.assert_not_awaited()
        r.xreadgroup.assert_awaited_once_with(
            groupname="kb_embedder", consumername="host-1", streams={"kb_ingest:1:slack": ">"}, count=5, block=1
        )

    async def test_decodes_bytes_and_str_payloads_and_acks(self, consumer):
        entries = [
            ("1-0", {b"payload": json.dumps({"id": "a"}).encode()}),
            ("2-0", {"payload": json.dumps({"id": "b"})}),
            ("3-0", {"payload": "{broken"}),
        ]
        r = self._redis([("kb_ingest:1:slack", entries)])
        out, process = await self._consume(consumer, r)

        assert out == {"read": 2, "indexed": 2, "skipped": 0, "failed": 0}
        process.assert_awaited_once_with(1, "t", "Slack", [{"id": "a"}, {"id": "b"}], 10)
        r.xack.assert_awaited_once_with("kb_ingest:1:slack", "kb_embedder", "1-0", "2-0")

    async def test_only_malformed_messages(self, consumer):
        r = self._redis([("kb_ingest:1:slack", [("1-0", {"payload": "{broken"})])])
        out, process = await self._consume(consumer, r)
        assert out == {"read": 0, "indexed": 0, "skipped": 0, "failed": 0}
        process.assert_not_awaited()
        r.xack.assert_not_awaited()


class TestProcessBatch:
    DOCS = [{"id": "ext-1", "content": CONTENT, "metadata": {}}]

    async def _run(self, consumer, docs=None, embed=None):
        embed = embed or AsyncMock(return_value=[[0.1, 0.2]])
        with patch.object(consumer, "_embed_batch", embed):
            return await consumer._process_batch(
                kb_id=42, tenant_id="tenant-1", source_type="slack", raw_docs=docs or self.DOCS, min_tokens=1
            )

    async def test_unknown_kb_fails_whole_batch(self, consumer, batch_env):
        search, dedup, _ = batch_env
        with patch(f"{MOD}.create_celery_async_session", return_value=_session_factory(None)):
            out = await self._run(consumer)
        assert out == {"indexed": 0, "skipped": 0, "failed": 1}
        dedup.filter_unseen.assert_not_awaited()
        search.index_documents.assert_not_awaited()

    async def test_all_filtered_out(self, consumer, batch_env):
        _, dedup, _ = batch_env
        docs = [{"id": "a", "content": "  "}, {"id": "b", "content": CONTENT, "metadata": {"is_bot": True}}]
        assert await self._run(consumer, docs) == {"indexed": 0, "skipped": 2, "failed": 0}
        dedup.filter_unseen.assert_not_awaited()

    async def test_all_duplicates(self, consumer, batch_env):
        search, dedup, _ = batch_env
        dedup.filter_unseen.return_value = []
        assert await self._run(consumer) == {"indexed": 0, "skipped": 1, "failed": 0}
        search.index_documents.assert_not_awaited()

    async def test_chunking_failure_counts_as_failed(self, consumer, batch_env):
        search, dedup, chunk = batch_env
        chunk.side_effect = RuntimeError("boom")
        assert await self._run(consumer) == {"indexed": 0, "skipped": 0, "failed": 1}
        search.index_documents.assert_not_awaited()
        dedup.mark_seen_batch.assert_not_awaited()

    async def test_embedding_failure_fails_all_chunks(self, consumer, batch_env):
        search, dedup, chunk = batch_env
        chunk.return_value = [
            {"id": "ext-1", "chunk_index": 0, "chunk_content": "a"},
            {"id": "ext-1", "chunk_index": 1, "chunk_content": "b"},
        ]
        out = await self._run(consumer, embed=AsyncMock(side_effect=RuntimeError("no model")))
        assert out == {"indexed": 0, "skipped": 0, "failed": 2}
        search.index_documents.assert_not_awaited()
        dedup.mark_seen_batch.assert_not_awaited()

    async def test_success_marks_seen(self, consumer, batch_env):
        search, dedup, _ = batch_env
        assert await self._run(consumer) == {"indexed": 1, "skipped": 0, "failed": 0}
        dedup.mark_seen_batch.assert_awaited_once_with("tenant-1", "slack", ["ext-1"])
        doc = search.index_documents.await_args.kwargs["documents"][0]
        assert (doc["doc_id"], doc["external_id"], doc["embedding"]) == ("ext-1_0", "ext-1", [0.1, 0.2])

    async def test_index_failure_does_not_mark_seen(self, consumer, batch_env):
        search, dedup, _ = batch_env
        search.index_documents.return_value = {"indexed": 0, "failed": 1}
        assert await self._run(consumer) == {"indexed": 0, "skipped": 0, "failed": 1}
        dedup.mark_seen_batch.assert_not_awaited()


class TestPassesFilter:
    @pytest.mark.parametrize(
        ("doc", "expected"),
        [
            ({"content": CONTENT}, True),
            ({"text": CONTENT}, True),
            ({"content": None}, False),
            ({"content": "   "}, False),
            ({"content": "short"}, False),
            ({"content": CONTENT, "metadata": {"is_bot": True}}, False),
        ],
    )
    def test_filter(self, consumer, doc, expected):
        assert consumer._passes_filter(doc, min_tokens=5) is expected


class TestEmbedBatch:
    async def test_uses_kb_embedding_config(self, consumer):
        kb = MagicMock(embedding_provider=MagicMock(value="openai"), embedding_model="text-embedding-3-small")
        kb.get_embedding_config_decrypted.return_value = {"api_key": "k"}
        with patch("src.services.knowledge_base.embedding_service.EmbeddingService") as service_cls:
            service_cls.return_value.embed_texts.return_value = [[1.0]]
            assert await consumer._embed_batch(["x"], kb) == [[1.0]]
        service_cls.assert_called_once_with(
            provider="openai", model_name="text-embedding-3-small", config={"api_key": "k"}
        )
        service_cls.return_value.embed_texts.assert_called_once_with(["x"], batch_size=32)

    async def test_defaults_when_kb_has_no_embedding_settings(self, consumer):
        kb = MagicMock(embedding_provider=None, embedding_model=None)
        kb.get_embedding_config_decrypted.return_value = {}
        with patch("src.services.knowledge_base.embedding_service.EmbeddingService") as service_cls:
            service_cls.return_value.embed_texts.return_value = []
            assert await consumer._embed_batch([], kb) == []
        service_cls.assert_called_once_with(provider="sentence_transformers", model_name="all-MiniLM-L6-v2", config={})
