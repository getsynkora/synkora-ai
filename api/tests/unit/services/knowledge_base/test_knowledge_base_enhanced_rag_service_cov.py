"""Extra unit tests for EnhancedRAGService: caching, retrieval pipeline, fusion, reranking, context."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.knowledge_base import IngestionMode
from src.services.knowledge_base import enhanced_rag_service as ers
from src.services.knowledge_base.enhanced_rag_service import (
    EnhancedRAGService,
    RAGConfig,
    RAGResponse,
    RAGResult,
    RetrievalStrategy,
)

EMBEDDING_SERVICE = "src.services.knowledge_base.embedding_service.EmbeddingService"


def _rag_result(id_="1", text="some text", score=0.5, kb_name="KB", source="Doc", **metadata):
    return RAGResult(
        id=id_,
        text=text,
        score=score,
        vector_score=score,
        keyword_score=0.0,
        rerank_score=None,
        source=source,
        kb_name=kb_name,
        kb_id=1,
        metadata=metadata,
    )


def _response(results=None):
    return RAGResponse(
        results=results or [],
        context_text="",
        query_variations=["q"],
        total_retrieved=0,
        retrieval_time_ms=1.0,
        strategy_used="hybrid",
    )


def _kb(kb_id=1, name="KB", ingestion_mode=None):
    kb = MagicMock()
    kb.id = kb_id
    kb.name = name
    kb.tenant_id = "tenant-1"
    kb.embedding_provider = SimpleNamespace(value="SENTENCE_TRANSFORMERS")
    kb.embedding_model = "mini"
    kb.ingestion_mode = ingestion_mode
    kb.vector_db_provider = "qdrant"
    kb.get_embedding_config_decrypted.return_value = {"dimension": 3}
    kb.get_vector_db_config_decrypted.return_value = {"url": "http://qdrant"}
    return kb


def _agent_kb(kb, retrieval_config=None):
    return SimpleNamespace(knowledge_base=kb, retrieval_config=retrieval_config)


class TestReranker:
    def test_lazy_loads_once(self):
        service = EnhancedRAGService()
        reranker = MagicMock()
        with patch("src.services.knowledge_base.reranker_service.get_reranker", return_value=reranker) as get:
            assert service._get_reranker() is reranker
            assert service._get_reranker() is reranker
        get.assert_called_once()

    def test_init_failure_returns_none(self):
        service = EnhancedRAGService()
        with patch("src.services.knowledge_base.reranker_service.get_reranker", side_effect=RuntimeError("no model")):
            assert service._get_reranker() is None

    def test_disabled_reranking_never_loads(self):
        service = EnhancedRAGService(RAGConfig(enable_reranking=False))
        with patch("src.services.knowledge_base.reranker_service.get_reranker") as get:
            assert service._get_reranker() is None
        get.assert_not_called()


class TestCache:
    def test_cache_key_is_order_independent(self):
        service = EnhancedRAGService()
        assert service._cache_key("q", [2, 1]) == service._cache_key("q", [1, 2])
        assert service._cache_key("q", [1]) != service._cache_key("other", [1])

    def test_hit_marks_response_and_expiry_evicts(self):
        service = EnhancedRAGService(RAGConfig(cache_ttl_seconds=100))
        response = _response()
        with patch.object(ers.time, "time", return_value=1000.0):
            service._set_cache("k", response)
        with patch.object(ers.time, "time", return_value=1050.0):
            assert service._check_cache("k") is response
        assert response.cache_hit is True
        with patch.object(ers.time, "time", return_value=1200.0):
            assert service._check_cache("k") is None
        assert "k" not in service._cache
        assert service._check_cache("missing") is None

    def test_disabled_cache_stores_and_returns_nothing(self):
        service = EnhancedRAGService(RAGConfig(enable_cache=False))
        service._set_cache("k", _response())
        assert service._cache == {}
        service._cache["k"] = (9e12, _response())
        assert service._check_cache("k") is None

    def test_oldest_entries_evicted_past_limit(self):
        service = EnhancedRAGService()
        service._cache = {f"k{i}": (float(i), _response()) for i in range(1000)}
        with patch.object(ers.time, "time", return_value=5000.0):
            service._set_cache("new", _response())
        assert len(service._cache) == 901
        assert "k0" not in service._cache
        assert "k99" not in service._cache
        assert "k100" in service._cache
        assert "new" in service._cache


class TestRetrieve:
    async def test_full_pipeline_ranks_caches_and_survives_kb_errors(self):
        service = EnhancedRAGService()
        good, bad = _agent_kb(_kb(1, "Good")), _agent_kb(_kb(2, "Bad"))
        results = [
            _rag_result("a", "alpha text about cats", 0.4, kb_name="Good"),
            _rag_result("b", "alpha text about cats", 0.9, kb_name="Good"),  # duplicate text of "a"
            _rag_result("c", "completely different words here", 0.7, kb_name="Good"),
        ]
        service._retrieve_from_kb = AsyncMock(side_effect=[results, RuntimeError("vector db down")])
        service._rerank_results = AsyncMock(side_effect=lambda query, res, config: res)
        llm = MagicMock()
        llm.generate_content = AsyncMock(return_value="variation number one\nvariation number two\nvariation three")

        response = await service.retrieve(
            "what about cats",
            [good, bad],
            embedding_service=MagicMock(),
            vector_db_pool=MagicMock(),
            llm_client=llm,
            config_override={"enable_query_expansion": True, "max_query_variations": 2, "rerank_top_k": 1},
        )

        assert response.query_variations == ["what about cats", "variation number one"]
        assert response.total_retrieved == 3
        assert [r.id for r in response.results] == ["c"]  # "b" deduplicated against "a", top_k=1 keeps best
        assert response.results[0].rank == 1
        assert response.strategy_used == "hybrid_rerank"
        assert response.cache_hit is False
        assert "completely different words here" in response.context_text
        assert service._retrieve_from_kb.await_count == 2
        first_call = service._retrieve_from_kb.await_args_list[0].kwargs
        assert first_call["kb"] is good.knowledge_base
        assert first_call["config"].rerank_top_k == 1
        service._rerank_results.assert_awaited_once()

        cached = await service.retrieve("what about cats", [bad, good], MagicMock(), MagicMock())
        assert cached is response
        assert cached.cache_hit is True
        assert service._retrieve_from_kb.await_count == 2

    async def test_expansion_failure_and_no_results(self):
        service = EnhancedRAGService(RAGConfig(enable_query_expansion=True, enable_cache=False))
        service._expand_query = AsyncMock(side_effect=RuntimeError("llm down"))
        service._retrieve_from_kb = AsyncMock(return_value=[])
        service._rerank_results = AsyncMock()

        response = await service.retrieve("q", [_agent_kb(_kb())], MagicMock(), MagicMock(), llm_client=MagicMock())

        assert response.query_variations == ["q"]
        assert response.results == []
        assert response.context_text == ""
        assert response.total_retrieved == 0
        service._rerank_results.assert_not_awaited()
        assert service._cache == {}


class TestRetrieveFromKb:
    async def test_vector_db_path_with_embedding_cache_and_hybrid_scoring(self):
        service = EnhancedRAGService()
        kb = _kb(7, "Docs")
        agent_kb = _agent_kb(kb, {"max_results": 3, "min_score": 0.5})
        vector_db = MagicMock()
        vector_db.search.return_value = [
            {"id": "x", "score": 0.6, "payload": {"text": "refund policy details", "title": "Refunds", "page": 2}},
            {"id": "y", "score": 0.8, "payload": {"text": "unrelated", "external_id": "ext-9", "knowledge_base_id": 7}},
        ]
        pool = MagicMock()
        pool.get_connection.return_value.__enter__.return_value = vector_db
        embedder = MagicMock()
        embedder.embed_texts.return_value = [[0.1, 0.2, 0.3]]

        with (
            patch(EMBEDDING_SERVICE, return_value=embedder) as embedder_cls,
            patch.object(ers, "kb_collection_name", return_value="kb_7"),
        ):
            first = await service._retrieve_from_kb(
                "refund policy", ["refund policy"], kb, agent_kb, MagicMock(), pool, RAGConfig()
            )
            await service._retrieve_from_kb(
                "refund policy", ["refund policy"], kb, agent_kb, MagicMock(), pool, RAGConfig()
            )

        embedder_cls.assert_called_with(provider="SENTENCE_TRANSFORMERS", model_name="mini", config={"dimension": 3})
        embedder.embed_texts.assert_called_once_with(["refund policy"])  # second call served from embedding cache
        pool.get_connection.assert_called_with(provider_type="qdrant", config={"url": "http://qdrant"})
        vector_db.search.assert_called_with(
            collection_name="kb_7", namespace="7", query_vector=[0.1, 0.2, 0.3], limit=3, score_threshold=0.5
        )
        by_id = {r.id: r for r in first}
        assert by_id["x"].source == "Refunds"
        assert by_id["x"].metadata == {"title": "Refunds", "page": 2}
        assert by_id["x"].keyword_score > 0
        assert by_id["x"].vector_score == 0.6
        assert by_id["x"].score == pytest.approx(0.7 * 0.6 + 0.3 * by_id["x"].keyword_score)
        assert by_id["y"].source == "ext-9"
        assert by_id["y"].metadata == {"external_id": "ext-9"}
        assert by_id["y"].keyword_score == 0
        assert (by_id["x"].kb_name, by_id["x"].kb_id) == ("Docs", 7)

    async def test_vector_only_strategy_skips_hybrid_scoring_and_defaults_provider(self):
        service = EnhancedRAGService()
        kb = _kb()
        kb.embedding_provider = None
        kb.embedding_model = None
        pool = MagicMock()
        pool.get_connection.return_value.__enter__.return_value.search.return_value = [{"id": "x", "score": 0.6}]
        embedder = MagicMock()
        embedder.embed_texts.return_value = [[1.0]]

        with (
            patch(EMBEDDING_SERVICE, return_value=embedder) as embedder_cls,
            patch.object(ers, "kb_collection_name", return_value="c"),
        ):
            results = await service._retrieve_from_kb(
                "q", ["q"], kb, _agent_kb(kb), MagicMock(), pool, RAGConfig(strategy=RetrievalStrategy.VECTOR_ONLY)
            )

        assert embedder_cls.call_args.kwargs["provider"] == "sentence_transformers"
        assert embedder_cls.call_args.kwargs["model_name"] == "all-MiniLM-L6-v2"
        assert len(results) == 1
        assert (results[0].score, results[0].keyword_score, results[0].source) == (0.6, 0, "Unknown")
        assert results[0].text == ""

    async def test_advanced_ingestion_uses_search_backend_and_filters_by_score(self):
        service = EnhancedRAGService()
        kb = _kb(3, "Brain", ingestion_mode=IngestionMode.ADVANCED)
        backend = MagicMock()
        backend.search = AsyncMock(
            return_value=SimpleNamespace(
                results=[
                    SimpleNamespace(
                        doc_id="d1", score=0.9, keyword_score=0.4, content="body", title="T", metadata={"a": 1}
                    ),
                    SimpleNamespace(
                        doc_id="d2", score=0.05, keyword_score=0.0, content="low", title="L", metadata=None
                    ),
                ]
            )
        )
        pool = MagicMock()
        embedder = MagicMock()
        embedder.embed_texts.return_value = [[0.5]]

        with (
            patch(EMBEDDING_SERVICE, return_value=embedder),
            patch.object(ers, "kb_collection_name", return_value="c"),
            patch.object(ers, "get_search_backend", return_value=backend),
        ):
            results = await service._retrieve_from_kb(
                "q", ["q"], kb, _agent_kb(kb), MagicMock(), pool, RAGConfig(strategy=RetrievalStrategy.VECTOR_ONLY)
            )

        backend.search.assert_awaited_once_with(
            tenant_id="tenant-1", knowledge_base_id="3", query="q", query_vector=[0.5], limit=20
        )
        pool.get_connection.assert_not_called()
        assert [r.id for r in results] == ["d1"]
        assert results[0].text == "body"
        assert results[0].source == "T"
        assert results[0].keyword_score == 0.4
        assert results[0].metadata == {"title": "T", "a": 1}

    async def test_embedding_cache_evicts_oldest_when_full(self):
        service = EnhancedRAGService()
        service._embedding_cache = {f"h{i}": [float(i)] for i in range(service._MAX_EMBEDDING_CACHE)}
        kb = _kb()
        pool = MagicMock()
        pool.get_connection.return_value.__enter__.return_value.search.return_value = []
        embedder = MagicMock()
        embedder.embed_texts.return_value = [[9.0]]

        with patch(EMBEDDING_SERVICE, return_value=embedder), patch.object(ers, "kb_collection_name", return_value="c"):
            results = await service._retrieve_from_kb("q", ["q"], kb, _agent_kb(kb), MagicMock(), pool, RAGConfig())

        assert results == []
        assert len(service._embedding_cache) == service._MAX_EMBEDDING_CACHE - 100 + 1
        assert "h0" not in service._embedding_cache
        assert "h100" in service._embedding_cache
        assert [9.0] in service._embedding_cache.values()


class TestFusionAndScoring:
    def test_single_variation_is_returned_untouched(self):
        results = [{"id": "a"}]
        assert EnhancedRAGService()._reciprocal_rank_fusion({"q": results}) is results

    def test_rrf_merges_and_normalises(self):
        merged = EnhancedRAGService()._reciprocal_rank_fusion(
            {
                "q1": [{"id": "a", "score": 0.9}, {"id": "b", "score": 0.8}],
                "q2": [{"id": "b", "score": 0.7}, {"id": "c", "score": 0.6}],
            }
        )

        assert [r["id"] for r in merged] == ["b", "a", "c"]
        assert merged[0]["rrf_score"] == pytest.approx(1 / 62 + 1 / 61)
        assert merged[0]["combined_score"] == pytest.approx((1 / 62 + 1 / 61) / (2 / 61))
        assert merged[0]["score"] == 0.8  # first-seen payload is kept
        assert merged[1]["combined_score"] == pytest.approx(0.5)

    def test_hybrid_scoring_rewards_keyword_and_phrase_matches(self):
        results = [
            {"id": "plain", "score": 0.8, "payload": {"text": "nothing relevant"}},
            {"id": "match", "score": 0.5, "payload": {"text": "Our Refund Policy explains the refund steps"}},
            {"id": "empty", "combined_score": 0.1},
        ]

        scored = EnhancedRAGService()._apply_hybrid_scoring("refund policy", results, keyword_weight=0.5)

        by_id = {r["id"]: r for r in scored}
        assert by_id["plain"]["keyword_score"] == 0
        assert by_id["plain"]["combined_score"] == pytest.approx(0.4)
        assert 0.3 < by_id["match"]["keyword_score"] <= 1.0
        assert by_id["match"]["combined_score"] == pytest.approx(0.25 + 0.5 * by_id["match"]["keyword_score"])
        assert by_id["empty"]["combined_score"] == pytest.approx(0.05)
        assert [r["id"] for r in scored] == sorted(by_id, key=lambda i: by_id[i]["combined_score"], reverse=True)

    def test_hybrid_scoring_with_no_query_terms(self):
        scored = EnhancedRAGService()._apply_hybrid_scoring("?", [{"score": 0.6, "payload": {"text": "abc"}}], 0.5)
        assert scored[0]["keyword_score"] == 0
        assert scored[0]["combined_score"] == pytest.approx(0.3)


class TestRerank:
    async def test_without_reranker_returns_input(self):
        service = EnhancedRAGService(RAGConfig(enable_reranking=False))
        results = [_rag_result()]
        assert await service._rerank_results("q", results, service.config) is results

    async def test_maps_reranked_scores_back(self):
        service = EnhancedRAGService()
        first, second = _rag_result("a", "ta", 0.2, page=1), _rag_result("b", "tb", 0.9)
        reranker = MagicMock()
        reranker.rerank.return_value = [
            SimpleNamespace(id="b", rerank_score=0.95, combined_score=0.93),
            SimpleNamespace(id="ghost", rerank_score=0.5, combined_score=0.5),
            SimpleNamespace(id="a", rerank_score=0.4, combined_score=0.35),
        ]
        service._reranker = reranker
        config = RAGConfig(rerank_top_k=2, rerank_score_weight=0.1)

        reranked = await service._rerank_results("q", [first, second], config)

        assert reranked == [second, first]
        assert (second.rerank_score, second.score) == (0.95, 0.93)
        assert (first.rerank_score, first.score) == (0.4, 0.35)
        reranker.rerank.assert_called_once_with(
            query="q",
            results=[
                {"id": "a", "score": 0.2, "payload": {"text": "ta", "page": 1}},
                {"id": "b", "score": 0.9, "payload": {"text": "tb"}},
            ],
            top_k=2,
            score_weight=0.1,
        )

    async def test_reranker_failure_returns_original_results(self):
        service = EnhancedRAGService()
        service._reranker = MagicMock()
        service._reranker.rerank.side_effect = RuntimeError("model crashed")
        results = [_rag_result()]
        assert await service._rerank_results("q", results, service.config) is results
        assert results[0].rerank_score is None


class TestDeduplicate:
    def test_single_result_short_circuits(self):
        results = [_rag_result()]
        assert EnhancedRAGService()._deduplicate_results(results, 0.9) is results

    def test_removes_near_duplicates_keeping_first(self):
        a = _rag_result("a", "the quick brown fox jumps")
        b = _rag_result("b", "The Quick Brown Fox Jumps")
        c = _rag_result("c", "the quick brown fox sleeps")
        d = _rag_result("d", "")
        e = _rag_result("e", "")

        service = EnhancedRAGService()
        assert service._deduplicate_results([a, b, c, d, e], 0.9) == [a, c, d, e]
        assert service._deduplicate_results([a, b, c], 0.6) == [a]


class TestExpandQuery:
    async def test_returns_up_to_three_meaningful_lines(self):
        llm = MagicMock()
        llm.generate_content = AsyncMock(
            return_value="first variation\n\nok\n  second variation  \nthird one\nfourth one"
        )

        variations = await EnhancedRAGService()._expand_query("original", llm)

        assert variations == ["first variation", "second variation", "third one"]
        prompt = llm.generate_content.await_args.args[0]
        assert "Original question: original" in prompt
        assert llm.generate_content.await_args.kwargs == {"max_tokens": 200}

    async def test_llm_failure_returns_empty(self):
        llm = MagicMock()
        llm.generate_content = AsyncMock(side_effect=RuntimeError("rate limited"))
        assert await EnhancedRAGService()._expand_query("original", llm) == []


class TestBuildContext:
    def test_empty_results(self):
        assert EnhancedRAGService()._build_context_text([], 100) == ""

    def test_includes_each_source_with_rank_and_score(self):
        first = _rag_result("a", "alpha body", 0.91, kb_name="KB One", source="Doc A")
        first.rank = 1
        second = _rag_result("b", "beta body", 0.5, kb_name="KB Two", source="")
        second.rank = 2

        text = EnhancedRAGService()._build_context_text([first, second], 4000)

        assert text.startswith("# Retrieved Context from Knowledge Bases")
        assert "## Source 1 (Relevance: 0.91, KB: KB One)" in text
        assert "## Source 2 (Relevance: 0.50, KB: KB Two)" in text
        assert text.index("alpha body") < text.index("beta body")

    def test_long_result_is_truncated_to_budget(self):
        long = _rag_result("a", "x" * 5000, 0.9)
        long.rank = 1
        later = _rag_result("b", "never included", 0.8)
        later.rank = 2

        text = EnhancedRAGService()._build_context_text([long, later], 600)

        assert "x" * 200 + "..." in text
        assert "x" * 5000 not in text
        assert len(text) <= 600 * 4 + 10
        assert "never included" not in text

    def test_stops_when_no_room_remains(self):
        result = _rag_result("a", "y" * 500, 0.9)
        result.rank = 1
        text = EnhancedRAGService()._build_context_text([result], 10)
        assert "yyy" not in text
        assert text.startswith("# Retrieved Context from Knowledge Bases")


class TestSingleton:
    def test_get_enhanced_rag_service_creates_once(self, monkeypatch):
        monkeypatch.setattr(ers, "_enhanced_rag_service", None)
        config = RAGConfig(rerank_top_k=2)

        service = ers.get_enhanced_rag_service(config)

        assert service.config is config
        assert ers.get_enhanced_rag_service(RAGConfig()) is service
