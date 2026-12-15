"""Additional coverage tests for the database connections controller."""

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import src.controllers.database_connections as dc_module
from src.controllers.database_connections import (
    _audit_log,
    _make_connector,
    router,
    validate_connection_target,
)
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.models.database_connection import DatabaseConnectionType

MOD = "src.controllers.database_connections"
BASE = "/api/v1/database-connections"


def _res(one=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = one
    return result


def _conn(tenant_id, **kwargs):
    conn = MagicMock()
    conn.id = uuid.uuid4()
    conn.tenant_id = tenant_id
    conn.name = "Conn"
    conn.database_type = kwargs.get("database_type", DatabaseConnectionType.POSTGRESQL)
    conn.host = kwargs.get("host", "db.example.com")
    conn.port = kwargs.get("port", 5432)
    conn.database_name = "appdb"
    conn.username = "user"
    conn.database_path = None
    conn.connection_params = kwargs.get("connection_params", {})
    conn.get_safe_connection_params.return_value = {}
    conn.status = kwargs.get("status", "active")
    conn.created_at = datetime.now(UTC)
    conn.updated_at = datetime.now(UTC)
    return conn


@pytest.fixture
def ctx():
    app = FastAPI()
    app.include_router(router)
    db = AsyncMock()
    db.add = MagicMock()

    def _on_add(conn):
        conn.id = uuid.uuid4()
        conn.created_at = datetime.now(UTC)
        conn.updated_at = datetime.now(UTC)

    db.add.side_effect = _on_add
    tenant_id = uuid.uuid4()
    account = MagicMock()
    account.id = uuid.uuid4()

    async def mock_db():
        yield db

    app.dependency_overrides[get_async_db] = mock_db
    app.dependency_overrides[get_current_tenant_id] = lambda: tenant_id
    app.dependency_overrides[dc_module._require_admin] = lambda: None  # caller is a workspace admin
    app.dependency_overrides[get_current_account] = lambda: account
    with patch(f"{MOD}.check_database_target", return_value=None), patch(f"{MOD}._audit_log", new=AsyncMock()):
        yield TestClient(app), tenant_id, db


PG = {
    "name": "PG",
    "type": "POSTGRESQL",
    "host": "db.example.com",
    "port": 5432,
    "database": "appdb",
    "username": "user",
    "password": "pw",
}


class TestHelpers:
    async def test_audit_log_queues_activity(self):
        tenant_id, account_id, resource_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        with patch("src.services.activity.activity_log_service.ActivityLogService.queue_activity") as queue:
            await _audit_log(MagicMock(), account_id, tenant_id, "create", "database_connection", resource_id)

        queue.assert_called_once_with(
            tenant_id=tenant_id,
            account_id=account_id,
            action="create",
            resource_type="database_connection",
            resource_id=resource_id,
            details={},
        )

    async def test_audit_log_never_raises(self):
        with patch(
            "src.services.activity.activity_log_service.ActivityLogService.queue_activity",
            side_effect=RuntimeError("queue down"),
        ) as queue:
            result = await _audit_log(MagicMock(), uuid.uuid4(), uuid.uuid4(), "delete", "database_connection")

        assert result is None
        queue.assert_called_once()

    @pytest.mark.parametrize(
        ("db_type", "cls_name"),
        [
            (DatabaseConnectionType.POSTGRESQL, "PostgreSQLConnector"),
            (DatabaseConnectionType.SUPABASE, "SupabaseConnector"),
            (DatabaseConnectionType.MYSQL, "MySQLConnector"),
            (DatabaseConnectionType.MONGODB, "MongoDBConnector"),
            (DatabaseConnectionType.ELASTICSEARCH, "ElasticsearchConnector"),
            (DatabaseConnectionType.BIGQUERY, "BigQueryConnector"),
            (DatabaseConnectionType.SNOWFLAKE, "SnowflakeConnector"),
            (DatabaseConnectionType.SQLSERVER, "SQLServerConnector"),
            (DatabaseConnectionType.CLICKHOUSE, "ClickHouseConnector"),
            (DatabaseConnectionType.DUCKDB, "DuckDBConnector"),
            (DatabaseConnectionType.DATADOG, "DatadogConnector"),
            (DatabaseConnectionType.DATABRICKS, "DatabricksConnector"),
            (DatabaseConnectionType.DOCKER, "DockerConnector"),
        ],
    )
    def test_make_connector_dispatch(self, db_type, cls_name):
        connection = MagicMock()
        with patch.object(dc_module, cls_name) as cls:
            connector = _make_connector(db_type, connection)

        cls.assert_called_once_with(database_connection=connection)
        assert connector is cls.return_value

    def test_make_connector_sqlite_uses_path_and_tenant(self):
        connection = MagicMock()
        with patch.object(dc_module, "SQLiteConnector") as cls:
            connector = _make_connector(DatabaseConnectionType.SQLITE, connection)

        cls.assert_called_once_with(database_path=connection.database_path, tenant_id=connection.tenant_id)
        assert connector is cls.return_value

    def test_make_connector_unknown_type(self):
        assert _make_connector("ORACLE", MagicMock()) is None

    async def test_validate_connection_target_rejects(self):
        with patch(f"{MOD}.check_database_target", return_value="internal address") as check:
            with pytest.raises(HTTPException) as exc:
                await validate_connection_target(DatabaseConnectionType.MYSQL, "10.0.0.1", 3306)

        assert exc.value.status_code == 400
        assert exc.value.detail == "internal address"
        check.assert_called_once_with(DatabaseConnectionType.MYSQL, "10.0.0.1", 3306)


CREATE_VALIDATION_CASES = [
    ({"type": "DATADOG", "username": "app", "host": "datadoghq.com"}, "API key (password) is required"),
    ({"type": "DATADOG", "password": "k", "host": "datadoghq.com"}, "Application key (username) is required"),
    ({"type": "DATADOG", "password": "k", "username": "app"}, "Site (host) is required"),
    ({"type": "DATABRICKS", "database_path": "/sql", "password": "t"}, "Server hostname (host) is required"),
    ({"type": "DATABRICKS", "host": "dbx.example.com", "password": "t"}, "HTTP path (database_path) is required"),
    ({"type": "DATABRICKS", "host": "dbx.example.com", "database_path": "/sql"}, "Access token (password)"),
    ({"type": "BIGQUERY"}, "service_account_json is required"),
    ({"type": "BIGQUERY", "connection_params": {"project": "p"}}, "service_account_json is required"),
    ({"type": "DOCKER"}, "Docker host is required"),
    ({"type": "SUPABASE", "host": "https://x.supabase.co", "username": "anon"}, "required for Supabase"),
    ({"type": "MYSQL", "host": "db.example.com"}, "host and port are required"),
    ({"type": "MYSQL", "host": "db.example.com", "port": 3306}, "database is required"),
    ({"type": "MYSQL", "host": "db.example.com", "port": 3306, "database": "d"}, "username and password"),
]


class TestCreate:
    @pytest.mark.parametrize(("payload", "detail"), CREATE_VALIDATION_CASES)
    def test_required_fields(self, ctx, payload, detail):
        client, _, db = ctx

        response = client.post(BASE, json={"name": "X", **payload})

        assert response.status_code == 400
        assert detail in response.json()["detail"]
        db.add.assert_not_called()

    def test_duckdb_needs_no_host(self, ctx):
        client, tenant_id, db = ctx
        with patch(f"{MOD}.DuckDBConnector") as cls:
            cls.return_value.test_connection = AsyncMock(return_value={"success": True})
            response = client.post(BASE, json={"name": "Duck", "type": "DUCKDB"})

        assert response.status_code == 201
        data = response.json()
        assert data["type"] == "DUCKDB"
        assert data["status"] == "active"
        assert data["host"] is None
        assert data["tenant_id"] == str(tenant_id)

    def test_failed_auto_test_marks_error(self, ctx):
        client, _, db = ctx
        with patch(f"{MOD}.PostgreSQLConnector") as cls:
            cls.return_value.test_connection = AsyncMock(return_value={"success": False})
            response = client.post(BASE, json=PG)

        assert response.status_code == 201
        assert response.json()["status"] == "error"

    def test_unsupported_connector_marks_error(self, ctx):
        client, _, db = ctx
        with patch(f"{MOD}._make_connector", return_value=None):
            response = client.post(BASE, json=PG)

        assert response.status_code == 201
        assert response.json()["status"] == "error"

    def test_auto_test_exception_keeps_pending(self, ctx):
        client, _, db = ctx
        with patch(f"{MOD}.PostgreSQLConnector") as cls:
            cls.return_value.test_connection = AsyncMock(side_effect=RuntimeError("driver exploded"))
            response = client.post(BASE, json=PG)

        assert response.status_code == 201
        assert response.json()["status"] == "pending"

    def test_commit_failure_rolls_back(self, ctx):
        client, _, db = ctx
        db.commit.side_effect = RuntimeError("db down")

        response = client.post(BASE, json=PG)

        assert response.status_code == 500
        db.rollback.assert_awaited_once()


class TestListGetUpdateDelete:
    def test_list_error(self, ctx):
        client, _, db = ctx
        db.execute.side_effect = RuntimeError("boom")

        assert client.get(BASE).status_code == 500

    def test_get_error(self, ctx):
        client, _, db = ctx
        db.execute.side_effect = RuntimeError("boom")

        assert client.get(f"{BASE}/{uuid.uuid4()}").status_code == 500

    def test_update_all_fields_resets_status_to_pending(self, ctx):
        client, tenant_id, db = ctx
        conn = _conn(tenant_id, connection_params={"keep": 1, "ssl": False})
        db.execute.return_value = _res(conn)

        with patch(f"{MOD}.check_database_target", return_value=None) as check:
            response = client.put(
                f"{BASE}/{conn.id}",
                json={
                    "name": "Renamed",
                    "host": "new.example.com",
                    "database": "newdb",
                    "username": "newuser",
                    "password": "newpw",
                    "database_path": "/tmp/x.db",
                    "connection_params": {"ssl": True},
                },
            )

        assert response.status_code == 200
        # Host changed but port did not: target is validated with the new host and stored port.
        check.assert_called_once_with(DatabaseConnectionType.POSTGRESQL, "new.example.com", 5432)
        assert conn.name == "Renamed"
        assert conn.host == "new.example.com"
        assert conn.database_name == "newdb"
        assert conn.username == "newuser"
        assert conn.database_path == "/tmp/x.db"
        assert conn.connection_params == {"keep": 1, "ssl": True}
        conn.set_password.assert_called_once_with("newpw")
        assert conn.status == "pending"
        db.commit.assert_awaited_once()

    def test_update_port_only_validates_with_existing_host(self, ctx):
        client, tenant_id, db = ctx
        conn = _conn(tenant_id)
        db.execute.return_value = _res(conn)

        with patch(f"{MOD}.check_database_target", return_value=None) as check:
            response = client.put(f"{BASE}/{conn.id}", json={"port": 6543, "password": "pw"})

        assert response.status_code == 200
        check.assert_called_once_with(DatabaseConnectionType.POSTGRESQL, "db.example.com", 6543)
        assert conn.port == 6543

    def test_update_explicit_status_wins(self, ctx):
        client, tenant_id, db = ctx
        conn = _conn(tenant_id)
        db.execute.return_value = _res(conn)

        response = client.put(f"{BASE}/{conn.id}", json={"status": "inactive", "username": "u2"})

        assert response.status_code == 200
        assert conn.status == "inactive"

    def test_update_rejects_internal_target(self, ctx):
        client, tenant_id, db = ctx
        conn = _conn(tenant_id)
        db.execute.return_value = _res(conn)

        with patch(f"{MOD}.check_database_target", return_value="blocked target"):
            response = client.put(f"{BASE}/{conn.id}", json={"host": "169.254.169.254", "password": "pw"})

        assert response.status_code == 400
        assert response.json()["detail"] == "blocked target"
        assert conn.host == "db.example.com"

    def test_update_error_rolls_back(self, ctx):
        client, _, db = ctx
        db.execute.side_effect = RuntimeError("boom")

        response = client.put(f"{BASE}/{uuid.uuid4()}", json={"name": "x"})

        assert response.status_code == 500
        db.rollback.assert_awaited_once()

    def test_delete_error_rolls_back(self, ctx):
        client, tenant_id, db = ctx
        db.execute.return_value = _res(_conn(tenant_id))
        db.delete.side_effect = RuntimeError("fk")

        response = client.delete(f"{BASE}/{uuid.uuid4()}")

        assert response.status_code == 500
        db.rollback.assert_awaited_once()


TEST_VALIDATION_CASES = [
    ({"type": "SQLITE"}, "database_path is required"),
    ({"type": "BIGQUERY"}, "service_account_json is required"),
    ({"type": "DATADOG", "host": "datadoghq.com"}, "API key (password) is required"),
    ({"type": "DATADOG", "password": "k"}, "Site (host) is required"),
    ({"type": "DATABRICKS", "database_path": "/sql", "password": "t"}, "Server hostname (host) is required"),
    ({"type": "DATABRICKS", "host": "dbx.example.com", "password": "t"}, "HTTP path (database_path) is required"),
    ({"type": "DATABRICKS", "host": "dbx.example.com", "database_path": "/sql"}, "Access token (password)"),
    ({"type": "DOCKER"}, "Docker host is required"),
    ({"type": "SUPABASE", "host": "https://x.supabase.co"}, "required for Supabase"),
    ({"type": "MYSQL", "host": "db.example.com"}, "host and port are required"),
]


class TestAdHocConnectionTest:
    @pytest.mark.parametrize(("payload", "detail"), TEST_VALIDATION_CASES)
    def test_required_fields(self, ctx, payload, detail):
        client, _, _ = ctx

        response = client.post(f"{BASE}/test", json={"name": "X", **payload})

        assert response.status_code == 400
        assert detail in response.json()["detail"]

    def test_success(self, ctx):
        client, _, _ = ctx
        with patch(f"{MOD}.PostgreSQLConnector") as cls:
            cls.return_value.test_connection = AsyncMock(return_value={"success": True})
            response = client.post(f"{BASE}/test", json=PG)

        assert response.status_code == 200
        assert response.json() == {
            "success": True,
            "message": "Connection successful",
            "details": {"type": "POSTGRESQL"},
        }

    def test_unsupported_type(self, ctx):
        client, _, _ = ctx
        with patch(f"{MOD}._make_connector", return_value=None):
            response = client.post(f"{BASE}/test", json=PG)

        assert response.status_code == 400
        assert "Unsupported database type" in response.json()["detail"]

    @pytest.mark.parametrize(
        ("message", "category"),
        [
            ("password authentication failed for user", "authentication_failed"),
            ("connection timed out", "connection_timeout"),
            ("connection refused", "host_unreachable"),
            ("something else broke", "connection_failed"),
        ],
    )
    def test_failure_is_categorised(self, ctx, message, category):
        client, _, _ = ctx
        with patch(f"{MOD}.PostgreSQLConnector") as cls:
            cls.return_value.test_connection = AsyncMock(return_value={"success": False, "message": message})
            response = client.post(f"{BASE}/test", json=PG)

        assert response.status_code == 200
        assert response.json() == {
            "success": False,
            "message": f"Connection failed: {category}",
            "details": {"error_code": category},
        }


class TestExistingConnectionTest:
    def test_unsupported_type(self, ctx):
        client, tenant_id, db = ctx
        db.execute.return_value = _res(_conn(tenant_id))
        with patch(f"{MOD}._make_connector", return_value=None):
            response = client.post(f"{BASE}/{uuid.uuid4()}/test")

        assert response.status_code == 400
        assert "Unsupported database type" in response.json()["detail"]

    def test_failed_result_marks_error(self, ctx):
        client, tenant_id, db = ctx
        conn = _conn(tenant_id)
        db.execute.return_value = _res(conn)
        connector = MagicMock()
        connector.test_connection = AsyncMock(return_value={"success": False, "message": "nope", "details": {"a": 1}})

        with patch(f"{MOD}._make_connector", return_value=connector):
            response = client.post(f"{BASE}/{conn.id}/test")

        assert response.status_code == 200
        assert response.json() == {"success": False, "message": "nope", "details": {"a": 1}}
        assert conn.status == "error"
        db.commit.assert_awaited_once()

    @pytest.mark.parametrize(
        ("message", "category"),
        [
            ("Authentication error", "authentication_failed"),
            ("read timeout", "connection_timeout"),
            ("host unreachable", "host_unreachable"),
            ("weird failure", "connection_failed"),
        ],
    )
    def test_exception_is_categorised(self, ctx, message, category):
        client, tenant_id, db = ctx
        conn = _conn(tenant_id)
        db.execute.return_value = _res(conn)
        connector = MagicMock()
        connector.test_connection = AsyncMock(side_effect=RuntimeError(message))

        with patch(f"{MOD}._make_connector", return_value=connector):
            response = client.post(f"{BASE}/{conn.id}/test")

        assert response.status_code == 200
        assert response.json() == {
            "success": False,
            "message": f"Connection test failed: {category}",
            "details": {"error_code": category},
        }
