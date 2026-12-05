"""Unit tests for MongoDBConnector (motor client mocked)."""

import json
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.database.mongodb_connector import MongoDBConnector

MODULE = "src.services.database.mongodb_connector"
MOTOR_CLIENT = "motor.motor_asyncio.AsyncIOMotorClient"


class _ObjectId:
    def __str__(self):
        return "65a000000000000000000001"


def _db(**overrides):
    conn = MagicMock()
    conn.host = "mongo.internal"
    conn.port = 27018
    conn.database_name = "appdb"
    conn.username = "reader"
    conn.password_encrypted = "enc"
    for key, value in overrides.items():
        setattr(conn, key, value)
    return conn


def _failed(error):
    return {"success": False, "rows": [], "row_count": 0, "columns": [], "error": error}


def _motor_client():
    client = MagicMock(name="motor_client")
    client.admin.command = AsyncMock(return_value={"ok": 1})
    client.server_info = AsyncMock(return_value={"version": "7.0.1"})
    return client


@pytest.fixture
def connector():
    c = MongoDBConnector(_db())
    c._client = _motor_client()
    c._db = MagicMock(name="database")
    return c


def _collection(connector, docs):
    collection = connector._db.__getitem__.return_value
    cursor = collection.find.return_value.limit.return_value
    cursor.to_list = AsyncMock(return_value=docs)
    return collection


class TestConnect:
    async def test_with_credentials(self):
        c = MongoDBConnector(_db(), timeout_ms=1500)
        client = _motor_client()
        with (
            patch(f"{MODULE}.decrypt_value", return_value="pw") as dec,
            patch(MOTOR_CLIENT, return_value=client) as client_cls,
        ):
            assert await c.connect() is True
        dec.assert_called_once_with("enc")
        client_cls.assert_called_once_with(
            "mongodb://reader:pw@mongo.internal:27018/appdb", serverSelectionTimeoutMS=1500
        )
        client.__getitem__.assert_called_once_with("appdb")
        assert c._db is client.__getitem__.return_value
        client.admin.command.assert_awaited_once_with("ping")

    async def test_without_credentials_uses_defaults(self):
        c = MongoDBConnector(_db(host=None, port=None, password_encrypted=None))
        with (
            patch(f"{MODULE}.decrypt_value") as dec,
            patch(MOTOR_CLIENT, return_value=_motor_client()) as client_cls,
        ):
            assert await c.connect() is True
        dec.assert_not_called()
        client_cls.assert_called_once_with("mongodb://localhost:27017", serverSelectionTimeoutMS=30_000)

    async def test_ping_failure(self):
        c = MongoDBConnector(_db())
        client = _motor_client()
        client.admin.command.side_effect = RuntimeError("server selection timeout")
        with patch(f"{MODULE}.decrypt_value", return_value="pw"), patch(MOTOR_CLIENT, return_value=client):
            assert await c.connect() is False

    async def test_missing_driver(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "motor.motor_asyncio", None)
        c = MongoDBConnector(_db())
        assert await c.connect() is False
        assert c._client is None

    async def test_disconnect(self, connector):
        client = connector._client
        await connector.disconnect()
        client.close.assert_called_once_with()
        assert connector._client is None
        assert connector._db is None

    async def test_disconnect_noop(self):
        c = MongoDBConnector(_db())
        await c.disconnect()
        assert c._client is None


class TestExecuteQuery:
    async def test_not_connected(self):
        assert await MongoDBConnector(_db()).execute_query("{}") == _failed("Not connected")

    async def test_rejects_non_json(self, connector):
        result = await connector.execute_query("db.users.find()")
        assert result == _failed("MongoDB query must be a JSON string. See tool description for format.")

    async def test_requires_collection(self, connector):
        assert await connector.execute_query('{"filter": {}}') == _failed("Missing 'collection' key in query")

    async def test_find_with_filter_projection_and_limit(self, connector):
        collection = _collection(connector, [{"_id": _ObjectId(), "name": "a", "n": 1, "tags": ["x"], "none": None}])
        query = json.dumps(
            {"collection": "users", "filter": {"active": True}, "projection": {"name": 1}, "limit": 50000}
        )
        result = await connector.execute_query(query)
        assert result == {
            "success": True,
            "rows": [{"_id": "65a000000000000000000001", "name": "a", "n": 1, "tags": ["x"], "none": None}],
            "row_count": 1,
            "columns": ["_id", "name", "n", "tags", "none"],
        }
        connector._db.__getitem__.assert_called_once_with("users")
        collection.find.assert_called_once_with({"active": True}, {"name": 1})
        collection.find.return_value.limit.assert_called_once_with(10000)
        collection.find.return_value.limit.return_value.to_list.assert_awaited_once_with(length=10000)

    async def test_find_defaults_and_empty_result(self, connector):
        collection = _collection(connector, [])
        result = await connector.execute_query('{"collection": "users"}')
        assert result == {"success": True, "rows": [], "row_count": 0, "columns": []}
        collection.find.assert_called_once_with({}, None)
        collection.find.return_value.limit.assert_called_once_with(100)

    async def test_driver_error(self, connector):
        collection = _collection(connector, [])
        collection.find.return_value.limit.return_value.to_list.side_effect = RuntimeError("unauthorized")
        assert await connector.execute_query('{"collection": "users"}') == _failed("unauthorized")


class TestTestConnection:
    async def test_connect_fails(self):
        c = MongoDBConnector(_db())
        c.connect = AsyncMock(return_value=False)
        assert await c.test_connection() == {"success": False, "message": "Failed to connect", "details": {}}

    async def test_success(self, connector):
        client = connector._client
        connector.connect = AsyncMock(return_value=True)
        assert await connector.test_connection() == {
            "success": True,
            "message": "Connection successful",
            "details": {"version": "7.0.1", "database": "appdb", "host": "mongo.internal", "port": 27018},
        }
        client.close.assert_called_once_with()
        assert connector._client is None

    async def test_server_info_failure(self, connector):
        client = connector._client
        client.server_info.side_effect = RuntimeError("not primary")
        connector.connect = AsyncMock(return_value=True)
        assert await connector.test_connection() == {
            "success": False,
            "message": "Connection test failed: not primary",
            "details": {},
        }
        client.close.assert_called_once_with()


class TestSchema:
    async def test_get_tables_not_connected(self):
        assert await MongoDBConnector(_db()).get_tables() == []

    async def test_get_tables(self, connector):
        connector._db.list_collection_names = AsyncMock(return_value=["users", "orders"])
        assert await connector.get_tables() == ["users", "orders"]

    async def test_get_tables_error(self, connector):
        connector._db.list_collection_names = AsyncMock(side_effect=RuntimeError("denied"))
        assert await connector.get_tables() == []

    async def test_get_schema_samples_collections(self, connector):
        connector._db.list_collection_names = AsyncMock(return_value=["users", "empty", "broken"])
        users, empty, broken = MagicMock(), MagicMock(), MagicMock()
        users.find_one = AsyncMock(return_value={"_id": 1, "email": "a@b.c"})
        empty.find_one = AsyncMock(return_value=None)
        broken.find_one = AsyncMock(side_effect=RuntimeError("cursor"))
        connector._db.__getitem__.side_effect = {"users": users, "empty": empty, "broken": broken}.__getitem__
        assert await connector.get_schema() == {
            "success": True,
            "tables": [
                {"name": "users", "columns": [{"name": "_id"}, {"name": "email"}]},
                {"name": "empty", "columns": []},
                {"name": "broken", "columns": []},
            ],
        }

    async def test_get_schema_not_connected(self):
        assert await MongoDBConnector(_db()).get_schema() == {"success": True, "tables": []}
