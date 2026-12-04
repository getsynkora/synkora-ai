"""Git clone/remote tools validate URLs and run git with a minimal environment."""

from unittest.mock import patch

import pytest

from src.services.agents.internal_tools import git_helpers
from src.services.agents.internal_tools.git_repo_tools import internal_git_add_remote, internal_git_clone_repo

pytestmark = pytest.mark.unit

WS = "/tmp/synkora/workspaces/t/c"


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc",
        "/srv/repo",
        "ext::sh -c touch% /tmp/pwned",
        "--upload-pack=touch /tmp/x",
        "http://github.com/a/b.git",
        "git://github.com/a/b.git",
        "https://127.0.0.1/a/b.git",
        "https://localhost/a/b.git",
        "https://169.254.169.254/a/b",
        "git@127.0.0.1:a/b.git",
        "git@-oProxyCommand=x:a/b.git",
        "https://github.com/a/../b.git",
    ],
)
def test_remote_url_rejected(url):
    assert git_helpers._remote_url_error(url) is not None


@pytest.mark.parametrize(
    "url",
    ["https://github.com/user/repo.git", "git@github.com:user/repo.git", "https://gitlab.com/group/sub/repo.git"],
)
def test_remote_url_allowed(url):
    with patch("src.services.security.url_validator.resolve_hostname", return_value=["140.82.112.3"]):
        assert git_helpers._remote_url_error(url) is None


def test_git_env_is_minimal(monkeypatch):
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "s3cr3t")
    monkeypatch.setenv("DB_PASSWORD", "pw")
    with patch("subprocess.run") as run:
        run.return_value.returncode = 0
        run.return_value.stdout = ""
        git_helpers._run_git_command(["git", "status"], "/tmp")
    env = run.call_args.kwargs["env"]
    assert "AWS_SECRET_ACCESS_KEY" not in env and "DB_PASSWORD" not in env
    assert env["GIT_ALLOW_PROTOCOL"] == "https:ssh"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert "PATH" in env


@pytest.mark.asyncio
async def test_clone_rejects_internal_url_without_running_git():
    with (
        patch("src.services.agents.internal_tools.git_repo_tools._get_workspace_path", return_value=WS),
        patch("src.services.agents.internal_tools.git_repo_tools.async_run_git_command") as run,
    ):
        result = await internal_git_clone_repo("https://169.254.169.254/a/b")
    assert result["success"] is False
    run.assert_not_called()


@pytest.mark.asyncio
async def test_clone_passes_double_dash_before_url():
    with (
        patch("src.services.agents.internal_tools.git_repo_tools._get_workspace_path", return_value=WS),
        patch("src.services.agents.internal_tools.git_repo_tools.async_makedirs"),
        patch("src.services.agents.internal_tools.git_repo_tools.async_get_repo_size", return_value=1.0),
        patch("src.services.agents.internal_tools.git_repo_tools.async_run_git_command") as run,
        patch("src.services.security.url_validator.resolve_hostname", return_value=["140.82.112.3"]),
        patch(
            "src.services.agents.internal_tools.github_auth_helper.prepare_authenticated_git_url",
            return_value=("https://github.com/user/repo.git", False),
        ),
    ):
        run.return_value = {"success": True}
        result = await internal_git_clone_repo("https://github.com/user/repo.git", branch="main")
    assert result["success"] is True
    cmd = run.call_args_list[0].args[0]
    assert cmd[cmd.index("--") + 1] == "https://github.com/user/repo.git"


@pytest.mark.asyncio
async def test_add_remote_rejects_bad_url_and_name():
    with (
        patch("src.services.agents.internal_tools.git_repo_tools._get_workspace_path", return_value=WS),
        patch("src.services.agents.internal_tools.git_repo_tools.async_validate_repo_path", return_value=(True, None)),
        patch("src.services.agents.internal_tools.git_repo_tools.async_run_git_command") as run,
    ):
        bad_url = await internal_git_add_remote(WS + "/repos/r", "origin", "ext::sh -c id")
        bad_name = await internal_git_add_remote(WS + "/repos/r", "x;y", "https://github.com/a/b.git")
    assert bad_url["success"] is False and bad_name["success"] is False
    run.assert_not_called()
