"""Coverage tests for src/controllers/agents/compute.py."""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.agents import compute as ctl
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.models.agent_compute import ComputeStatus

AGENT_ID = uuid.uuid4()
URL = f"/{AGENT_ID}/compute"


def _result(value=None):
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    return res


def _compute(**overrides):
    compute = MagicMock()
    compute.to_dict.return_value = {"compute_type": overrides.get("compute_type", "remote_server")}
    compute.get_credentials.return_value = overrides.get("credentials")
    compute.compute_type = overrides.get("compute_type", "remote_server")
    compute.remote_host = overrides.get("remote_host", "ssh.example.com")
    compute.remote_port = overrides.get("remote_port", 22)
    return compute


@pytest.fixture
def ctx():
    app = FastAPI()
    app.include_router(ctl.router)
    db = AsyncMock()
    db.add = MagicMock()
    tenant_id = uuid.uuid4()

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: tenant_id
    app.dependency_overrides[get_current_account] = lambda: MagicMock(id=uuid.uuid4())
    with patch("src.middleware.auth_middleware.AuthService.check_permission", AsyncMock(return_value=True)):
        yield TestClient(app), db, tenant_id


class TestGetCompute:
    def test_agent_not_found(self, ctx):
        client, db, _ = ctx
        db.execute = AsyncMock(side_effect=[_result(None)])
        resp = client.get(URL)
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Agent not found"

    def test_not_configured(self, ctx):
        client, db, _ = ctx
        db.execute = AsyncMock(side_effect=[_result(MagicMock()), _result(None)])
        resp = client.get(URL)
        assert resp.status_code == 200
        assert resp.json()["configured"] is False
        assert resp.json()["compute_type"] == "platform_managed"

    def test_configured_serializes_credential_flags(self, ctx):
        client, db, _ = ctx
        db.execute = AsyncMock(side_effect=[_result(MagicMock()), _result(_compute())])
        with patch(
            "src.services.compute.remote_backend.unpack_ssh_credentials", return_value=("secret", "ssh-ed25519 AAA")
        ):
            resp = client.get(URL)
        assert resp.status_code == 200
        body = resp.json()
        assert body["configured"] is True
        assert body["has_credentials"] is True
        assert body["host_key_pinned"] is True
        assert "secret" not in resp.text

    def test_serialize_tolerates_credential_errors(self):
        compute = _compute()
        compute.get_credentials.side_effect = RuntimeError("cannot decrypt")
        data = ctl._serialize(compute)
        assert data["configured"] is True
        assert data["host_key_pinned"] is False
        assert "has_credentials" not in data


class TestAssignCompute:
    def test_invalid_compute_type(self, ctx):
        client, db, _ = ctx
        db.execute = AsyncMock(side_effect=[_result(MagicMock())])
        resp = client.post(URL, json={"compute_type": "quantum"})
        assert resp.status_code == 400
        assert "Invalid compute_type 'quantum'" in resp.json()["detail"]

    def test_remote_server_requires_host(self, ctx):
        client, db, _ = ctx
        db.execute = AsyncMock(side_effect=[_result(MagicMock())])
        resp = client.post(URL, json={"compute_type": "remote_server"})
        assert resp.status_code == 400
        assert "remote_host is required" in resp.json()["detail"]

    def test_platform_managed_replaces_existing(self, ctx):
        client, db, tenant_id = ctx
        existing = MagicMock()
        db.execute = AsyncMock(side_effect=[_result(MagicMock()), _result(existing)])
        resp = client.post(URL, json={"compute_type": "platform_managed"})
        assert resp.status_code == 201
        db.delete.assert_awaited_once_with(existing)
        db.flush.assert_awaited_once()
        added = db.add.call_args.args[0]
        assert added.agent_id == AGENT_ID
        assert added.tenant_id == tenant_id
        assert added.compute_type == "platform_managed"
        assert added.status == ComputeStatus.ACTIVE
        db.commit.assert_awaited_once()
        body = resp.json()
        assert body["configured"] is True
        assert body["has_credentials"] is False

    def test_remote_server_stores_credentials(self, ctx):
        client, db, _ = ctx
        db.execute = AsyncMock(side_effect=[_result(MagicMock()), _result(None)])
        with (
            patch.object(ctl, "_validate_remote_target", AsyncMock()) as validate,
            patch.object(ctl.AgentCompute, "set_credentials", autospec=True) as set_creds,
            patch.object(ctl.AgentCompute, "get_credentials", return_value=None),
        ):
            resp = client.post(
                URL,
                json={"compute_type": "remote_server", "remote_host": "ssh.example.com", "remote_credentials": "pw"},
            )
        assert resp.status_code == 201
        validate.assert_awaited_once_with("ssh.example.com", 22)
        assert set_creds.call_args.args[1] == "pw"
        db.delete.assert_not_awaited()
        assert db.add.call_args.args[0].remote_host == "ssh.example.com"


class TestUpdateCompute:
    def test_no_compute_assigned(self, ctx):
        client, db, _ = ctx
        db.execute = AsyncMock(side_effect=[_result(MagicMock()), _result(None)])
        resp = client.put(URL, json={"timeout_seconds": 60})
        assert resp.status_code == 404
        assert "No compute assigned" in resp.json()["detail"]

    def test_target_change_without_credentials_clears_envelope(self, ctx):
        client, db, _ = ctx
        compute = _compute()
        db.execute = AsyncMock(side_effect=[_result(MagicMock()), _result(compute)])
        with (
            patch.object(ctl, "_validate_remote_target", AsyncMock()) as validate,
            patch("src.services.compute.remote_backend.unpack_ssh_credentials", return_value=(None, "pinned-key")),
        ):
            resp = client.put(URL, json={"remote_host": "new.example.com"})
        assert resp.status_code == 200
        validate.assert_awaited_once_with("new.example.com", 22)
        assert compute.remote_host == "new.example.com"
        assert compute.remote_credentials_encrypted is None
        compute.set_credentials.assert_not_called()
        db.commit.assert_awaited_once()


class TestRemoveCompute:
    def test_removes_existing(self, ctx):
        client, db, _ = ctx
        compute = _compute()
        db.execute = AsyncMock(side_effect=[_result(MagicMock()), _result(compute)])
        resp = client.delete(URL)
        assert resp.status_code == 204
        db.delete.assert_awaited_once_with(compute)
        db.commit.assert_awaited_once()

    def test_noop_when_nothing_assigned(self, ctx):
        client, db, _ = ctx
        db.execute = AsyncMock(side_effect=[_result(MagicMock()), _result(None)])
        resp = client.delete(URL)
        assert resp.status_code == 204
        db.delete.assert_not_awaited()
        db.commit.assert_not_awaited()


class TestTestCompute:
    def test_session_build_failure_reports_unavailable(self, ctx):
        client, db, _ = ctx
        db.execute = AsyncMock(side_effect=[_result(MagicMock())])
        with patch(
            "src.services.compute.resolver.build_compute_session_for_agent",
            AsyncMock(side_effect=RuntimeError("no sandbox")),
        ):
            resp = client.post(f"{URL}/test")
        assert resp.status_code == 200
        assert resp.json() == {
            "success": False,
            "message": "Isolated compute is unavailable",
            "output": "",
            "error": "",
            "latency_ms": 0,
        }

    def test_exec_exception_marks_error_without_leaking(self, ctx):
        client, db, _ = ctx
        compute = _compute()
        db.execute = AsyncMock(side_effect=[_result(MagicMock()), _result(compute)])
        session = MagicMock()
        session.exec_command = AsyncMock(side_effect=RuntimeError("connect to 10.0.0.1 refused"))
        session.close = AsyncMock()
        with patch("src.services.compute.resolver.build_compute_session_for_agent", AsyncMock(return_value=session)):
            resp = client.post(f"{URL}/test")
        body = resp.json()
        assert body["success"] is False
        assert body["error"] == "Connection failed"
        assert "10.0.0.1" not in resp.text
        assert compute.status == ComputeStatus.ERROR
        assert compute.error_message == "Connection failed"
        session.close.assert_awaited_once()

    def test_success_updates_status(self, ctx):
        client, db, _ = ctx
        compute = _compute()
        compute.last_connected_at = None
        db.execute = AsyncMock(side_effect=[_result(MagicMock()), _result(compute)])
        session = MagicMock()
        session.exec_command = AsyncMock(return_value={"success": True, "output": "hello\n"})
        session.close = AsyncMock()
        with patch("src.services.compute.resolver.build_compute_session_for_agent", AsyncMock(return_value=session)):
            resp = client.post(f"{URL}/test")
        body = resp.json()
        assert body["success"] is True
        assert body["message"] == "Connection successful"
        assert body["output"] == "hello\n"
        assert compute.status == ComputeStatus.ACTIVE
        assert compute.error_message is None
        assert compute.last_connected_at is not None
        session.exec_command.assert_awaited_once_with(["echo", "hello"])
        db.commit.assert_awaited_once()
