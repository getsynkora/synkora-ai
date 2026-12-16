"""Knowledge-base retrieval must not hold the event loop: the vector store and reranker clients are synchronous."""

import contextlib
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.services.knowledge_base import enhanced_rag_service as module
from src.services.knowledge_base.enhanced_rag_service import EnhancedRAGService, RAGConfig


def _agent_kb(n):
    kb = SimpleNamespace(
        id=n,
        name=f"kb{n}",
        tenant_id="t",
        ingestion_mode=None,
        embedding_provider=None,
        embedding_model=None,
        vector_db_provider="pinecone",
        get_embedding_config_decrypted=lambda: {},
        get_vector_db_config_decrypted=lambda: {},
    )
    return SimpleNamespace(knowledge_base=kb, retrieval_config={})


class _Pool:
    def __init__(self, fail_namespace=None):
        self.threads = []
        self.fail_namespace = fail_namespace

    @contextlib.contextmanager
    def get_connection(self, **_):
        yield self

    def search(self, **kwargs):
        self.threads.append(threading.current_thread())
        if kwargs["namespace"] == self.fail_namespace:
            raise RuntimeError("vector store down")
        return [
            {
                "id": f"{kwargs['namespace']}-0",
                "score": 0.9,
                "payload": {"text": f"refund policy of knowledge base {kwargs['namespace']}", "title": "t"},
            }
        ]


async def _retrieve(pool, kbs, **config):
    embedding = MagicMock()
    embedding.embed_texts.return_value = [[0.1, 0.2]]
    with (
        patch.object(module, "kb_collection_name", return_value="c"),
        patch("src.services.knowledge_base.embedding_service.EmbeddingService", return_value=embedding),
    ):
        service = EnhancedRAGService(RAGConfig(enable_cache=False, **config))
        return service, await service.retrieve("how do refunds work", kbs, None, pool)


async def test_vector_search_runs_off_the_event_loop_thread():
    pool = _Pool()
    _, response = await _retrieve(pool, [_agent_kb(1), _agent_kb(2)], enable_reranking=False)

    assert len(pool.threads) == 2
    assert all(t is not threading.current_thread() for t in pool.threads)
    assert sorted(r.id for r in response.results) == ["1-0", "2-0"]


async def test_one_failing_knowledge_base_does_not_lose_the_others():
    pool = _Pool(fail_namespace="1")
    _, response = await _retrieve(pool, [_agent_kb(1), _agent_kb(2)], enable_reranking=False)

    assert [r.id for r in response.results] == ["2-0"]


async def test_reranking_runs_off_the_event_loop_thread():
    seen = []

    def rerank(**kwargs):
        seen.append(threading.current_thread())
        return [SimpleNamespace(id=r["id"], rerank_score=0.5, combined_score=0.7) for r in kwargs["results"]]

    service = EnhancedRAGService(RAGConfig(enable_cache=False))
    service._reranker = SimpleNamespace(rerank=rerank)
    result = module.RAGResult(
        id="a", text="x", score=0.9, vector_score=0.9, keyword_score=0, rerank_score=None,
        source="s", kb_name="kb", kb_id=1, metadata={},
    )  # fmt: skip

    reranked = await service._rerank_results("q", [result], service.config)

    assert seen and seen[0] is not threading.current_thread()
    assert reranked[0].rerank_score == 0.5 and reranked[0].score == 0.7
