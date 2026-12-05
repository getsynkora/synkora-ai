"""Unit tests for WorkspaceManager (filesystem confined to tmp_path)."""

import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.services.agents import workspace_manager as mod
from src.services.agents.workspace_manager import (
    DEFAULT_WORKSPACE_BASE_PATH,
    DEFAULT_WORKSPACE_MAX_SIZE_MB,
    DEFAULT_WORKSPACE_TTL_HOURS,
    WorkspaceManager,
    get_workspace_manager,
    get_workspace_path_from_config,
)


@pytest.fixture
def manager(tmp_path):
    return WorkspaceManager(base_path=str(tmp_path / "workspaces"), ttl_hours=24, max_size_mb=1)


def _set_last_accessed(workspace: str, when: datetime) -> None:
    meta_file = Path(workspace) / WorkspaceManager.METADATA_FILE
    meta = json.loads(meta_file.read_text())
    meta["last_accessed"] = when.isoformat()
    meta_file.write_text(json.dumps(meta))


# ------------------------------------------------------------------ settings


def test_explicit_arguments_are_used(manager, tmp_path):
    assert manager.base_path == str(tmp_path / "workspaces")
    assert manager.ttl_hours == 24
    assert manager.max_size_mb == 1


def test_defaults_come_from_settings():
    from src.config.settings import settings

    wm = WorkspaceManager()
    assert wm.base_path == getattr(settings, "workspace_base_path", DEFAULT_WORKSPACE_BASE_PATH)
    assert wm.ttl_hours == getattr(settings, "workspace_ttl_hours", DEFAULT_WORKSPACE_TTL_HOURS)
    assert wm.max_size_mb == getattr(settings, "workspace_max_size_mb", DEFAULT_WORKSPACE_MAX_SIZE_MB)


def test_defaults_used_when_settings_unavailable(monkeypatch):
    monkeypatch.setitem(__import__("sys").modules, "src.config.settings", None)
    wm = WorkspaceManager()
    assert wm.base_path == DEFAULT_WORKSPACE_BASE_PATH
    assert wm.ttl_hours == DEFAULT_WORKSPACE_TTL_HOURS
    assert wm.max_size_mb == DEFAULT_WORKSPACE_MAX_SIZE_MB


# ------------------------------------------------------------------ metadata


def test_read_metadata_missing_and_invalid(manager, tmp_path):
    assert manager._read_metadata(tmp_path) is None
    (tmp_path / WorkspaceManager.METADATA_FILE).write_text("{not json")
    assert manager._read_metadata(tmp_path) is None


def test_write_metadata_swallows_os_error(manager, tmp_path):
    missing_dir = tmp_path / "does-not-exist"
    manager._write_metadata(missing_dir, {"a": 1})
    assert not missing_dir.exists()


def test_update_last_accessed_without_metadata_is_noop(manager, tmp_path):
    manager._update_last_accessed(tmp_path)
    assert not (tmp_path / WorkspaceManager.METADATA_FILE).exists()


# ------------------------------------------------------- get_or_create + paths


def test_get_or_create_workspace_creates_structure(manager, tmp_path):
    tenant_id, session_id = uuid.uuid4(), uuid.uuid4()

    workspace = manager.get_or_create_workspace(tenant_id, session_id)

    path = Path(workspace)
    assert path == tmp_path / "workspaces" / str(tenant_id) / str(session_id)
    for subdir in ("repos", "files", "artifacts"):
        assert (path / subdir).is_dir()
    meta = json.loads((path / WorkspaceManager.METADATA_FILE).read_text())
    assert meta["tenant_id"] == str(tenant_id)
    assert meta["session_id"] == str(session_id)
    assert meta["created_at"] == meta["last_accessed"]


def test_get_or_create_workspace_updates_last_accessed(manager):
    tenant_id, session_id = uuid.uuid4(), uuid.uuid4()
    workspace = manager.get_or_create_workspace(tenant_id, session_id)
    old = datetime.now(UTC) - timedelta(days=3)
    _set_last_accessed(workspace, old)

    assert manager.get_or_create_workspace(tenant_id, session_id) == workspace

    meta = manager._read_metadata(Path(workspace))
    assert datetime.fromisoformat(meta["last_accessed"]) > old + timedelta(days=2)


def test_subdirectory_path_helpers(manager):
    assert manager.get_repos_path("/ws") == "/ws/repos"
    assert manager.get_files_path("/ws") == "/ws/files"
    assert manager.get_artifacts_path("/ws") == "/ws/artifacts"


def test_get_repo_path_sanitizes_name(manager):
    assert manager.get_repo_path("/ws", "org/repo") == "/ws/repos/org_repo"
    traversal = Path(manager.get_repo_path("/ws", "../../etc/passwd"))
    assert traversal.parent == Path("/ws/repos")
    assert ".." not in traversal.name


def test_repo_exists(manager, tmp_path):
    workspace = manager.get_or_create_workspace(uuid.uuid4(), uuid.uuid4())
    assert manager.repo_exists(workspace, "proj") is False
    repo = Path(manager.get_repo_path(workspace, "proj"))
    repo.mkdir()
    assert manager.repo_exists(workspace, "proj") is False
    (repo / ".git").mkdir()
    assert manager.repo_exists(workspace, "proj") is True


# ------------------------------------------------------------------- cleanup


def test_cleanup_workspace_removes_workspace_and_empty_tenant_dir(manager):
    tenant_id = uuid.uuid4()
    workspace = manager.get_or_create_workspace(tenant_id, uuid.uuid4())
    assert manager.cleanup_workspace(workspace) is True
    assert not Path(workspace).exists()
    assert not Path(workspace).parent.exists()


def test_cleanup_workspace_keeps_tenant_dir_with_other_sessions(manager):
    tenant_id = uuid.uuid4()
    first = manager.get_or_create_workspace(tenant_id, uuid.uuid4())
    second = manager.get_or_create_workspace(tenant_id, uuid.uuid4())
    assert manager.cleanup_workspace(first) is True
    assert not Path(first).exists()
    assert Path(second).exists()


def test_cleanup_workspace_missing_path_is_ok(manager, tmp_path):
    assert manager.cleanup_workspace(str(tmp_path / "nope")) is True


def test_cleanup_workspace_returns_false_on_os_error(manager):
    workspace = manager.get_or_create_workspace(uuid.uuid4(), uuid.uuid4())
    with patch.object(mod.shutil, "rmtree", side_effect=OSError("busy")):
        assert manager.cleanup_workspace(workspace) is False
    assert Path(workspace).exists()


def test_cleanup_expired_workspaces_without_base_dir(manager):
    assert manager.cleanup_expired_workspaces() == {"cleaned": 0, "failed": 0, "total_size_mb": 0}


def test_cleanup_expired_workspaces(manager):
    tenant_id = uuid.uuid4()
    expired = manager.get_or_create_workspace(tenant_id, uuid.uuid4())
    fresh = manager.get_or_create_workspace(tenant_id, uuid.uuid4())
    invalid = manager.get_or_create_workspace(tenant_id, uuid.uuid4())
    no_meta = Path(manager.base_path) / str(tenant_id) / "no-meta"
    no_meta.mkdir()
    (Path(manager.base_path) / "stray-file").write_text("x")
    (Path(manager.base_path) / str(tenant_id) / "stray-file").write_text("x")
    (Path(expired) / "files" / "data.bin").write_bytes(b"0" * (1024 * 1024))
    _set_last_accessed(expired, datetime.now(UTC) - timedelta(hours=48))
    (Path(invalid) / WorkspaceManager.METADATA_FILE).write_text(json.dumps({"tenant_id": "x"}))

    result = manager.cleanup_expired_workspaces()

    assert result["cleaned"] == 2
    assert result["failed"] == 0
    assert result["total_size_mb"] >= 1.0
    assert not Path(expired).exists()
    assert not Path(invalid).exists()
    assert Path(fresh).exists()
    assert no_meta.exists()


def test_cleanup_expired_workspaces_ttl_override_and_failures(manager):
    tenant_id = uuid.uuid4()
    recent = manager.get_or_create_workspace(tenant_id, uuid.uuid4())
    invalid = manager.get_or_create_workspace(tenant_id, uuid.uuid4())
    _set_last_accessed(recent, datetime.now(UTC) - timedelta(hours=2))
    _set_last_accessed(invalid, datetime.now(UTC))
    meta_file = Path(invalid) / WorkspaceManager.METADATA_FILE
    meta_file.write_text(json.dumps({"last_accessed": "not-a-date"}))

    # Not expired under the default 24h TTL (the invalid one is always removed, so block deletion here)
    with patch.object(manager, "cleanup_workspace", return_value=False) as cleanup:
        result = manager.cleanup_expired_workspaces(ttl_hours=1)

    assert result == {"cleaned": 0, "failed": 2, "total_size_mb": result["total_size_mb"]}
    assert {c.args[0] for c in cleanup.call_args_list} == {recent, invalid}
    assert Path(recent).exists()


def test_cleanup_tenant_workspaces(manager):
    tenant_id = uuid.uuid4()
    assert manager.cleanup_tenant_workspaces(tenant_id) == {"cleaned": 0, "failed": 0, "total_size_mb": 0}

    first = manager.get_or_create_workspace(tenant_id, uuid.uuid4())
    manager.get_or_create_workspace(tenant_id, uuid.uuid4())
    other = manager.get_or_create_workspace(uuid.uuid4(), uuid.uuid4())
    (Path(first) / "artifacts" / "out.bin").write_bytes(b"1" * (2 * 1024 * 1024))

    result = manager.cleanup_tenant_workspaces(tenant_id)

    assert result["cleaned"] == 2
    assert result["failed"] == 0
    assert result["total_size_mb"] >= 2.0
    assert not Path(first).parent.exists()
    assert Path(other).exists()


def test_cleanup_tenant_workspaces_counts_failures(manager):
    tenant_id = uuid.uuid4()
    workspace = manager.get_or_create_workspace(tenant_id, uuid.uuid4())
    with patch.object(manager, "cleanup_workspace", return_value=False):
        result = manager.cleanup_tenant_workspaces(tenant_id)
    assert result["cleaned"] == 0
    assert result["failed"] == 1
    assert Path(workspace).exists()


def test_cleanup_tenant_workspaces_removes_empty_tenant_dir(manager):
    tenant_id = uuid.uuid4()
    tenant_dir = Path(manager.base_path) / str(tenant_id)
    tenant_dir.mkdir(parents=True)
    assert manager.cleanup_tenant_workspaces(tenant_id) == {"cleaned": 0, "failed": 0, "total_size_mb": 0.0}
    assert not tenant_dir.exists()


def test_cleanup_tenant_workspaces_tolerates_rmdir_error(manager):
    tenant_id = uuid.uuid4()
    tenant_dir = Path(manager.base_path) / str(tenant_id)
    tenant_dir.mkdir(parents=True)
    with patch.object(Path, "rmdir", side_effect=OSError("in use")):
        result = manager.cleanup_tenant_workspaces(tenant_id)
    assert result == {"cleaned": 0, "failed": 0, "total_size_mb": 0.0}
    assert tenant_dir.exists()


# ---------------------------------------------------------------- size + info


def test_get_directory_size_handles_os_error(manager, tmp_path):
    (tmp_path / "a.txt").write_text("12345")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "b.txt").write_text("123")
    assert manager._get_directory_size(tmp_path) == 8
    with patch.object(Path, "rglob", side_effect=OSError("denied")):
        assert manager._get_directory_size(tmp_path) == 0


def test_get_workspace_info(manager, tmp_path):
    assert manager.get_workspace_info(str(tmp_path / "missing")) is None

    tenant_id, session_id = uuid.uuid4(), uuid.uuid4()
    workspace = manager.get_or_create_workspace(tenant_id, session_id)
    (Path(workspace) / "repos" / "alpha").mkdir()
    (Path(workspace) / "repos" / "README").write_text("not a repo")

    info = manager.get_workspace_info(workspace)

    assert info["path"] == workspace
    assert info["repos"] == ["alpha"]
    assert info["repo_count"] == 1
    assert info["metadata"]["session_id"] == str(session_id)
    assert info["size_mb"] == 0.0


def test_get_workspace_info_without_repos_dir(manager, tmp_path):
    bare = tmp_path / "bare"
    bare.mkdir()
    info = manager.get_workspace_info(str(bare))
    assert info == {"path": str(bare), "size_mb": 0.0, "repos": [], "repo_count": 0, "metadata": None}


def test_check_workspace_size(manager, tmp_path):
    assert manager.check_workspace_size(str(tmp_path / "missing")) is True
    workspace = manager.get_or_create_workspace(uuid.uuid4(), uuid.uuid4())
    assert manager.check_workspace_size(workspace) is True
    (Path(workspace) / "files" / "big.bin").write_bytes(b"0" * (1024 * 1024 + 1024))
    assert manager.check_workspace_size(workspace) is False


# ------------------------------------------------------------ module helpers


def test_get_workspace_manager_is_singleton(monkeypatch):
    monkeypatch.setattr(mod, "_workspace_manager", None)
    first = get_workspace_manager()
    assert isinstance(first, WorkspaceManager)
    assert get_workspace_manager() is first


def test_get_workspace_path_from_config_explicit_override():
    assert get_workspace_path_from_config({"workspace_path": "/explicit"}) == "/explicit"


def test_get_workspace_path_from_config_uses_conversation_id(manager, monkeypatch):
    monkeypatch.setattr(mod, "_workspace_manager", manager)
    tenant_id, conversation_id = uuid.uuid4(), uuid.uuid4()
    ctx = SimpleNamespace(tenant_id=tenant_id, conversation_id=conversation_id)

    path = get_workspace_path_from_config({"_runtime_context": ctx})

    assert path == str(Path(manager.base_path) / str(tenant_id) / str(conversation_id))
    assert Path(path).is_dir()


def test_get_workspace_path_from_config_background_fallback(manager, monkeypatch):
    monkeypatch.setattr(mod, "_workspace_manager", manager)
    tenant_id = uuid.uuid4()
    ctx = SimpleNamespace(tenant_id=str(tenant_id), conversation_id=None)

    path = get_workspace_path_from_config({"_runtime_context": ctx})

    expected_session = uuid.uuid5(tenant_id, "background_tasks")
    assert path == str(Path(manager.base_path) / str(tenant_id) / str(expected_session))
    # Stable across calls
    assert get_workspace_path_from_config({"_runtime_context": ctx}) == path


def test_get_workspace_path_from_config_reads_context_var(manager, monkeypatch):
    monkeypatch.setattr(mod, "_workspace_manager", manager)
    tenant_id, conversation_id = uuid.uuid4(), uuid.uuid4()
    ctx = SimpleNamespace(tenant_id=tenant_id, conversation_id=conversation_id)

    with patch("src.services.agents.runtime_context.get_runtime_context", return_value=ctx):
        path = get_workspace_path_from_config(None)
    assert path == str(Path(manager.base_path) / str(tenant_id) / str(conversation_id))

    with patch("src.services.agents.runtime_context.get_runtime_context", return_value=None):
        assert get_workspace_path_from_config({}) is None


def test_get_workspace_path_from_config_without_tenant_or_on_error(manager, monkeypatch):
    monkeypatch.setattr(mod, "_workspace_manager", manager)
    assert get_workspace_path_from_config({"_runtime_context": SimpleNamespace(tenant_id=None)}) is None
    bad = SimpleNamespace(tenant_id="not-a-uuid", conversation_id=None)
    assert get_workspace_path_from_config({"_runtime_context": bad}) is None
    assert not Path(manager.base_path).exists()
