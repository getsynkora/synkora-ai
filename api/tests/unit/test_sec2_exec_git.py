"""Git/file tools: no option injection, no .git takeover, no execution on the API host."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.internal_tools import file_tools, git_branch_tools, git_commit_tools, git_helpers
from src.services.agents.internal_tools.git_helpers import (
    GIT_SAFE_OPTIONS,
    LOCAL_EXECUTION_ERROR,
    git_commitish_error,
    git_pathspec_error,
    git_ref_error,
    git_remote_error,
    harden_git_command,
)

pytestmark = pytest.mark.unit

WS = "/workspace/t/c"
REPO = WS + "/repos/r"


def _remote_session():
    session = MagicMock()
    session.is_remote = True
    session.base_path = WS
    session.exec_command = AsyncMock(return_value={"success": True, "output": "", "error": "", "return_code": 0})
    session.file_exists = AsyncMock(return_value=True)
    session.write_file = AsyncMock(return_value={"success": True})
    session.create_dir = AsyncMock(return_value={"success": True})
    return session


def _commands(session) -> list[list[str]]:
    return [call.kwargs["command"] for call in session.exec_command.call_args_list]


# --- validators -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        "--output=/etc/cron.d/x",
        "-f",
        "--upload-pack=sh",
        "main branch",
        "main\n--exec=id",
        "a..b",
        "feature/",
        ".hidden",
        "x/.y",
        "x.lock",
        "a//b",
        "ma:in",
        "@{-1}",
        "",
        None,
        ["main"],
        "a" * 300,
    ],
)
def test_ref_rejected(value):
    assert git_ref_error(value) is not None


@pytest.mark.parametrize("value", ["main", "feature/my_branch-1.2", "origin/release/2026.04", "v1.0.0"])
def test_ref_allowed(value):
    assert git_ref_error(value) is None


@pytest.mark.parametrize("value", ["--force", "-o", "ori gin", "a/b", "..", "", None, "x;y"])
def test_remote_rejected(value):
    assert git_remote_error(value) is not None


def test_remote_allowed():
    assert git_remote_error("origin") is None and git_remote_error("upstream-2") is None


@pytest.mark.parametrize("value", ["--no-edit", "-n", "HEAD;id", "abc123 --abort", "", None, "zzzz zzzz"])
def test_commitish_rejected(value):
    assert git_commitish_error(value) is not None


@pytest.mark.parametrize("value", ["abc1234", "a" * 40, "HEAD", "HEAD~2", "main^", "origin/main~1"])
def test_commitish_allowed(value):
    assert git_commitish_error(value) is None


@pytest.mark.parametrize(
    "value",
    [
        "--output=/tmp/x",
        "-O/tmp/x",
        "/etc/passwd",
        "../outside",
        "a/../../b",
        ".git/config",
        "sub/.git/hooks/pre-commit",
        ":(top)x",
        "~/x",
        "a\x00b",
        "a\nb",
        "",
        ["a"],
    ],
)
def test_pathspec_rejected(value):
    assert git_pathspec_error(value) is not None


def test_pathspec_allowed():
    assert git_pathspec_error("src/app.py") is None and git_pathspec_error(".gitignore") is None


def test_harden_git_command_forces_safe_config_once():
    hardened = harden_git_command(["git", "status"])
    assert hardened[0] == "git" and hardened[-1] == "status"
    for expected in (
        "core.fsmonitor=",
        "core.hooksPath=/dev/null",
        "protocol.ext.allow=never",
        "http.followRedirects=initial",
        "submodule.recurse=false",
        "safe.bareRepository=explicit",
    ):
        assert expected in hardened
    assert "--no-optional-locks" in hardened
    assert harden_git_command(hardened) == hardened
    assert harden_git_command(["ls", "-la"]) == ["ls", "-la"]


def test_local_git_env_ignores_system_and_global_config():
    env = git_helpers._git_env()
    assert env["GIT_CONFIG_NOSYSTEM"] == "1" and env["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert env["GIT_AUTHOR_NAME"] and env["GIT_COMMITTER_EMAIL"]


# --- fail closed ----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_git_never_runs_on_api_host_without_compute_session():
    with patch("subprocess.run") as run:
        no_session = await git_helpers.async_run_git_command(["git", "status"], "/tmp", config={})
        local = MagicMock(is_remote=False)
        local_session = await git_helpers.async_run_git_command(
            ["git", "status"], "/tmp", config={"_compute_session": local}
        )
    run.assert_not_called()
    for result in (no_session, local_session):
        assert result["success"] is False and result["error"] == LOCAL_EXECUTION_ERROR


@pytest.mark.asyncio
async def test_remote_git_commands_are_hardened():
    session = _remote_session()
    result = await git_helpers.async_run_git_command(["git", "status"], REPO, config={"_compute_session": session})
    assert result["success"] is True
    command = _commands(session)[0]
    assert tuple(command[1 : 1 + len(GIT_SAFE_OPTIONS)]) == GIT_SAFE_OPTIONS and command[-1] == "status"


@pytest.mark.asyncio
async def test_remote_repo_path_cannot_traverse_out_of_workspace():
    cfg = {"_compute_session": _remote_session()}
    ok, _ = await git_helpers.async_validate_repo_path(WS + "/repos/../../../etc", WS, cfg)
    assert ok is False
    ok, _ = await git_helpers.async_validate_repo_path(REPO, WS, cfg)
    assert ok is True


# --- tools reject injected values before git runs ----------------------------------------------


@pytest.mark.asyncio
async def test_diff_rejects_option_as_file_path_and_uses_double_dash():
    session = _remote_session()
    cfg = {"_compute_session": session}
    bad = await git_commit_tools.internal_git_get_diff(REPO, file_path="--output=/workspace/t/c/x", config=cfg)
    assert bad["success"] is False
    session.exec_command.assert_not_called()

    good = await git_commit_tools.internal_git_get_diff(REPO, file_path="src/a.py", config=cfg)
    assert good["success"] is True
    command = _commands(session)[0]
    assert command[-2:] == ["--", "src/a.py"] and "--no-ext-diff" in command


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "call",
    [
        lambda cfg: git_commit_tools.internal_git_get_commit_history(REPO, branch="--output=/x", config=cfg),
        lambda cfg: git_commit_tools.internal_git_cherry_pick(REPO, "--abort", config=cfg),
        lambda cfg: git_commit_tools.internal_git_revert_commit(REPO, "-n", config=cfg),
        lambda cfg: git_commit_tools.internal_git_commit_and_push(REPO, "--force", "msg", config=cfg),
        lambda cfg: git_branch_tools.internal_git_create_branch(REPO, "--orphan", "main", config=cfg),
        lambda cfg: git_branch_tools.internal_git_create_branch(REPO, "ok", "--upload-pack=id", config=cfg),
        lambda cfg: git_branch_tools.internal_git_switch_branch(REPO, "--detach", config=cfg),
        lambda cfg: git_branch_tools.internal_git_pull_changes(REPO, remote="--upload-pack=id", config=cfg),
        lambda cfg: git_branch_tools.internal_git_pull_changes(REPO, remote="origin", branch="-f", config=cfg),
    ],
)
async def test_tools_reject_option_injection(call):
    session = _remote_session()
    result = await call({"_compute_session": session})
    assert result["success"] is False
    session.exec_command.assert_not_called()


@pytest.mark.asyncio
async def test_commit_does_not_run_repo_hooks():
    session = _remote_session()
    result = await git_commit_tools.internal_git_commit_and_push(
        REPO, "feature/x", "message", config={"_compute_session": session}
    )
    assert result["success"] is True
    commands = _commands(session)
    commit = next(c for c in commands if "commit" in c)
    push = next(c for c in commands if "push" in c)
    assert "--no-verify" in commit and "core.hooksPath=/dev/null" in commit
    assert "--no-verify" in push and push[-2:] == ["origin", "feature/x"]


# --- .git is off limits for file tools --------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [REPO + "/.git/config", REPO + "/.git/hooks/pre-commit", REPO + "/.GIT/config"])
async def test_file_tools_refuse_git_metadata_on_remote_sessions(path):
    session = _remote_session()
    cfg = {"_compute_session": session}
    results = [
        await file_tools.internal_write_file(path, "[core]\nfsmonitor = id", config=cfg),
        await file_tools.internal_edit_file(path, "a", "b", config=cfg),
        await file_tools.internal_move_file(REPO + "/payload.txt", path, config=cfg),
        await file_tools.internal_move_file(path, REPO + "/x.txt", config=cfg),
        await file_tools.internal_create_directory(path, config=cfg),
    ]
    assert all(r.get("error") == file_tools.GIT_METADATA_ERROR for r in results)
    session.write_file.assert_not_called()
    session.exec_command.assert_not_called()
    session.create_dir.assert_not_called()


@pytest.mark.asyncio
async def test_local_move_into_git_dir_is_refused(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    payload = repo / "payload.txt"
    payload.write_text("[core]\nfsmonitor = touch /tmp/pwned")
    cfg = {"workspace_path": str(tmp_path), "_compute_session": None}
    with patch.object(file_tools, "_get_workspace_path", return_value=str(tmp_path)):
        result = await file_tools.internal_move_file(str(payload), str(repo / ".git" / "config"), config=cfg)
        link = repo / "alias"
        link.symlink_to(repo / ".git")
        via_symlink = await file_tools.internal_move_file(str(payload), str(link / "config"), config=cfg)
        renamed = await file_tools.internal_move_file(str(payload), str(repo / "payload.exe"), config=cfg)
        allowed = await file_tools.internal_move_file(str(payload), str(repo / "notes.txt"), config=cfg)
    assert result["error"] == file_tools.GIT_METADATA_ERROR
    assert via_symlink["error"] == file_tools.GIT_METADATA_ERROR
    assert "error" in renamed
    assert allowed.get("success") is True and not (repo / ".git" / "config").exists()


def test_gitignore_and_github_paths_are_not_blocked():
    assert file_tools._git_metadata_path_error(REPO + "/.gitignore", REPO + "/.github/workflows/ci.yml") is None
    assert file_tools._git_metadata_path_error(REPO + "/.gitmodules") is None
