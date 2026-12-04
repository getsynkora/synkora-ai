"""Additional coverage tests for git_branch_tools using a mocked remote compute session."""

from unittest.mock import AsyncMock, MagicMock, patch

from src.services.agents.internal_tools import git_branch_tools as gb
from src.services.agents.internal_tools.git_helpers import GIT_SAFE_OPTIONS

MOD = "src.services.agents.internal_tools.git_branch_tools"
REPO = "/remote/repos/r1"


def ok(output=""):
    return {"success": True, "output": output, "error": "", "return_code": 0}


def fail(error="boom", output=""):
    return {"success": False, "output": output, "error": error, "return_code": 1}


def make_config(handler, exists=True):
    """Config with a remote compute session; ``handler`` receives the git args without hardening options."""
    cs = MagicMock()
    cs.is_remote = True
    cs.base_path = "/remote"
    cs.calls = []

    async def exec_command(command, cwd=None, timeout=300):
        assert tuple(command[1 : 1 + len(GIT_SAFE_OPTIONS)]) == GIT_SAFE_OPTIONS
        args = command[1 + len(GIT_SAFE_OPTIONS) :]
        cs.calls.append(args)
        return handler(args)

    cs.exec_command = AsyncMock(side_effect=exec_command)
    cs.file_exists = AsyncMock(return_value=exists)
    return {"_compute_session": cs}, cs


class TestCreateBranch:
    async def test_path_outside_workspace(self):
        config, cs = make_config(lambda a: ok())
        result = await gb.internal_git_create_branch("/elsewhere/r", "feat", config=config)
        assert result["success"] is False
        assert "outside the workspace" in result["error"]
        cs.exec_command.assert_not_awaited()

    async def test_repo_missing(self):
        config, _ = make_config(lambda a: ok(), exists=False)
        result = await gb.internal_git_create_branch(REPO, "feat", config=config)
        assert result == {"success": False, "error": f"Repository path does not exist: {REPO}"}

    async def test_invalid_refs(self):
        config, _ = make_config(lambda a: ok())
        result = await gb.internal_git_create_branch(REPO, "-bad", config=config)
        assert result["error"].startswith("Invalid branch name")
        result = await gb.internal_git_create_branch(REPO, "feat", from_branch="a..b", config=config)
        assert result["error"] == "Invalid source branch"

    async def test_success_even_when_fetch_fails(self):
        def handler(args):
            if args[:2] == ["fetch", "origin"]:
                return fail("offline")
            return ok()

        config, cs = make_config(handler)
        result = await gb.internal_git_create_branch(REPO, "feat", config=config)
        assert result == {
            "success": True,
            "message": "Successfully created branch 'feat' from 'origin/main'",
            "branch": "feat",
        }
        assert cs.calls[-1] == ["checkout", "-b", "feat", "origin/main"]

    async def test_widen_fetch_recovers_source_branch(self):
        state = {"verified": 0}

        def handler(args):
            if args[:2] == ["rev-parse", "--verify"]:
                state["verified"] += 1
                return fail() if state["verified"] == 1 else ok("abc")
            return ok()

        config, cs = make_config(handler)
        result = await gb.internal_git_create_branch(REPO, "feat", from_branch="develop", config=config)
        assert result["success"] is True
        assert ["remote", "set-branches", "--add", "origin", "develop"] in cs.calls
        assert ["fetch", "origin", "develop"] in cs.calls
        assert cs.calls[-1] == ["checkout", "-b", "feat", "origin/develop"]

    async def test_falls_back_to_remote_head(self):
        def handler(args):
            if args[:2] == ["rev-parse", "--verify"] or args == ["fetch", "origin", "main"]:
                return fail()
            if args[0] == "symbolic-ref":
                return ok("refs/remotes/origin/trunk\n")
            return ok()

        config, cs = make_config(handler)
        result = await gb.internal_git_create_branch(REPO, "feat", config=config)
        assert result["message"] == "Successfully created branch 'feat' from 'origin/trunk'"
        assert cs.calls[-1] == ["checkout", "-b", "feat", "origin/trunk"]

    async def test_remote_head_with_unsafe_ref_is_rejected(self):
        def handler(args):
            if args[:2] == ["rev-parse", "--verify"] or args == ["fetch", "origin", "main"]:
                return fail()
            if args[0] == "symbolic-ref":
                return ok("refs/remotes/--upload-pack=evil")
            return ok()

        config, cs = make_config(handler)
        result = await gb.internal_git_create_branch(REPO, "feat", config=config)
        assert result == {"success": False, "error": "Could not determine a valid source branch"}
        assert not any(c[0] == "checkout" for c in cs.calls)

    async def test_falls_back_to_common_default_branch(self):
        def handler(args):
            if args == ["rev-parse", "--verify", "origin/main"]:
                return ok("abc")
            if args[:2] == ["rev-parse", "--verify"] or args[0] == "symbolic-ref":
                return fail()
            if args == ["fetch", "origin", "master"]:
                return fail()
            return ok()

        config, cs = make_config(handler)
        result = await gb.internal_git_create_branch(REPO, "feat", from_branch="master", config=config)
        assert result["message"] == "Successfully created branch 'feat' from 'origin/main'"
        # the requested source itself is skipped in the candidate loop: it is verified exactly once
        assert cs.calls.count(["rev-parse", "--verify", "origin/master"]) == 1

    async def test_checkout_failure(self):
        config, _ = make_config(lambda a: fail("exists") if a[0] == "checkout" else ok())
        result = await gb.internal_git_create_branch(REPO, "feat", from_branch="origin/dev", config=config)
        assert result == {"success": False, "error": "Failed to create branch: exists"}

    async def test_unexpected_exception(self):
        config, _ = make_config(lambda a: ok())
        with patch(f"{MOD}.async_path_exists", AsyncMock(side_effect=RuntimeError("kaboom"))):
            result = await gb.internal_git_create_branch(REPO, "feat", config=config)
        assert result == {"success": False, "error": "kaboom"}


class TestSwitchBranch:
    async def test_validation_errors(self):
        config, _ = make_config(lambda a: ok())
        assert "outside the workspace" in (await gb.internal_git_switch_branch("/x", "b", config=config))["error"]
        assert (await gb.internal_git_switch_branch(REPO, "bad name", config=config))["error"].startswith(
            "Invalid branch name"
        )
        config, _ = make_config(lambda a: ok(), exists=False)
        assert (await gb.internal_git_switch_branch(REPO, "b", config=config))["error"] == (
            f"Repository path does not exist: {REPO}"
        )

    async def test_success(self):
        config, cs = make_config(lambda a: ok())
        result = await gb.internal_git_switch_branch(REPO, "dev", config=config)
        assert result == {"success": True, "message": "Successfully switched to branch 'dev'", "branch": "dev"}
        assert cs.calls == [["checkout", "dev"]]

    async def test_widen_fetch_then_retry(self):
        state = {"n": 0}

        def handler(args):
            if args == ["checkout", "dev"]:
                state["n"] += 1
                return fail("no such branch") if state["n"] == 1 else ok()
            return ok()

        config, cs = make_config(handler)
        result = await gb.internal_git_switch_branch(REPO, "dev", config=config)
        assert result["success"] is True
        assert cs.calls == [
            ["checkout", "dev"],
            ["remote", "set-branches", "--add", "origin", "dev"],
            ["fetch", "origin", "dev"],
            ["checkout", "dev"],
        ]

    async def test_failure_when_fetch_also_fails(self):
        config, cs = make_config(lambda a: fail("nope"))
        result = await gb.internal_git_switch_branch(REPO, "dev", config=config)
        assert result == {"success": False, "error": "Failed to switch branch: nope"}
        assert cs.calls.count(["checkout", "dev"]) == 1

    async def test_unexpected_exception(self):
        config, _ = make_config(lambda a: ok())
        with patch(f"{MOD}.async_path_exists", AsyncMock(side_effect=RuntimeError("kaboom"))):
            assert await gb.internal_git_switch_branch(REPO, "b", config=config) == {
                "success": False,
                "error": "kaboom",
            }


class TestListBranches:
    async def test_parses_output(self):
        config, cs = make_config(lambda a: ok("  dev\n* main\n\n  remotes/origin/main\n"))
        result = await gb.internal_git_list_branches(REPO, include_remote=True, config=config)
        assert result == {
            "success": True,
            "branches": ["dev", "main", "remotes/origin/main"],
            "current_branch": "main",
            "total_branches": 3,
        }
        assert cs.calls == [["branch", "-a"]]

    async def test_errors(self):
        config, _ = make_config(lambda a: fail("bad"))
        assert await gb.internal_git_list_branches(REPO, config=config) == {
            "success": False,
            "error": "Failed to list branches: bad",
        }
        assert "outside the workspace" in (await gb.internal_git_list_branches("/x", config=config))["error"]
        config, _ = make_config(lambda a: ok(), exists=False)
        assert "does not exist" in (await gb.internal_git_list_branches(REPO, config=config))["error"]
        with patch(f"{MOD}.async_path_exists", AsyncMock(side_effect=RuntimeError("kaboom"))):
            assert (await gb.internal_git_list_branches(REPO, config=config))["error"] == "kaboom"


class TestPullChanges:
    async def test_success_with_branch(self):
        config, cs = make_config(lambda a: ok("Already up to date."))
        result = await gb.internal_git_pull_changes(REPO, branch="dev", config=config)
        assert result == {
            "success": True,
            "message": "Successfully pulled changes from origin/dev",
            "output": "Already up to date.",
        }
        assert cs.calls == [["pull", "origin", "dev"]]

    async def test_success_without_branch(self):
        config, cs = make_config(lambda a: ok())
        result = await gb.internal_git_pull_changes(REPO, remote="upstream", config=config)
        assert result["message"] == "Successfully pulled changes from upstream"
        assert cs.calls == [["pull", "upstream"]]

    async def test_errors(self):
        config, _ = make_config(lambda a: fail("conflict"))
        assert await gb.internal_git_pull_changes(REPO, config=config) == {
            "success": False,
            "error": "Failed to pull changes: conflict",
        }
        assert "outside the workspace" in (await gb.internal_git_pull_changes("/x", config=config))["error"]
        assert (await gb.internal_git_pull_changes(REPO, remote="-x", config=config))["error"] == "Invalid remote name"
        assert (await gb.internal_git_pull_changes(REPO, branch="a b", config=config))["error"].startswith(
            "Invalid branch name"
        )
        config, _ = make_config(lambda a: ok(), exists=False)
        assert "does not exist" in (await gb.internal_git_pull_changes(REPO, config=config))["error"]
        with patch(f"{MOD}.async_path_exists", AsyncMock(side_effect=RuntimeError("kaboom"))):
            assert (await gb.internal_git_pull_changes(REPO, config=config))["error"] == "kaboom"
