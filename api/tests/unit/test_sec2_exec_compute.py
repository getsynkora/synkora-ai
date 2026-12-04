"""Agent compute: admin-only mutations, validated SSH targets, generic errors, pinned host keys."""

import inspect
import sys
import types
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from src.controllers.agents import compute as ctl
from src.services.compute import remote_backend
from src.services.compute.remote_backend import (
    RemoteSSHComputeSession,
    pack_ssh_credentials,
    unpack_ssh_credentials,
)

pytestmark = pytest.mark.unit

PUBLIC_IP = "93.184.216.34"


# --- controller ------------------------------------------------------------------------------


@pytest.mark.parametrize("endpoint", [ctl.assign_compute, ctl.update_compute, ctl.remove_compute, ctl.test_compute])
def test_mutating_endpoints_require_a_role_check(endpoint):
    dependency = inspect.signature(endpoint).parameters["_"].default.dependency
    assert dependency.__qualname__.startswith("require_role")


def test_read_endpoint_has_no_admin_requirement():
    assert "_" not in inspect.signature(ctl.get_compute).parameters


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["127.0.0.1", "10.0.0.5", "169.254.169.254", "localhost", "metadata.google.internal"])
async def test_remote_host_must_be_public(host, monkeypatch):
    monkeypatch.setattr("src.services.security.url_validator.private_network_targets_allowed", lambda: False)
    monkeypatch.setattr("src.services.security.url_validator.resolve_hostname", lambda _h: ["127.0.0.1"])
    with pytest.raises(HTTPException) as exc:
        await ctl._validate_remote_target(host, 22)
    assert exc.value.status_code == 400
    # No resolution details that would turn the endpoint into a DNS/port oracle.
    assert exc.value.detail == "remote_host is not an allowed target"


@pytest.mark.asyncio
async def test_assign_rejects_internal_target_before_touching_the_db(monkeypatch):
    monkeypatch.setattr("src.services.security.url_validator.private_network_targets_allowed", lambda: False)
    monkeypatch.setattr(ctl, "_get_agent_or_404", AsyncMock())
    db = MagicMock()
    db.execute = AsyncMock()
    body = ctl.ComputeAssignRequest(compute_type="remote_server", remote_host="10.1.2.3", remote_port=6379)
    with pytest.raises(HTTPException) as exc:
        await ctl.assign_compute(uuid.uuid4(), body, uuid.uuid4(), db, None)
    assert exc.value.status_code == 400
    db.execute.assert_not_called()


def test_port_must_be_a_valid_tcp_port():
    with pytest.raises(ValueError):
        ctl.ComputeAssignRequest(compute_type="remote_server", remote_host="h.example", remote_port=70000)
    with pytest.raises(ValueError):
        ctl.ComputeUpdateRequest(remote_port=0)


@pytest.mark.asyncio
async def test_connection_test_returns_generic_error(monkeypatch):
    monkeypatch.setattr(ctl, "_get_agent_or_404", AsyncMock())
    session = MagicMock()
    session.exec_command = AsyncMock(
        return_value={"success": False, "output": "", "error": "[Errno 111] Connect call failed ('10.0.0.5', 6379)"}
    )
    session.close = AsyncMock()
    compute = SimpleNamespace(status=None, error_message=None, last_connected_at=None)
    db = MagicMock()
    db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=compute)))
    db.commit = AsyncMock()
    with patch("src.services.compute.resolver.build_compute_session_for_agent", AsyncMock(return_value=session)):
        result = await ctl.test_compute(uuid.uuid4(), uuid.uuid4(), db, None)
    assert result["success"] is False
    assert result["error"] == "Connection failed" and result["output"] == "" and result["latency_ms"] == 0
    assert "10.0.0.5" not in str(result) and "111" not in str(result)
    assert compute.error_message == "Connection failed"
    session.close.assert_awaited()


@pytest.mark.asyncio
async def test_update_keeps_pin_on_credential_rotation_and_drops_it_on_target_change(monkeypatch):
    monkeypatch.setattr(ctl, "_get_agent_or_404", AsyncMock())
    monkeypatch.setattr(ctl, "_validate_remote_target", AsyncMock())

    class Compute:
        compute_type = "remote_server"
        remote_host = "ssh.example.com"
        remote_port = 22
        remote_credentials_encrypted = None
        updated_at = None

        def __init__(self):
            self.stored = pack_ssh_credentials("old-key", "ssh-ed25519 AAAAPIN")

        def get_credentials(self):
            return self.stored

        def set_credentials(self, value):
            self.stored = value

        def to_dict(self):
            return {"remote_host": self.remote_host, "has_credentials": True}

    compute = Compute()
    db = MagicMock()
    db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=compute)))
    db.commit = AsyncMock()
    db.refresh = AsyncMock()

    out = await ctl.update_compute(
        uuid.uuid4(), ctl.ComputeUpdateRequest(remote_credentials="new-key"), uuid.uuid4(), db, None
    )
    assert unpack_ssh_credentials(compute.stored) == ("new-key", "ssh-ed25519 AAAAPIN")
    assert out["host_key_pinned"] is True and out["has_credentials"] is True

    out = await ctl.update_compute(
        uuid.uuid4(), ctl.ComputeUpdateRequest(remote_host="other.example.com"), uuid.uuid4(), db, None
    )
    assert unpack_ssh_credentials(compute.stored) == ("new-key", None)
    assert out["host_key_pinned"] is False
    ctl._validate_remote_target.assert_awaited_with("other.example.com", 22)


# --- SSH session: trust on first use ----------------------------------------------------------


def test_credential_envelope_round_trip_and_legacy_values():
    assert unpack_ssh_credentials(pack_ssh_credentials("pw", "ssh-ed25519 AAAA")) == ("pw", "ssh-ed25519 AAAA")
    assert unpack_ssh_credentials("-----BEGIN OPENSSH PRIVATE KEY-----\nabc") == (
        "-----BEGIN OPENSSH PRIVATE KEY-----\nabc",
        None,
    )
    assert unpack_ssh_credentials('{"just": "json"}') == ('{"just": "json"}', None)
    assert unpack_ssh_credentials(None) == (None, None)


@pytest.fixture
def fake_asyncssh(monkeypatch):
    module = types.ModuleType("asyncssh")
    host_key = MagicMock()
    host_key.export_public_key.return_value = b"ssh-ed25519 AAAAFIRSTUSE\n"
    conn = MagicMock()
    conn.get_server_host_key.return_value = host_key
    conn.is_closed.return_value = False
    module.connect = AsyncMock(return_value=conn)
    module.import_public_key = MagicMock(side_effect=lambda text: ("KEY", text))
    module.import_private_key = MagicMock(return_value="PRIVATE")
    module.import_known_hosts = MagicMock(return_value="KNOWN_HOSTS")
    monkeypatch.setitem(sys.modules, "asyncssh", module)
    monkeypatch.setattr(remote_backend, "_ASYNCSSH_AVAILABLE", True)
    monkeypatch.setattr(remote_backend, "_resolve_allowed_target", lambda host, port: PUBLIC_IP)
    return module


@pytest.mark.asyncio
async def test_first_connect_pins_the_host_key(fake_asyncssh):
    pinned = AsyncMock()
    session = RemoteSSHComputeSession(
        "ssh.example.com", credentials="pw", auth_type="password", on_host_key_trusted=pinned
    )
    await session._get_conn()
    kwargs = fake_asyncssh.connect.call_args.kwargs
    assert kwargs["known_hosts"] is None  # first use only
    assert kwargs["host"] == PUBLIC_IP and kwargs["host_key_alias"] == "ssh.example.com"
    pinned.assert_awaited_once_with("ssh-ed25519 AAAAFIRSTUSE")
    assert session._pinned_host_key == "ssh-ed25519 AAAAFIRSTUSE"


@pytest.mark.asyncio
async def test_later_connects_verify_the_pinned_key(fake_asyncssh):
    pinned = AsyncMock()
    session = RemoteSSHComputeSession(
        "ssh.example.com",
        credentials="pw",
        auth_type="password",
        pinned_host_key="ssh-ed25519 AAAAPIN",
        on_host_key_trusted=pinned,
    )
    await session._get_conn()
    known_hosts = fake_asyncssh.connect.call_args.kwargs["known_hosts"]
    assert known_hosts == ([("KEY", "ssh-ed25519 AAAAPIN")], [], [])
    pinned.assert_not_awaited()


@pytest.mark.asyncio
async def test_platform_known_hosts_take_precedence(fake_asyncssh):
    session = RemoteSSHComputeSession("ssh.example.com", known_hosts_content="ssh.example.com ssh-ed25519 AAAA")
    await session._get_conn()
    assert fake_asyncssh.connect.call_args.kwargs["known_hosts"] == "KNOWN_HOSTS"


@pytest.mark.asyncio
async def test_connection_is_dropped_when_the_pin_cannot_be_stored(fake_asyncssh):
    session = RemoteSSHComputeSession(
        "ssh.example.com", on_host_key_trusted=AsyncMock(side_effect=RuntimeError("db down"))
    )
    result = await session.exec_command(["echo", "hi"])
    assert result["success"] is False and result["error"] == "Could not record SSH host key"
    fake_asyncssh.connect.return_value.close.assert_called_once()
    assert session._conn is None


@pytest.mark.asyncio
async def test_host_key_mismatch_and_transport_errors_are_generic(fake_asyncssh):
    class HostKeyNotVerifiable(Exception):
        pass

    fake_asyncssh.connect.side_effect = HostKeyNotVerifiable("Host key is not trusted for host 10.0.0.5")
    session = RemoteSSHComputeSession("ssh.example.com", pinned_host_key="ssh-ed25519 AAAAPIN")
    result = await session.exec_command(["echo", "hi"])
    assert result == {"success": False, "output": "", "error": "SSH host key verification failed", "return_code": -1}

    fake_asyncssh.connect.side_effect = OSError("[Errno 111] Connect call failed ('10.0.0.5', 22)")
    result = await session.exec_command(["echo", "hi"])
    assert result["error"] == "SSH connection failed"


@pytest.mark.asyncio
async def test_internal_targets_are_refused_at_connect_time(monkeypatch):
    module = types.ModuleType("asyncssh")
    module.connect = AsyncMock()
    module.import_public_key = MagicMock()
    monkeypatch.setitem(sys.modules, "asyncssh", module)
    monkeypatch.setattr(remote_backend, "_ASYNCSSH_AVAILABLE", True)
    monkeypatch.setattr("src.services.security.url_validator.private_network_targets_allowed", lambda: False)
    # DNS rebinding: the name now resolves to an internal address.
    monkeypatch.setattr("src.services.security.url_validator.resolve_hostname", lambda _h: ["10.0.0.5"])
    session = RemoteSSHComputeSession("rebind.example.com")
    result = await session.exec_command(["echo", "hi"])
    assert result["success"] is False and result["error"] == "Remote host is not allowed"
    module.connect.assert_not_called()


@pytest.mark.asyncio
async def test_persist_host_key_stores_pin_with_credentials_and_refuses_overwrite():
    from src.services.compute import resolver

    class Row:
        def __init__(self, stored):
            self.stored = stored

        def get_credentials(self):
            return self.stored

        def set_credentials(self, value):
            self.stored = value

    row = Row("my-password")
    db = MagicMock()
    db.get = AsyncMock(return_value=row)
    db.commit = AsyncMock()
    factory = MagicMock()
    factory.return_value.__aenter__ = AsyncMock(return_value=db)
    factory.return_value.__aexit__ = AsyncMock(return_value=False)
    with patch("src.core.database.get_async_session_factory", return_value=factory):
        await resolver.persist_ssh_host_key(uuid.uuid4(), "ssh-ed25519 AAAAFIRST")
        assert unpack_ssh_credentials(row.stored) == ("my-password", "ssh-ed25519 AAAAFIRST")
        db.commit.assert_awaited_once()
        with pytest.raises(RuntimeError):
            await resolver.persist_ssh_host_key(uuid.uuid4(), "ssh-ed25519 AAAAOTHER")
    assert unpack_ssh_credentials(row.stored) == ("my-password", "ssh-ed25519 AAAAFIRST")
