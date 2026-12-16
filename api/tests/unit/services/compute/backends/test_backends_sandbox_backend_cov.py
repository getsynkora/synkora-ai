"""Additional unit tests for SandboxComputeBackend/SandboxComputeSession HTTP calls."""

import base64
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

import src.services.compute.backends.sandbox_backend as mod
from src.services.compute.backends.sandbox_backend import SandboxComputeBackend, SandboxComputeSession

AGENT = "11111111-1111-1111-1111-111111111111"


def _resp(json_data=None, status=200):
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status
    resp.text = ""
    resp.json.return_value = json_data
    return resp


@pytest.fixture
def client():
    fake = MagicMock()
    for verb in ("get", "post", "put", "delete"):
        setattr(fake, verb, AsyncMock(return_value=_resp({"success": True})))
    with (
        patch.object(mod, "_client", fake),
        patch("src.services.security.sandbox_capability.issue_capability", return_value="cap-token") as issue,
    ):
        fake.issue = issue
        yield fake


@pytest.fixture
def backend():
    return SandboxComputeBackend("t1", "http://sandbox:9000/", sandbox_api_key="key")


@pytest.fixture
def session(backend):
    return SandboxComputeSession("t1", "ws-1", backend)


class TestBackend:
    def test_type_and_headers(self, backend, client):
        assert backend.backend_type == "sandbox"
        assert backend._headers("ws-1") == {"X-Sandbox-Key": "cap-token"}
        client.issue.assert_called_once_with("key", "t1", "ws-1")

    async def test_checkout_derives_workspace_from_agent_and_conversation(self, backend):
        session = await backend.checkout_session(AGENT, "t1", "conv-1")
        assert session.agent_id == str(uuid.uuid5(uuid.UUID(AGENT), "conv-1"))
        assert session.tenant_id == "t1"
        assert session.base_path == f"/workspaces/t1/{session.agent_id}"
        assert session.is_remote is True

    async def test_checkout_rejects_other_tenant(self, backend):
        with pytest.raises(ValueError, match="tenant does not match"):
            await backend.checkout_session(AGENT, "t2", "conv-1")

    async def test_return_session_of_an_unused_workspace_calls_nothing(self, backend, session, client):
        # The workspace only exists once something used it; a reply that never did must not wait on the sandbox
        await backend.return_session(session)
        client.delete.assert_not_awaited()

    async def test_asking_for_the_workspace_path_counts_as_use(self, backend, session, client):
        assert session.base_path == "/workspaces/t1/ws-1"
        await backend.return_session(session)
        client.delete.assert_awaited_once()

    async def test_return_session_deletes_workspace(self, backend, session, client):
        client.get.return_value = _resp({"exists": True})
        await session.file_exists("notes.txt")
        await backend.return_session(session)
        client.delete.assert_awaited_once_with(
            "http://sandbox:9000/v1/workspace",
            params={"tenant_id": "t1", "agent_id": "ws-1"},
            headers={"X-Sandbox-Key": "cap-token"},
        )

    async def test_return_session_swallows_errors(self, backend, session, client):
        client.delete.side_effect = httpx.ConnectError("down")
        session.used = True
        await backend.return_session(session)
        client.delete.assert_awaited_once()


class TestSessionCalls:
    async def test_exec_command(self, session, client):
        client.post.return_value = _resp({"success": True, "output": "hi", "return_code": 0})
        result = await session.exec_command(["ls"], cwd="src", timeout=5)
        assert result == {"success": True, "output": "hi", "return_code": 0}
        client.post.assert_awaited_once_with(
            "http://sandbox:9000/v1/exec",
            json={"tenant_id": "t1", "agent_id": "ws-1", "command": ["ls"], "cwd": "src", "timeout": 5},
            headers={"X-Sandbox-Key": "cap-token"},
            timeout=15,
        )

    async def test_exec_command_error(self, session, client):
        client.post.side_effect = httpx.ConnectError("down")
        assert await session.exec_command(["ls"]) == {
            "success": False,
            "output": "",
            "error": "down",
            "return_code": -1,
        }

    async def test_read_file(self, session, client):
        client.get.return_value = _resp({"success": True, "content": "x", "total_lines": 1})
        assert (await session.read_file("a.txt", start_line=3, max_lines=9))["content"] == "x"
        assert client.get.await_args.kwargs["params"] == {
            "tenant_id": "t1",
            "agent_id": "ws-1",
            "path": "a.txt",
            "start_line": 3,
            "max_lines": 9,
        }

    async def test_read_file_error(self, session, client):
        client.get.side_effect = RuntimeError("boom")
        assert await session.read_file("a.txt") == {
            "success": False,
            "content": "",
            "total_lines": 0,
            "error": "boom",
        }

    async def test_write_file(self, session, client):
        assert await session.write_file("a.txt", "data") == {"success": True}
        client.put.assert_awaited_once_with(
            "http://sandbox:9000/v1/files",
            json={"tenant_id": "t1", "agent_id": "ws-1", "path": "a.txt", "content": "data"},
            headers={"X-Sandbox-Key": "cap-token"},
        )

    async def test_write_file_error(self, session, client):
        client.put.side_effect = RuntimeError("boom")
        assert await session.write_file("a.txt", "data") == {"success": False, "error": "boom"}

    async def test_list_dir(self, session, client):
        client.get.return_value = _resp({"success": True, "entries": [{"name": "a"}]})
        assert await session.list_dir() == {"success": True, "entries": [{"name": "a"}]}
        assert client.get.await_args.args == ("http://sandbox:9000/v1/dir",)
        assert client.get.await_args.kwargs["params"]["path"] == "."

    async def test_list_dir_error(self, session, client):
        client.get.side_effect = RuntimeError("boom")
        assert await session.list_dir("x") == {"success": False, "entries": [], "error": "boom"}

    async def test_create_dir(self, session, client):
        assert await session.create_dir("d") == {"success": True}
        assert client.post.await_args.args == ("http://sandbox:9000/v1/dir",)
        assert client.post.await_args.kwargs["json"] == {"tenant_id": "t1", "agent_id": "ws-1", "path": "d"}

    async def test_create_dir_error(self, session, client):
        client.post.side_effect = RuntimeError("boom")
        assert await session.create_dir("d") == {"success": False, "error": "boom"}

    async def test_write_file_bytes(self, session, client):
        assert await session.write_file_bytes("b.bin", b"\x00\x01") == {"success": True}
        assert client.put.await_args.args == ("http://sandbox:9000/v1/files/binary",)
        assert client.put.await_args.kwargs["json"]["content_base64"] == base64.b64encode(b"\x00\x01").decode()

    async def test_write_file_bytes_error(self, session, client):
        client.put.side_effect = RuntimeError("boom")
        assert await session.write_file_bytes("b.bin", b"x") == {"success": False, "error": "boom"}

    async def test_read_file_bytes(self, session, client):
        client.get.return_value = _resp({"content_base64": base64.b64encode(b"\x00raw").decode()})
        assert await session.read_file_bytes("b.bin") == b"\x00raw"
        client.get.return_value.raise_for_status.assert_called_once_with()

    async def test_file_exists(self, session, client):
        client.get.return_value = _resp({"exists": True})
        assert await session.file_exists("a") is True
        client.get.return_value = _resp({})
        assert await session.file_exists("a") is False

    async def test_file_exists_error(self, session, client):
        client.get.side_effect = RuntimeError("boom")
        assert await session.file_exists("a") is False

    async def test_close_returns_session(self, session, backend):
        backend.return_session = AsyncMock()
        await session.close()
        backend.return_session.assert_awaited_once_with(session)

    async def test_close_swallows_errors(self, session, backend):
        backend.return_session = AsyncMock(side_effect=RuntimeError("boom"))
        await session.close()
        backend.return_session.assert_awaited_once_with(session)
