"""Unit tests for DockerComputeSession (commands/files proxied into a Docker container)."""

import io
import tarfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.compute.docker_backend import DockerComputeSession


def _tar_bytes(name: str, data: bytes) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo(name=name)
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


@pytest.fixture
def container():
    return MagicMock()


@pytest.fixture
def session(container):
    client = MagicMock()
    client.containers.get.return_value = container
    with patch("docker.from_env", return_value=client) as from_env:
        sess = DockerComputeSession("cid-1", base_path="/workspace/a", max_output_chars=20)
        sess.from_env = from_env
        sess.client_mock = client
        yield sess


class TestProperties:
    def test_defaults(self):
        sess = DockerComputeSession("cid")
        assert sess.base_path == "/workspace"
        assert sess.is_remote is False


class TestExecCommand:
    async def test_success_uses_base_path_and_caches_client(self, session, container):
        container.exec_run.return_value = SimpleNamespace(exit_code=0, output=b"hello")

        result = await session.exec_command(["echo", "hello"])
        await session.exec_command(["echo", "again"], cwd="/tmp")

        assert result == {"success": True, "output": "hello", "error": "", "return_code": 0}
        assert container.exec_run.call_args_list[0].kwargs == {
            "cmd": ["echo", "hello"],
            "workdir": "/workspace/a",
            "demux": False,
        }
        assert container.exec_run.call_args_list[1].kwargs["workdir"] == "/tmp"
        session.from_env.assert_called_once_with()
        session.client_mock.containers.get.assert_called_with("cid-1")

    async def test_failure_puts_output_in_error(self, session, container):
        container.exec_run.return_value = SimpleNamespace(exit_code=2, output=b"bad")
        assert await session.exec_command(["false"]) == {
            "success": False,
            "output": "",
            "error": "bad",
            "return_code": 2,
        }

    async def test_none_output_and_truncation(self, session, container):
        container.exec_run.return_value = SimpleNamespace(exit_code=0, output=None)
        assert (await session.exec_command(["true"]))["output"] == ""

        container.exec_run.return_value = SimpleNamespace(exit_code=0, output=b"x" * 50)
        result = await session.exec_command(["yes"])
        assert result["output"] == "x" * 20 + "\n[OUTPUT TRUNCATED]"

    async def test_timeout(self, session):
        async def raise_timeout(awaitable, timeout):
            awaitable.cancel()
            raise TimeoutError

        with patch("src.services.compute.docker_backend.asyncio.wait_for", raise_timeout):
            result = await session.exec_command(["sleep", "99"], timeout=7)

        assert result == {
            "success": False,
            "output": "",
            "error": "Command timed out after 7s",
            "return_code": -1,
        }

    async def test_docker_error(self, session):
        session.client_mock.containers.get.side_effect = RuntimeError("no such container")
        result = await session.exec_command(["ls"])
        assert result == {"success": False, "output": "", "error": "no such container", "return_code": -1}


class TestReadFile:
    async def test_reads_selected_lines(self, session, container):
        raw = _tar_bytes("f.txt", b"l1\nl2\nl3\nl4\n")
        container.get_archive.return_value = (iter([raw[:64], raw[64:]]), {})

        result = await session.read_file("/workspace/a/f.txt", start_line=2, max_lines=2)

        container.get_archive.assert_called_once_with("/workspace/a/f.txt")
        assert result == {"success": True, "content": "l2\nl3\n", "total_lines": 4, "error": ""}

    async def test_error(self, session, container):
        container.get_archive.side_effect = RuntimeError("404")
        assert await session.read_file("/nope") == {
            "success": False,
            "content": "",
            "total_lines": 0,
            "error": "404",
        }


class TestWriteFile:
    async def test_writes_tar_into_parent(self, session, container):
        result = await session.write_file("/workspace/a/sub/out.txt", "héllo")

        assert result == {"success": True, "error": ""}
        container.exec_run.assert_called_once_with(["mkdir", "-p", "/workspace/a/sub"])
        parent, raw = container.put_archive.call_args.args
        assert parent == "/workspace/a/sub"
        with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
            member = tar.getmembers()[0]
            assert member.name == "out.txt"
            assert tar.extractfile(member).read() == "héllo".encode()

    async def test_bare_filename_uses_root_parent(self, session, container):
        await session.write_file("out.txt", "x")
        assert container.put_archive.call_args.args[0] == "/"

    async def test_error(self, session, container):
        container.put_archive.side_effect = RuntimeError("read-only")
        assert await session.write_file("/a/b.txt", "x") == {"success": False, "error": "read-only"}


class TestDirHelpers:
    async def test_list_dir_skips_total_and_malformed_lines(self, session):
        session.exec_command = AsyncMock(return_value={"success": True, "output": "total 8\nshort line\n", "error": ""})

        result = await session.list_dir("/workspace/a")

        session.exec_command.assert_awaited_once_with(["ls", "-la", "--time-style=long-iso", "/workspace/a"])
        assert result == {"success": True, "entries": [], "error": ""}

    async def test_list_dir_failure(self, session):
        session.exec_command = AsyncMock(return_value={"success": False, "output": "", "error": "No such dir"})
        assert await session.list_dir("/x") == {"success": False, "entries": [], "error": "No such dir"}

    async def test_create_dir(self, session):
        session.exec_command = AsyncMock(return_value={"success": True, "error": ""})
        assert await session.create_dir("/x/y") == {"success": True, "error": ""}
        session.exec_command.assert_awaited_once_with(["mkdir", "-p", "/x/y"])

    @pytest.mark.parametrize(("code", "expected"), [(0, True), (1, False)])
    async def test_file_exists(self, session, code, expected):
        session.exec_command = AsyncMock(return_value={"return_code": code})
        assert await session.file_exists("/x") is expected
        session.exec_command.assert_awaited_once_with(["test", "-e", "/x"])


class TestClose:
    async def test_closes_client(self, session):
        client = MagicMock()
        session._client = client
        await session.close()
        client.close.assert_called_once_with()
        assert session._client is None

    async def test_close_swallows_errors(self, session):
        client = MagicMock()
        client.close.side_effect = RuntimeError("boom")
        session._client = client
        await session.close()
        assert session._client is None

    async def test_close_without_client(self, session):
        await session.close()
        session.from_env.assert_not_called()
