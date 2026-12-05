"""Additional coverage tests for blog_site_tools."""

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from src.services.agents.internal_tools import blog_site_tools as bst

MOD = "src.services.agents.internal_tools.blog_site_tools"


def _http_client(status_code=201, json_data=None, text=""):
    response = MagicMock()
    response.status_code = status_code
    response.json.return_value = json_data or {}
    response.text = text
    client = MagicMock()
    client.post = AsyncMock(return_value=response)
    return client


class TestValidatePath:
    def test_realpath_error(self):
        with patch(f"{MOD}.os.path.realpath", side_effect=OSError("loop")):
            ok, err = bst._validate_path_in_workspace("/ws/site", "/ws")
        assert ok is False
        assert err == "Error validating path: loop"


class TestGenerate:
    async def test_makedirs_failure(self):
        with (
            patch(f"{MOD}._get_workspace_path", return_value="/ws"),
            patch(f"{MOD}.async_makedirs", AsyncMock(side_effect=OSError("read-only"))),
        ):
            result = await bst.internal_generate_blog_site("My Blog")
        assert result == {"success": False, "error": "Failed to create blog site: read-only"}


class TestCreateRepo:
    async def test_unexpected_status(self):
        client = _http_client(status_code=500, text="oops")
        with patch(f"{MOD}.get_httpx_client", AsyncMock(return_value=client)):
            result = await bst.internal_create_github_repo("repo", config={"github_token": "t"})
        assert result == {"success": False, "error": "GitHub API error (500): oops"}
        assert client.post.await_args.kwargs["headers"]["Authorization"] == "token t"

    async def test_request_error(self):
        client = MagicMock()
        client.post = AsyncMock(side_effect=httpx.ConnectError("dns"))
        with patch(f"{MOD}.get_httpx_client", AsyncMock(return_value=client)):
            result = await bst.internal_create_github_repo("repo", config={"github_token": "t"})
        assert result == {"success": False, "error": "Failed to connect to GitHub: dns"}

    async def test_generic_error(self):
        with patch(f"{MOD}.get_httpx_client", AsyncMock(side_effect=RuntimeError("pool closed"))):
            result = await bst.internal_create_github_repo("repo", config={"github_token": "t"})
        assert result == {"success": False, "error": "Failed to create repository: pool closed"}


@pytest.fixture
def deploy_env():
    with (
        patch(f"{MOD}._get_workspace_path", return_value="/ws"),
        patch(f"{MOD}._validate_path_in_workspace", return_value=(True, None)),
        patch(f"{MOD}.async_path_exists", AsyncMock(return_value=True)),
        patch(f"{MOD}.async_validate_remote_url", AsyncMock(return_value=None)) as validate_url,
        patch(f"{MOD}.async_run_git_command", new_callable=AsyncMock) as run_git,
    ):
        run_git.return_value = {"success": True, "return_code": 0, "output": "ok", "error": ""}
        run_git.validate_url = validate_url
        yield run_git


class TestDeploy:
    async def test_empty_repo_url(self, deploy_env):
        result = await bst.internal_deploy_to_github("/ws/site", "")
        assert result == {"success": False, "error": "Invalid repository URL"}
        deploy_env.assert_not_called()

    async def test_invalid_branch(self, deploy_env):
        result = await bst.internal_deploy_to_github("/ws/site", "https://github.com/o/r.git", branch="--upload-pack=x")
        assert result["success"] is False
        assert result["error"]
        deploy_env.assert_not_called()

    async def test_remote_url_rejected(self, deploy_env):
        deploy_env.validate_url.return_value = "Remote URL not allowed"
        result = await bst.internal_deploy_to_github("/ws/site", "https://evil.internal/r.git")
        assert result == {"success": False, "error": "Remote URL not allowed"}
        deploy_env.assert_not_called()

    async def test_success_runs_all_git_commands(self, deploy_env):
        result = await bst.internal_deploy_to_github(
            "/ws/site", "https://github.com/o/r.git", branch="gh-pages", commit_message="msg"
        )
        assert result["success"] is True
        assert result["branch"] == "gh-pages"
        commands = [c.args[0] for c in deploy_env.await_args_list]
        assert commands == [
            ["git", "init"],
            ["git", "add", "."],
            ["git", "commit", "-m", "msg"],
            ["git", "branch", "-M", "gh-pages"],
            ["git", "remote", "add", "origin", "https://github.com/o/r.git"],
            ["git", "push", "-u", "origin", "gh-pages"],
        ]
        assert all(c.args[1] == "/ws/site" for c in deploy_env.await_args_list)
        assert result["results"][0] == {"command": "git init", "returncode": 0, "stdout": "ok", "stderr": ""}

    async def test_push_failure(self, deploy_env):
        ok = {"success": True, "return_code": 0, "output": "", "error": ""}
        fail = {"success": False, "return_code": 1, "output": "", "error": "rejected"}
        deploy_env.side_effect = [ok, ok, ok, ok, ok, fail]
        result = await bst.internal_deploy_to_github("/ws/site", "https://github.com/o/r.git")
        assert result["success"] is False
        assert result["error"] == "Git push failed: rejected"
        assert len(result["results"]) == 6
        assert result["results"][-1]["returncode"] == 1

    async def test_existing_remote_is_tolerated(self, deploy_env):
        ok = {"success": True, "return_code": 0, "output": "", "error": ""}
        exists = {"success": False, "return_code": 3, "output": "", "error": "error: remote origin already exists."}
        deploy_env.side_effect = [ok, ok, ok, ok, exists, ok]
        result = await bst.internal_deploy_to_github("/ws/site", "https://github.com/o/r.git")
        assert result["success"] is True
        assert result["results"][4]["stderr"] == "error: remote origin already exists."

    async def test_unexpected_exception(self, deploy_env):
        deploy_env.side_effect = RuntimeError("sandbox gone")
        result = await bst.internal_deploy_to_github("/ws/site", "https://github.com/o/r.git")
        assert result == {"success": False, "error": "Failed to deploy: sandbox gone"}


class TestEnablePages:
    async def test_unexpected_status(self):
        client = _http_client(status_code=403, text="forbidden")
        with patch(f"{MOD}.get_httpx_client", AsyncMock(return_value=client)):
            result = await bst.internal_enable_github_pages("repo", "owner", config={"github_token": "t"})
        assert result == {"success": False, "error": "GitHub API error (403): forbidden"}
        assert client.post.await_args.args[0] == "https://api.github.com/repos/owner/repo/pages"

    async def test_request_error(self):
        client = MagicMock()
        client.post = AsyncMock(side_effect=httpx.ReadTimeout("slow"))
        with patch(f"{MOD}.get_httpx_client", AsyncMock(return_value=client)):
            result = await bst.internal_enable_github_pages("repo", "owner", config={"github_token": "t"})
        assert result == {"success": False, "error": "Failed to connect to GitHub: slow"}

    async def test_generic_error(self):
        with patch(f"{MOD}.get_httpx_client", AsyncMock(side_effect=RuntimeError("pool closed"))):
            result = await bst.internal_enable_github_pages("repo", "owner", config={"github_token": "t"})
        assert result == {"success": False, "error": "Failed to enable GitHub Pages: pool closed"}

    async def test_invalid_owner_name_rejected(self):
        with patch(f"{MOD}.get_httpx_client", new_callable=AsyncMock) as get_client:
            result = await bst.internal_enable_github_pages("repo", "owner/../x", config={"github_token": "t"})
        assert result == {"success": False, "error": "Invalid GitHub owner or repository name"}
        get_client.assert_not_called()
