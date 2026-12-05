"""Unit tests for the Elasticsearch Company Brain search backend."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.company_brain.search.base import SearchFilter
from src.services.company_brain.search.elasticsearch_backend import ElasticsearchBackend, _index_name

TENANT = "11111111-2222-3333-4444-555555555555"
HOT = "cb_111111112222333344445555_hot"
WARM = "cb_111111112222333344445555_warm"


@pytest.fixture
def client():
    c = MagicMock()
    c.indices.exists = AsyncMock(return_value=False)
    c.indices.create = AsyncMock()
    c.search = AsyncMock(return_value={"hits": {"total": {"value": 0}, "hits": []}})
    c.delete_by_query = AsyncMock(return_value={"deleted": 2})
    c.update_by_query = AsyncMock(return_value={"updated": 3})
    c.cluster.health = AsyncMock(return_value={"status": "green"})
    return c


@pytest.fixture
def backend(client):
    b = ElasticsearchBackend()
    b._client = client
    return b


def test_index_name_strips_dashes_and_truncates():
    assert _index_name("cb", TENANT, "hot") == HOT


class TestGetClient:
    def test_builds_client_from_config_and_caches(self):
        backend = ElasticsearchBackend({"host": "es", "port": 9243, "api_key": "k", "use_ssl": True})
        with patch("elasticsearch.AsyncElasticsearch") as es_cls:
            first = backend._get_client()
            assert backend._get_client() is first
        es_cls.assert_called_once_with(hosts=["https://es:9243"], api_key="k")

    def test_defaults_without_api_key(self):
        with patch("elasticsearch.AsyncElasticsearch") as es_cls:
            ElasticsearchBackend()._get_client()
        es_cls.assert_called_once_with(hosts=["http://localhost:9200"])

    def test_construction_failure_propagates(self):
        with (
            patch("elasticsearch.AsyncElasticsearch", side_effect=RuntimeError("bad config")),
            pytest.raises(RuntimeError, match="bad config"),
        ):
            ElasticsearchBackend()._get_client()


class TestIndexHelpers:
    def test_indices_for_tiers_excludes_archive_and_uses_prefix(self):
        backend = ElasticsearchBackend({"index_prefix": "kb"})
        assert backend._indices_for_tiers("t", ["hot", "archive", "warm"]) == ["kb_t_hot", "kb_t_warm"]

    async def test_ensure_index_creates_missing_index(self, backend, client):
        backend._config = {"shards": 5, "replicas": 2}
        await backend._ensure_index("idx", 384)

        client.indices.exists.assert_awaited_once_with(index="idx")
        kwargs = client.indices.create.await_args.kwargs
        assert kwargs["index"] == "idx"
        assert kwargs["body"]["settings"] == {"number_of_shards": 5, "number_of_replicas": 2}
        embedding = kwargs["body"]["mappings"]["properties"]["embedding"]
        assert (embedding["type"], embedding["dims"], embedding["similarity"]) == ("dense_vector", 384, "cosine")

    async def test_ensure_index_skips_existing(self, backend, client):
        client.indices.exists.return_value = True
        await backend._ensure_index("idx", 384)
        client.indices.create.assert_not_awaited()

    async def test_ensure_index_swallows_errors(self, backend, client):
        client.indices.exists.side_effect = RuntimeError("boom")
        await backend._ensure_index("idx", 384)
        client.indices.create.assert_not_awaited()


class TestBuildFilter:
    def test_tenant_only(self, backend):
        assert backend._build_filter("t", None) == [{"term": {"tenant_id": "t"}}]

    def test_all_clauses(self, backend):
        filters = SearchFilter(source_types=["slack"], channels=["dev"], time_from="2024-01-01", time_to="2024-02-01")
        assert backend._build_filter("t", filters, knowledge_base_id="9") == [
            {"term": {"tenant_id": "t"}},
            {"term": {"metadata.knowledge_base_id": 9}},
            {"terms": {"source_type": ["slack"]}},
            {"terms": {"metadata.channel": ["dev"]}},
            {"range": {"occurred_at": {"gte": "2024-01-01", "lte": "2024-02-01"}}},
        ]

    def test_open_ended_range(self, backend):
        assert backend._build_filter("t", SearchFilter(time_to="2024-02-01"))[-1] == {
            "range": {"occurred_at": {"lte": "2024-02-01"}}
        }


class TestSearch:
    async def test_builds_query_and_maps_hits(self, backend, client):
        client.search.return_value = {
            "hits": {
                "total": {"value": 12},
                "hits": [
                    {
                        "_id": "es-1",
                        "_score": 1.5,
                        "_source": {
                            "doc_id": "d1",
                            "external_id": "e1",
                            "source_type": "slack",
                            "content": "hello",
                            "title": "T",
                            "metadata": {"channel": "dev"},
                            "source_url": "https://x",
                            "occurred_at": "2024-01-01",
                            "storage_tier": "warm",
                        },
                    },
                    {"_id": "es-2"},
                ],
            }
        }
        filters = SearchFilter(storage_tiers=["hot", "warm", "archive"])

        resp = await backend.search(TENANT, "9", "hello", filters=filters, limit=5, offset=2)

        kwargs = client.search.await_args.kwargs
        assert kwargs["index"] == f"{HOT},{WARM}"
        body = kwargs["body"]
        assert (body["size"], body["from"]) == (5, 2)
        assert body["query"]["bool"]["must"] == [
            {"multi_match": {"query": "hello", "fields": ["title^2", "content"], "boost": 0.3}}
        ]
        assert body["query"]["bool"]["filter"][:2] == [
            {"term": {"tenant_id": TENANT}},
            {"term": {"metadata.knowledge_base_id": 9}},
        ]

        assert (resp.total_found, resp.backend_used) == (12, "elasticsearch")
        full, bare = resp.results
        assert (full.doc_id, full.external_id, full.source_type, full.content) == ("d1", "e1", "slack", "hello")
        assert (full.score, full.keyword_score, full.vector_score) == (1.5, 1.5, None)
        assert (full.metadata, full.source_url, full.storage_tier) == ({"channel": "dev"}, "https://x", "warm")
        assert (bare.doc_id, bare.content, bare.score, bare.storage_tier) == ("es-2", "", 0.0, "hot")

    async def test_defaults_to_hot_tier_without_filters(self, backend, client):
        await backend.search(TENANT, None, "q")
        assert client.search.await_args.kwargs["index"] == HOT

    async def test_archive_only_skips_search(self, backend, client):
        resp = await backend.search(TENANT, "9", "q", filters=SearchFilter(storage_tiers=["archive"]))
        assert (resp.results, resp.total_found) == ([], 0)
        client.search.assert_not_awaited()

    async def test_search_error_returns_empty(self, backend, client):
        client.search.side_effect = RuntimeError("timeout")
        resp = await backend.search(TENANT, "9", "q")
        assert (resp.results, resp.total_found, resp.took_ms, resp.backend_used) == ([], 0, 0, "elasticsearch")


class TestIndexDocuments:
    DOCS = [
        {"doc_id": "a", "content": "x", "embedding": [0.1, 0.2], "metadata": {"k": 1}},
        {"doc_id": "b", "storage_tier": "warm"},
        {"doc_id": "c", "storage_tier": "archive"},
    ]

    async def test_groups_by_tier_and_bulk_indexes(self, backend, client):
        bulk = AsyncMock(side_effect=[(1, []), (0, [{"error": "x"}])])
        with (
            patch("elasticsearch.helpers.async_bulk", bulk),
            patch.object(backend, "_ensure_index", AsyncMock()) as ens,
        ):
            out = await backend.index_documents(TENANT, "9", self.DOCS)

        assert out == {"indexed": 1, "failed": 1}
        assert [c.args for c in ens.await_args_list] == [(HOT, 2), (WARM, 1536)]
        assert bulk.await_count == 2
        bulk_client, actions = bulk.await_args_list[0].args
        assert bulk_client is client
        assert bulk.await_args_list[0].kwargs == {"raise_on_error": False}
        assert actions == [
            {
                "_index": HOT,
                "_id": "a",
                "_source": {
                    "doc_id": "a",
                    "external_id": "",
                    "source_type": "",
                    "title": None,
                    "content": "x",
                    "embedding": [0.1, 0.2],
                    "source_url": None,
                    "occurred_at": None,
                    "storage_tier": "hot",
                    "tenant_id": TENANT,
                    "metadata": {"k": 1},
                },
            }
        ]

    async def test_bulk_exception_fails_whole_tier(self, backend):
        with (
            patch("elasticsearch.helpers.async_bulk", AsyncMock(side_effect=RuntimeError("boom"))),
            patch.object(backend, "_ensure_index", AsyncMock()),
        ):
            out = await backend.index_documents(TENANT, "9", [{"doc_id": "a"}, {"doc_id": "b"}])
        assert out == {"indexed": 0, "failed": 2}


class TestDeleteAndUpdateTier:
    async def test_delete_sums_both_tiers(self, backend, client):
        assert await backend.delete_documents(TENANT, "9", ["a", "b"]) == 4
        assert [c.kwargs["index"] for c in client.delete_by_query.await_args_list] == [HOT, WARM]
        assert client.delete_by_query.await_args.kwargs["body"] == {"query": {"terms": {"doc_id": ["a", "b"]}}}

    async def test_delete_tolerates_missing_index(self, backend, client):
        client.delete_by_query.side_effect = [RuntimeError("index_not_found"), {"deleted": 1}]
        assert await backend.delete_documents(TENANT, "9", ["a"]) == 1

    async def test_update_tier(self, backend, client):
        client.update_by_query.side_effect = [{"updated": 2}, RuntimeError("index_not_found")]
        assert await backend.update_tier(TENANT, "9", ["a"], "warm") == 2
        body = client.update_by_query.await_args_list[0].kwargs["body"]
        assert body["script"] == {"source": "ctx._source.storage_tier = 'warm'", "lang": "painless"}
        assert body["query"] == {"terms": {"doc_id": ["a"]}}


class TestHealthCheck:
    async def test_green(self, backend):
        assert await backend.health_check() == {"status": "ok", "cluster_status": "green"}

    async def test_red_is_degraded(self, backend, client):
        client.cluster.health.return_value = {"status": "red"}
        assert await backend.health_check() == {"status": "degraded", "cluster_status": "red"}

    async def test_unreachable(self, backend, client):
        client.cluster.health.side_effect = ConnectionError("refused")
        assert await backend.health_check() == {"status": "down", "error": "refused"}
