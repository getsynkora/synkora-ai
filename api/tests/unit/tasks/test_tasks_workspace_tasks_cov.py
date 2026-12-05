"""Coverage tests for src/tasks/workspace_tasks.py."""

import uuid
from unittest.mock import MagicMock, patch

from src.tasks.workspace_tasks import (
    cleanup_expired_workspaces,
    cleanup_session_workspace,
    cleanup_tenant_workspaces,
)

MANAGER = "src.services.agents.workspace_manager.WorkspaceManager"
TENANT = str(uuid.uuid4())
SESSION = str(uuid.uuid4())
STATS = {"cleaned": 3, "failed": 1, "total_size_mb": 12.5}


class TestCleanupExpiredWorkspaces:
    def test_success(self):
        manager = MagicMock()
        manager.cleanup_expired_workspaces.return_value = STATS
        with patch(MANAGER, return_value=manager):
            out = cleanup_expired_workspaces.run(ttl_hours=6)
        assert out == {"success": True, **STATS}
        manager.cleanup_expired_workspaces.assert_called_once_with(ttl_hours=6)

    def test_failure_reports_zero_stats(self):
        with patch(MANAGER, side_effect=OSError("disk gone")):
            out = cleanup_expired_workspaces.run()
        assert out == {"success": False, "error": "disk gone", "cleaned": 0, "failed": 0, "total_size_mb": 0}


class TestCleanupTenantWorkspaces:
    def test_invalid_tenant_id(self):
        with patch(MANAGER) as manager_cls:
            out = cleanup_tenant_workspaces.run("nope")
        assert out["success"] is False
        assert out["error"].startswith("Invalid tenant_id format:")
        assert (out["cleaned"], out["failed"], out["total_size_mb"]) == (0, 0, 0)
        manager_cls.assert_not_called()

    def test_success(self):
        manager = MagicMock()
        manager.cleanup_tenant_workspaces.return_value = STATS
        with patch(MANAGER, return_value=manager):
            out = cleanup_tenant_workspaces.run(TENANT)
        assert out == {"success": True, "tenant_id": TENANT, **STATS}
        manager.cleanup_tenant_workspaces.assert_called_once_with(uuid.UUID(TENANT))

    def test_failure(self):
        manager = MagicMock()
        manager.cleanup_tenant_workspaces.side_effect = RuntimeError("perm")
        with patch(MANAGER, return_value=manager):
            out = cleanup_tenant_workspaces.run(TENANT)
        assert out == {
            "success": False,
            "tenant_id": TENANT,
            "error": "perm",
            "cleaned": 0,
            "failed": 0,
            "total_size_mb": 0,
        }


class TestCleanupSessionWorkspace:
    def test_invalid_uuid(self):
        with patch(MANAGER) as manager_cls:
            out = cleanup_session_workspace.run(TENANT, "bad-session")
        assert out["success"] is False
        assert out["error"].startswith("Invalid UUID format:")
        manager_cls.assert_not_called()

    def test_success_reports_size_before_cleanup(self):
        manager = MagicMock()
        manager.get_or_create_workspace.return_value = "/tmp/ws"
        manager.get_workspace_info.return_value = {"size_mb": 4.2}
        manager.cleanup_workspace.return_value = True
        with patch(MANAGER, return_value=manager):
            out = cleanup_session_workspace.run(TENANT, SESSION)
        assert out == {"success": True, "tenant_id": TENANT, "session_id": SESSION, "size_mb": 4.2}
        manager.get_or_create_workspace.assert_called_once_with(uuid.UUID(TENANT), uuid.UUID(SESSION))
        manager.cleanup_workspace.assert_called_once_with("/tmp/ws")

    def test_missing_info_reports_zero_size(self):
        manager = MagicMock()
        manager.get_workspace_info.return_value = None
        manager.cleanup_workspace.return_value = False
        with patch(MANAGER, return_value=manager):
            out = cleanup_session_workspace.run(TENANT, SESSION)
        assert out == {"success": False, "tenant_id": TENANT, "session_id": SESSION, "size_mb": 0}

    def test_failure(self):
        manager = MagicMock()
        manager.get_or_create_workspace.side_effect = RuntimeError("no space")
        with patch(MANAGER, return_value=manager):
            out = cleanup_session_workspace.run(TENANT, SESSION)
        assert out == {"success": False, "tenant_id": TENANT, "session_id": SESSION, "error": "no space"}
