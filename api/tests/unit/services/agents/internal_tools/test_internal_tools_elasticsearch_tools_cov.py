"""Coverage tests for src/services/agents/internal_tools/elasticsearch_tools.py."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.internal_tools import elasticsearch_tools
from src.services.agents.internal_tools.elasticsearch_tools import (
    _get_typesafe_client,
    internal_elasticsearch_get_index_stats,
    internal_elasticsearch_list_indices,
    internal_elasticsearch_search,
)

ES_SERVICE = "src.services.search.elasticsearch_service.ElasticsearchService"
RESOLVER = "src.services.agents.credential_resolver.CredentialResolver"


def _connection(**overrides):
    conn = MagicMock()
    conn.status = "active"
    conn.host = "es.local"
    conn.port = 9200
    conn.username = "elastic"
    conn.password_encrypted = "enc"
    conn.get_password.return_value = "pw"
    conn.connection_params = None
    for key, value in overrides.items():
        setattr(conn, key, value)
    return conn


def _runtime(connection):
    db = MagicMock()
    db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=connection)))
    # The connection is attached to the agent (per-agent allow-list).
    allowed = [str(connection.id)] if connection is not None else []
    return SimpleNamespace(tenant_id=uuid.uuid4(), db_session=db, allowed_database_connections=allowed)


def _es(**methods):
    service = MagicMock()
    service.close = AsyncMock()
    for name, value in methods.items():
        setattr(service, name, value)
    return service


class TestGetTypesafeClient:
    async def test_no_runtime_context(self):
        assert await _get_typesafe_client(None) is None

    async def test_no_credentials(self):
        with patch(RESOLVER) as resolver:
            resolver.return_value.get_typesafe_credentials = AsyncMock(return_value=None)
            assert await _get_typesafe_client(object()) is None

    async def test_builds_client(self):
        with (
            patch(RESOLVER) as resolver,
            patch("src.core.typesafe_client.make_typesafe_client", return_value="client") as make,
        ):
            resolver.return_value.get_typesafe_credentials = AsyncMock(return_value={"api_key": "k"})
            assert await _get_typesafe_client(object()) == "client"
        make.assert_called_once_with({"api_key": "k"})

    async def test_errors_are_swallowed(self):
        with patch(RESOLVER, side_effect=RuntimeError("no resolver")):
            assert await _get_typesafe_client(object()) is None


class TestSearch:
    async def test_requires_db_session(self):
        ctx = SimpleNamespace(tenant_id="t", db_session=None)
        result = await internal_elasticsearch_search("conn", "idx", "q", runtime_context=ctx)
        assert result == {"success": False, "error": "No database session in runtime context"}

    async def test_password_decrypt_failure(self):
        conn = _connection()
        conn.get_password.side_effect = ValueError("bad key")
        result = await internal_elasticsearch_search("conn", "idx", "q", runtime_context=_runtime(conn))
        assert result == {"success": False, "error": "Failed to decrypt connection password"}

    async def test_success_by_uuid_filters_results_and_caps_limit(self):
        hits = [
            {"id": "1", "source": {"title": "First", "body": "x", "skip": None}},
            {"id": "2", "source": {"name": "Second"}},
        ]
        service = _es(search=AsyncMock(return_value={"success": True, "total": 2, "took_ms": 4, "results": hits}))
        with (
            patch(ES_SERVICE, return_value=service) as service_cls,
            patch.object(elasticsearch_tools, "_get_typesafe_client", AsyncMock(return_value=None)),
        ):
            result = await internal_elasticsearch_search(
                str(uuid.uuid4()),
                "logs_*",
                "error",
                filters={"term_filters": {"a": "b"}},
                limit=500,
                runtime_context=_runtime(_connection()),
            )

        assert result["success"] is True
        assert result["message"] == "Found 2 results in 4ms"
        assert result["results"] == hits
        assert result["triage"]["applied"] is False
        service_cls.assert_called_once_with(
            {"host": "es.local", "port": 9200, "username": "elastic", "password": "pw", "connection_params": {}}
        )
        service.search.assert_awaited_once_with(
            index_pattern="logs_*", query="error", filters={"term_filters": {"a": "b"}}, size=100
        )
        service.close.assert_awaited_once()

    async def test_failed_search_passes_through_without_triage(self):
        service = _es(search=AsyncMock(return_value={"success": False, "error": "index missing"}))
        with patch(ES_SERVICE, return_value=service):
            result = await internal_elasticsearch_search(
                "conn", "idx", "q", runtime_context=_runtime(_connection(password_encrypted=None))
            )
        assert result == {"success": False, "error": "index missing"}

    async def test_inner_exception(self):
        service = _es(search=AsyncMock(side_effect=RuntimeError("es down")))
        with patch(ES_SERVICE, return_value=service):
            result = await internal_elasticsearch_search("conn", "idx", "q", runtime_context=_runtime(_connection()))
        assert result == {"success": False, "error": "es down", "results": []}


class TestListIndices:
    async def test_requires_db_session(self):
        ctx = SimpleNamespace(tenant_id="t", db_session=None)
        result = await internal_elasticsearch_list_indices("conn", runtime_context=ctx)
        assert result == {"success": False, "error": "No database session in runtime context"}

    async def test_connection_not_found(self):
        result = await internal_elasticsearch_list_indices("missing", runtime_context=_runtime(None))
        assert result == {"success": False, "error": "Connection 'missing' not found"}

    async def test_password_decrypt_failure(self):
        conn = _connection()
        conn.get_password.side_effect = ValueError("bad key")
        result = await internal_elasticsearch_list_indices("conn", runtime_context=_runtime(conn))
        assert result == {"success": False, "error": "Failed to decrypt connection password"}

    @pytest.mark.parametrize("name", ["Main ES", str(uuid.uuid4())])
    async def test_success(self, name):
        service = _es(get_indices=AsyncMock(return_value=["a", "b", "c"]))
        with patch(ES_SERVICE, return_value=service) as service_cls:
            result = await internal_elasticsearch_list_indices(
                name, runtime_context=_runtime(_connection(connection_params={"use_ssl": True}))
            )
        assert result == {"success": True, "indices": ["a", "b", "c"], "count": 3, "message": "Found 3 indices"}
        assert service_cls.call_args.args[0]["connection_params"] == {"use_ssl": True}
        service.close.assert_awaited_once()

    async def test_inner_exception(self):
        service = _es(get_indices=AsyncMock(side_effect=RuntimeError("timeout")))
        with patch(ES_SERVICE, return_value=service):
            result = await internal_elasticsearch_list_indices("conn", runtime_context=_runtime(_connection()))
        assert result == {"success": False, "error": "timeout"}


class TestIndexStats:
    async def test_requires_tenant_id(self):
        ctx = SimpleNamespace(tenant_id=None, db_session=MagicMock())
        result = await internal_elasticsearch_get_index_stats("conn", "idx", runtime_context=ctx)
        assert result == {"success": False, "error": "No tenant ID in runtime context"}

    async def test_requires_db_session(self):
        ctx = SimpleNamespace(tenant_id="t", db_session=None)
        result = await internal_elasticsearch_get_index_stats("conn", "idx", runtime_context=ctx)
        assert result == {"success": False, "error": "No database session in runtime context"}

    async def test_connection_not_found(self):
        result = await internal_elasticsearch_get_index_stats("missing", "idx", runtime_context=_runtime(None))
        assert result == {"success": False, "error": "Connection 'missing' not found"}

    async def test_password_decrypt_failure(self):
        conn = _connection()
        conn.get_password.side_effect = ValueError("bad key")
        result = await internal_elasticsearch_get_index_stats("conn", "idx", runtime_context=_runtime(conn))
        assert result == {"success": False, "error": "Failed to decrypt connection password"}

    @pytest.mark.parametrize("name", ["Main ES", str(uuid.uuid4())])
    async def test_success_adds_message(self, name):
        service = _es(get_index_stats=AsyncMock(return_value={"success": True, "document_count": 42}))
        with patch(ES_SERVICE, return_value=service):
            result = await internal_elasticsearch_get_index_stats(
                name, "logs_*", runtime_context=_runtime(_connection())
            )
        assert result == {"success": True, "document_count": 42, "message": "Index has 42 documents"}
        service.get_index_stats.assert_awaited_once_with("logs_*")
        service.close.assert_awaited_once()

    async def test_failed_stats_have_no_message(self):
        service = _es(get_index_stats=AsyncMock(return_value={"success": False, "error": "nope"}))
        with patch(ES_SERVICE, return_value=service):
            result = await internal_elasticsearch_get_index_stats(
                "conn", "idx", runtime_context=_runtime(_connection())
            )
        assert result == {"success": False, "error": "nope"}

    async def test_inner_exception(self):
        service = _es(get_index_stats=AsyncMock(side_effect=RuntimeError("timeout")))
        with patch(ES_SERVICE, return_value=service):
            result = await internal_elasticsearch_get_index_stats(
                "conn", "idx", runtime_context=_runtime(_connection())
            )
        assert result == {"success": False, "error": "timeout"}
