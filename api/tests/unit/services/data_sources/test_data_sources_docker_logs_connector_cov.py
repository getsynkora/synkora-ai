"""Unit tests for DockerLogsConnector and its host policy check."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.data_sources import docker_logs_connector as mod
from src.services.data_sources.docker_logs_connector import (
    DockerHostNotAllowed,
    DockerLogsConnector,
    docker_host_error,
)

VALIDATOR = "src.services.security.url_validator"
REMOTE = "tcp://docker.example:2375"


def _connector(config=None):
    """Build a connector the way the existing security tests do (bypassing __init__)."""
    config = config if config is not None else {"host": REMOTE}
    connector = DockerLogsConnector.__new__(DockerLogsConnector)
    connector.config = config
    connector.data_source = MagicMock()
    connector.db = AsyncMock()
    connector.docker_host = config.get("host") or "unix:///var/run/docker.sock"
    connector.container_ids = config.get("container_ids", [])
    connector.container_names = config.get("container_names", [])
    return connector


def _container(name="web", cid="abc123", tags=("nginx:latest",), logs=b""):
    container = MagicMock()
    container.id = cid
    container.short_id = cid[:6]
    container.name = name
    container.status = "running"
    container.image.tags = list(tags)
    container.image.id = "sha256:deadbeef"
    container.attrs = {"Created": "2025-01-01T00:00:00Z"}
    container.labels = {"app": name}
    container.logs.return_value = logs
    return container


@pytest.fixture
def docker_client():
    """Patch the Docker SDK client and allow the configured remote host."""
    with (
        patch("docker.DockerClient") as client_cls,
        patch(f"{VALIDATOR}.check_network_target", return_value=None),
    ):
        yield client_cls


class TestDockerHostError:
    def test_non_string_host_rejected(self):
        assert docker_host_error(123) == "Docker host must be a string"

    @pytest.mark.parametrize("host", [None, "", "unix:///var/run/docker.sock", "ssh://ops@box"])
    def test_local_transports_allowed_only_with_private_targets(self, host):
        with patch(f"{VALIDATOR}.private_network_targets_allowed", return_value=True):
            assert docker_host_error(host) is None
        with patch(f"{VALIDATOR}.private_network_targets_allowed", return_value=False):
            assert "tcp://, http:// or https://" in docker_host_error(host)

    def test_unknown_scheme_rejected_even_when_private_allowed(self):
        with patch(f"{VALIDATOR}.private_network_targets_allowed", return_value=True):
            assert "tcp://, http:// or https://" in docker_host_error("ftp://docker.example")

    @pytest.mark.parametrize("host", ["tcp://docker.example:notaport", "tcp://user:pw@docker.example:2375", "tcp://"])
    def test_malformed_remote_hosts(self, host):
        assert docker_host_error(host) == "Invalid Docker host"

    @pytest.mark.parametrize(
        ("host", "port"),
        [("tcp://docker.example", 2375), ("https://docker.example", 2376), (" http://docker.example:9000 ", 9000)],
    )
    def test_remote_host_checked_against_network_policy(self, host, port):
        with patch(f"{VALIDATOR}.check_network_target", return_value="blocked") as check:
            assert docker_host_error(host) == "blocked"
        check.assert_called_once_with("docker.example", port)


class TestClient:
    def test_client_uses_configured_host(self, docker_client):
        client = _connector()._client()
        assert client is docker_client.return_value
        docker_client.assert_called_once_with(base_url=REMOTE)

    def test_client_refuses_disallowed_host(self):
        with (
            patch("docker.DockerClient") as client_cls,
            patch(f"{VALIDATOR}.check_network_target", return_value="Host resolves to a private/internal address"),
            pytest.raises(DockerHostNotAllowed, match="private/internal"),
        ):
            _connector()._client()
        client_cls.assert_not_called()

    def test_error_message_hides_raw_errors(self):
        assert DockerLogsConnector._error_message(DockerHostNotAllowed("nope")) == "nope"
        assert DockerLogsConnector._error_message(OSError("10.0.0.5:2375 refused")) == mod._CONNECT_FAILED


class TestTestConnection:
    async def test_success(self, docker_client):
        client = docker_client.return_value
        client.version.return_value = {"Version": "27.0", "ApiVersion": "1.46"}
        client.containers.list.return_value = [_container(), _container("db")]

        result = await _connector().test_connection()

        assert result == {
            "success": True,
            "message": "Connection successful",
            "details": {"docker_version": "27.0", "api_version": "1.46", "containers_count": 2},
        }
        client.containers.list.assert_called_once_with(all=True)
        client.close.assert_called_once()

    async def test_missing_docker_package(self, monkeypatch):
        monkeypatch.setitem(__import__("sys").modules, "docker", None)
        result = await _connector().test_connection()
        assert result["success"] is False
        assert "docker package not installed" in result["message"]

    async def test_connect_reflects_test_connection(self, docker_client):
        connector = _connector()
        assert await connector.connect() is True
        docker_client.return_value.version.side_effect = OSError("refused")
        assert await connector.connect() is False


class TestListContainers:
    async def test_lists_containers_with_image_fallback(self, docker_client):
        client = docker_client.return_value
        client.containers.list.return_value = [_container(), _container("db", "def456", tags=())]

        result = await _connector().list_containers(all_containers=False)

        client.containers.list.assert_called_once_with(all=False)
        assert result["success"] is True and result["count"] == 2
        assert result["containers"][0] == {
            "id": "abc123",
            "short_id": "abc123",
            "name": "web",
            "status": "running",
            "image": "nginx:latest",
            "created": "2025-01-01T00:00:00Z",
            "labels": {"app": "web"},
        }
        assert result["containers"][1]["image"] == "sha256:deadbeef"
        client.close.assert_called_once()

    async def test_failure_is_sanitised(self, docker_client):
        docker_client.side_effect = OSError("connect to 10.1.2.3 refused")

        result = await _connector().list_containers()

        assert result == {
            "success": False,
            "message": f"Failed to list containers: {mod._CONNECT_FAILED}",
            "error": mod._CONNECT_FAILED,
        }


class TestFetchLogs:
    async def test_requires_identifier(self, docker_client):
        result = await _connector().fetch_logs()
        assert result["success"] is False
        assert result["error"] == "Missing container identifier"
        docker_client.assert_not_called()

    async def test_by_id_parses_timestamps(self, docker_client):
        client = docker_client.return_value
        container = _container(logs=b"2025-01-01T00:00:00Z started\nnotimestamp\n")
        client.containers.get.return_value = container
        since, until = datetime(2025, 1, 1, tzinfo=UTC), datetime(2025, 1, 2, tzinfo=UTC)

        result = await _connector().fetch_logs(container_id="abc123", since=since, until=until, tail=50)

        client.containers.get.assert_called_once_with("abc123")
        container.logs.assert_called_once_with(timestamps=True, tail=50, since=since, until=until)
        assert result["success"] is True
        assert result["container"] == {"id": "abc123", "name": "web", "status": "running"}
        assert result["logs"] == [
            {"timestamp": "2025-01-01T00:00:00Z", "message": "started"},
            {"timestamp": None, "message": "notimestamp"},
        ]
        assert result["count"] == 2
        client.close.assert_called_once()

    async def test_by_name_without_timestamps(self, docker_client):
        client = docker_client.return_value
        container = _container(logs=b"line one\nline two")
        client.containers.list.return_value = [container]

        result = await _connector().fetch_logs(container_name="web", timestamps=False)

        client.containers.list.assert_called_once_with(all=True, filters={"name": "web"})
        container.logs.assert_called_once_with(timestamps=False, tail=1000)
        assert result["logs"] == [
            {"timestamp": None, "message": "line one"},
            {"timestamp": None, "message": "line two"},
        ]

    async def test_by_name_not_found(self, docker_client):
        docker_client.return_value.containers.list.return_value = []

        result = await _connector().fetch_logs(container_name="ghost")

        assert result == {
            "success": False,
            "message": "Container 'ghost' not found",
            "error": "Container not found",
        }

    async def test_failure_is_sanitised(self, docker_client):
        docker_client.return_value.containers.get.side_effect = RuntimeError("No such container at 10.0.0.9")

        result = await _connector().fetch_logs(container_id="abc")

        assert result["success"] is False
        assert result["message"] == f"Failed to fetch logs: {mod._CONNECT_FAILED}"
        assert "10.0.0.9" not in str(result)


class TestFetchAllConfiguredLogs:
    async def test_collects_successes_and_errors(self):
        connector = _connector({"host": REMOTE, "container_ids": ["a", "b"], "container_names": ["web", "db"]})
        ok = {"success": True, "logs": []}
        bad = {"success": False, "message": "nope"}
        connector.fetch_logs = AsyncMock(side_effect=[ok, bad, bad, ok])
        since = datetime(2025, 1, 1, tzinfo=UTC)

        result = await connector.fetch_all_configured_logs(since=since, tail=5)

        assert result == {
            "success": True,
            "containers": [ok, ok],
            "errors": [{"container_id": "b", "error": "nope"}, {"container_name": "web", "error": "nope"}],
            "total_containers": 2,
            "failed_containers": 2,
        }
        connector.fetch_logs.assert_any_await(container_id="a", since=since, tail=5)
        connector.fetch_logs.assert_any_await(container_name="db", since=since, tail=5)

    async def test_unexpected_failure(self):
        connector = _connector({"host": REMOTE, "container_ids": ["a"]})
        connector.fetch_logs = AsyncMock(side_effect=RuntimeError("boom"))

        result = await connector.fetch_all_configured_logs()

        assert result == {
            "success": False,
            "message": f"Failed to fetch logs: {mod._CONNECT_FAILED}",
            "error": mod._CONNECT_FAILED,
        }


class TestQueryBasedDefaults:
    async def test_sync_is_a_no_op(self):
        result = await _connector().sync()
        assert result["success"] is True
        assert result["documents_processed"] == 0
        assert "no sync needed" in result["message"]

    async def test_oauth_not_supported(self):
        connector = _connector()
        assert connector.get_oauth_url() is None
        assert await connector.handle_oauth_callback("code") == {
            "success": False,
            "message": "Docker doesn't use OAuth authentication",
        }

    async def test_document_api_is_empty(self):
        connector = _connector()
        assert await connector.disconnect() is None
        assert await connector.fetch_documents() == []
        assert await connector.get_document_count() == 0
        assert connector.get_required_config_fields() == []
