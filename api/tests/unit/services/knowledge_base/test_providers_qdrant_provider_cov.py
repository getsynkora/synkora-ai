"""Unit tests for the Qdrant vector DB provider (client fully mocked)."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from qdrant_client.models import Distance, Filter, PointStruct

from src.services.knowledge_base.providers import qdrant_provider as mod
from src.services.knowledge_base.providers.qdrant_provider import QdrantProvider

VID = "11111111-1111-1111-1111-111111111111"


@pytest.fixture
def provider():
    p = QdrantProvider({})
    p.client = MagicMock()
    return p


class TestConnect:
    def test_connect_without_its_own_qdrant_is_refused(self):
        # No shared default: a knowledge base without a URL or host cannot connect
        p = QdrantProvider({"timeout": 5, "api_key": "k"})
        with patch.object(mod, "QdrantClient") as qc, pytest.raises(ConnectionError, match="no Qdrant URL"):
            p.connect()
        qc.assert_not_called()

    def test_connect_with_host_and_port(self):
        p = QdrantProvider({"host": "qdrant.example.com", "port": 7000, "timeout": 5, "api_key": "k"})
        with (
            patch.object(mod, "QdrantClient") as qc,
            patch("src.services.security.url_validator.check_network_target", return_value=None),
        ):
            p.connect()
        qc.assert_called_once_with(host="qdrant.example.com", port=7000, api_key="k", timeout=5)
        assert p.client is qc.return_value

    def test_connect_failure_wrapped(self):
        p = QdrantProvider({"url": "https://qdrant.example.com"})
        with (
            patch("src.services.security.url_validator.check_network_target", return_value=None),
            patch.object(mod, "QdrantClient", side_effect=RuntimeError("refused")),
            pytest.raises(ConnectionError, match="Failed to connect to Qdrant: refused"),
        ):
            p.connect()

    def test_connect_rejects_url_with_credentials(self):
        p = QdrantProvider({"url": "http://user:pw@example.com:6333"})
        with patch.object(mod, "QdrantClient") as qc, pytest.raises(ConnectionError, match="embedded credentials"):
            p.connect()
        qc.assert_not_called()

    def test_connect_with_allowed_url(self):
        p = QdrantProvider({"url": "https://qdrant.example.com", "api_key": "k"})
        with (
            patch.object(mod, "QdrantClient") as qc,
            patch("src.services.security.url_validator.check_network_target", return_value=None) as check,
            patch("src.config.settings.settings.qdrant_url", "http://platform-qdrant:6333"),
        ):
            p.connect()
        check.assert_called_once_with("qdrant.example.com", 6333)
        qc.assert_called_once_with(url="https://qdrant.example.com", api_key="k", timeout=30)

    def test_connect_blocked_destination(self):
        p = QdrantProvider({"host": "10.0.0.9", "port": "7000"})
        with (
            patch.object(mod, "QdrantClient") as qc,
            patch("src.services.security.url_validator.check_network_target", return_value="private address") as check,
            patch("src.config.settings.settings.qdrant_url", "http://platform-qdrant:6333"),
            pytest.raises(ConnectionError, match="Qdrant destination not allowed: private address"),
        ):
            p.connect()
        check.assert_called_once_with("10.0.0.9", 7000)
        qc.assert_not_called()

    def test_the_platform_qdrant_url_gets_no_exemption(self):
        p = QdrantProvider({"url": "http://Platform-Qdrant:6333"})
        with (
            patch.object(mod, "QdrantClient") as qc,
            patch("src.services.security.url_validator.check_network_target", return_value="private address") as check,
            patch("src.config.settings.settings.qdrant_url", "http://platform-qdrant"),
            pytest.raises(ConnectionError, match="not allowed"),
        ):
            p.connect()
        check.assert_called_once_with("platform-qdrant", 6333)
        qc.assert_not_called()

    def test_disconnect_closes_client(self, provider):
        client = provider.client
        provider.disconnect()
        client.close.assert_called_once_with()
        assert provider.client is None

    def test_disconnect_without_client_is_noop(self):
        p = QdrantProvider({})
        p.disconnect()
        assert p.client is None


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
            call(QdrantProvider({}))

    def test_health_check_false(self):
        assert QdrantProvider({}).health_check() is False


class TestCollections:
    @pytest.mark.parametrize(
        ("metric", "expected"),
        [
            ("cosine", Distance.COSINE),
            ("EUCLIDEAN", Distance.EUCLID),
            ("dot_product", Distance.DOT),
            ("x", Distance.COSINE),
        ],
    )
    def test_create_collection(self, provider, metric, expected):
        provider.create_collection("col", 4, metric)
        kwargs = provider.client.create_collection.call_args.kwargs
        assert kwargs["collection_name"] == "col"
        assert kwargs["vectors_config"].size == 4
        assert kwargs["vectors_config"].distance == expected

    def test_create_collection_failure(self, provider):
        provider.client.create_collection.side_effect = RuntimeError("dup")
        with pytest.raises(ValueError, match="Failed to create collection: dup"):
            provider.create_collection("col", 4)

    def test_delete_collection(self, provider):
        provider.delete_collection("col")
        provider.client.delete_collection.assert_called_once_with(collection_name="col")

    def test_delete_collection_failure(self, provider):
        provider.client.delete_collection.side_effect = RuntimeError("bad")
        with pytest.raises(RuntimeError, match="bad"):
            provider.delete_collection("col")

    def test_collection_exists(self, provider):
        provider.client.get_collections.return_value = SimpleNamespace(collections=[SimpleNamespace(name="a")])
        assert provider.collection_exists("a") is True
        assert provider.collection_exists("b") is False

    def test_collection_exists_error(self, provider):
        provider.client.get_collections.side_effect = RuntimeError("down")
        assert provider.collection_exists("a") is False

    def test_get_collection_info(self, provider):
        vectors = SimpleNamespace(size=8, distance=Distance.COSINE)
        provider.client.get_collection.return_value = SimpleNamespace(
            points_count=7, config=SimpleNamespace(params=SimpleNamespace(vectors=vectors))
        )
        assert provider.get_collection_info("col") == {
            "name": "col",
            "dimension": 8,
            "vector_count": 7,
            "distance_metric": "cosine",
        }

    def test_get_collection_info_failure(self, provider):
        provider.client.get_collection.side_effect = RuntimeError("missing")
        with pytest.raises(RuntimeError, match="missing"):
            provider.get_collection_info("col")

    def test_health_check(self, provider):
        assert provider.health_check() is True
        provider.client.get_collections.side_effect = RuntimeError("down")
        assert provider.health_check() is False


class TestVectors:
    def test_add_vectors(self, provider):
        ids = provider.add_vectors("col", [{"id": VID, "vector": [0.1], "payload": {"a": 1}}, {"vector": [0.2]}])
        assert ids[0] == VID
        assert len(ids) == 2
        points = provider.client.upsert.call_args.kwargs["points"]
        assert all(isinstance(p, PointStruct) for p in points)
        assert points[0].payload == {"a": 1}
        assert points[1].payload == {}

    def test_add_vectors_failure(self, provider):
        provider.client.upsert.side_effect = RuntimeError("full")
        with pytest.raises(ValueError, match="Failed to add vectors: full"):
            provider.add_vectors("col", [{"vector": [0.2]}])

    def test_search_builds_filter(self, provider):
        provider.client.search.return_value = [SimpleNamespace(id=5, score=0.7, payload={"t": "x"})]
        out = provider.search("col", [0.1], limit=3, filters={"kb": "1"}, score_threshold=0.4)
        assert out == [{"id": "5", "score": 0.7, "payload": {"t": "x"}}]
        kwargs = provider.client.search.call_args.kwargs
        assert isinstance(kwargs["query_filter"], Filter)
        assert kwargs["query_filter"].must[0].key == "kb"
        assert kwargs["limit"] == 3
        assert kwargs["score_threshold"] == 0.4

    def test_search_without_filter(self, provider):
        provider.client.search.return_value = []
        assert provider.search("col", [0.1]) == []
        assert provider.client.search.call_args.kwargs["query_filter"] is None

    def test_search_failure(self, provider):
        provider.client.search.side_effect = RuntimeError("timeout")
        with pytest.raises(RuntimeError, match="timeout"):
            provider.search("col", [0.1])

    def test_delete_vectors(self, provider):
        provider.delete_vectors("col", ["a"])
        provider.client.delete.assert_called_once_with(collection_name="col", points_selector=["a"])

    def test_delete_vectors_failure(self, provider):
        provider.client.delete.side_effect = RuntimeError("bad")
        with pytest.raises(RuntimeError, match="bad"):
            provider.delete_vectors("col", ["a"])

    def test_update_vector(self, provider):
        provider.update_vector("col", VID, vector=[0.5])
        point = provider.client.upsert.call_args.kwargs["points"][0]
        assert point.vector == [0.5]
        assert point.payload == {}
        provider.client.set_payload.assert_not_called()

    def test_update_payload_only(self, provider):
        provider.update_vector("col", VID, payload={"a": 2})
        provider.client.set_payload.assert_called_once_with(collection_name="col", payload={"a": 2}, points=[VID])
        provider.client.upsert.assert_not_called()

    def test_update_failure(self, provider):
        provider.client.set_payload.side_effect = RuntimeError("bad")
        with pytest.raises(RuntimeError, match="bad"):
            provider.update_vector("col", VID, payload={"a": 2})
