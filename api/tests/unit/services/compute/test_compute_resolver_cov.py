"""Unit tests for compute session resolution (explicit injection, RuntimeContext, AgentCompute record)."""

import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.agent_compute import ComputeType
from src.services.compute.remote_backend import RemoteSSHComputeSession, pack_ssh_credentials
from src.services.compute.resolver import (
    build_compute_session_for_agent,
    get_compute_session_from_config,
    persist_ssh_host_key,
)

RUNTIME_CTX = "src.services.agents.runtime_context.get_runtime_context"
FACTORY = "src.services.compute.backends.factory.get_backend_for_tenant"
PLATFORM_SETTINGS = "src.services.billing.platform_settings_service.PlatformSettingsService"
AGENT_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")


class TestGetComputeSessionFromConfig:
    async def test_explicit_injection_wins(self):
        sentinel = object()
        with patch(RUNTIME_CTX) as get_ctx:
            assert await get_compute_session_from_config({"_compute_session": sentinel}) is sentinel
        get_ctx.assert_not_called()

    async def test_runtime_context_session(self):
        sentinel = object()
        with patch(RUNTIME_CTX, return_value=SimpleNamespace(compute_session=sentinel)):
            assert await get_compute_session_from_config({}) is sentinel

    @pytest.mark.parametrize("ctx", [None, SimpleNamespace(compute_session=None), SimpleNamespace()])
    async def test_none_when_context_has_no_session(self, ctx):
        with patch(RUNTIME_CTX, return_value=ctx):
            assert await get_compute_session_from_config(None) is None

    async def test_none_when_context_lookup_fails(self):
        with patch(RUNTIME_CTX, side_effect=RuntimeError("no ctx")):
            assert await get_compute_session_from_config({}) is None


def _db_factory(compute):
    db = MagicMock()
    db.get = AsyncMock(return_value=compute)
    db.commit = AsyncMock()

    @asynccontextmanager
    async def _session():
        yield db

    return db, patch("src.core.database.get_async_session_factory", return_value=lambda: _session())


class TestPersistSshHostKey:
    async def test_pins_key_on_first_use(self):
        compute = MagicMock()
        compute.get_credentials.return_value = "PEM"
        db, factory = _db_factory(compute)
        with factory:
            await persist_ssh_host_key("cid", "ssh-ed25519 AAA")

        compute.set_credentials.assert_called_once_with(pack_ssh_credentials("PEM", "ssh-ed25519 AAA"))
        db.commit.assert_awaited_once()

    async def test_same_key_already_pinned_is_noop(self):
        compute = MagicMock()
        compute.get_credentials.return_value = pack_ssh_credentials("PEM", "KEY")
        db, factory = _db_factory(compute)
        with factory:
            await persist_ssh_host_key("cid", "KEY")

        compute.set_credentials.assert_not_called()
        db.commit.assert_not_awaited()

    async def test_different_pinned_key_rejected(self):
        compute = MagicMock()
        compute.get_credentials.return_value = pack_ssh_credentials("PEM", "OLD")
        db, factory = _db_factory(compute)
        with factory, pytest.raises(RuntimeError, match="different SSH host key is already pinned"):
            await persist_ssh_host_key("cid", "NEW")
        compute.set_credentials.assert_not_called()

    async def test_missing_record(self):
        _, factory = _db_factory(None)
        with factory, pytest.raises(RuntimeError, match="no longer exists"):
            await persist_ssh_host_key("cid", "KEY")


def _db_with(compute):
    result = MagicMock()
    result.scalar_one_or_none.return_value = compute
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    return db


def _remote(**overrides):
    values = {
        "id": uuid.uuid4(),
        "compute_type": ComputeType.REMOTE_SERVER,
        "remote_host": "box.example.com",
        "remote_port": None,
        "remote_user": None,
        "remote_auth_type": None,
        "remote_base_path": None,
        "timeout_seconds": 60,
        "max_output_chars": 500,
    }
    values.update(overrides)
    compute = MagicMock(**values)
    compute.get_credentials.return_value = pack_ssh_credentials("PEM", "PINNED")
    return compute


class TestBuildComputeSessionForAgent:
    @pytest.mark.parametrize(
        "compute",
        [
            None,
            SimpleNamespace(compute_type=ComputeType.LOCAL),
            SimpleNamespace(compute_type=ComputeType.PLATFORM_MANAGED),
        ],
    )
    async def test_platform_backend_checkout(self, compute):
        backend = MagicMock(backend_type="sandbox")
        backend.checkout_session = AsyncMock(return_value="session")
        db = _db_with(compute)

        with patch(FACTORY, AsyncMock(return_value=backend)) as factory:
            result = await build_compute_session_for_agent(str(AGENT_ID), db, tenant_id="t1", conversation_id="conv-1")

        assert result == "session"
        factory.assert_awaited_once_with("t1", db)
        backend.checkout_session.assert_awaited_once_with(
            agent_id=str(AGENT_ID), tenant_id="t1", conversation_id="conv-1"
        )

    async def test_generates_conversation_id_when_missing(self):
        backend = MagicMock(backend_type="sandbox")
        backend.checkout_session = AsyncMock(return_value="session")

        with patch(FACTORY, AsyncMock(return_value=backend)):
            await build_compute_session_for_agent(AGENT_ID, _db_with(None), tenant_id="t1")

        conv_id = backend.checkout_session.await_args.kwargs["conversation_id"]
        assert str(uuid.UUID(conv_id)) == conv_id

    async def test_platform_backend_requires_tenant(self):
        with pytest.raises(RuntimeError, match="tenant_id was not provided"):
            await build_compute_session_for_agent(AGENT_ID, _db_with(None))

    async def test_provisioning_failure_propagates(self):
        with (
            patch(FACTORY, AsyncMock(side_effect=RuntimeError("SANDBOX_SERVICE_URL is not configured"))),
            pytest.raises(RuntimeError, match="SANDBOX_SERVICE_URL"),
        ):
            await build_compute_session_for_agent(AGENT_ID, _db_with(None), tenant_id="t1")

    async def test_invalid_agent_id_raises(self):
        with pytest.raises(ValueError):
            await build_compute_session_for_agent("not-a-uuid", _db_with(None), tenant_id="t1")

    async def test_remote_without_host_returns_none(self):
        compute = _remote(remote_host=None)
        assert await build_compute_session_for_agent(AGENT_ID, _db_with(compute), tenant_id="t1") is None

    async def test_remote_session_uses_platform_defaults(self):
        compute = _remote()
        platform_cfg = SimpleNamespace(compute_ssh_known_hosts="host ssh-rsa AAA", compute_default_base_path="/srv/ws")
        ps = MagicMock()
        ps.get_settings = AsyncMock(return_value=platform_cfg)

        with patch(PLATFORM_SETTINGS, return_value=ps):
            session = await build_compute_session_for_agent(AGENT_ID, _db_with(compute))

        assert isinstance(session, RemoteSSHComputeSession)
        assert session._host == "box.example.com"
        assert session._port == 22
        assert session._username == "root"
        assert session._auth_type == "key"
        assert session._credentials == "PEM"
        assert session._pinned_host_key == "PINNED"
        assert session._known_hosts_content == "host ssh-rsa AAA"
        assert session.base_path == "/srv/ws"
        assert session._timeout == 60
        assert session._max_output_chars == 500

    async def test_remote_session_survives_platform_settings_failure(self):
        compute = _remote(
            remote_port=2222, remote_user="deploy", remote_auth_type="password", remote_base_path="/home/d"
        )

        with patch(PLATFORM_SETTINGS, side_effect=RuntimeError("db down")):
            session = await build_compute_session_for_agent(AGENT_ID, _db_with(compute))

        assert session._port == 2222
        assert session._username == "deploy"
        assert session._auth_type == "password"
        assert session.base_path == "/home/d"
        assert session._known_hosts_content is None

    async def test_remote_default_base_path_fallback(self):
        with patch(PLATFORM_SETTINGS, side_effect=RuntimeError("db down")):
            session = await build_compute_session_for_agent(AGENT_ID, _db_with(_remote()))
        assert session.base_path == "/tmp/agent_workspace"

    async def test_host_key_callback_persists_for_compute_record(self):
        compute = _remote()
        with (
            patch(PLATFORM_SETTINGS, side_effect=RuntimeError("db down")),
            patch("src.services.compute.resolver.persist_ssh_host_key", AsyncMock()) as persist,
        ):
            session = await build_compute_session_for_agent(AGENT_ID, _db_with(compute))
            await session._on_host_key_trusted("ssh-ed25519 NEW")

        persist.assert_awaited_once_with(compute.id, "ssh-ed25519 NEW")
