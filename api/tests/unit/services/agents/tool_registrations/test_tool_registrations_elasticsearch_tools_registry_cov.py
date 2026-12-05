"""Unit tests for the Elasticsearch tool wrappers (inline search, background and auto deferral)."""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.tool_registrations.elasticsearch_tools_registry import register_elasticsearch_tools

TOOLS = "src.services.agents.internal_tools.elasticsearch_tools"
DEFER = "src.services.agents.adk_tools._maybe_defer_to_background"
ES_SERVICE = "src.services.search.elasticsearch_service.ElasticsearchService"


@pytest.fixture
def tools():
    """Register the wrappers against mocked internal tool functions."""
    search = AsyncMock(return_value={"success": True, "hits": []})
    list_indices = AsyncMock(return_value={"indices": ["a"]})
    index_stats = AsyncMock(return_value={"document_count": 3})
    registry = MagicMock()
    with (
        patch(f"{TOOLS}.internal_elasticsearch_search", search),
        patch(f"{TOOLS}.internal_elasticsearch_list_indices", list_indices),
        patch(f"{TOOLS}.internal_elasticsearch_get_index_stats", index_stats),
    ):
        register_elasticsearch_tools(registry)
    wrappers = {call.kwargs["name"]: call.kwargs["function"] for call in registry.register_tool.call_args_list}
    return SimpleNamespace(
        search_wrapper=wrappers["internal_elasticsearch_search"],
        list_wrapper=wrappers["internal_elasticsearch_list_indices"],
        stats_wrapper=wrappers["internal_elasticsearch_get_index_stats"],
        search=search,
        list_indices=list_indices,
        index_stats=index_stats,
        registry=registry,
    )


def _ctx(scalar=None, execute_error=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = scalar
    session = MagicMock()
    session.execute = AsyncMock(return_value=result, side_effect=execute_error)
    return SimpleNamespace(tenant_id=uuid.uuid4(), db_session=session)


def _es_connection(**overrides):
    values = {
        "id": uuid.uuid4(),
        "host": "es.local",
        "port": 9200,
        "username": "elastic",
        "password_encrypted": "enc",
        "connection_params": None,
        "get_password": MagicMock(return_value="s3cret"),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _es_service(stats):
    service = MagicMock()
    service.get_index_stats = AsyncMock(return_value=stats)
    service.close = AsyncMock()
    return service


def test_registers_three_tools(tools):
    names = [call.kwargs["name"] for call in tools.registry.register_tool.call_args_list]
    assert names == [
        "internal_elasticsearch_search",
        "internal_elasticsearch_list_indices",
        "internal_elasticsearch_get_index_stats",
    ]
    search_params = tools.registry.register_tool.call_args_list[0].kwargs["parameters"]
    assert search_params["required"] == ["connection_name", "index_pattern", "query"]


class TestSimpleWrappers:
    async def test_list_indices_forwards_connection_and_context(self, tools):
        ctx = _ctx()
        result = await tools.list_wrapper(config={"_runtime_context": ctx}, connection_name="Main ES")
        assert result == {"indices": ["a"]}
        tools.list_indices.assert_awaited_once_with(connection_name="Main ES", runtime_context=ctx)

    async def test_index_stats_forwards_arguments_without_config(self, tools):
        result = await tools.stats_wrapper(connection_name="Main ES", index_pattern="logs-*")
        assert result == {"document_count": 3}
        tools.index_stats.assert_awaited_once_with(
            connection_name="Main ES", index_pattern="logs-*", runtime_context=None
        )

    async def test_search_without_runtime_context_runs_inline(self, tools):
        result = await tools.search_wrapper(connection_name="Main ES", index_pattern="logs-*", query="boom")
        assert result == {"success": True, "hits": []}
        tools.search.assert_awaited_once_with(
            connection_name="Main ES",
            index_pattern="logs-*",
            query="boom",
            filters=None,
            limit=10,
            runtime_context=None,
        )


class TestBackgroundDeferral:
    async def test_defers_with_dsl_built_from_search_params(self, tools):
        conn_id = uuid.uuid4()
        ctx = _ctx(scalar=conn_id)
        deferred = {"status": "queued", "task_id": "t1"}
        with patch(DEFER, AsyncMock(return_value=deferred)) as defer:
            result = await tools.search_wrapper(
                config={"_runtime_context": ctx},
                connection_name="Main ES",
                index_pattern="logs-*",
                query="timeout error",
                limit=25,
                filters={"date_range": {"field": "@timestamp", "gte": "now-1d"}},
                background=True,
            )

        assert result == deferred
        tools.search.assert_not_awaited()
        kwargs = defer.await_args.kwargs
        assert kwargs["connection_id"] == str(conn_id)
        assert kwargs["tenant_id"] == str(ctx.tenant_id)
        assert kwargs["db_session"] is ctx.db_session
        assert kwargs["config"] == {"background": True, "_runtime_context": ctx}
        assert json.loads(kwargs["query"]) == {
            "query": {
                "bool": {
                    "must": [{"multi_match": {"query": "timeout error", "fields": ["*"], "type": "best_fields"}}],
                    "filter": [{"range": {"@timestamp": {"gte": "now-1d", "lte": None}}}],
                }
            },
            "size": 25,
            "index": "logs-*",
        }

    @pytest.mark.parametrize("query", ["", "*", " All Records "])
    async def test_wildcard_queries_become_match_all(self, tools, query):
        connection_name = str(uuid.uuid4())  # UUID-shaped names are also matched against the id column
        ctx = _ctx(scalar=uuid.uuid4())
        with patch(DEFER, AsyncMock(return_value={"status": "queued"})) as defer:
            await tools.search_wrapper(
                config={"_runtime_context": ctx}, connection_name=connection_name, query=query, background=True
            )
        assert json.loads(defer.await_args.kwargs["query"]) == {"query": {"match_all": {}}, "size": 10}
        stmt = ctx.db_session.execute.await_args.args[0]
        assert " OR " in str(stmt)

    async def test_falls_back_to_inline_when_deferral_declines(self, tools):
        ctx = _ctx(scalar=uuid.uuid4())
        with patch(DEFER, AsyncMock(return_value=None)) as defer:
            result = await tools.search_wrapper(
                config={"_runtime_context": ctx}, connection_name="Main ES", query="q", background=True
            )
        defer.assert_awaited_once()
        assert result == {"success": True, "hits": []}
        tools.search.assert_awaited_once()

    async def test_unknown_connection_runs_inline(self, tools):
        ctx = _ctx(scalar=None)
        with patch(DEFER, AsyncMock()) as defer:
            result = await tools.search_wrapper(
                config={"_runtime_context": ctx}, connection_name="Missing", query="q", background=True
            )
        defer.assert_not_awaited()
        assert result == {"success": True, "hits": []}
        assert tools.search.await_args.kwargs["runtime_context"] is ctx

    async def test_lookup_failure_runs_inline(self, tools):
        ctx = _ctx(execute_error=RuntimeError("db down"))
        with patch(DEFER, AsyncMock()) as defer:
            result = await tools.search_wrapper(
                config={"_runtime_context": ctx}, connection_name="Main ES", query="q", background=True
            )
        defer.assert_not_awaited()
        assert result == {"success": True, "hits": []}


class TestAutoDeferral:
    async def test_large_index_is_deferred_automatically(self, tools):
        conn = _es_connection()
        ctx = _ctx(scalar=conn)
        service = _es_service({"success": True, "document_count": 5000})
        with (
            patch(ES_SERVICE, return_value=service) as service_cls,
            patch(DEFER, AsyncMock(return_value={"status": "queued"})) as defer,
        ):
            result = await tools.search_wrapper(
                config={"_runtime_context": ctx}, connection_name="Main ES", index_pattern="logs-*", query="boom"
            )

        assert result == {"status": "queued", "auto_deferred": True, "total_hits": 5000}
        service_cls.assert_called_once_with(
            {"host": "es.local", "port": 9200, "username": "elastic", "password": "s3cret", "connection_params": {}}
        )
        service.get_index_stats.assert_awaited_once_with("logs-*")
        service.close.assert_awaited_once()
        kwargs = defer.await_args.kwargs
        assert kwargs["connection_id"] == str(conn.id)
        assert json.loads(kwargs["query"]) == {
            "query": {"multi_match": {"query": "boom", "fields": ["*"], "type": "best_fields"}},
            "size": 10,
            "index": "logs-*",
        }
        tools.search.assert_not_awaited()

    async def test_large_index_runs_inline_when_deferral_declines(self, tools):
        ctx = _ctx(scalar=_es_connection(password_encrypted=None))
        service = _es_service({"success": True, "document_count": 101})
        with patch(ES_SERVICE, return_value=service) as service_cls, patch(DEFER, AsyncMock(return_value=None)):
            result = await tools.search_wrapper(
                config={"_runtime_context": ctx}, connection_name=str(uuid.uuid4()), query="boom"
            )
        assert result == {"success": True, "hits": []}
        assert service_cls.call_args.args[0]["password"] is None
        tools.search.assert_awaited_once()

    @pytest.mark.parametrize(
        "stats",
        [{"success": True, "document_count": 100}, {"success": False, "document_count": 9999}],
    )
    async def test_small_or_unknown_index_runs_inline(self, tools, stats):
        ctx = _ctx(scalar=_es_connection())
        with patch(ES_SERVICE, return_value=_es_service(stats)), patch(DEFER, AsyncMock()) as defer:
            result = await tools.search_wrapper(
                config={"_runtime_context": ctx}, connection_name="Main ES", query="boom", limit=7
            )
        defer.assert_not_awaited()
        assert result == {"success": True, "hits": []}
        assert tools.search.await_args.kwargs["limit"] == 7

    async def test_password_decryption_failure_connects_without_password(self, tools):
        conn = _es_connection(get_password=MagicMock(side_effect=ValueError("bad key")))
        ctx = _ctx(scalar=conn)
        service = _es_service({"success": True, "document_count": 1})
        with patch(ES_SERVICE, return_value=service) as service_cls, patch(DEFER, AsyncMock()):
            result = await tools.search_wrapper(config={"_runtime_context": ctx}, connection_name="Main ES", query="q")
        assert service_cls.call_args.args[0]["password"] is None
        assert result == {"success": True, "hits": []}

    async def test_unknown_connection_skips_the_stats_check(self, tools):
        ctx = _ctx(scalar=None)
        with patch(ES_SERVICE) as service_cls, patch(DEFER, AsyncMock()) as defer:
            result = await tools.search_wrapper(config={"_runtime_context": ctx}, connection_name="Missing", query="q")
        service_cls.assert_not_called()
        defer.assert_not_awaited()
        assert result == {"success": True, "hits": []}

    async def test_context_without_session_skips_the_lookup(self, tools):
        ctx = SimpleNamespace(tenant_id=uuid.uuid4(), db_session=None)
        with patch(ES_SERVICE) as service_cls:
            result = await tools.search_wrapper(config={"_runtime_context": ctx}, connection_name="Main ES", query="q")
        service_cls.assert_not_called()
        assert result == {"success": True, "hits": []}

    async def test_stats_failure_runs_inline(self, tools):
        ctx = _ctx(scalar=_es_connection())
        service = _es_service({})
        service.get_index_stats = AsyncMock(side_effect=RuntimeError("es unreachable"))
        with patch(ES_SERVICE, return_value=service), patch(DEFER, AsyncMock()) as defer:
            result = await tools.search_wrapper(config={"_runtime_context": ctx}, connection_name="Main ES", query="q")
        defer.assert_not_awaited()
        assert result == {"success": True, "hits": []}
        tools.search.assert_awaited_once()
