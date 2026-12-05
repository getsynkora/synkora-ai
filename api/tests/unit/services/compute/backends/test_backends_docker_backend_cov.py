"""Unit tests for the platform DockerComputeBackend (shared container + S3 workspace sync)."""

import io
import sys
import tarfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import docker.errors
import pytest

from src.services.compute.backends.docker_backend import DockerComputeBackend, DockerManagedSession

SETTINGS_MODULE = "src.config.settings"


def _tar_bytes(files: dict[str, bytes], dirs: tuple[str, ...] = ()) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name in dirs:
            info = tarfile.TarInfo(name=name)
            info.type = tarfile.DIRTYPE
            tar.addfile(info)
        for name, data in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _tar_names(raw: bytes) -> dict[str, bytes]:
    with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
        return {m.name: tar.extractfile(m).read() for m in tar.getmembers()}


@pytest.fixture
def docker_client():
    client = MagicMock()
    with patch("docker.from_env", return_value=client):
        yield client


@pytest.fixture
def s3():
    client = MagicMock()
    with patch("boto3.client", return_value=client) as factory:
        client.factory = factory
        yield client


@pytest.fixture
def backend():
    return DockerComputeBackend(tenant_id="tenant-1", s3_bucket="bkt", s3_region="eu-west-1")


class TestBasics:
    def test_backend_type_and_agent_path(self, backend):
        assert backend.backend_type == "docker"
        assert backend._agent_path("agent-9") == "/workspace/tenant-1/agent-9"

    def test_container_id_from_settings(self, backend, monkeypatch):
        monkeypatch.setattr(sys.modules[SETTINGS_MODULE], "settings", SimpleNamespace(compute_container_id="cid-1"))
        assert backend._container_id() == "cid-1"

    def test_container_id_missing_raises(self, backend, monkeypatch):
        monkeypatch.setattr(sys.modules[SETTINGS_MODULE], "settings", SimpleNamespace(compute_container_id=None))
        with pytest.raises(RuntimeError, match="COMPUTE_CONTAINER_ID is not set"):
            backend._container_id()


class TestContainerHelpers:
    def test_prepare_agent_dir(self, backend, docker_client):
        backend._prepare_agent_dir("cid", "/workspace/t/a")
        docker_client.containers.get.assert_called_once_with("cid")
        docker_client.containers.get.return_value.exec_run.assert_called_once_with(["mkdir", "-p", "/workspace/t/a"])

    def test_remove_agent_dir(self, backend, docker_client):
        backend._remove_agent_dir("cid", "/workspace/t/a")
        docker_client.containers.get.return_value.exec_run.assert_called_once_with(["rm", "-rf", "/workspace/t/a"])

    def test_remove_agent_dir_swallows_errors(self, backend, docker_client):
        docker_client.containers.get.side_effect = RuntimeError("gone")
        assert backend._remove_agent_dir("cid", "/workspace/t/a") is None
        docker_client.containers.get.assert_called_once_with("cid")


class TestSyncFromS3:
    def test_no_bucket_is_noop(self, docker_client, s3):
        DockerComputeBackend("tenant-1")._sync_from_s3("cid", "a1", "/workspace/tenant-1/a1")
        s3.factory.assert_not_called()
        docker_client.containers.get.assert_not_called()

    def test_no_objects_skips_container(self, backend, docker_client, s3):
        s3.list_objects_v2.return_value = {}
        backend._sync_from_s3("cid", "a1", "/workspace/tenant-1/a1")
        s3.factory.assert_called_once_with("s3", region_name="eu-west-1")
        s3.list_objects_v2.assert_called_once_with(Bucket="bkt", Prefix="tenant-1/a1/")
        docker_client.containers.get.assert_not_called()

    def test_injects_files_as_tar(self, backend, docker_client, s3):
        s3.list_objects_v2.return_value = {
            "Contents": [
                {"Key": "tenant-1/a1/"},
                {"Key": "tenant-1/a1/sub/"},
                {"Key": "tenant-1/a1/sub/x.txt"},
            ]
        }
        s3.get_object.return_value = {"Body": io.BytesIO(b"hello")}

        backend._sync_from_s3("cid", "a1", "/workspace/tenant-1/a1")

        s3.get_object.assert_called_once_with(Bucket="bkt", Key="tenant-1/a1/sub/x.txt")
        container = docker_client.containers.get.return_value
        path, raw = container.put_archive.call_args.args
        assert path == "/workspace/tenant-1/a1"
        assert _tar_names(raw) == {"sub/x.txt": b"hello"}


class TestSyncToS3:
    def test_no_bucket_is_noop(self, docker_client, s3):
        DockerComputeBackend("tenant-1")._sync_to_s3("cid", "a1", "/workspace/tenant-1/a1")
        docker_client.containers.get.assert_not_called()
        s3.factory.assert_not_called()

    def test_container_not_found(self, backend, docker_client, s3):
        docker_client.containers.get.side_effect = docker.errors.NotFound("nope")
        backend._sync_to_s3("cid", "a1", "/workspace/tenant-1/a1")
        s3.put_object.assert_not_called()

    def test_get_archive_failure(self, backend, docker_client, s3):
        docker_client.containers.get.return_value.get_archive.side_effect = RuntimeError("io")
        backend._sync_to_s3("cid", "a1", "/workspace/tenant-1/a1")
        s3.put_object.assert_not_called()

    def test_uploads_files_with_relative_keys(self, backend, docker_client, s3):
        raw = _tar_bytes(
            {"a1/main.py": b"print(1)", "./notes.md": b"n", "plain.txt": b"p"},
            dirs=("a1",),
        )
        container = docker_client.containers.get.return_value
        container.get_archive.return_value = (iter([raw[:100], raw[100:]]), {})

        backend._sync_to_s3("cid", "a1", "/workspace/tenant-1/a1/")

        container.get_archive.assert_called_once_with("/workspace/tenant-1/a1/")
        uploaded = {c.kwargs["Key"]: c.kwargs["Body"] for c in s3.put_object.call_args_list}
        assert uploaded == {
            "tenant-1/a1/main.py": b"print(1)",
            "tenant-1/a1/notes.md": b"n",
            "tenant-1/a1/plain.txt": b"p",
        }
        assert all(c.kwargs["Bucket"] == "bkt" for c in s3.put_object.call_args_list)


class TestCheckoutAndReturn:
    async def test_checkout_prepares_dir_and_syncs(self, backend, monkeypatch):
        monkeypatch.setattr(sys.modules[SETTINGS_MODULE], "settings", SimpleNamespace(compute_container_id="cid-1"))
        backend._prepare_agent_dir = MagicMock()
        backend._sync_from_s3 = MagicMock()

        session = await backend.checkout_session("agent-123456", "tenant-1", "conv")

        backend._prepare_agent_dir.assert_called_once_with("cid-1", "/workspace/tenant-1/agent-123456")
        backend._sync_from_s3.assert_called_once_with("cid-1", "agent-123456", "/workspace/tenant-1/agent-123456")
        assert isinstance(session, DockerManagedSession)
        assert session.container_id == "cid-1"
        assert session.agent_id == "agent-123456"
        assert session.tenant_id == "tenant-1"
        assert session.base_path == "/workspace/tenant-1/agent-123456"
        assert session.is_remote is False
        assert session._base_session.base_path == "/workspace/tenant-1/agent-123456"

    async def test_return_syncs_then_cleans(self, backend):
        backend._sync_to_s3 = MagicMock()
        backend._remove_agent_dir = MagicMock()
        session = SimpleNamespace(container_id="cid", agent_id="agent-123456", agent_path="/workspace/t/a")

        await backend.return_session(session)

        backend._sync_to_s3.assert_called_once_with("cid", "agent-123456", "/workspace/t/a")
        backend._remove_agent_dir.assert_called_once_with("cid", "/workspace/t/a")

    async def test_return_cleans_even_if_sync_fails(self, backend):
        backend._sync_to_s3 = MagicMock(side_effect=RuntimeError("s3 down"))
        backend._remove_agent_dir = MagicMock()
        session = SimpleNamespace(container_id="cid", agent_id="agent-123456", agent_path="/workspace/t/a")

        await backend.return_session(session)

        backend._remove_agent_dir.assert_called_once_with("cid", "/workspace/t/a")


class TestManagedSession:
    def _session(self, backend=None):
        base = MagicMock()
        for name in ("exec_command", "read_file", "write_file", "list_dir", "create_dir", "file_exists"):
            setattr(base, name, AsyncMock(return_value=f"{name}-result"))
        return (
            DockerManagedSession("cid", "a1", "t1", "/workspace/t1/a1", base, backend or MagicMock()),
            base,
        )

    @pytest.mark.parametrize(
        "method", ["exec_command", "read_file", "write_file", "list_dir", "create_dir", "file_exists"]
    )
    async def test_delegates_to_base_session(self, method):
        session, base = self._session()
        assert await getattr(session, method)("arg", key="v") == f"{method}-result"
        getattr(base, method).assert_awaited_once_with("arg", key="v")

    async def test_close_returns_session_to_backend(self):
        owner = MagicMock()
        owner.return_session = AsyncMock()
        session, _ = self._session(owner)
        await session.close()
        owner.return_session.assert_awaited_once_with(session)

    async def test_close_swallows_backend_errors(self):
        owner = MagicMock()
        owner.return_session = AsyncMock(side_effect=RuntimeError("boom"))
        session, _ = self._session(owner)
        await session.close()
        owner.return_session.assert_awaited_once_with(session)
