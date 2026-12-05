"""Unit tests for the Agent Lens quality query aggregations (Elasticsearch mocked)."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.config.settings import settings
from src.services.eval import quality_query

START = datetime(2026, 1, 1, tzinfo=UTC)
END = datetime(2026, 1, 31, tzinfo=UTC)


@pytest.fixture
def es(monkeypatch):
    client = AsyncMock()
    monkeypatch.setattr(quality_query, "_get_es_client", AsyncMock(return_value=client))
    return client


class TestGetEsClient:
    async def test_creates_and_caches_client(self, monkeypatch):
        monkeypatch.setattr(quality_query, "_es_client", None)
        with patch("elasticsearch.AsyncElasticsearch") as es_cls:
            first = await quality_query._get_es_client()
            second = await quality_query._get_es_client()
        assert first is es_cls.return_value
        assert second is first
        es_cls.assert_called_once()

    async def test_returns_existing_client(self, monkeypatch):
        sentinel = object()
        monkeypatch.setattr(quality_query, "_es_client", sentinel)
        assert await quality_query._get_es_client() is sentinel


class TestGetQualityStats:
    async def test_aggregates_feedback_and_outcomes(self, es):
        feedback = {
            "aggregations": {
                "thumbs_up": {"doc_count": 3},
                "thumbs_down": {"doc_count": 1},
                "by_channel": {
                    "buckets": [
                        {"key": "slack", "up": {"doc_count": 3}, "down": {"doc_count": 1}},
                        {"key": "widget", "up": {"doc_count": 0}, "down": {"doc_count": 0}},
                    ]
                },
            }
        }
        outcomes = {
            "aggregations": {
                "by_outcome": {
                    "buckets": [
                        {"key": "success", "doc_count": 6},
                        {"key": "partial", "doc_count": 2},
                        {"key": "failure", "doc_count": 1},
                        {"key": "unknown", "doc_count": 1},
                    ]
                },
                "explicit": {"doc_count": 4},
                "implicit": {"doc_count": 6},
            }
        }

        async def search(index, body):
            return feedback if index == settings.agent_feedback_index else outcomes

        es.search.side_effect = search
        es.count.side_effect = [{"count": 3}, {"count": 3}]
        tenant_id, agent_id = uuid4(), uuid4()

        stats = await quality_query.get_quality_stats(tenant_id, agent_id, START, END)

        assert stats["period_start"] == START.isoformat()
        assert stats["period_end"] == END.isoformat()
        assert stats["satisfaction"] == {
            "total_rated": 4,
            "thumbs_up": 3,
            "thumbs_down": 1,
            "satisfaction_rate": 0.75,
            "by_channel": [
                {"channel": "slack", "satisfaction_rate": 0.75, "rated_count": 4},
                {"channel": "widget", "satisfaction_rate": 0.0, "rated_count": 0},
            ],
        }
        assert stats["outcomes"] == {
            "total_sessions": 10,
            "success": 6,
            "partial": 2,
            "failure": 1,
            "unknown": 1,
            "success_rate": 0.6,
            "explicit_rate": 0.75,
            "implicit_rate": 0.5,
        }
        assert stats["top_disliked_tools"] == []
        assert es.search.await_count == 2
        filters = es.search.call_args.kwargs["body"]["query"]["bool"]["filter"]
        assert {"term": {"agent_id.keyword": str(agent_id)}} in filters
        assert {"term": {"tenant_id.keyword": str(tenant_id)}} in filters

    async def test_empty_aggregations_yield_zero_rates(self, es):
        es.search.return_value = {}
        es.count.return_value = {}

        stats = await quality_query.get_quality_stats(uuid4(), uuid4(), START, END)

        assert stats == quality_query._empty_quality_response(START, END)

    async def test_failed_searches_degrade_to_empty_sections(self, es):
        es.search.side_effect = RuntimeError("es down")
        es.count.side_effect = RuntimeError("es down")

        stats = await quality_query.get_quality_stats(uuid4(), uuid4(), START, END)

        assert stats["satisfaction"]["total_rated"] == 0
        assert stats["outcomes"]["total_sessions"] == 0
        assert stats["outcomes"]["explicit_rate"] == 0.0

    async def test_multi_search_failure_returns_empty_response(self, es, monkeypatch):
        monkeypatch.setattr(quality_query, "_safe_multi_search", AsyncMock(side_effect=RuntimeError("boom")))

        stats = await quality_query.get_quality_stats(uuid4(), uuid4(), START, END)

        assert stats == quality_query._empty_quality_response(START, END)
        es.count.assert_not_awaited()


class TestHelpers:
    async def test_safe_multi_search_replaces_exceptions_with_empty_dicts(self):
        es = MagicMock()
        es.search = AsyncMock(side_effect=[{"a": 1}, RuntimeError("bad")])

        results = await quality_query._safe_multi_search(es, [("i1", {"q": 1}), ("i2", {"q": 2})])

        assert results == [{"a": 1}, {}]
        es.search.assert_any_await(index="i1", body={"q": 1})
        es.search.assert_any_await(index="i2", body={"q": 2})

    async def test_count_helpers_add_source_and_outcome_filters(self):
        es = MagicMock()
        es.count = AsyncMock(return_value={"count": 7})
        base = [{"term": {"agent_id.keyword": "a"}}]

        assert await quality_query._count_explicit_positive(es, settings, base) == 7
        explicit_filters = es.count.call_args.kwargs["body"]["query"]["bool"]["filter"]
        assert explicit_filters == [
            *base,
            {"term": {"source.keyword": "explicit"}},
            {"term": {"outcome.keyword": "success"}},
        ]

        assert await quality_query._count_implicit_success(es, settings, base) == 7
        implicit_filters = es.count.call_args.kwargs["body"]["query"]["bool"]["filter"]
        assert {"term": {"source.keyword": "implicit"}} in implicit_filters
        assert es.count.call_args.kwargs["index"] == settings.agent_outcomes_index

    async def test_count_helpers_return_zero_on_error(self):
        es = MagicMock()
        es.count = AsyncMock(side_effect=RuntimeError("es down"))
        assert await quality_query._count_explicit_positive(es, settings, []) == 0
        assert await quality_query._count_implicit_success(es, settings, []) == 0

    async def test_top_disliked_tools_is_empty_until_supported(self):
        assert await quality_query._get_top_disliked_tools(MagicMock(), settings, []) == []
