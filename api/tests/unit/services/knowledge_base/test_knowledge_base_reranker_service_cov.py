"""Unit tests for the RAG reranker service."""

import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.knowledge_base import reranker_service as mod
from src.services.knowledge_base.reranker_service import RerankerProvider, RerankerService, RerankResult, get_reranker

RESULTS = [
    {"id": "a", "score": 0.9, "payload": {"text": "the weather is sunny"}},
    {"id": "b", "score": 0.5, "payload": {"text": "python async programming guide"}},
    {"id": "c", "score": 0.1, "payload": {"text": "unrelated"}},
]


def test_run_async_returns_coroutine_result():
    async def coro():
        return 41 + 1

    assert mod._run_async(coro()) == 42


def test_defaults():
    svc = RerankerService()
    assert svc.provider == RerankerProvider.CROSS_ENCODER
    assert svc.model_name == RerankerService.DEFAULT_MODEL
    assert svc.config == {}


def test_rerank_empty_results_skips_init():
    svc = RerankerService()
    assert svc.rerank("q", []) == []
    assert svc._initialized is False


def test_lazy_init_only_once():
    svc = RerankerService(provider=RerankerProvider.COHERE, config={"api_key": "k"})
    with patch.object(svc, "_init_cohere") as init:
        svc._lazy_init()
        svc._lazy_init()
    init.assert_called_once_with()
    assert svc._initialized is True


def test_lazy_init_propagates_errors():
    svc = RerankerService(provider=RerankerProvider.COHERE)
    with patch.object(svc, "_init_cohere", side_effect=ValueError("no key")), pytest.raises(ValueError, match="no key"):
        svc._lazy_init()
    assert svc._initialized is False


def test_init_cohere_creates_client(monkeypatch):
    fake = MagicMock()
    monkeypatch.setitem(sys.modules, "cohere", fake)
    svc = RerankerService(provider=RerankerProvider.COHERE, model_name="rerank-x", config={"api_key": "k"})
    svc._init_cohere()
    fake.Client.assert_called_once_with("k")
    assert svc._client is fake.Client.return_value
    assert svc.model_name == "rerank-x"


def test_init_cohere_requires_api_key(monkeypatch):
    monkeypatch.setitem(sys.modules, "cohere", MagicMock())
    svc = RerankerService(provider=RerankerProvider.COHERE)
    with pytest.raises(ValueError, match="Cohere API key required"):
        svc._init_cohere()


def test_init_cohere_falls_back_when_package_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "cohere", None)  # makes `import cohere` raise ImportError
    svc = RerankerService(provider=RerankerProvider.COHERE, config={"api_key": "k"})
    svc._init_cohere()
    assert svc.provider == RerankerProvider.CROSS_ENCODER


def test_rerank_cross_encoder_uses_ml_client():
    raw = [
        {"id": "b", "original_score": 0.5, "rerank_score": 0.95, "combined_score": 0.8, "payload": {"t": 1}, "rank": 1}
    ]
    client = MagicMock()
    client.rerank = AsyncMock(return_value=raw)
    svc = RerankerService(model_name="m1")
    with patch("src.core.ml_client.get_ml_client", return_value=client):
        out = svc.rerank("query", RESULTS, top_k=1, score_weight=0.2)
    assert out == [
        RerankResult(id="b", original_score=0.5, rerank_score=0.95, combined_score=0.8, payload={"t": 1}, rank=1)
    ]
    client.rerank.assert_awaited_once_with(query="query", results=RESULTS, top_k=1, score_weight=0.2, model="m1")


def test_rerank_falls_back_to_original_order_on_error():
    client = MagicMock()
    client.rerank = AsyncMock(side_effect=RuntimeError("ml down"))
    svc = RerankerService()
    with patch("src.core.ml_client.get_ml_client", return_value=client):
        out = svc.rerank("query", RESULTS, top_k=2)
    assert [r.id for r in out] == ["a", "b"]
    assert [r.rank for r in out] == [1, 2]
    assert out[0].rerank_score == out[0].original_score == out[0].combined_score == 0.9


def test_rerank_cohere():
    svc = RerankerService(provider=RerankerProvider.COHERE, model_name="rerank-x", config={"api_key": "k"})
    svc._initialized = True
    svc._client = MagicMock()
    svc._client.rerank.return_value = SimpleNamespace(
        results=[SimpleNamespace(index=1, relevance_score=0.8), SimpleNamespace(index=0, relevance_score=0.4)]
    )
    results = [{"id": "a", "score": 1.0, "payload": {"text": "alpha"}}, {"score": 0.5, "payload": {"title": "no text"}}]
    out = svc.rerank("q", results, top_k=5, score_weight=0.5)

    svc._client.rerank.assert_called_once_with(
        model="rerank-x", query="q", documents=["alpha", str({"title": "no text"})], top_n=2
    )
    assert [r.id for r in out] == ["result_1", "a"]
    assert [r.rank for r in out] == [1, 2]
    assert out[0].combined_score == pytest.approx(0.5 * 0.8 + 0.5 * 0.5)
    assert out[1].combined_score == pytest.approx(0.5 * 0.4 + 0.5 * 1.0)


def test_rerank_llm_keyword_heuristics():
    svc = RerankerService(provider=RerankerProvider.LLM)
    out = svc.rerank("python async", RESULTS, top_k=2, score_weight=0.0)
    assert len(out) == 2
    assert out[0].id == "b"
    # both keywords overlap (1.0) + exact phrase bonus, capped at 1.0
    assert out[0].rerank_score == 1.0
    assert out[0].combined_score == 1.0
    assert [r.rank for r in out] == [1, 2]
    assert out[1].rerank_score == 0


def test_rerank_llm_missing_ids_and_weighting():
    svc = RerankerService(provider=RerankerProvider.LLM)
    out = svc.rerank("zzz", [{"score": 0.4}], top_k=5, score_weight=1.0)
    assert out[0].id == "result_0"
    assert out[0].combined_score == pytest.approx(0.4)
    assert out[0].payload == {}


def test_fallback_results_defaults():
    out = RerankerService()._fallback_results([{}, {"id": "x", "score": 0.3, "payload": {"a": 1}}], top_k=5)
    assert out[0] == RerankResult(id="result_0", original_score=0, rerank_score=0, combined_score=0, payload={}, rank=1)
    assert out[1].id == "x"
    assert out[1].rank == 2


def test_get_reranker_is_singleton(monkeypatch):
    monkeypatch.setattr(mod, "_reranker_instance", None)
    first = get_reranker(provider=RerankerProvider.LLM, model_name="m")
    second = get_reranker()
    assert first is second
    assert first.provider == RerankerProvider.LLM
    assert first.model_name == "m"
