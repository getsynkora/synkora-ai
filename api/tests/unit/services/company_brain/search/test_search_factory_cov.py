"""Unit tests for the Company Brain search backend factory."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.services.company_brain.search import factory
from src.services.company_brain.search.elasticsearch_backend import ElasticsearchBackend
from src.services.company_brain.search.postgres_fts_backend import PostgresFTSBackend
from src.services.company_brain.search.qdrant_hybrid_backend import QdrantHybridBackend


@pytest.fixture(autouse=True)
def clean_cache(monkeypatch):
    monkeypatch.setattr(factory, "_cache", {})


class TestBuildBackend:
    @pytest.mark.parametrize(
        ("backend_type", "cls"),
        [
            ("qdrant_hybrid", QdrantHybridBackend),
            ("postgres_fts", PostgresFTSBackend),
            ("elasticsearch", ElasticsearchBackend),
        ],
    )
    def test_builds_each_backend_with_config(self, backend_type, cls):
        backend = factory._build_backend(backend_type, {"k": "v"})
        assert isinstance(backend, cls)
        assert backend._config == {"k": "v"}

    def test_typesense_not_implemented(self):
        with pytest.raises(NotImplementedError, match="Typesense"):
            factory._build_backend("typesense", {})

    def test_unknown_backend(self):
        with pytest.raises(ValueError, match="Unknown Company Brain search backend: 'solr'"):
            factory._build_backend("solr", {})


class TestGetSearchBackend:
    def test_caches_per_type_and_config(self):
        first = factory.get_search_backend("postgres_fts")
        assert factory.get_search_backend("postgres_fts") is first
        other = factory.get_search_backend("postgres_fts", {"language": "german"})
        assert other is not first
        assert other._lang == "german"

    def test_type_from_settings(self):
        settings = SimpleNamespace(company_brain_search_backend="elasticsearch")
        with patch("src.config.settings.get_settings", return_value=settings):
            assert isinstance(factory.get_search_backend(), ElasticsearchBackend)

    def test_defaults_to_qdrant(self):
        with patch("src.config.settings.get_settings", return_value=SimpleNamespace()):
            assert isinstance(factory.get_search_backend(), QdrantHybridBackend)

    def test_invalidate_cache_forces_rebuild(self):
        first = factory.get_search_backend("postgres_fts")
        factory.invalidate_cache()
        assert factory.get_search_backend("postgres_fts") is not first


class TestStableHash:
    def test_key_order_does_not_matter(self):
        assert factory._stable_hash({"a": 1, "b": 2}) == factory._stable_hash({"b": 2, "a": 1})
        assert len(factory._stable_hash(None)) == 8

    def test_unserialisable_config_uses_default(self):
        assert factory._stable_hash({"x": object()}) == "default"
