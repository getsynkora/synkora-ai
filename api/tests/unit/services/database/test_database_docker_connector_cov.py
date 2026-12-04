"""Unit tests for the Docker and Databricks database connectors (SDKs mocked)."""

from unittest.mock import MagicMock, patch

import pytest

from src.services.database.databricks_connector import DatabricksConnector
from src.services.database.docker_connector import DockerConnector


def _docker_db(host="tcp://docker:2375"):
    conn = MagicMock()
    conn.host = host
    return conn


@pytest.fixture
def docker_client():
    with patch("docker.DockerClient") as client_cls:
        yield client_cls


class TestDockerConnector:
    def test_base_url_default(self):
        assert DockerConnector(_docker_db(host=None))._base_url() == "unix://var/run/docker.sock"

    async def test_test_connection_success(self, docker_client):
        client = docker_client.return_value
        client.version.return_value = {"Version": "26.1.0"}
        result = await DockerConnector(_docker_db()).test_connection()
        assert result == {
            "success": True,
            "message": "Connected to Docker daemon (tcp://docker:2375)",
            "details": {"base_url": "tcp://docker:2375", "docker_version": "26.1.0"},
        }
        docker_client.assert_called_once_with(base_url="tcp://docker:2375", timeout=10)
        client.ping.assert_called_once_with()
        client.close.assert_called_once_with()

    async def test_test_connection_unknown_version(self, docker_client):
        docker_client.return_value.version.return_value = {}
        result = await DockerConnector(_docker_db()).test_connection()
        assert result["details"]["docker_version"] == "unknown"

    async def test_test_connection_failure_closes_client(self, docker_client):
        client = docker_client.return_value
        client.ping.side_effect = RuntimeError("daemon unreachable")
        result = await DockerConnector(_docker_db()).test_connection()
        assert result == {"success": False, "message": "Connection failed: daemon unreachable"}
        client.close.assert_called_once_with()

    async def test_test_connection_requires_host(self, docker_client):
        connector = DockerConnector(_docker_db())
        with patch.object(connector, "_base_url", return_value=""):
            result = await connector.test_connection()
        assert result == {"success": False, "message": "Docker host is required"}
        docker_client.assert_not_called()

    @pytest.mark.parametrize("query", ["containers", " PS "])
    async def test_list_containers(self, docker_client, query):
        tagged = MagicMock(short_id="abc", status="running", attrs={"Created": "2024-01-01"})
        tagged.name = "web"
        tagged.image.tags = ["nginx:latest", "nginx:1"]
        untagged = MagicMock(short_id="def", status="exited", attrs={})
        untagged.name = "job"
        untagged.image.tags = []
        untagged.image.short_id = "sha256:123"
        client = docker_client.return_value
        client.containers.list.return_value = [tagged, untagged]

        result = await DockerConnector(_docker_db()).execute_query(query)

        assert result == {
            "success": True,
            "data": [
                {"id": "abc", "name": "web", "image": "nginx:latest", "status": "running", "created": "2024-01-01"},
                {"id": "def", "name": "job", "image": "sha256:123", "status": "exited", "created": ""},
            ],
        }
        docker_client.assert_called_once_with(base_url="tcp://docker:2375", timeout=30)
        client.containers.list.assert_called_once_with(all=True)
        client.close.assert_called_once_with()

    async def test_list_images(self, docker_client):
        docker_client.return_value.images.list.return_value = [
            MagicMock(short_id="i1", tags=["a:1"], attrs={"Size": 42}),
            MagicMock(short_id="i2", tags=[], attrs={}),
        ]
        result = await DockerConnector(_docker_db()).execute_query("images")
        assert result == {
            "success": True,
            "data": [{"id": "i1", "tags": ["a:1"], "size": 42}, {"id": "i2", "tags": [], "size": 0}],
        }

    async def test_logs_preserve_container_id_case(self, docker_client):
        client = docker_client.return_value
        client.containers.get.return_value.logs.return_value = b"line1\nline2\xff"
        result = await DockerConnector(_docker_db()).execute_query("logs  MyApp ")
        assert result == {"success": True, "data": {"container_id": "MyApp", "logs": "line1\nline2�"}}
        client.containers.get.assert_called_once_with("MyApp")
        client.containers.get.return_value.logs.assert_called_once_with(tail=100, timestamps=True)

    async def test_inspect(self, docker_client):
        client = docker_client.return_value
        client.containers.get.return_value.attrs = {"Id": "abc", "State": {"Running": True}}
        result = await DockerConnector(_docker_db()).execute_query("inspect abc")
        assert result == {"success": True, "data": {"Id": "abc", "State": {"Running": True}}}
        client.containers.get.assert_called_once_with("abc")

    async def test_unknown_query(self, docker_client):
        result = await DockerConnector(_docker_db()).execute_query("rm -f all")
        assert result["success"] is True
        assert result["data"]["error"].startswith("Unknown query: 'rm -f all'")
        docker_client.return_value.close.assert_called_once_with()

    async def test_query_error(self, docker_client):
        client = docker_client.return_value
        client.containers.get.side_effect = RuntimeError("No such container")
        result = await DockerConnector(_docker_db()).execute_query("inspect ghost")
        assert result == {"success": False, "error": "No such container"}
        client.close.assert_called_once_with()

    async def test_get_schema_lists_containers(self, docker_client):
        docker_client.return_value.containers.list.return_value = []
        assert await DockerConnector(_docker_db()).get_schema() == {"success": True, "data": []}
        docker_client.return_value.containers.list.assert_called_once_with(all=True)


DBX_MODULE = "src.services.database.databricks_connector"


def _dbx_db(**overrides):
    conn = MagicMock()
    conn.host = "ws.cloud.databricks.com"
    conn.database_path = "/sql/1.0/warehouses/abc"
    conn.password_encrypted = "enc"
    conn.database_name = "analytics"
    conn.username = "gold"
    for key, value in overrides.items():
        setattr(conn, key, value)
    return conn


@pytest.fixture
def dbx_sql():
    """Patch databricks.sql.connect; yields (connect_mock, cursor_mock)."""
    with patch(f"{DBX_MODULE}.decrypt_value", return_value="token"), patch("databricks.sql.connect") as connect:
        connection = connect.return_value.__enter__.return_value
        cursor = connection.cursor.return_value.__enter__.return_value
        yield connect, cursor


class TestDatabricksConnector:
    def test_get_config(self):
        with patch(f"{DBX_MODULE}.decrypt_value", return_value="token") as dec:
            cfg = DatabricksConnector(_dbx_db())._get_config()
        dec.assert_called_once_with("enc")
        assert cfg == {
            "server_hostname": "ws.cloud.databricks.com",
            "http_path": "/sql/1.0/warehouses/abc",
            "access_token": "token",
            "catalog": "analytics",
            "schema": "gold",
        }

    def test_get_config_defaults(self):
        with patch(f"{DBX_MODULE}.decrypt_value") as dec:
            cfg = DatabricksConnector(
                _dbx_db(host=None, database_path=None, password_encrypted=None, database_name=None, username=None)
            )._get_config()
        dec.assert_not_called()
        assert cfg == {
            "server_hostname": "",
            "http_path": "",
            "access_token": "",
            "catalog": "main",
            "schema": "default",
        }

    @pytest.mark.parametrize(
        ("overrides", "message"),
        [
            ({"host": None}, "Server hostname is required"),
            ({"database_path": None}, "HTTP path is required"),
            ({"password_encrypted": None}, "Access token is required"),
        ],
    )
    async def test_test_connection_validates_config(self, dbx_sql, overrides, message):
        connect, _ = dbx_sql
        result = await DatabricksConnector(_dbx_db(**overrides)).test_connection()
        assert result == {"success": False, "message": message}
        connect.assert_not_called()

    async def test_test_connection_success(self, dbx_sql):
        connect, cursor = dbx_sql
        result = await DatabricksConnector(_dbx_db()).test_connection()
        assert result == {
            "success": True,
            "message": "Connected to Databricks (ws.cloud.databricks.com)",
            "details": {
                "server_hostname": "ws.cloud.databricks.com",
                "http_path": "/sql/1.0/warehouses/abc",
                "catalog": "analytics",
            },
        }
        connect.assert_called_once_with(
            server_hostname="ws.cloud.databricks.com",
            http_path="/sql/1.0/warehouses/abc",
            access_token="token",
            catalog="analytics",
            schema="gold",
        )
        cursor.execute.assert_called_once_with("SELECT 1")
        cursor.fetchone.assert_called_once_with()

    async def test_test_connection_failure(self, dbx_sql):
        connect, _ = dbx_sql
        connect.side_effect = RuntimeError("invalid token")
        result = await DatabricksConnector(_dbx_db()).test_connection()
        assert result == {"success": False, "message": "Connection failed: invalid token"}

    async def test_execute_query_stringifies_values(self, dbx_sql):
        _, cursor = dbx_sql
        cursor.description = [("id",), ("name",)]
        cursor.fetchall.return_value = [(1, "a"), (2, None)]
        result = await DatabricksConnector(_dbx_db()).execute_query("SELECT id, name FROM t")
        assert result == {
            "success": True,
            "columns": ["id", "name"],
            "rows": [["1", "a"], ["2", None]],
            "row_count": 2,
        }
        cursor.execute.assert_called_once_with("SELECT id, name FROM t")

    async def test_execute_query_without_description(self, dbx_sql):
        _, cursor = dbx_sql
        cursor.description = None
        cursor.fetchall.return_value = []
        result = await DatabricksConnector(_dbx_db()).execute_query("USE CATALOG main")
        assert result == {"success": True, "columns": [], "rows": [], "row_count": 0}

    async def test_execute_query_error(self, dbx_sql):
        _, cursor = dbx_sql
        cursor.execute.side_effect = RuntimeError("TABLE_OR_VIEW_NOT_FOUND")
        result = await DatabricksConnector(_dbx_db()).execute_query("SELECT * FROM nope")
        assert result == {"success": False, "error": "TABLE_OR_VIEW_NOT_FOUND"}

    async def test_get_schema_shows_tables(self, dbx_sql):
        _, cursor = dbx_sql
        cursor.description = [("tableName",)]
        cursor.fetchall.return_value = [("orders",)]
        result = await DatabricksConnector(_dbx_db()).get_schema()
        assert result["rows"] == [["orders"]]
        cursor.execute.assert_called_once_with("SHOW TABLES")
