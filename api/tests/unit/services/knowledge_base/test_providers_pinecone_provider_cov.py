"""Unit tests for the Pinecone vector DB provider (client fully mocked)."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from src.services.knowledge_base.providers import pinecone_provider as mod
from src.services.knowledge_base.providers.pinecone_provider import PineconeProvider


@pytest.fixture
def provider():
    p = PineconeProvider({"api_key": "pk-test", "environment": "eu-west-1", "cloud": "gcp"})
    p.client = MagicMock()
    return p


@pytest.fixture
def index(provider):
    idx = MagicMock()
    provider.client.Index.return_value = idx
    return idx


def _disconnected():
    return PineconeProvider({"api_key": "pk-test"})


class TestInitAndConnect:
    def test_requires_api_key(self, monkeypatch):
        monkeypatch.delenv("PINECONE_API_KEY", raising=False)
        with pytest.raises(ValueError, match="API key is required"):
            PineconeProvider({})

    def test_platform_key_fallback(self, monkeypatch):
        monkeypatch.setenv("PINECONE_API_KEY", "platform-key")
        p = PineconeProvider({})
        assert p.api_key == "platform-key"
        assert p.uses_platform_key is True

    def test_connect_creates_client(self):
        p = _disconnected()
        with patch.object(mod, "Pinecone") as pc:
            p.connect()
        pc.assert_called_once_with(api_key="pk-test")
        assert p.client is pc.return_value

    def test_connect_failure_raises_connection_error(self):
        p = _disconnected()
        with (
            patch.object(mod, "Pinecone", side_effect=RuntimeError("boom")),
            pytest.raises(ConnectionError, match="boom"),
        ):
            p.connect()

    def test_disconnect_clears_client(self, provider):
        provider.disconnect()
        assert provider.client is None


class TestNotConnected:
    @pytest.mark.parametrize(
        "call",
        [
            lambda p: p.create_collection("c", 3),
            lambda p: p.delete_collection("c"),
            lambda p: p.collection_exists("c"),
            lambda p: p.add_vectors("c", []),
            lambda p: p.search("c", [0.1]),
            lambda p: p.delete_vectors("c", ["a"]),
            lambda p: p.update_vector("c", "a", vector=[0.1]),
            lambda p: p.get_collection_info("c"),
        ],
    )
    def test_raises_connection_error(self, call):
        with pytest.raises(ConnectionError, match="Not connected"):
            call(_disconnected())

    def test_health_check_false_when_not_connected(self):
        assert _disconnected().health_check() is False


class TestCollections:
    def test_create_collection_maps_metric(self, provider):
        with patch.object(mod, "ServerlessSpec") as spec:
            provider.create_collection("idx", 8, "dot_product")
        spec.assert_called_once_with(cloud="gcp", region="eu-west-1")
        provider.client.create_index.assert_called_once_with(
            name="idx", dimension=8, metric="dotproduct", spec=spec.return_value
        )

    def test_create_collection_unknown_metric_defaults_to_cosine(self, provider):
        with patch.object(mod, "ServerlessSpec"):
            provider.create_collection("idx", 8, "weird")
        assert provider.client.create_index.call_args.kwargs["metric"] == "cosine"

    def test_create_collection_failure(self, provider):
        provider.client.create_index.side_effect = RuntimeError("exists")
        with patch.object(mod, "ServerlessSpec"), pytest.raises(ValueError, match="Failed to create index: exists"):
            provider.create_collection("idx", 8)

    def test_delete_collection(self, provider):
        provider.delete_collection("idx")
        provider.client.delete_index.assert_called_once_with("idx")

    def test_delete_collection_blocked_for_platform_key(self, monkeypatch):
        monkeypatch.setenv("PINECONE_API_KEY", "platform-key")
        p = PineconeProvider({})
        p.client = MagicMock()
        with pytest.raises(PermissionError):
            p.delete_collection("idx")
        p.client.delete_index.assert_not_called()

    def test_delete_collection_failure_reraises(self, provider):
        provider.client.delete_index.side_effect = RuntimeError("nope")
        with pytest.raises(RuntimeError, match="nope"):
            provider.delete_collection("idx")

    def test_collection_exists(self, provider):
        provider.client.list_indexes.return_value = [SimpleNamespace(name="a"), SimpleNamespace(name="b")]
        assert provider.collection_exists("b") is True
        assert provider.collection_exists("z") is False

    def test_collection_exists_error_returns_false(self, provider):
        provider.client.list_indexes.side_effect = RuntimeError("down")
        assert provider.collection_exists("a") is False

    def test_get_collection_info(self, provider, index):
        index.describe_index_stats.return_value = SimpleNamespace(total_vector_count=42)
        provider.client.describe_index.return_value = SimpleNamespace(dimension=16, metric="cosine")
        assert provider.get_collection_info("idx") == {
            "name": "idx",
            "dimension": 16,
            "vector_count": 42,
            "distance_metric": "cosine",
        }

    def test_get_collection_info_failure(self, provider, index):
        index.describe_index_stats.side_effect = RuntimeError("bad")
        with pytest.raises(RuntimeError, match="bad"):
            provider.get_collection_info("idx")

    def test_health_check(self, provider):
        assert provider.health_check() is True
        provider.client.list_indexes.side_effect = RuntimeError("down")
        assert provider.health_check() is False


class TestVectors:
    def test_add_vectors_batches_and_generates_ids(self, provider, index):
        vectors = [{"vector": [float(i)]} for i in range(150)]
        vectors[0] = {"id": "fixed", "vector": [0.0], "payload": {"k": "v"}}
        ids = provider.add_vectors("idx", vectors)
        assert len(ids) == 150
        assert ids[0] == "fixed"
        assert len(set(ids)) == 150
        assert index.upsert.call_count == 2
        first_batch = index.upsert.call_args_list[0].kwargs["vectors"]
        assert len(first_batch) == 100
        assert first_batch[0] == {"id": "fixed", "values": [0.0], "metadata": {"k": "v"}}
        assert "namespace" not in index.upsert.call_args_list[0].kwargs

    def test_add_vectors_with_namespace(self, provider, index):
        ids = provider.add_vectors("idx", [{"id": "a", "vector": [1.0]}], namespace="kb_1")
        assert ids == ["a"]
        index.upsert.assert_called_once_with(vectors=[{"id": "a", "values": [1.0], "metadata": {}}], namespace="kb_1")

    def test_add_vectors_failure(self, provider, index):
        index.upsert.side_effect = RuntimeError("quota")
        with pytest.raises(ValueError, match="Failed to add vectors: quota"):
            provider.add_vectors("idx", [{"vector": [1.0]}])

    def test_search_applies_threshold_and_namespace(self, provider, index):
        index.query.return_value = SimpleNamespace(
            matches=[
                SimpleNamespace(id="a", score=0.9, metadata={"t": 1}),
                SimpleNamespace(id="b", score=0.2, metadata={"t": 2}),
            ]
        )
        out = provider.search("idx", [0.1], limit=5, filters={"f": 1}, score_threshold=0.5, namespace="ns")
        assert out == [{"id": "a", "score": 0.9, "payload": {"t": 1}}]
        index.query.assert_called_once_with(
            vector=[0.1], top_k=5, filter={"f": 1}, include_metadata=True, namespace="ns"
        )

    def test_search_without_threshold_returns_all(self, provider, index):
        index.query.return_value = SimpleNamespace(matches=[SimpleNamespace(id="a", score=0.1, metadata=None)])
        out = provider.search("idx", [0.1])
        assert out == [{"id": "a", "score": 0.1, "payload": None}]
        assert "namespace" not in index.query.call_args.kwargs

    def test_search_failure_reraises(self, provider, index):
        index.query.side_effect = RuntimeError("timeout")
        with pytest.raises(RuntimeError, match="timeout"):
            provider.search("idx", [0.1])

    def test_delete_vectors(self, provider, index):
        provider.delete_vectors("idx", ["a", "b"])
        index.delete.assert_called_once_with(ids=["a", "b"])

    def test_delete_vectors_namespace(self, provider, index):
        provider.delete_vectors("idx", ["a"], namespace="ns")
        index.delete.assert_called_once_with(ids=["a"], namespace="ns")

    def test_delete_vectors_failure(self, provider, index):
        index.delete.side_effect = RuntimeError("bad")
        with pytest.raises(RuntimeError, match="bad"):
            provider.delete_vectors("idx", ["a"])

    def test_update_vector_with_values(self, provider, index):
        provider.update_vector("idx", "a", vector=[1.0])
        index.upsert.assert_called_once_with(vectors=[{"id": "a", "values": [1.0], "metadata": {}}])

    def test_update_payload_only_fetches_existing_values(self, provider, index):
        index.fetch.return_value = SimpleNamespace(vectors={"a": SimpleNamespace(values=[3.0])})
        provider.update_vector("idx", "a", payload={"x": 1})
        index.fetch.assert_called_once_with(ids=["a"])
        index.upsert.assert_called_once_with(vectors=[{"id": "a", "values": [3.0], "metadata": {"x": 1}}])

    def test_update_payload_only_missing_vector(self, provider, index):
        index.fetch.return_value = SimpleNamespace(vectors={})
        with pytest.raises(ValueError, match="Vector a not found"):
            provider.update_vector("idx", "a", payload={"x": 1})
        index.upsert.assert_not_called()

    def test_update_vector_noop_when_nothing_given(self, provider, index):
        provider.update_vector("idx", "a")
        index.upsert.assert_not_called()
        index.fetch.assert_not_called()
