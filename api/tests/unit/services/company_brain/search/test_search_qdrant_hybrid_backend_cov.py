"""Additional unit tests for QdrantHybridBackend (client, filters, search, indexing, tiers)."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.company_brain.search import qdrant_hybrid_backend as mod
from src.services.company_brain.search.base import SearchFilter
from src.services.company_brain.search.qdrant_hybrid_backend import QdrantHybridBackend, _collection_name, _point_id

TENANT = "tenant-abc"
HOT = "cb_tenantabc_9_hot"
WARM = "cb_tenantabc_9_warm"


def _point(doc_id, score, **payload):
    return SimpleNamespace(id=f"pid-{doc_id}", score=score, payload={"doc_id": doc_id, **payload})


@pytest.fixture
def client():
    c = MagicMock()
    c.get_collection = AsyncMock()
    c.create_collection = AsyncMock()
    c.query_points = AsyncMock(return_value=SimpleNamespace(points=[]))
    c.upsert = AsyncMock()
    c.delete = AsyncMock()
    c.set_payload = AsyncMock()
    c.get_collections = AsyncMock(return_value=SimpleNamespace(collections=[1, 2, 3]))
    return c


@pytest.fixture
def backend(client):
    b = QdrantHybridBackend()
    b._client = client
    return b


def test_point_id_is_deterministic_uuid():
    assert _point_id("C0B0_1786959431.976139_0") == _point_id("C0B0_1786959431.976139_0")
    assert uuid.UUID(_point_id("a")) != uuid.UUID(_point_id("b"))


class TestGetClient:
    def test_config_overrides_settings_and_client_is_cached(self):
        backend = QdrantHybridBackend({"url": "http://q:6333", "api_key": "k"})
        settings = SimpleNamespace(qdrant_url="http://ignored", qdrant_api_key="ignored")
        with (
            patch.object(mod, "get_settings", return_value=settings),
            patch("qdrant_client.AsyncQdrantClient") as client_cls,
        ):
            first = backend._get_client()
            assert backend._get_client() is first
        client_cls.assert_called_once_with(url="http://q:6333", api_key="k")

    def test_falls_back_to_settings_then_localhost(self):
        settings = SimpleNamespace(qdrant_url=None, qdrant_api_key="sk")
        with (
            patch.object(mod, "get_settings", return_value=settings),
            patch("qdrant_client.AsyncQdrantClient") as client_cls,
        ):
            QdrantHybridBackend()._get_client()
        client_cls.assert_called_once_with(url="http://localhost:6333", api_key="sk")

    def test_construction_failure_propagates(self):
        with (
            patch.object(mod, "get_settings", side_effect=RuntimeError("no settings")),
            pytest.raises(RuntimeError, match="no settings"),
        ):
            QdrantHybridBackend()._get_client()


class TestEnsureCollection:
    async def test_existing_collection_is_left_alone(self, backend, client):
        await backend._ensure_collection(TENANT, "9", "hot")
        client.get_collection.assert_awaited_once_with(HOT)
        client.create_collection.assert_not_awaited()


class TestBuildFilter:
    def test_no_filters(self, backend):
        assert backend._build_filter(TENANT, None) is None

    def test_all_conditions(self, backend):
        filters = SearchFilter(source_types=["slack"], channels=["dev"], authors=["alice"], time_from=1.0, time_to=2.0)
        built = backend._build_filter(TENANT, filters)

        by_key = {cond.key: cond for cond in built.must}
        assert list(by_key) == [
            "metadata.tenant_id",
            "source_type",
            "metadata.channel",
            "metadata.author",
            "occurred_at",
        ]
        assert by_key["metadata.tenant_id"].match.value == TENANT
        assert by_key["source_type"].match.any == ["slack"]
        assert by_key["metadata.channel"].match.any == ["dev"]
        assert by_key["metadata.author"].match.any == ["alice"]
        assert (by_key["occurred_at"].range.gte, by_key["occurred_at"].range.lte) == (1.0, 2.0)

    def test_tenant_condition_always_present(self, backend):
        built = backend._build_filter(TENANT, SearchFilter())
        assert [cond.key for cond in built.must] == ["metadata.tenant_id"]

    def test_invalid_filter_values_degrade_to_no_filter(self, backend):
        assert backend._build_filter(TENANT, SearchFilter(time_from=object())) is None

    def test_collections_for_tiers_skips_archive(self, backend):
        assert backend._collections_for_tiers(TENANT, "9", ["hot", "archive", "warm"]) == [HOT, WARM]


class TestSearch:
    async def test_merges_tiers_sorted_and_limited(self, backend, client):
        client.query_points.side_effect = [
            SimpleNamespace(points=[_point("a", 0.2, content="A", metadata={"k": 1}, storage_tier="hot")]),
            SimpleNamespace(points=[_point("b", 0.9), _point("c", 0.5)]),
        ]
        filters = SearchFilter(storage_tiers=["hot", "warm"])

        resp = await backend.search(TENANT, "9", "q", query_vector=[0.1], filters=filters, limit=2)

        assert [r.doc_id for r in resp.results] == ["b", "c"]
        assert (resp.total_found, resp.backend_used) == (2, "qdrant_hybrid")
        first = client.query_points.await_args_list[0].kwargs
        assert first["collection_name"] == HOT
        assert (first["query"], first["using"], first["limit"], first["with_payload"]) == ([0.1], "dense", 2, True)
        assert first["query_filter"].must[0].key == "metadata.tenant_id"
        assert client.query_points.await_args_list[1].kwargs["collection_name"] == WARM

    async def test_without_query_vector_returns_nothing(self, backend, client):
        resp = await backend.search(TENANT, "9", "q")
        assert resp.results == []
        client.query_points.assert_not_awaited()

    async def test_failing_collection_is_skipped(self, backend, client):
        client.query_points.side_effect = [RuntimeError("404"), SimpleNamespace(points=[_point("b", 0.9)])]
        resp = await backend.search(
            TENANT, "9", "q", query_vector=[0.1], filters=SearchFilter(storage_tiers=["hot", "warm"])
        )
        assert [r.doc_id for r in resp.results] == ["b"]


class TestPointToResult:
    def test_full_payload(self, backend):
        point = _point(
            "d1",
            0.7,
            external_id=42,
            source_type="slack",
            content="hello",
            title="T",
            metadata={"channel": "dev"},
            source_url="https://x",
            occurred_at="2024-01-01",
            storage_tier="warm",
        )
        result = backend._point_to_result(point)
        assert (result.doc_id, result.external_id, result.source_type) == ("d1", "42", "slack")
        assert (result.content, result.title, result.score) == ("hello", "T", 0.7)
        assert (result.metadata, result.source_url, result.occurred_at, result.storage_tier) == (
            {"channel": "dev"},
            "https://x",
            "2024-01-01",
            "warm",
        )

    def test_missing_payload_uses_point_id_and_defaults(self, backend):
        result = backend._point_to_result(SimpleNamespace(id="pid", payload=None))
        assert (result.doc_id, result.external_id, result.source_type, result.content) == ("pid", "", "unknown", "")
        assert (result.score, result.metadata, result.storage_tier) == (0.0, {}, "hot")


class TestIndexDocuments:
    async def test_upserts_points_per_tier_and_counts_missing_embeddings(self, backend, client):
        docs = [
            {
                "doc_id": "a",
                "content": "x",
                "embedding": [0.1, 0.2],
                "sparse_indices": [1],
                "sparse_values": [0.5],
                "metadata": {"k": 1},
            },
            {"doc_id": "no-emb"},
            {"doc_id": "w", "embedding": [0.3], "storage_tier": "warm"},
            {"doc_id": "arch", "embedding": [0.3], "storage_tier": "archive"},
        ]
        with patch.object(backend, "_ensure_collection", AsyncMock()) as ensure:
            out = await backend.index_documents(TENANT, "9", docs)

        assert out == {"indexed": 2, "failed": 1}
        assert [c.args for c in ensure.await_args_list] == [(TENANT, "9", "hot", 2), (TENANT, "9", "warm", 1)]
        hot_call, warm_call = client.upsert.await_args_list
        assert hot_call.kwargs["collection_name"] == HOT
        (point,) = hot_call.kwargs["points"]
        assert point.id == _point_id("a")
        assert point.vector["dense"] == [0.1, 0.2]
        assert (point.vector["sparse"].indices, point.vector["sparse"].values) == ([1], [0.5])
        assert point.payload["doc_id"] == "a"
        assert point.payload["metadata"] == {"k": 1, "tenant_id": TENANT}
        assert point.payload["storage_tier"] == "hot"
        assert warm_call.kwargs["collection_name"] == WARM
        assert list(warm_call.kwargs["points"][0].vector) == ["dense"]

    async def test_upsert_failure_counts_points_as_failed(self, backend, client):
        client.upsert.side_effect = RuntimeError("boom")
        with patch.object(backend, "_ensure_collection", AsyncMock()):
            out = await backend.index_documents(TENANT, "9", [{"doc_id": "a", "embedding": [0.1]}])
        assert out == {"indexed": 0, "failed": 1}

    async def test_no_embeddings_means_no_upsert(self, backend, client):
        with patch.object(backend, "_ensure_collection", AsyncMock()) as ensure:
            out = await backend.index_documents(TENANT, "9", [{"doc_id": "a"}])
        assert out == {"indexed": 0, "failed": 1}
        assert ensure.await_args.args == (TENANT, "9", "hot", 1536)
        client.upsert.assert_not_awaited()


class TestDeleteAndUpdateTier:
    async def test_delete_uses_uuid_point_ids_in_both_tiers(self, backend, client):
        assert await backend.delete_documents(TENANT, "9", ["a", "b"]) == 4
        assert [c.kwargs["collection_name"] for c in client.delete.await_args_list] == [HOT, WARM]
        assert client.delete.await_args.kwargs["points_selector"].points == [_point_id("a"), _point_id("b")]

    async def test_delete_tolerates_missing_collection(self, backend, client):
        client.delete.side_effect = [RuntimeError("404"), None]
        assert await backend.delete_documents(TENANT, "9", ["a"]) == 1

    async def test_update_tier_sets_payload_on_other_tier_only(self, backend, client):
        assert await backend.update_tier(TENANT, "9", ["a", "b"], "warm") == 2
        client.set_payload.assert_awaited_once_with(
            collection_name=HOT, payload={"storage_tier": "warm"}, points=[_point_id("a"), _point_id("b")]
        )

    async def test_update_tier_to_archive_touches_both_and_tolerates_errors(self, backend, client):
        client.set_payload.side_effect = [RuntimeError("404"), None]
        assert await backend.update_tier(TENANT, "9", ["a"], "archive") == 1
        assert client.set_payload.await_count == 2


class TestHealthCheck:
    async def test_ok(self, backend):
        assert await backend.health_check() == {"status": "ok", "collections": 3}

    async def test_down(self, backend, client):
        client.get_collections.side_effect = ConnectionError("refused")
        assert await backend.health_check() == {"status": "down", "error": "refused"}


def test_collection_name_truncates_long_tenant_ids():
    assert _collection_name("a" * 40, "9", "hot") == f"cb_{'a' * 32}_9_hot"
