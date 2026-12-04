"""Coverage tests for pr_review_tools.py."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from src.services.agents.internal_tools import pr_review_tools as mod


class TestGetGithubToken:
    async def test_uses_tool_name_from_config(self, monkeypatch):
        getter = AsyncMock(return_value="ghp_x")
        monkeypatch.setattr(
            "src.services.agents.internal_tools.github_auth_helper.get_github_token_from_context", getter
        )
        ctx = {"k": "v"}
        token = await mod._get_github_token(ctx, {"_tool_name": "internal_post_pr_review"}, owner="o", repo="r")
        assert token == "ghp_x"
        getter.assert_awaited_once_with(ctx, tool_name="internal_post_pr_review", owner="o", repo="r")

    async def test_fallback_tool_name_and_missing_token(self, monkeypatch):
        getter = AsyncMock(return_value=None)
        monkeypatch.setattr(
            "src.services.agents.internal_tools.github_auth_helper.get_github_token_from_context", getter
        )
        with pytest.raises(ValueError, match="GitHub token not found"):
            await mod._get_github_token({}, None)
        assert getter.await_args.kwargs["tool_name"] == "pr_review_tools"


class TestMakeGithubRequest:
    async def test_sends_authenticated_request(self, monkeypatch):
        response = MagicMock()
        response.json.return_value = {"ok": 1}
        client = MagicMock()
        client.request = AsyncMock(return_value=response)
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=client)
        cm.__aexit__ = AsyncMock(return_value=False)
        monkeypatch.setattr(mod.httpx, "AsyncClient", MagicMock(return_value=cm))

        result = await mod._make_github_request("POST", "/repos/o/r", "tok", params={"a": 1}, json_data={"b": 2})

        assert result == {"ok": 1}
        response.raise_for_status.assert_called_once()
        kwargs = client.request.await_args.kwargs
        assert kwargs["method"] == "POST"
        assert kwargs["url"] == "https://api.github.com/repos/o/r"
        assert kwargs["headers"]["Authorization"] == "Bearer tok"
        assert kwargs["params"] == {"a": 1}
        assert kwargs["json"] == {"b": 2}

    async def test_http_error_propagates(self, monkeypatch):
        response = MagicMock()
        response.raise_for_status.side_effect = httpx.HTTPStatusError("403", request=MagicMock(), response=MagicMock())
        client = MagicMock()
        client.request = AsyncMock(return_value=response)
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=client)
        cm.__aexit__ = AsyncMock(return_value=False)
        monkeypatch.setattr(mod.httpx, "AsyncClient", MagicMock(return_value=cm))
        with pytest.raises(httpx.HTTPStatusError):
            await mod._make_github_request("GET", "/x", "tok")


class TestGetTypesafeClient:
    async def test_no_runtime_context(self):
        assert await mod._get_typesafe_client(None) is None

    async def test_no_credentials(self, monkeypatch):
        resolver = MagicMock()
        resolver.get_typesafe_credentials = AsyncMock(return_value=None)
        monkeypatch.setattr("src.services.agents.credential_resolver.CredentialResolver", lambda ctx: resolver)
        assert await mod._get_typesafe_client(object()) is None

    async def test_builds_client(self, monkeypatch):
        resolver = MagicMock()
        resolver.get_typesafe_credentials = AsyncMock(return_value={"api_key": "k"})
        monkeypatch.setattr("src.services.agents.credential_resolver.CredentialResolver", lambda ctx: resolver)
        maker = MagicMock(return_value="CLIENT")
        monkeypatch.setattr("src.core.typesafe_client.make_typesafe_client", maker)
        assert await mod._get_typesafe_client(object()) == "CLIENT"
        maker.assert_called_once_with({"api_key": "k"})

    async def test_error_returns_none(self, monkeypatch):
        resolver = MagicMock()
        resolver.get_typesafe_credentials = AsyncMock(side_effect=RuntimeError("db"))
        monkeypatch.setattr("src.services.agents.credential_resolver.CredentialResolver", lambda ctx: resolver)
        assert await mod._get_typesafe_client(object()) is None


class TestErrorPaths:
    async def test_get_pr_diff_error(self, monkeypatch):
        monkeypatch.setattr(mod, "_get_github_token", AsyncMock(side_effect=ValueError("no token")))
        result = await mod.internal_get_pr_diff("o", "r", 1)
        assert result == {"success": False, "error": "no token"}

    async def test_post_review_error(self, monkeypatch):
        monkeypatch.setattr(mod, "_get_github_token", AsyncMock(side_effect=ValueError("no token")))
        result = await mod.internal_post_pr_review("o", "r", 1, "body")
        assert result == {"success": False, "error": "no token"}

    async def test_analyze_security_propagates_details_failure(self, monkeypatch):
        failure = {"success": False, "error": "nope"}
        monkeypatch.setattr(mod, "internal_get_pr_details", AsyncMock(return_value=failure))
        assert await mod.internal_analyze_pr_security("o", "r", 1) == failure

    async def test_analyze_security_exception(self, monkeypatch):
        monkeypatch.setattr(mod, "internal_get_pr_details", AsyncMock(side_effect=RuntimeError("kaboom")))
        result = await mod.internal_analyze_pr_security("o", "r", 1)
        assert result == {"success": False, "error": "kaboom"}


REVIEW = {"id": 9, "html_url": "https://gh/r/9", "state": "COMMENTED", "submitted_at": "2025-01-01T00:00:00Z"}


class TestPostReviewComments:
    @pytest.fixture(autouse=True)
    def _token(self, monkeypatch):
        monkeypatch.setattr(mod, "_get_github_token", AsyncMock(return_value="tok"))

    async def test_auto_fetches_commit_id(self, monkeypatch):
        request = AsyncMock(side_effect=[{"head": {"sha": "abc"}}, REVIEW])
        monkeypatch.setattr(mod, "_make_github_request", request)
        comments = [{"path": "a.py", "line": 1, "body": "nit"}]
        result = await mod.internal_post_pr_review("o", "r", 5, "body", review_comments=comments)
        assert result == {
            "success": True,
            "review_id": 9,
            "html_url": "https://gh/r/9",
            "state": "COMMENTED",
            "submitted_at": "2025-01-01T00:00:00Z",
        }
        assert request.await_args_list[0].args[:2] == ("GET", "/repos/o/r/pulls/5")
        posted = request.await_args_list[1].kwargs["json_data"]
        assert posted == {"body": "body", "event": "COMMENT", "commit_id": "abc", "comments": comments}

    async def test_commit_fetch_failure_drops_inline_comments(self, monkeypatch):
        request = AsyncMock(side_effect=[RuntimeError("404"), REVIEW])
        monkeypatch.setattr(mod, "_make_github_request", request)
        result = await mod.internal_post_pr_review(
            "o", "r", 5, "body", review_event="APPROVE", review_comments=[{"path": "a.py", "line": 1, "body": "x"}]
        )
        assert result["success"] is True
        assert request.await_args_list[1].kwargs["json_data"] == {"body": "body", "event": "APPROVE"}

    async def test_commit_id_without_comments(self, monkeypatch):
        request = AsyncMock(return_value=REVIEW)
        monkeypatch.setattr(mod, "_make_github_request", request)
        await mod.internal_post_pr_review("o", "r", 5, "body", commit_id="sha1")
        assert request.await_args.kwargs["json_data"] == {"body": "body", "event": "COMMENT", "commit_id": "sha1"}

    async def test_invalid_event(self):
        result = await mod.internal_post_pr_review("o", "r", 5, "body", review_event="LGTM")
        assert result["success"] is False
        assert "Invalid review_event" in result["error"]


class TestGetFileContentLocal:
    @pytest.fixture(autouse=True)
    def _no_compute(self, monkeypatch):
        self.get_cs = AsyncMock(return_value=None)
        monkeypatch.setattr("src.services.compute.resolver.get_compute_session_from_config", self.get_cs)

    async def test_reads_file(self, tmp_path):
        (tmp_path / "a.txt").write_text("hello")
        result = await mod.internal_get_file_content("o", "r", "a.txt", repo_path=str(tmp_path))
        assert result == {"success": True, "type": "file", "content": "hello", "path": "a.txt", "size": 5}

    async def test_lists_directory_dirs_first(self, tmp_path):
        (tmp_path / "pkg" / "sub").mkdir(parents=True)
        (tmp_path / "pkg" / "b.py").write_text("xx")
        (tmp_path / "pkg" / "a.py").write_text("x")
        result = await mod.internal_get_file_content("o", "r", "pkg", repo_path=str(tmp_path))
        assert result["success"] is True
        assert result["type"] == "directory"
        assert result["contents"] == [
            {"name": "sub", "type": "dir", "path": "pkg/sub", "size": 0},
            {"name": "a.py", "type": "file", "path": "pkg/a.py", "size": 1},
            {"name": "b.py", "type": "file", "path": "pkg/b.py", "size": 2},
        ]

    async def test_path_traversal_blocked(self, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        (tmp_path / "secret.txt").write_text("s")
        result = await mod.internal_get_file_content("o", "r", "../secret.txt", repo_path=str(repo))
        assert result == {"success": False, "error": "Path '../secret.txt' is outside the repository directory"}

    async def test_not_found(self, tmp_path):
        result = await mod.internal_get_file_content("o", "r", "missing.py", repo_path=str(tmp_path))
        assert result == {"success": False, "error": "Path 'missing.py' not found in repository"}

    async def test_too_large(self, tmp_path, monkeypatch):
        (tmp_path / "big.bin").write_text("x")
        monkeypatch.setattr("os.path.getsize", lambda p: 6 * 1024 * 1024)
        result = await mod.internal_get_file_content("o", "r", "big.bin", repo_path=str(tmp_path))
        assert result == {"success": False, "error": "File 'big.bin' is too large (6144KB) to read"}

    async def test_exception(self, tmp_path):
        self.get_cs.side_effect = RuntimeError("resolver down")
        result = await mod.internal_get_file_content("o", "r", "a.txt", repo_path=str(tmp_path))
        assert result == {"success": False, "error": "resolver down"}


class TestGetFileContentRemote:
    def _session(self, monkeypatch, list_result, read_result=None):
        cs = SimpleNamespace(
            is_remote=True,
            list_dir=AsyncMock(return_value=list_result),
            read_file=AsyncMock(return_value=read_result),
        )
        monkeypatch.setattr("src.services.compute.resolver.get_compute_session_from_config", AsyncMock(return_value=cs))
        return cs

    async def test_directory(self, monkeypatch):
        entries = [
            {"name": "z.py", "size": 3},
            {"name": "src", "is_dir": True},
            {"name": "a.py", "size": 7},
        ]
        cs = self._session(monkeypatch, {"success": True, "entries": entries})
        result = await mod.internal_get_file_content("o", "r", "lib", repo_path="/work/repo")
        assert result == {
            "success": True,
            "type": "directory",
            "path": "lib",
            "contents": [
                {"name": "src", "type": "dir", "path": "lib/src", "size": 0},
                {"name": "a.py", "type": "file", "path": "lib/a.py", "size": 7},
                {"name": "z.py", "type": "file", "path": "lib/z.py", "size": 3},
            ],
        }
        cs.list_dir.assert_awaited_once_with("/work/repo/lib")

    async def test_file(self, monkeypatch):
        cs = self._session(monkeypatch, {"success": False}, {"success": True, "content": "abc"})
        result = await mod.internal_get_file_content("o", "r", "f.py", repo_path="/work/repo")
        assert result == {"success": True, "type": "file", "content": "abc", "path": "f.py", "size": 3}
        cs.read_file.assert_awaited_once_with("/work/repo/f.py", max_lines=10000)

    async def test_not_found(self, monkeypatch):
        self._session(monkeypatch, {"success": False}, {"success": False})
        result = await mod.internal_get_file_content("o", "r", "f.py", repo_path="/work/repo")
        assert result == {"success": False, "error": "Path 'f.py' not found in repository"}

    async def test_absolute_path_outside_repo(self, monkeypatch):
        cs = self._session(monkeypatch, {"success": True})
        result = await mod.internal_get_file_content("o", "r", "/etc/passwd", repo_path="/work/repo")
        assert result == {"success": False, "error": "Path '/etc/passwd' is outside the repository directory"}
        cs.list_dir.assert_not_awaited()


class TestGetFileContentGithub:
    @pytest.fixture(autouse=True)
    def _token(self, monkeypatch):
        monkeypatch.setattr(mod, "_get_github_token", AsyncMock(return_value="tok"))

    async def test_directory_listing(self, monkeypatch):
        listing = [
            {"name": "a.py", "type": "file", "path": "src/a.py", "size": 4},
            {"name": "sub", "type": "dir", "path": "src/sub"},
        ]
        request = AsyncMock(return_value=listing)
        monkeypatch.setattr(mod, "_make_github_request", request)
        result = await mod.internal_get_file_content("o", "r", "src", ref="dev")
        assert result == {
            "success": True,
            "type": "directory",
            "path": "src",
            "contents": [
                {"name": "a.py", "type": "file", "path": "src/a.py", "size": 4},
                {"name": "sub", "type": "dir", "path": "src/sub", "size": 0},
            ],
        }
        assert request.await_args.kwargs["params"] == {"ref": "dev"}

    @pytest.mark.parametrize("message", ["404 Not Found", "500 Server Error"])
    async def test_api_error(self, monkeypatch, message):
        monkeypatch.setattr(mod, "_make_github_request", AsyncMock(side_effect=RuntimeError(message)))
        result = await mod.internal_get_file_content("o", "r", "nope.py")
        assert result == {"success": False, "error": message}
