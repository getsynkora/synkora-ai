"""Unit tests for the PostgreSQL full-text search backend."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.company_brain.search.base import SearchFilter
from src.services.company_brain.search.postgres_fts_backend import PostgresFTSBackend


@pytest.fixture
def conn():
    conn = MagicMock()
    conn.fetch = AsyncMock(return_value=[])
    conn.fetchval = AsyncMock(return_value=1)
    conn.close = AsyncMock()
    with (
        patch("asyncpg.connect", AsyncMock(return_value=conn)) as connect,
        patch("src.config.settings.get_settings", return_value=SimpleNamespace(database_url="postgresql://x")),
    ):
        conn.connect = connect
        yield conn


class TestInit:
    def test_language_config(self):
        assert PostgresFTSBackend()._lang == "english"
        assert PostgresFTSBackend({"language": "german"})._lang == "german"

    def test_get_session_uses_session_factory(self):
        sentinel = object()
        with patch("src.core.database.SessionLocal", return_value=sentinel):
            assert PostgresFTSBackend()._get_session() is sentinel


class TestBuildWhere:
    def test_tenant_only(self):
        assert PostgresFTSBackend()._build_where("t1", None) == ("dsd.tenant_id = $1", ["t1"])

    def test_all_filters_are_parameterised_in_order(self):
        filters = SearchFilter(source_types=["SLACK", "JIRA"], time_from="2024-01-01", time_to="2024-02-01")
        where, params = PostgresFTSBackend()._build_where("t1", filters, knowledge_base_id="9")
        assert where == (
            "dsd.tenant_id = $1 AND ds.knowledge_base_id = $2 AND ds.type IN ($3, $4)"
            " AND dsd.source_created_at >= $5 AND dsd.source_created_at <= $6"
        )
        assert params == ["t1", 9, "SLACK", "JIRA", "2024-01-01", "2024-02-01"]

    def test_empty_filter_adds_nothing(self):
        where, params = PostgresFTSBackend()._build_where("t1", SearchFilter())
        assert (where, params) == ("dsd.tenant_id = $1", ["t1"])


class TestSearch:
    async def test_maps_rows_and_renumbers_placeholders(self, conn):
        conn.fetch.return_value = [
            {
                "doc_id": "1",
                "external_id": None,
                "source_type": "SLACK",
                "content": None,
                "title": "T",
                "score": 0.25,
                "doc_metadata": {"channel": "dev"},
                "external_url": "https://x",
                "occurred_at": "2024-01-01",
            }
        ]
        backend = PostgresFTSBackend({"language": "simple"})
        filters = SearchFilter(source_types=["SLACK"])

        resp = await backend.search("t1", "9", "hello", filters=filters, limit=5, offset=10)

        sql, *params = conn.fetch.await_args.args
        assert params == ["hello", "t1", 9, "SLACK"]
        assert "dsd.tenant_id = $2 AND ds.knowledge_base_id = $3 AND ds.type IN ($4)" in sql
        assert "plainto_tsquery('simple', $1)" in sql
        assert "LIMIT 5" in sql
        assert "OFFSET 10" in sql
        conn.connect.assert_awaited_once_with("postgresql://x")
        conn.close.assert_awaited_once()

        assert (resp.total_found, resp.backend_used) == (1, "postgres_fts")
        result = resp.results[0]
        assert (result.doc_id, result.external_id, result.content, result.title) == ("1", "", "", "T")
        assert (result.score, result.keyword_score, result.vector_score) == (0.25, 0.25, None)
        assert result.metadata == {"channel": "dev"}
        assert (result.source_url, result.occurred_at) == ("https://x", "2024-01-01")

    async def test_query_failure_returns_empty_response_and_closes(self, conn):
        conn.fetch.side_effect = RuntimeError("syntax error")
        resp = await PostgresFTSBackend().search("t1", None, "hello")
        assert (resp.results, resp.total_found, resp.took_ms, resp.backend_used) == ([], 0, 0, "postgres_fts")
        conn.close.assert_awaited_once()


class TestIndexlessOperations:
    async def test_counts_are_echoed(self):
        backend = PostgresFTSBackend()
        assert await backend.index_documents("t1", "9", [{}, {}]) == {"indexed": 2, "failed": 0}
        assert await backend.delete_documents("t1", "9", ["a", "b", "c"]) == 3
        assert await backend.update_tier("t1", "9", ["a"], "warm") == 1


class TestHealthCheck:
    async def test_ok(self, conn):
        assert await PostgresFTSBackend().health_check() == {"status": "ok", "backend": "postgres_fts"}
        conn.fetchval.assert_awaited_once_with("SELECT 1")
        conn.close.assert_awaited_once()

    async def test_down(self, conn):
        conn.connect.side_effect = OSError("connection refused")
        assert await PostgresFTSBackend().health_check() == {"status": "down", "error": "connection refused"}
