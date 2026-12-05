"""Additional coverage tests for git_commit_tools using a mocked remote compute session."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.internal_tools import git_commit_tools as gc
from src.services.agents.internal_tools.git_helpers import GIT_SAFE_OPTIONS

MOD = "src.services.agents.internal_tools.git_commit_tools"
REPO = "/remote/repos/r1"


def ok(output=""):
    return {"success": True, "output": output, "error": "", "return_code": 0}


def fail(error="boom", output=""):
    return {"success": False, "output": output, "error": error, "return_code": 1}


def make_config(handler, exists=True):
    cs = MagicMock()
    cs.is_remote = True
    cs.base_path = "/remote"
    cs.calls = []

    async def exec_command(command, cwd=None, timeout=300):
        args = command[1 + len(GIT_SAFE_OPTIONS) :]
        cs.calls.append(args)
        return handler(args)

    cs.exec_command = AsyncMock(side_effect=exec_command)
    cs.file_exists = AsyncMock(return_value=exists)
    return {"_compute_session": cs}, cs


ALL_TOOLS = [
    (gc.internal_git_get_status, ()),
    (gc.internal_git_get_diff, ()),
    (gc.internal_git_get_commit_history, ()),
    (gc.internal_git_commit_and_push, ("main", "msg")),
    (gc.internal_git_cherry_pick, ("abc1234",)),
    (gc.internal_git_revert_commit, ("abc1234",)),
]


class TestCommonGuards:
    @pytest.mark.parametrize(("tool", "extra"), ALL_TOOLS)
    async def test_path_outside_workspace(self, tool, extra):
        config, cs = make_config(lambda a: ok())
        result = await tool("/elsewhere", *extra, config=config)
        assert result["success"] is False
        assert "outside the workspace" in result["error"]
        cs.exec_command.assert_not_awaited()

    @pytest.mark.parametrize(("tool", "extra"), ALL_TOOLS)
    async def test_repo_missing(self, tool, extra):
        config, _ = make_config(lambda a: ok(), exists=False)
        result = await tool(REPO, *extra, config=config)
        assert result == {"success": False, "error": f"Repository path does not exist: {REPO}"}

    @pytest.mark.parametrize(("tool", "extra"), ALL_TOOLS)
    async def test_unexpected_exception(self, tool, extra):
        config, _ = make_config(lambda a: ok())
        with patch(f"{MOD}.async_path_exists", AsyncMock(side_effect=RuntimeError("kaboom"))):
            result = await tool(REPO, *extra, config=config)
        assert result == {"success": False, "error": "kaboom"}


class TestStatus:
    async def test_parses_porcelain(self):
        out = "M  staged.py\n M modified.py\n?? new.py\nA  added.py\n\nD  deleted.py"
        config, _ = make_config(lambda a: ok(out))
        result = await gc.internal_git_get_status(REPO, config=config)
        assert result["staged_files"] == ["staged.py", "added.py"]
        assert result["modified_files"] == ["modified.py"]
        assert result["untracked_files"] == ["new.py"]
        assert result["has_changes"] is True
        assert result["raw_output"] == out

    async def test_command_failure(self):
        config, _ = make_config(lambda a: fail("not a repo"))
        assert await gc.internal_git_get_status(REPO, config=config) == {
            "success": False,
            "error": "Failed to get status: not a repo",
        }


class TestDiff:
    async def test_staged_file_diff(self):
        config, cs = make_config(lambda a: ok("diff --git a b"))
        result = await gc.internal_git_get_diff(REPO, file_path="src/a.py", staged=True, config=config)
        assert result == {
            "success": True,
            "diff": "diff --git a b",
            "has_changes": True,
            "file_path": "src/a.py",
            "staged": True,
        }
        assert cs.calls == [["diff", "--no-ext-diff", "--no-textconv", "--cached", "--", "src/a.py"]]

    async def test_invalid_pathspec_and_failure(self):
        config, _ = make_config(lambda a: fail("bad"))
        result = await gc.internal_git_get_diff(REPO, file_path="../etc/passwd", config=config)
        assert result["error"] == "Invalid file path: must be a relative path inside the repository"
        assert await gc.internal_git_get_diff(REPO, config=config) == {
            "success": False,
            "error": "Failed to get diff: bad",
        }


class TestCommitHistory:
    async def test_parses_commits_and_clamps_count(self):
        config, cs = make_config(lambda a: ok("abc123 first commit\nlonely\n\ndef456 (HEAD) second"))
        result = await gc.internal_git_get_commit_history(REPO, max_commits=99999, branch="dev", config=config)
        assert result["commits"] == [
            {"hash": "abc123", "message": "first commit"},
            {"hash": "def456", "message": "(HEAD) second"},
        ]
        assert result["total_commits"] == 2
        assert result["branch"] == "dev"
        assert cs.calls == [["log", "--max-count=1000", "--oneline", "--decorate", "dev", "--"]]

    async def test_validation_and_failure(self):
        config, _ = make_config(lambda a: fail("bad"))
        assert (await gc.internal_git_get_commit_history(REPO, branch="-x", config=config))["error"].startswith(
            "Invalid branch name"
        )
        assert await gc.internal_git_get_commit_history(REPO, max_commits="many", config=config) == {
            "success": False,
            "error": "Invalid max_commits: must be an integer",
        }
        assert await gc.internal_git_get_commit_history(REPO, config=config) == {
            "success": False,
            "error": "Failed to get commit history: bad",
        }


class TestCommitAndPush:
    async def test_success(self, monkeypatch):
        monkeypatch.setenv("GIT_AGENT_EMAIL", "bot@example.com")
        monkeypatch.setenv("GIT_AGENT_NAME", "Bot")
        config, cs = make_config(lambda a: ok())
        result = await gc.internal_git_commit_and_push(REPO, "feat", "add thing", config=config)
        assert result == {
            "success": True,
            "message": "Successfully committed and pushed changes to 'feat'",
            "committed": True,
            "pushed": True,
            "branch": "feat",
        }
        assert cs.calls == [
            ["config", "user.email", "bot@example.com"],
            ["config", "user.name", "Bot"],
            ["add", "--", "."],
            ["commit", "--no-verify", "-m", "add thing"],
            ["push", "--no-verify", "--set-upstream", "origin", "feat"],
        ]

    async def test_validation(self):
        config, _ = make_config(lambda a: ok())
        assert (await gc.internal_git_commit_and_push(REPO, "bad branch", "m", config=config))["error"].startswith(
            "Invalid branch name"
        )
        assert await gc.internal_git_commit_and_push(REPO, "feat", "   ", config=config) == {
            "success": False,
            "error": "Invalid commit message: must be a non-empty string",
        }

    async def test_add_failure(self):
        config, _ = make_config(lambda a: fail("locked") if a[0] == "add" else ok())
        assert await gc.internal_git_commit_and_push(REPO, "feat", "m", config=config) == {
            "success": False,
            "error": "Failed to add files: locked",
        }

    async def test_nothing_to_commit(self):
        def handler(args):
            return fail("", output="Nothing to commit, working tree clean") if args[0] == "commit" else ok()

        config, cs = make_config(handler)
        result = await gc.internal_git_commit_and_push(REPO, "feat", "m", config=config)
        assert result == {"success": True, "message": "No changes to commit", "committed": False}
        assert not any(c[0] == "push" for c in cs.calls)

    async def test_commit_failure(self):
        config, _ = make_config(lambda a: fail("hook") if a[0] == "commit" else ok())
        assert await gc.internal_git_commit_and_push(REPO, "feat", "m", config=config) == {
            "success": False,
            "error": "Failed to commit: hook",
        }

    async def test_push_failure_reports_committed(self):
        config, _ = make_config(lambda a: fail("rejected") if a[0] == "push" else ok())
        assert await gc.internal_git_commit_and_push(REPO, "feat", "m", config=config) == {
            "success": False,
            "error": "Failed to push: rejected",
            "committed": True,
        }


class TestCherryPickRevert:
    async def test_cherry_pick(self):
        config, cs = make_config(lambda a: ok())
        result = await gc.internal_git_cherry_pick(REPO, "abc1234", config=config)
        assert result == {
            "success": True,
            "message": "Successfully cherry-picked commit abc1234",
            "commit_hash": "abc1234",
        }
        assert cs.calls == [["cherry-pick", "abc1234"]]

    async def test_cherry_pick_errors(self):
        config, _ = make_config(lambda a: fail("conflict"))
        assert (await gc.internal_git_cherry_pick(REPO, "--abort", config=config))["error"] == (
            "Invalid commit: expected a commit hash or ref name"
        )
        assert await gc.internal_git_cherry_pick(REPO, "abc1234", config=config) == {
            "success": False,
            "error": "Failed to cherry-pick commit: conflict",
        }

    async def test_revert(self):
        config, cs = make_config(lambda a: ok())
        result = await gc.internal_git_revert_commit(REPO, "HEAD~1", config=config)
        assert result == {"success": True, "message": "Successfully reverted commit HEAD~1", "commit_hash": "HEAD~1"}
        assert cs.calls == [["revert", "--no-edit", "HEAD~1"]]

    async def test_revert_errors(self):
        config, _ = make_config(lambda a: fail("conflict"))
        assert (await gc.internal_git_revert_commit(REPO, "", config=config))["error"] == (
            "Invalid commit: must be a non-empty string"
        )
        assert await gc.internal_git_revert_commit(REPO, "abc1234", config=config) == {
            "success": False,
            "error": "Failed to revert commit: conflict",
        }
