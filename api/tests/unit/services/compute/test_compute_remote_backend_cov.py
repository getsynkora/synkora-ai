"""Unit tests for RemoteSSHComputeSession and its credential/target helpers (asyncssh fully mocked)."""

import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import asyncssh
import pytest

import src.services.compute.remote_backend as mod
from src.services.compute.remote_backend import (
    RemoteSSHComputeSession,
    _connection_error_message,
    _ensure_asyncssh,
    _resolve_allowed_target,
    pack_ssh_credentials,
    unpack_ssh_credentials,
)

URLV = "src.services.security.url_validator"


class _AsyncCM:
    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, *exc):
        return False


def _conn(sftp=None):
    conn = MagicMock()
    conn.is_closed.return_value = False
    conn.run = AsyncMock()
    conn.start_sftp_client = MagicMock(return_value=_AsyncCM(sftp or MagicMock()))
    return conn


def _session(conn=None, **kwargs):
    session = RemoteSSHComputeSession(host="box.example.com", max_output_chars=10, **kwargs)
    if conn is not None:
        session._get_conn = AsyncMock(return_value=conn)
    return session


class TestEnsureAsyncssh:
    def test_available(self, monkeypatch):
        monkeypatch.setattr(mod, "_ASYNCSSH_AVAILABLE", None)
        _ensure_asyncssh()
        assert mod._ASYNCSSH_AVAILABLE is True

    def test_missing_package_raises(self, monkeypatch):
        monkeypatch.setattr(mod, "_ASYNCSSH_AVAILABLE", None)
        monkeypatch.setitem(sys.modules, "asyncssh", None)
        with pytest.raises(RuntimeError, match="asyncssh is not installed"):
            _ensure_asyncssh()
        assert mod._ASYNCSSH_AVAILABLE is False


class TestCredentialEnvelope:
    def test_round_trip(self):
        packed = pack_ssh_credentials("KEY", "ssh-ed25519 AAA")
        assert json.loads(packed) == {"synkora_ssh_v1": True, "credential": "KEY", "host_key": "ssh-ed25519 AAA"}
        assert unpack_ssh_credentials(packed) == ("KEY", "ssh-ed25519 AAA")

    def test_empty_host_key_is_none(self):
        assert unpack_ssh_credentials(pack_ssh_credentials("KEY", "")) == ("KEY", None)

    @pytest.mark.parametrize("stored", ["plain-password", None, "{not json", '{"other": 1}', "[1]"])
    def test_legacy_values_pass_through(self, stored):
        assert unpack_ssh_credentials(stored) == (stored, None)


class TestResolveAllowedTarget:
    def test_blocked_hostname(self):
        with (
            patch(f"{URLV}.check_network_target", return_value="blocked"),
            pytest.raises(ConnectionError, match="Remote host is not allowed"),
        ):
            _resolve_allowed_target("evil", 22)

    def test_ip_literal_returned_without_dns(self):
        with (
            patch(f"{URLV}.check_network_target", return_value=None),
            patch(f"{URLV}.resolve_hostname") as resolve,
        ):
            assert _resolve_allowed_target(" [8.8.8.8] ", 22) == "8.8.8.8"
        resolve.assert_not_called()

    def test_hostname_resolves_to_first_ip(self):
        with (
            patch(f"{URLV}.check_network_target", return_value=None),
            patch(f"{URLV}.resolve_hostname", return_value=["1.2.3.4", "5.6.7.8"]) as resolve,
        ):
            assert _resolve_allowed_target("box.example.com", 22) == "1.2.3.4"
        resolve.assert_called_once_with("box.example.com")

    def test_no_ips(self):
        with (
            patch(f"{URLV}.check_network_target", return_value=None),
            patch(f"{URLV}.resolve_hostname", return_value=[]),
            pytest.raises(ConnectionError),
        ):
            _resolve_allowed_target("box.example.com", 22)

    def test_any_resolved_ip_blocked(self):
        def check(target, _port):
            return "blocked" if target == "10.0.0.1" else None

        with (
            patch(f"{URLV}.check_network_target", side_effect=check),
            patch(f"{URLV}.resolve_hostname", return_value=["1.2.3.4", "10.0.0.1"]),
            pytest.raises(ConnectionError, match="Remote host is not allowed"),
        ):
            _resolve_allowed_target("rebind.example.com", 22)


class TestConnectionErrorMessage:
    def test_messages(self):
        host_key_exc = type("HostKeyNotVerifiable", (Exception,), {})()
        denied = type("PermissionDenied", (Exception,), {})()
        assert _connection_error_message(host_key_exc) == "SSH host key verification failed"
        assert _connection_error_message(denied) == "SSH authentication failed"
        assert _connection_error_message(ConnectionError("Remote host is not allowed")) == "Remote host is not allowed"
        assert _connection_error_message(ConnectionError("10.0.0.1 refused")) == "SSH connection failed"
        assert _connection_error_message(ValueError("secret detail")) == "SSH connection failed"


class TestGetConn:
    @pytest.fixture
    def ssh(self):
        conn = _conn()
        conn.get_server_host_key.return_value.export_public_key.return_value = b"ssh-ed25519 HOSTKEY\n"
        with (
            patch.object(mod, "_resolve_allowed_target", return_value="1.2.3.4") as resolve,
            patch("asyncssh.connect", AsyncMock(return_value=conn)) as connect,
            patch("asyncssh.import_known_hosts", return_value="KNOWN") as import_known_hosts,
            patch("asyncssh.import_public_key", return_value="PUB") as import_public_key,
            patch("asyncssh.import_private_key", return_value="PRIV") as import_private_key,
        ):
            yield SimpleNamespace(
                conn=conn,
                resolve=resolve,
                connect=connect,
                import_known_hosts=import_known_hosts,
                import_public_key=import_public_key,
                import_private_key=import_private_key,
            )

    async def test_first_use_pins_host_key_and_caches_connection(self, ssh):
        trusted = AsyncMock()
        session = _session(credentials="PEM", on_host_key_trusted=trusted)

        assert await session._get_conn() is ssh.conn
        assert await session._get_conn() is ssh.conn

        ssh.connect.assert_awaited_once()
        ssh.resolve.assert_called_once_with("box.example.com", 22)
        kwargs = ssh.connect.await_args.kwargs
        assert kwargs["host"] == "1.2.3.4"
        assert kwargs["host_key_alias"] == "box.example.com"
        assert kwargs["known_hosts"] is None
        assert kwargs["client_keys"] == ["PRIV"]
        assert kwargs["password"] is None
        trusted.assert_awaited_once_with("ssh-ed25519 HOSTKEY")
        assert session._pinned_host_key == "ssh-ed25519 HOSTKEY"

    async def test_platform_known_hosts_win(self, ssh):
        session = _session(known_hosts_content="host ssh-rsa AAA", pinned_host_key="PIN")
        await session._get_conn()
        ssh.import_known_hosts.assert_called_once_with("host ssh-rsa AAA")
        assert ssh.connect.await_args.kwargs["known_hosts"] == "KNOWN"
        ssh.conn.get_server_host_key.assert_not_called()

    async def test_pinned_key_and_password_auth(self, ssh):
        session = _session(pinned_host_key="PIN", auth_type="password", credentials="pw")
        await session._get_conn()
        ssh.import_public_key.assert_called_once_with("PIN")
        kwargs = ssh.connect.await_args.kwargs
        assert kwargs["known_hosts"] == (["PUB"], [], [])
        assert kwargs["password"] == "pw"
        assert kwargs["client_keys"] == []

    async def test_pin_failure_closes_connection(self, ssh):
        session = _session(on_host_key_trusted=AsyncMock(side_effect=RuntimeError("db down")))
        with pytest.raises(ConnectionError, match="Could not record SSH host key"):
            await session._get_conn()
        ssh.conn.close.assert_called_once_with()
        assert session._conn is None

    async def test_reconnects_when_cached_connection_closed(self, ssh):
        session = _session(pinned_host_key="PIN")
        stale = MagicMock()
        stale.is_closed.return_value = True
        session._conn = stale
        assert await session._get_conn() is ssh.conn


class TestClose:
    async def test_closes_open_connection(self):
        session = _session()
        conn = _conn()
        session._conn = conn
        await session.close()
        conn.close.assert_called_once_with()
        assert session._conn is None

    async def test_noop_without_connection(self):
        session = _session()
        await session.close()
        assert session._conn is None

    def test_properties(self):
        session = _session()
        assert session.base_path == "/tmp/agent_workspace"
        assert session.is_remote is True


class TestExecCommand:
    async def test_success_quotes_arguments(self):
        conn = _conn()
        conn.run.return_value = SimpleNamespace(stdout="ok", stderr="warn", exit_status=0)
        session = _session(conn)

        result = await session.exec_command(["echo", "a b"], cwd="/my dir", input_text="in")

        conn.run.assert_awaited_once_with("cd '/my dir' && echo 'a b'", input="in", timeout=300)
        assert result == {"success": True, "output": "ok", "error": "", "return_code": 0}

    async def test_failure_truncates_and_reports_stderr(self):
        conn = _conn()
        conn.run.return_value = SimpleNamespace(stdout="x" * 30, stderr="boom", exit_status=3)
        result = await _session(conn).exec_command(["false"])
        assert result == {
            "success": False,
            "output": "x" * 10 + "\n[OUTPUT TRUNCATED]",
            "error": "boom",
            "return_code": 3,
        }

    async def test_missing_exit_status_treated_as_success(self):
        conn = _conn()
        conn.run.return_value = SimpleNamespace(stdout=None, stderr=None, exit_status=None)
        result = await _session(conn).exec_command(["true"])
        assert result == {"success": True, "output": "", "error": "", "return_code": 0}

    async def test_timeout(self):
        conn = _conn()
        conn.run.side_effect = TimeoutError
        result = await _session(conn).exec_command(["sleep", "9"], timeout=4)
        assert result == {"success": False, "output": "", "error": "Command timed out after 4s", "return_code": -1}

    async def test_connection_error_is_generic(self):
        session = _session()
        session._get_conn = AsyncMock(side_effect=OSError("10.1.2.3: connection refused"))
        result = await session.exec_command(["ls"])
        assert result == {"success": False, "output": "", "error": "SSH connection failed", "return_code": -1}


class TestReadFile:
    async def test_parses_wc_header_and_content(self):
        conn = _conn()
        conn.run.return_value = SimpleNamespace(stdout="  42 /a/f.txt\nline2\nline3\n", stderr="", exit_status=0)
        result = await _session(conn).read_file("/a/f.txt", start_line=2, max_lines=2)

        conn.run.assert_awaited_once_with("wc -l /a/f.txt && sed -n '2,3p' /a/f.txt", timeout=300)
        assert result == {"success": True, "content": "line2\nline3\n", "total_lines": 42, "error": ""}

    async def test_header_only_and_unparseable_count(self):
        conn = _conn()
        conn.run.return_value = SimpleNamespace(stdout="garbage", stderr="", exit_status=0)
        result = await _session(conn).read_file("/a/f.txt")
        assert result == {"success": True, "content": "", "total_lines": 0, "error": ""}

    async def test_nonzero_exit(self):
        conn = _conn()
        conn.run.return_value = SimpleNamespace(stdout="", stderr="", exit_status=1)
        result = await _session(conn).read_file("/a/f.txt")
        assert result == {"success": False, "content": "", "total_lines": 0, "error": "Cannot read /a/f.txt"}

    async def test_exception(self):
        session = _session()
        session._get_conn = AsyncMock(side_effect=RuntimeError("x"))
        result = await session.read_file("/a/f.txt")
        assert result == {"success": False, "content": "", "total_lines": 0, "error": "SSH connection failed"}


class TestWriteFile:
    async def test_writes_via_sftp(self):
        fh = MagicMock()
        fh.write = AsyncMock()
        sftp = MagicMock()
        sftp.open = AsyncMock(return_value=_AsyncCM(fh))
        conn = _conn(sftp)

        result = await _session(conn).write_file("/a/b c/f.txt", "data")

        assert result == {"success": True, "error": ""}
        conn.run.assert_awaited_once_with("mkdir -p '/a/b c'", timeout=30)
        sftp.open.assert_awaited_once_with("/a/b c/f.txt", "w")
        fh.write.assert_awaited_once_with("data")

    async def test_error(self):
        session = _session()
        session._get_conn = AsyncMock(side_effect=type("PermissionDenied", (Exception,), {})())
        assert await session.write_file("f.txt", "x") == {"success": False, "error": "SSH authentication failed"}


class TestDirOps:
    async def test_list_dir(self):
        def entry(name, ftype, size):
            return SimpleNamespace(filename=name, attrs=SimpleNamespace(type=ftype, size=size))

        sftp = MagicMock()
        sftp.readdir = AsyncMock(
            return_value=[
                entry(".", asyncssh.FILEXFER_TYPE_DIRECTORY, 0),
                entry("..", asyncssh.FILEXFER_TYPE_DIRECTORY, 0),
                entry("src", asyncssh.FILEXFER_TYPE_DIRECTORY, None),
                entry("a.txt", asyncssh.FILEXFER_TYPE_REGULAR, 7),
            ]
        )
        result = await _session(_conn(sftp)).list_dir("/a")

        sftp.readdir.assert_awaited_once_with("/a")
        assert result == {
            "success": True,
            "entries": [
                {"name": "src", "is_dir": True, "size": 0},
                {"name": "a.txt", "is_dir": False, "size": 7},
            ],
            "error": "",
        }

    async def test_list_dir_error(self):
        session = _session()
        session._get_conn = AsyncMock(side_effect=RuntimeError("no dir"))
        assert await session.list_dir("/a") == {"success": False, "entries": [], "error": "no dir"}

    async def test_create_dir(self):
        session = _session()
        session.exec_command = AsyncMock(return_value={"success": True, "error": ""})
        assert await session.create_dir("/a/b") == {"success": True, "error": ""}
        session.exec_command.assert_awaited_once_with(["mkdir", "-p", "/a/b"], timeout=30)

    async def test_file_exists(self):
        sftp = MagicMock()
        sftp.stat = AsyncMock()
        assert await _session(_conn(sftp)).file_exists("/a") is True
        sftp.stat.assert_awaited_once_with("/a")

    async def test_file_missing(self):
        sftp = MagicMock()
        sftp.stat = AsyncMock(side_effect=FileNotFoundError())
        assert await _session(_conn(sftp)).file_exists("/a") is False
