"""Additional coverage tests for git_repo_tools using a mocked remote compute session."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.internal_tools import git_repo_tools as gr
from src.services.agents.internal_tools.git_helpers import GIT_SAFE_OPTIONS, MAX_CLONE_TIMEOUT

MOD = "src.services.agents.internal_tools.git_repo_tools"
AUTH = "src.services.agents.internal_tools.github_auth_helper"
REPO = "/remote/repos/r1"
URL = "https://github.com/acme/widgets.git"


def ok(output=""):
    return {"success": True, "output": output, "error": "", "return_code": 0}


def fail(error="boom", output=""):
    return {"success": False, "output": output, "error": error, "return_code": 1}


def make_config(handler, exists=True):
    """Remote session; git commands go to ``handler`` (args without hardening), others are recorded in ``other``."""
    cs = MagicMock()
    cs.is_remote = True
    cs.base_path = "/remote"
    cs.calls = []
    cs.other = []
    cs.timeouts = []

    async def exec_command(command, cwd=None, timeout=300):
        if command[0] != "git":
            cs.other.append(command)
            return cs.other_result
        args = command[1 + len(GIT_SAFE_OPTIONS) :]
        cs.calls.append(args)
        cs.timeouts.append(timeout)
        return handler(args)

    cs.other_result = ok("12\t/x")
    cs.exec_command = AsyncMock(side_effect=exec_command)
    cs.file_exists = AsyncMock(return_value=exists)
    cs.create_dir = AsyncMock()
    return {"_compute_session": cs}, cs


@pytest.fixture
def url_ok():
    with patch(f"{MOD}.async_validate_remote_url", AsyncMock(return_value=None)) as m:
        yield m


class TestClone:
    async def test_shallow_clone_success(self, url_ok):
        config, cs = make_config(lambda a: ok())
        result = await gr.internal_git_clone_repo(URL, branch="dev", config=config)
        assert result["success"] is True
        assert result["repo_path"].startswith("/remote/repos/git_")
        assert result["size_mb"] == 12.0
        cs.create_dir.assert_awaited_once_with("/remote/repos")
        assert cs.calls == [["clone", "--depth", "1", "--branch", "dev", "--", URL, result["repo_path"]]]
        assert cs.timeouts == [MAX_CLONE_TIMEOUT]
        assert cs.other == [["du", "-sm", result["repo_path"]]]

    async def test_no_workspace(self):
        with patch(f"{MOD}._get_workspace_path", return_value=None):
            result = await gr.internal_git_clone_repo(URL, config={"_compute_session": None})
        assert result == {
            "success": False,
            "error": "No workspace path configured. Clone requires a valid workspace.",
            "repo_path": None,
        }

    async def test_workspace_fallback_from_runtime_context(self, url_ok):
        tenant_id = uuid.uuid4()
        rc = SimpleNamespace(tenant_id=tenant_id, conversation_id=None)
        manager = MagicMock()
        manager.get_or_create_workspace.return_value = "/remote"
        config, cs = make_config(lambda a: ok())
        with (
            patch(f"{MOD}._get_workspace_path", return_value=None),
            patch("src.services.agents.workspace_manager.get_workspace_manager", return_value=manager),
            patch(f"{AUTH}.prepare_authenticated_git_url", AsyncMock(return_value=("https://tok@host/a/b", True))) as p,
        ):
            result = await gr.internal_git_clone_repo(URL, config=config, runtime_context=rc)
        assert result["success"] is True
        manager.get_or_create_workspace.assert_called_once_with(tenant_id, uuid.uuid5(tenant_id, "background_tasks"))
        p.assert_awaited_once_with(URL, rc, tool_name="internal_git_clone_repo", owner="acme", repo="widgets")
        assert cs.calls[0][-2] == "https://tok@host/a/b"

    async def test_validation_errors(self, url_ok):
        config, cs = make_config(lambda a: ok())
        result = await gr.internal_git_clone_repo(URL, branch="-evil", config=config)
        assert result["error"].startswith("Invalid branch name")
        assert result["repo_path"] is None
        result = await gr.internal_git_clone_repo(URL, depth="deep", config=config)
        assert result == {"success": False, "error": "Invalid depth: must be an integer", "repo_path": None}
        url_ok.return_value = "Repository host is not allowed: private"
        result = await gr.internal_git_clone_repo(URL, config=config)
        assert result == {"success": False, "error": "Repository host is not allowed: private", "repo_path": None}
        cs.exec_command.assert_not_awaited()

    async def test_use_ssh_full_clone(self, url_ok):
        config, cs = make_config(lambda a: ok())
        result = await gr.internal_git_clone_repo(URL, use_ssh=True, depth=0, config=config)
        assert result["success"] is True
        assert cs.calls == [["clone", "--", "git@github.com:acme/widgets.git", result["repo_path"]]]

    async def test_pre_clone_size_check_rejects_large_repo(self, url_ok):
        config, cs = make_config(lambda a: ok())
        rc = SimpleNamespace(tenant_id=uuid.uuid4())
        github_cls = MagicMock()
        github_cls.return_value.get_repo.return_value.size = 5000 * 1024
        with (
            patch(f"{AUTH}.prepare_authenticated_git_url", AsyncMock(return_value=(URL, False))),
            patch(f"{AUTH}.get_github_token_from_context", AsyncMock(return_value="tok")),
            patch("github.Github", github_cls),
        ):
            result = await gr.internal_git_clone_repo(URL, depth=0, config=config, runtime_context=rc)
        assert result["success"] is False
        assert "Repository size (5000.0MB) exceeds maximum allowed size" in result["error"]
        github_cls.assert_called_once_with("tok")
        github_cls.return_value.get_repo.assert_called_once_with("acme/widgets")
        cs.exec_command.assert_not_awaited()

    async def test_pre_clone_size_check_passes(self, url_ok):
        config, cs = make_config(lambda a: ok())
        rc = SimpleNamespace(tenant_id=uuid.uuid4())
        github_cls = MagicMock()
        github_cls.return_value.get_repo.return_value.size = 10 * 1024
        with (
            patch(f"{AUTH}.prepare_authenticated_git_url", AsyncMock(return_value=(URL, False))),
            patch(f"{AUTH}.get_github_token_from_context", AsyncMock(return_value="tok")),
            patch("github.Github", github_cls),
        ):
            result = await gr.internal_git_clone_repo(URL, depth=0, config=config, runtime_context=rc)
        assert result["success"] is True
        assert len(cs.calls) == 1

    async def test_pre_clone_size_check_failure_is_non_fatal(self, url_ok):
        config, cs = make_config(lambda a: ok())
        rc = SimpleNamespace(tenant_id=uuid.uuid4())
        with (
            patch(f"{AUTH}.prepare_authenticated_git_url", AsyncMock(return_value=(URL, False))),
            patch(f"{AUTH}.get_github_token_from_context", AsyncMock(side_effect=RuntimeError("no creds"))),
        ):
            result = await gr.internal_git_clone_repo(URL, depth=0, config=config, runtime_context=rc)
        assert result["success"] is True
        assert len(cs.calls) == 1

    async def test_clone_failure_cleans_up(self, url_ok):
        config, cs = make_config(lambda a: fail("auth failed"))
        result = await gr.internal_git_clone_repo(URL, config=config)
        assert result == {"success": False, "error": "Failed to clone repository: auth failed", "repo_path": None}
        assert len(cs.other) == 1
        assert cs.other[0][:2] == ["rm", "-rf"]
        assert cs.other[0][2].startswith("/remote/repos/git_")

    async def test_post_clone_size_limit(self, url_ok):
        config, cs = make_config(lambda a: ok())
        cs.other_result = ok("99999\t/x")
        result = await gr.internal_git_clone_repo(URL, config=config)
        assert result["success"] is False
        assert result["error"].startswith("Repository size (99999.0MB) exceeds maximum allowed size")
        assert [c[0] for c in cs.other] == ["du", "rm"]

    async def test_unexpected_exception(self, url_ok):
        config, _ = make_config(lambda a: ok())
        with patch(f"{MOD}.async_makedirs", AsyncMock(side_effect=RuntimeError("kaboom"))):
            result = await gr.internal_git_clone_repo(URL, config=config)
        assert result == {"success": False, "error": "kaboom", "repo_path": None}


def _fallback_patches(manager):
    return (
        patch(f"{MOD}._get_workspace_path", return_value=None),
        patch("src.services.agents.workspace_manager.get_workspace_manager", return_value=manager),
    )


class TestAddRemote:
    async def test_adds_new_remote(self, url_ok):
        config, cs = make_config(lambda a: fail("no such remote") if a[1] == "get-url" else ok())
        result = await gr.internal_git_add_remote(REPO, "upstream", URL, config=config)
        assert result == {
            "success": True,
            "message": "Successfully added remote 'upstream'",
            "remote_name": "upstream",
            "remote_url": URL,
        }
        assert cs.calls[-1] == ["remote", "add", "--", "upstream", URL]

    async def test_already_exists(self, url_ok):
        config, cs = make_config(lambda a: ok(URL))
        result = await gr.internal_git_add_remote(REPO, "upstream", URL, config=config)
        assert result["already_exists"] is True
        assert len(cs.calls) == 1

    async def test_updates_url(self, url_ok):
        config, cs = make_config(lambda a: ok("https://github.com/old/repo.git"))
        result = await gr.internal_git_add_remote(REPO, "upstream", URL, config=config)
        assert result == {"success": True, "message": f"Updated remote 'upstream' URL to {URL}", "updated": True}
        assert cs.calls[-1] == ["remote", "set-url", "--", "upstream", URL]

    async def test_update_and_add_failures(self, url_ok):
        def update_fails(args):
            return ok("https://github.com/old/repo.git") if args[1] == "get-url" else fail("ro")

        config, _ = make_config(update_fails)
        assert await gr.internal_git_add_remote(REPO, "upstream", URL, config=config) == {
            "success": False,
            "error": "Failed to update remote URL: ro",
        }
        config, _ = make_config(lambda a: fail("ro"))
        assert await gr.internal_git_add_remote(REPO, "upstream", URL, config=config) == {
            "success": False,
            "error": "Failed to add remote: ro",
        }

    async def test_validation_errors(self, url_ok):
        config, _ = make_config(lambda a: ok())
        assert "outside the workspace" in (await gr.internal_git_add_remote("/x", "up", URL, config=config))["error"]
        assert (await gr.internal_git_add_remote(REPO, "-up", URL, config=config))["error"] == "Invalid remote name"
        config, _ = make_config(lambda a: ok(), exists=False)
        assert await gr.internal_git_add_remote(REPO, "up", URL, config=config) == {
            "success": False,
            "error": f"Repository path does not exist: {REPO}",
        }
        url_ok.return_value = "Invalid repository URL format"
        assert await gr.internal_git_add_remote(REPO, "up", "ftp://x", config=config) == {
            "success": False,
            "error": "Invalid repository URL format",
        }

    async def test_workspace_fallback_from_runtime_context(self, url_ok):
        tenant_id = uuid.uuid4()
        conversation_id = uuid.uuid4()
        manager = MagicMock()
        manager.get_or_create_workspace.return_value = "/remote"
        config, _ = make_config(lambda a: ok(URL))
        config["_runtime_context"] = SimpleNamespace(tenant_id=str(tenant_id), conversation_id=conversation_id)
        p1, p2 = _fallback_patches(manager)
        with p1, p2:
            result = await gr.internal_git_add_remote(REPO, "upstream", URL, config=config)
        assert result["success"] is True
        manager.get_or_create_workspace.assert_called_once_with(str(tenant_id), conversation_id)

    async def test_no_workspace_at_all(self):
        with patch(f"{MOD}._get_workspace_path", return_value=None):
            result = await gr.internal_git_add_remote(REPO, "upstream", URL, config=None)
        assert result["success"] is False
        assert result["error"].startswith("No workspace path configured")

    async def test_unexpected_exception(self, url_ok):
        config, _ = make_config(lambda a: ok())
        with patch(f"{MOD}.async_path_exists", AsyncMock(side_effect=RuntimeError("kaboom"))):
            assert await gr.internal_git_add_remote(REPO, "up", URL, config=config) == {
                "success": False,
                "error": "kaboom",
            }


class TestCleanup:
    async def test_removes_repo(self):
        config, cs = make_config(lambda a: ok())
        result = await gr.internal_git_cleanup_repo(REPO, config=config)
        assert result == {"success": True, "message": f"Successfully cleaned up repository at {REPO}"}
        assert cs.other == [["rm", "-rf", REPO]]

    async def test_already_gone(self):
        config, cs = make_config(lambda a: ok(), exists=False)
        result = await gr.internal_git_cleanup_repo(REPO, config=config)
        assert result == {"success": True, "message": "Repository path does not exist (already cleaned up)"}
        assert cs.other == []

    async def test_refuses_outside_and_root(self):
        config, cs = make_config(lambda a: ok())
        result = await gr.internal_git_cleanup_repo("/etc", config=config)
        assert result["success"] is False
        assert result["error"].startswith("Can only cleanup directories within workspace.")
        assert await gr.internal_git_cleanup_repo("/remote", config=config) == {
            "success": False,
            "error": "Refusing to remove the workspace root",
        }
        assert cs.other == []

    async def test_workspace_fallback_from_runtime_context(self):
        tenant_id = uuid.uuid4()
        manager = MagicMock()
        manager.get_or_create_workspace.return_value = "/remote"
        config, cs = make_config(lambda a: ok())
        config["_runtime_context"] = SimpleNamespace(tenant_id=tenant_id, conversation_id=None)
        p1, p2 = _fallback_patches(manager)
        with p1, p2:
            result = await gr.internal_git_cleanup_repo(REPO, config=config)
        assert result["success"] is True
        manager.get_or_create_workspace.assert_called_once_with(tenant_id, uuid.uuid5(tenant_id, "background_tasks"))

    async def test_unexpected_exception(self):
        config, _ = make_config(lambda a: ok())
        with patch(f"{MOD}.async_rmtree", AsyncMock(side_effect=RuntimeError("kaboom"))):
            assert await gr.internal_git_cleanup_repo(REPO, config=config) == {"success": False, "error": "kaboom"}
