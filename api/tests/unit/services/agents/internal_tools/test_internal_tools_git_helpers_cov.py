"""Additional coverage tests for git_helpers."""

import os
from unittest.mock import AsyncMock, MagicMock, patch

from src.services.agents.internal_tools import git_helpers as gh

MOD = "src.services.agents.internal_tools.git_helpers"


def _remote(**returns):
    cs = MagicMock()
    cs.is_remote = True
    cs.base_path = "/remote"
    for name in ("exec_command", "file_exists", "create_dir", "write_file", "write_file_bytes", "read_file_bytes"):
        setattr(cs, name, AsyncMock(return_value=returns.get(name)))
    return cs


LOCAL = {"_compute_session": None}


class TestWorkspacePath:
    def test_runtime_context_failure_falls_back_to_workspace_manager(self):
        with (
            patch("src.services.agents.runtime_context.get_runtime_context", side_effect=RuntimeError("no ctx")),
            patch("src.services.agents.workspace_manager.get_workspace_path_from_config", return_value="/ws") as getter,
        ):
            assert gh._get_workspace_path({"x": 1}) == "/ws"
        getter.assert_called_once_with({"x": 1})

    def test_remote_session_base_path_wins(self):
        assert gh._get_workspace_path({"_compute_session": _remote(), "workspace_path": "/local"}) == "/remote"


class TestValidateRepoPath:
    def test_no_workspace(self):
        ok, err = gh._validate_repo_path("/a", None)
        assert ok is False
        assert err.startswith("No workspace path configured")

    def test_inside_and_outside(self, tmp_path):
        ws = str(tmp_path)
        assert gh._validate_repo_path(os.path.join(ws, "repos", "r"), ws) == (True, None)
        assert gh._validate_repo_path(ws, ws) == (True, None)
        ok, err = gh._validate_repo_path("/somewhere/else", ws)
        assert ok is False
        assert "outside the workspace directory" in err

    def test_exception(self):
        with patch(f"{MOD}.os.path.realpath", side_effect=ValueError("bad")):
            assert gh._validate_repo_path("/a", "/w") == (False, "Error validating repository path: bad")


class TestValidateInput:
    def test_empty(self):
        assert gh._validate_input("", "branch_name") == {
            "valid": False,
            "error": "Invalid branch_name: must be a non-empty string",
        }

    def test_branch_name_rules(self):
        assert gh._validate_input("feature/x-1", "branch_name") == {"valid": True}
        assert "maximum length" in gh._validate_input("a" * 300, "branch_name")["error"]
        assert gh._validate_input("bad name", "branch_name")["error"] == "Branch name contains invalid characters"
        assert "forbidden characters" in gh._validate_input("a;b", "branch_name")["error"]

    def test_remote_name_rules(self):
        assert gh._validate_input("origin", "remote_name") == {"valid": True}
        assert "maximum length" in gh._validate_input("a" * 101, "remote_name")["error"]
        assert gh._validate_input("bad/remote", "remote_name")["error"] == "Remote name contains invalid characters"

    def test_commit_message_rules(self):
        assert gh._validate_input("fix: thing", "commit_message") == {"valid": True}
        assert "maximum length" in gh._validate_input("a" * 1001, "commit_message")["error"]

    def test_repo_url_rules(self):
        assert gh._validate_input("https://github.com/o/r.git", "repo_url") == {"valid": True}
        assert gh._validate_input("git@github.com:o/r.git", "repo_url") == {"valid": True}
        assert gh._validate_input("http://github.com/o/r", "repo_url")["error"] == "Invalid repository URL format"
        with patch(f"{MOD}.ALLOWED_URL_SCHEMES", {"ssh"}):
            assert gh._validate_input("https://github.com/o/r", "repo_url")["error"] == "URL scheme not allowed: https"

    def test_repo_path_rules(self, tmp_path):
        assert gh._validate_input(str(tmp_path), "repo_path") == {"valid": True}
        missing = str(tmp_path / "nope")
        assert gh._validate_input(missing, "repo_path")["error"] == f"Repository path does not exist: {missing}"


class TestMiscHelpers:
    def test_sanitize_output(self):
        assert gh._sanitize_output("") == ""
        out = gh._sanitize_output("token=abc123 ok\n-----BEGIN RSA PRIVATE KEY-----\nxx\n-----END RSA PRIVATE KEY-----")
        assert "abc123" not in out
        assert "token: [REDACTED]" in out
        assert "[REDACTED SSH KEY]" in out

    def test_convert_https_to_ssh(self):
        assert gh._convert_https_to_ssh("git@github.com:o/r.git") == "git@github.com:o/r.git"
        assert gh._convert_https_to_ssh("https://github.com/o/r.git") == "git@github.com:o/r.git"
        assert gh._convert_https_to_ssh("https:///o/r.git") == "https:///o/r.git"
        with patch(f"{MOD}.urlparse", side_effect=ValueError("bad")):
            assert gh._convert_https_to_ssh("https://github.com/o/r.git") == "https://github.com/o/r.git"

    def test_remote_url_error(self):
        with patch("src.services.security.url_validator.validate_url", return_value=(True, None)) as validate:
            assert gh._remote_url_error("https://github.com/o/r.git") is None
            assert gh._remote_url_error("git@gitlab.com:g/sub/r.git") is None
        assert [c.args[0] for c in validate.call_args_list] == ["https://github.com/", "https://gitlab.com/"]
        with patch("src.services.security.url_validator.validate_url", return_value=(False, "private IP")):
            assert gh._remote_url_error("https://internal.example/o/r") == (
                "Repository host is not allowed: private IP"
            )
        assert gh._remote_url_error("file:///etc/passwd") == "Invalid repository URL format"

    async def test_async_validate_remote_url(self):
        with patch(f"{MOD}._remote_url_error", return_value="nope") as checker:
            assert await gh.async_validate_remote_url("https://x/y/z") == "nope"
        checker.assert_called_once_with("https://x/y/z")


class TestAsyncRouting:
    async def test_run_git_command_requires_remote(self):
        assert await gh.async_run_git_command(["git", "status"], "/w", LOCAL) == {
            "success": False,
            "output": "",
            "error": gh.LOCAL_EXECUTION_ERROR,
            "return_code": -1,
        }

    async def test_run_git_command_remote_is_hardened(self):
        cs = _remote(exec_command={"success": True})
        assert await gh.async_run_git_command(["git", "status"], "/remote/r", {"_compute_session": cs}, timeout=5) == {
            "success": True
        }
        cs.exec_command.assert_awaited_once_with(
            command=["git", *gh.GIT_SAFE_OPTIONS, "status"], cwd="/remote/r", timeout=5
        )

    async def test_path_exists(self, tmp_path):
        cs = _remote(file_exists=True)
        assert await gh.async_path_exists("/remote/x", {"_compute_session": cs}) is True
        assert await gh.async_path_exists(str(tmp_path), LOCAL) is True
        assert await gh.async_path_exists(str(tmp_path / "nope"), LOCAL) is False

    async def test_makedirs(self, tmp_path):
        cs = _remote()
        await gh.async_makedirs("/remote/d", {"_compute_session": cs})
        cs.create_dir.assert_awaited_once_with("/remote/d")
        target = tmp_path / "a" / "b"
        await gh.async_makedirs(str(target), LOCAL)
        assert target.is_dir()

    async def test_rmtree(self, tmp_path):
        cs = _remote()
        await gh.async_rmtree("/remote/d", {"_compute_session": cs})
        cs.exec_command.assert_awaited_once_with(["rm", "-rf", "/remote/d"])
        target = tmp_path / "gone"
        target.mkdir()
        (target / "f.txt").write_text("x")
        await gh.async_rmtree(str(target), LOCAL)
        assert not target.exists()

    async def test_get_repo_size_remote(self):
        cs = _remote(exec_command={"success": True, "output": "42\t/remote/r"})
        assert await gh.async_get_repo_size("/remote/r", {"_compute_session": cs}) == 42.0
        cs.exec_command.assert_awaited_once_with(["du", "-sm", "/remote/r"])
        cs = _remote(exec_command={"success": True, "output": "n/a"})
        assert await gh.async_get_repo_size("/remote/r", {"_compute_session": cs}) == 0.0
        cs = _remote(exec_command={"success": False})
        assert await gh.async_get_repo_size("/remote/r", {"_compute_session": cs}) == 0.0

    async def test_get_repo_size_local(self, tmp_path):
        (tmp_path / "f.bin").write_bytes(b"x" * 1024 * 1024)
        assert await gh.async_get_repo_size(str(tmp_path), LOCAL) == 1.0

    async def test_write_file(self, tmp_path):
        cs = _remote(write_file={"success": True, "remote": True})
        assert await gh.async_write_file("/remote/f", "c", {"_compute_session": cs}) == {
            "success": True,
            "remote": True,
        }
        cs.write_file.assert_awaited_once_with("/remote/f", "c")

        target = tmp_path / "sub" / "f.txt"
        assert await gh.async_write_file(str(target), "hello", LOCAL) == {"success": True}
        assert target.read_text() == "hello"

        result = await gh.async_write_file(str(tmp_path), "x", LOCAL)
        assert result["success"] is False
        assert result["error"]

    async def test_write_file_bytes(self, tmp_path):
        cs = _remote(write_file_bytes={"success": True})
        assert await gh.async_write_file_bytes("/remote/f", b"c", {"_compute_session": cs}) == {"success": True}
        cs.write_file_bytes.assert_awaited_once_with("/remote/f", b"c")

        target = tmp_path / "sub" / "f.bin"
        assert await gh.async_write_file_bytes(str(target), b"\x00\x01", LOCAL) == {"success": True}
        assert target.read_bytes() == b"\x00\x01"

        result = await gh.async_write_file_bytes(str(tmp_path), b"x", LOCAL)
        assert result["success"] is False
        assert result["error"]

    async def test_read_file_bytes(self, tmp_path):
        cs = _remote(read_file_bytes=b"remote")
        assert await gh.async_read_file_bytes("/remote/f", {"_compute_session": cs}) == b"remote"
        target = tmp_path / "f.bin"
        target.write_bytes(b"local")
        assert await gh.async_read_file_bytes(str(target), LOCAL) == b"local"
        assert await gh.async_read_file_bytes(str(tmp_path / "nope"), LOCAL) is None

    async def test_validate_repo_path_remote(self):
        config = {"_compute_session": _remote()}
        assert await gh.async_validate_repo_path("/remote/r", "/remote", config) == (True, None)
        assert await gh.async_validate_repo_path("/remote", "/remote", config) == (True, None)
        ok, err = await gh.async_validate_repo_path("/remote/r", None, config)
        assert (ok, err.startswith("No workspace path configured")) == (False, True)
        assert await gh.async_validate_repo_path("/remote/../etc", "/remote", config) == (
            False,
            "Invalid repository path",
        )
        assert await gh.async_validate_repo_path("/remote/a\nb", "/remote", config) == (
            False,
            "Invalid repository path",
        )
        ok, err = await gh.async_validate_repo_path("/remote2/r", "/remote", config)
        assert ok is False
        assert "outside the workspace directory" in err

    async def test_validate_repo_path_local(self, tmp_path):
        assert await gh.async_validate_repo_path(str(tmp_path / "r"), str(tmp_path), LOCAL) == (True, None)


class TestArgvValidators:
    def test_git_ref_error(self):
        assert gh.git_ref_error("feature/x-1") is None
        assert gh.git_ref_error(None) == "Invalid branch name: must be a non-empty string"
        assert (
            gh.git_ref_error("a" * 256) == f"Invalid branch name: exceeds maximum length ({gh.MAX_BRANCH_NAME_LENGTH})"
        )
        assert gh.git_ref_error("a/.hidden", "source branch") == "Invalid source branch"
        assert gh.git_ref_error("refs/x.lock") == "Invalid branch name"

    def test_git_remote_error(self):
        assert gh.git_remote_error("origin") is None
        assert gh.git_remote_error("") == "Invalid remote name: must be a non-empty string"
        assert gh.git_remote_error("bad/remote") == "Invalid remote name"
        assert gh.git_remote_error("a..b") == "Invalid remote name"

    def test_git_pathspec_error(self):
        assert gh.git_pathspec_error("src/a.py") is None
        assert gh.git_pathspec_error("") == "Invalid file path: must be a non-empty string"
        assert gh.git_pathspec_error("a\x00b") == "Invalid file path"
        assert gh.git_pathspec_error("-rf") == "Invalid file path: must be a relative path inside the repository"
        assert gh.git_pathspec_error("x/.GIT/config") == (
            "Invalid file path: must be a relative path inside the repository"
        )

    def test_harden_git_command(self):
        assert gh.harden_git_command(["ls", "-la"]) == ["ls", "-la"]
        assert gh.harden_git_command([]) == []
        hardened = gh.harden_git_command(["/usr/bin/git", "status"])
        assert hardened == ["/usr/bin/git", *gh.GIT_SAFE_OPTIONS, "status"]
        assert gh.harden_git_command(hardened) == hardened


class TestLocalGitRunner:
    def test_git_env_is_minimal_and_sets_identity(self, monkeypatch):
        monkeypatch.setenv("GIT_AGENT_NAME", "Bot")
        monkeypatch.setenv("GIT_AGENT_EMAIL", "bot@example.com")
        monkeypatch.setenv("GIT_AUTHOR_NAME", "Explicit Author")
        monkeypatch.setenv("SECRET_KEY", "do-not-leak")
        env = gh._git_env()
        assert "SECRET_KEY" not in env
        assert env["GIT_AUTHOR_NAME"] == "Explicit Author"
        assert env["GIT_COMMITTER_NAME"] == "Bot"
        assert env["GIT_COMMITTER_EMAIL"] == "bot@example.com"
        assert env["GIT_TERMINAL_PROMPT"] == "0"
        assert env["GIT_ALLOW_PROTOCOL"] == "https:ssh"
        assert env["GIT_CONFIG_GLOBAL"] == os.devnull

    def test_run_git_command_success_and_failure(self):
        completed = MagicMock(returncode=0, stdout=" out \n", stderr="warn")
        with patch(f"{MOD}.subprocess.run", return_value=completed) as run:
            result = gh._run_git_command(["git", "status"], "/w", timeout=7)
        assert result == {"success": True, "output": "out", "error": "", "return_code": 0}
        assert run.call_args.args[0] == ["git", *gh.GIT_SAFE_OPTIONS, "status"]
        assert run.call_args.kwargs["cwd"] == "/w"
        assert run.call_args.kwargs["timeout"] == 7
        assert run.call_args.kwargs["env"]["GIT_TERMINAL_PROMPT"] == "0"

        completed = MagicMock(returncode=128, stdout="", stderr=" fatal: nope \n")
        with patch(f"{MOD}.subprocess.run", return_value=completed):
            result = gh._run_git_command(["git", "status"])
        assert result == {"success": False, "output": "", "error": "fatal: nope", "return_code": 128}

    def test_run_git_command_timeout_and_exception(self):
        with patch(f"{MOD}.subprocess.run", side_effect=gh.subprocess.TimeoutExpired(cmd="git", timeout=3)):
            result = gh._run_git_command(["git", "fetch"], timeout=3)
        assert result == {
            "success": False,
            "output": "",
            "error": "Command timed out after 3 seconds",
            "return_code": -1,
        }
        with patch(f"{MOD}.subprocess.run", side_effect=FileNotFoundError("git missing")):
            result = gh._run_git_command(["git", "fetch"])
        assert result == {"success": False, "output": "", "error": "git missing", "return_code": -1}
