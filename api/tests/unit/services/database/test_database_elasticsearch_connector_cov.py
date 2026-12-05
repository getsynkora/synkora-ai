"""Error-path and branch coverage for ElasticsearchConnector."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from elasticsearch.exceptions import NotFoundError

from src.models.database_connection import DatabaseConnection
from src.services.database.elasticsearch_connector import ElasticsearchConnector


@pytest.fixture
def connector():
    conn = MagicMock(spec=DatabaseConnection)
    conn.host = "es.internal"
    conn.port = 9200
    conn.username = "user"
    conn.password_encrypted = None
    conn.connection_params = None
    return ElasticsearchConnector(conn)


@pytest.fixture
def client(connector):
    c = MagicMock()
    c.search = AsyncMock()
    c.count = AsyncMock()
    c.cat.indices = AsyncMock()
    c.indices.get_mapping = AsyncMock()
    c.indices.get_settings = AsyncMock()
    connector.client = c
    return c


def _not_found():
    return NotFoundError("missing", MagicMock(status=404), {})


class TestRequiresClient:
    @pytest.mark.parametrize(
        ("method", "args"),
        [
            ("execute_search", ("idx", {})),
            ("execute_count", ("idx",)),
            ("get_indices", ()),
            ("get_index_mapping", ("idx",)),
            ("get_index_settings", ("idx",)),
            ("execute_aggregation", ("idx", {})),
        ],
    )
    async def test_methods_raise_before_connect(self, connector, method, args):
        with pytest.raises(RuntimeError, match="Client not initialized"):
            await getattr(connector, method)(*args)


class TestElasticsearchConnectorBranches:
    async def test_connect_without_password_uses_no_auth_and_http(self, connector):
        es_client = MagicMock()
        es_client.info = AsyncMock(return_value={})
        with patch(
            "src.services.database.elasticsearch_connector.AsyncElasticsearch", return_value=es_client
        ) as es_cls:
            assert await connector.connect() is True
        kwargs = es_cls.call_args.kwargs
        assert kwargs["hosts"] == ["http://es.internal:9200"]
        assert kwargs["verify_certs"] is False
        assert "basic_auth" not in kwargs

    async def test_test_connection_when_connect_fails(self, connector):
        with patch.object(connector, "connect", AsyncMock(return_value=False)):
            result = await connector.test_connection()
        assert result == {"success": False, "message": "Failed to establish connection", "details": {}}

    async def test_test_connection_exception(self, connector):
        with patch.object(connector, "connect", AsyncMock(side_effect=ConnectionError("refused"))):
            result = await connector.test_connection()
        assert result == {"success": False, "message": "Connection test failed: refused", "details": {}}

    async def test_execute_count_with_query(self, connector, client):
        client.count.return_value = {"count": 12}
        query = {"term": {"status": "open"}}
        assert await connector.execute_count("tickets", query) == {"success": True, "count": 12}
        client.count.assert_awaited_once_with(index="tickets", query=query)

    async def test_execute_count_error(self, connector, client):
        client.count.side_effect = RuntimeError("shard failure")
        assert await connector.execute_count("tickets") == {"success": False, "count": 0, "error": "shard failure"}

    async def test_get_indices_error(self, connector, client):
        client.cat.indices.side_effect = RuntimeError("timeout")
        assert await connector.get_indices() == {"success": False, "indices": [], "error": "timeout"}

    async def test_get_index_mapping_generic_error(self, connector, client):
        client.indices.get_mapping.side_effect = RuntimeError("bad gateway")
        assert await connector.get_index_mapping("idx") == {"success": False, "error": "bad gateway"}

    async def test_get_index_settings_success(self, connector, client):
        client.indices.get_settings.return_value = {"idx": {"settings": {"index": {"number_of_shards": "1"}}}}
        result = await connector.get_index_settings("idx")
        assert result == {"success": True, "index": "idx", "settings": {"index": {"number_of_shards": "1"}}}

    async def test_get_index_settings_not_found(self, connector, client):
        client.indices.get_settings.side_effect = _not_found()
        assert await connector.get_index_settings("idx") == {"success": False, "error": "Index 'idx' not found"}

    async def test_get_index_settings_generic_error(self, connector, client):
        client.indices.get_settings.side_effect = RuntimeError("oops")
        assert await connector.get_index_settings("idx") == {"success": False, "error": "oops"}

    async def test_get_sample_documents_error(self, connector):
        # No client connected: execute_search raises and the wrapper reports it.
        result = await connector.get_sample_documents("idx")
        assert result["success"] is False
        assert result["results"] == []
        assert "Client not initialized" in result["error"]

    async def test_execute_aggregation_with_query(self, connector, client):
        client.search.return_value = {"aggregations": {"by_status": {"buckets": []}}, "took": 4}
        aggs = {"by_status": {"terms": {"field": "status"}}}
        query = {"match_all": {}}
        result = await connector.execute_aggregation("tickets", aggs, query)
        assert result == {"success": True, "aggregations": {"by_status": {"buckets": []}}, "took": 4}
        client.search.assert_awaited_once_with(index="tickets", size=0, aggs=aggs, query=query)

    async def test_execute_aggregation_error(self, connector, client):
        client.search.side_effect = RuntimeError("too many buckets")
        result = await connector.execute_aggregation("tickets", {})
        assert result == {"success": False, "aggregations": {}, "error": "too many buckets"}
