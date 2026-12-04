"""Unit tests for the Company Brain multi-domain retriever (fan-out, merge, fallbacks)."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.company_brain.query import retriever
from src.services.company_brain.query.router import QueryIntent
from src.services.company_brain.search.base import SearchFilter, SearchResult

DS = "src.services.company_brain.domain_service"
TENANT = str(uuid.uuid4())


def _r(doc_id, score, source_type="slack"):
    return SearchResult(
        doc_id=doc_id,
        external_id=doc_id,
        source_type=source_type,
        content=f"content {doc_id}",
        title=None,
        score=score,
        vector_score=None,
        keyword_score=None,
        metadata={},
        source_url=None,
        occurred_at=None,
    )


def _domain(slug, weight=1.0, active=True):
    return {"id": f"id-{slug}", "slug": slug, "is_active": active, "rerank_weight": weight}


class TestRetrieve:
    async def test_domain_path_filters_to_requested_active_domains(self):
        domains = [_domain("eng"), _domain("ops"), _domain("old", active=False)]
        fan_out = AsyncMock(return_value=[_r("a", 0.9), _r("b", 0.8)])
        db = object()
        intent = QueryIntent(domains=["eng", "old"])
        with (
            patch(f"{DS}.get_domains_cached", AsyncMock(return_value=domains)),
            patch(f"{DS}.get_domain_source_types", AsyncMock()) as get_types,
            patch.object(retriever, "_fan_out_by_domain", fan_out),
            patch.object(retriever, "_fan_out_by_source_type", AsyncMock()) as legacy,
        ):
            out = await retriever.retrieve(TENANT, "q", intent, limit=1, db=db)

        assert [r.doc_id for r in out] == ["a"]
        kwargs = fan_out.await_args.kwargs
        assert [d["slug"] for d in kwargs["domains"]] == ["eng"]
        assert kwargs["get_source_types_fn"] is get_types
        assert (kwargs["tenant_id"], kwargs["query"], kwargs["limit"], kwargs["db"]) == (TENANT, "q", 1, db)
        legacy.assert_not_awaited()

    async def test_no_requested_domains_searches_all_active(self):
        domains = [_domain("eng"), _domain("old", active=False)]
        fan_out = AsyncMock(return_value=[])
        with (
            patch(f"{DS}.get_domains_cached", AsyncMock(return_value=domains)),
            patch.object(retriever, "_fan_out_by_domain", fan_out),
        ):
            assert await retriever.retrieve(TENANT, "q", QueryIntent(), db=object()) == []
        assert [d["slug"] for d in fan_out.await_args.kwargs["domains"]] == ["eng"]

    @pytest.mark.parametrize(
        "domains",
        [[], [_domain("old", active=False)], [_domain("eng")]],
        ids=["no-domains", "no-active-domains", "requested-domain-not-configured"],
    )
    async def test_falls_back_to_source_type_mode(self, domains):
        legacy = AsyncMock(return_value=[_r("x", 0.5)])
        intent = QueryIntent(domains=["missing"])
        with (
            patch(f"{DS}.get_domains_cached", AsyncMock(return_value=domains)),
            patch.object(retriever, "_fan_out_by_domain", AsyncMock()) as fan_out,
            patch.object(retriever, "_fan_out_by_source_type", legacy),
        ):
            out = await retriever.retrieve(TENANT, "q", intent, limit=7, db=object())

        assert [r.doc_id for r in out] == ["x"]
        fan_out.assert_not_awaited()
        legacy.assert_awaited_once_with(TENANT, "q", intent, 7)

    async def test_domain_lookup_failure_falls_back(self):
        legacy = AsyncMock(return_value=[_r("x", 0.5)])
        with (
            patch(f"{DS}.get_domains_cached", AsyncMock(side_effect=RuntimeError("db down"))),
            patch.object(retriever, "_fan_out_by_source_type", legacy),
        ):
            out = await retriever.retrieve(TENANT, "q", QueryIntent(), db=object())
        assert [r.doc_id for r in out] == ["x"]

    async def test_without_db_uses_source_type_mode(self):
        legacy = AsyncMock(return_value=[_r("x", 0.5), _r("y", 0.4)])
        with patch.object(retriever, "_fan_out_by_source_type", legacy):
            out = await retriever.retrieve(TENANT, "q", QueryIntent(entities=["alice"]), limit=1)
        assert [r.doc_id for r in out] == ["x"]

    async def test_graph_hits_are_merged_ahead_of_vector_results(self):
        graph = [_r("g", 0.95)]
        with (
            patch.object(retriever, "_graph_expand", AsyncMock(return_value=graph)),
            patch.object(
                retriever,
                "_fan_out_by_source_type",
                AsyncMock(return_value=[_r("g", 0.99), _r("v", 0.97), _r("w", 0.1)]),
            ),
        ):
            out = await retriever.retrieve(TENANT, "q", QueryIntent(), limit=2)
        assert [(r.doc_id, r.score) for r in out] == [("v", 0.97), ("g", 0.95)]


class TestGraphExpandGuards:
    async def test_invalid_tenant_uuid(self):
        db = MagicMock(execute=AsyncMock())
        assert await retriever._graph_expand("not-a-uuid", QueryIntent(entities=["alice"]), db) == []
        db.execute.assert_not_awaited()

    async def test_blank_entity_names_are_ignored(self):
        db = MagicMock(execute=AsyncMock())
        assert await retriever._graph_expand(TENANT, QueryIntent(entities=["  ", ""]), db) == []
        db.execute.assert_not_awaited()


class TestFanOutByDomain:
    async def test_weights_scores_skips_empty_and_failed_domains(self):
        domains = [_domain("eng", weight=2.0), _domain("empty"), _domain("broken"), {"id": "id-nw", "slug": "nw"}]
        types = {"id-eng": ["slack"], "id-empty": [], "id-nw": ["jira"]}

        async def get_types(domain_id, tenant_id, db):
            assert tenant_id == TENANT
            if domain_id == "id-broken":
                raise RuntimeError("boom")
            return types[domain_id]

        async def search(tenant_id, query, filters, limit):
            if filters.source_types == ["slack"]:
                return [_r("a", 0.3), _r("b", 0.1)]
            return [_r("c", 0.5)]

        intent = QueryIntent(time_from="2024-01-01", time_to="2024-02-01", tiers=["hot", "warm"])
        with patch.object(retriever, "_search_with_filter", AsyncMock(side_effect=search)) as search_mock:
            out = await retriever._fan_out_by_domain(TENANT, "q", intent, domains, 2, object(), get_types)

        assert [(r.doc_id, r.score) for r in out] == [("a", 0.6), ("c", 0.5)]
        assert search_mock.await_count == 2
        _tenant, _query, filters, per_domain = search_mock.await_args_list[0].args
        assert per_domain == 10
        assert filters == SearchFilter(
            source_types=["slack"], time_from="2024-01-01", time_to="2024-02-01", storage_tiers=["hot", "warm"]
        )


class TestFanOutBySourceType:
    async def test_single_source_type_is_one_search(self):
        search = AsyncMock(return_value=[_r("a", 0.2)])
        intent = QueryIntent(source_types=["slack"], time_from="2024-01-01")
        with patch.object(retriever, "_search_with_filter", search):
            out = await retriever._fan_out_by_source_type(TENANT, "q", intent, 3)

        assert [r.doc_id for r in out] == ["a"]
        tenant, query, filters, limit = search.await_args.args
        assert (tenant, query, limit) == (TENANT, "q", 3)
        assert filters.source_types == ["slack"]
        assert filters.time_from == "2024-01-01"

    async def test_multiple_sources_fan_out_and_tolerate_failures(self):
        async def search(tenant_id, query, filters, limit):
            assert limit == 10
            (source,) = filters.source_types
            if source == "jira":
                raise RuntimeError("boom")
            return [_r(f"{source}-1", {"slack": 0.4, "github": 0.9}[source], source)]

        intent = QueryIntent(source_types=["slack", "jira", "github"], use_pageindex=True)
        with patch.object(retriever, "_search_with_filter", AsyncMock(side_effect=search)):
            out = await retriever._fan_out_by_source_type(TENANT, "q", intent, 5)

        assert [r.doc_id for r in out] == ["github-1", "slack-1"]

    async def test_defaults_to_all_source_types_and_applies_limit(self):
        seen = []

        async def search(tenant_id, query, filters, limit):
            seen.extend(filters.source_types)
            return [_r(filters.source_types[0], 0.5)]

        with patch.object(retriever, "_search_with_filter", AsyncMock(side_effect=search)):
            out = await retriever._fan_out_by_source_type(TENANT, "q", QueryIntent(), 3)

        assert sorted(seen) == sorted(retriever._all_source_types())
        assert len(out) == 3


class TestSharedHelpers:
    async def test_search_with_filter_returns_backend_results(self):
        results = [_r("a", 0.1)]
        backend = MagicMock()
        backend.search = AsyncMock(return_value=SimpleNamespace(results=results))
        filters = SearchFilter(source_types=["slack"])
        with patch.object(retriever, "get_search_backend", return_value=backend):
            out = await retriever._search_with_filter(TENANT, "q", filters, 4, knowledge_base_id="9")

        assert out is results
        backend.search.assert_awaited_once_with(
            tenant_id=TENANT, knowledge_base_id="9", query="q", filters=filters, limit=4
        )

    async def test_search_with_filter_swallows_backend_errors(self):
        with patch.object(retriever, "get_search_backend", side_effect=RuntimeError("no backend")):
            assert await retriever._search_with_filter(TENANT, "q", SearchFilter(), 4) == []

    async def test_pageindex_placeholder_returns_nothing(self):
        assert await retriever._fetch_pageindex(TENANT, "q", QueryIntent()) == []

    def test_all_source_types(self):
        types = retriever._all_source_types()
        assert len(types) == len(set(types)) == 10
        assert {"slack", "github", "google_drive"} <= set(types)
