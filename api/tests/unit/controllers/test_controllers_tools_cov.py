"""Additional coverage tests for the tool configuration controller."""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import src.controllers.tools as tools_mod
from src.controllers.tools import _mask_value, _test_gmail, _update_env_file, router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.services.auth_service import AuthService


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(AuthService, "check_permission", AsyncMock(return_value=True))
    app = FastAPI()
    app.include_router(router)

    async def _db():
        yield AsyncMock()

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: uuid.uuid4()
    # These routes change process-wide settings, so the caller is a platform administrator.
    app.dependency_overrides[get_current_account] = lambda: MagicMock(id=uuid.uuid4(), is_platform_admin=True)
    return TestClient(app)


class TestEndpoints:
    def test_get_config_failure_is_500(self, client):
        with patch.object(tools_mod, "_mask_value", side_effect=RuntimeError("boom")):
            response = client.get("/tools/config")

        assert response.status_code == 500
        assert response.json()["detail"] == "Internal server error"

    def test_save_rejects_keys_outside_the_whitelist(self, client, monkeypatch):
        monkeypatch.delenv("DATABASE_URL", raising=False)
        with patch.object(tools_mod, "_update_env_file") as update:
            response = client.post(
                "/tools/config", json={"tool": "web_search", "config": {"DATABASE_URL": "postgres://evil"}}
            )

        assert response.status_code == 400
        assert response.json()["detail"] == "Configuration key 'DATABASE_URL' is not allowed"
        update.assert_not_called()
        assert "DATABASE_URL" not in tools_mod.os.environ

    def test_save_sets_only_non_empty_values(self, client, monkeypatch):
        monkeypatch.setenv("GITHUB_TOKEN", "old-token")
        monkeypatch.delenv("SERPAPI_KEY", raising=False)
        with patch.object(tools_mod, "_update_env_file") as update:
            response = client.post(
                "/tools/config", json={"tool": "github", "config": {"GITHUB_TOKEN": "", "SERPAPI_KEY": "serp-1"}}
            )

        assert response.status_code == 200
        assert tools_mod.os.environ["GITHUB_TOKEN"] == "old-token"
        assert tools_mod.os.environ["SERPAPI_KEY"] == "serp-1"
        path, config = update.call_args.args
        assert path.endswith(".env")
        assert config == {"GITHUB_TOKEN": "", "SERPAPI_KEY": "serp-1"}

    def test_save_failure_is_500(self, client, monkeypatch):
        monkeypatch.delenv("YOUTUBE_API_KEY", raising=False)
        with patch.object(tools_mod, "_update_env_file", side_effect=OSError("read-only file system")):
            response = client.post("/tools/config", json={"tool": "youtube", "config": {"YOUTUBE_API_KEY": "yt-1"}})

        assert response.status_code == 500
        assert response.json()["detail"] == "Internal server error"

    def test_test_endpoint_reports_a_crash_and_restores_the_environment(self, client, monkeypatch):
        monkeypatch.setenv("SERPAPI_KEY", "original")
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        seen = {}

        async def _crash():
            seen["SERPAPI_KEY"] = tools_mod.os.environ.get("SERPAPI_KEY")
            seen["GITHUB_TOKEN"] = tools_mod.os.environ.get("GITHUB_TOKEN")
            raise RuntimeError("search exploded")

        with patch.object(tools_mod, "_test_web_search", _crash):
            response = client.post("/tools/test/web_search", json={"SERPAPI_KEY": "candidate", "GITHUB_TOKEN": "tmp"})

        assert response.status_code == 200
        assert response.json() == {"success": False, "error": "search exploded"}
        assert seen == {"SERPAPI_KEY": "candidate", "GITHUB_TOKEN": "tmp"}  # the candidate values were in effect
        assert tools_mod.os.environ["SERPAPI_KEY"] == "original"
        assert "GITHUB_TOKEN" not in tools_mod.os.environ


class TestMaskValue:
    @pytest.mark.parametrize(
        ("value", "masked"),
        [("", ""), ("abc", "***"), ("12345678", "********"), ("abcd12345wxyz", "abcd*****wxyz")],
    )
    def test_mask(self, value, masked):
        assert _mask_value(value) == masked


class TestUpdateEnvFile:
    def test_updates_existing_keys_and_appends_new_ones(self, tmp_path):
        env = tmp_path / ".env"
        env.write_text("# comment\nSERPAPI_KEY=old\nOTHER=keep\n\n")

        _update_env_file(str(env), {"SERPAPI_KEY": "new", "GITHUB_TOKEN": "gh", "YOUTUBE_API_KEY": ""})

        assert env.read_text() == "# comment\nSERPAPI_KEY=new\nOTHER=keep\n\nGITHUB_TOKEN=gh\n"

    def test_creates_the_file_when_missing(self, tmp_path):
        env = tmp_path / "new.env"

        _update_env_file(str(env), {"SERPAPI_KEY": "k"})

        assert env.read_text() == "SERPAPI_KEY=k\n"

    def test_write_failure_is_raised(self, tmp_path):
        with pytest.raises(OSError):
            _update_env_file(str(tmp_path), {"SERPAPI_KEY": "k"})  # a directory, not a file


TOOL_TESTS = [
    ("_test_web_search", "web_search", {"query": "test", "num_results": 1}, "Web search is working correctly"),
    ("_test_github", "github_search_repos", {"query": "python", "limit": 1}, "GitHub integration is working correctly"),
    (
        "_test_youtube",
        "youtube_search",
        {"query": "test", "max_results": 1},
        "YouTube integration is working correctly",
    ),
]


class TestToolChecks:
    @pytest.fixture
    def execute(self, monkeypatch):
        mock = AsyncMock(return_value={"results": []})
        monkeypatch.setattr(tools_mod.tool_registry, "execute_tool", mock)
        return mock

    @pytest.mark.parametrize(("func", "tool", "args", "message"), TOOL_TESTS)
    async def test_success(self, execute, func, tool, args, message):
        result = await getattr(tools_mod, func)()

        assert result == {"success": True, "message": message}
        execute.assert_awaited_once_with(tool, args)

    @pytest.mark.parametrize(("func", "tool", "args", "message"), TOOL_TESTS)
    async def test_tool_error_is_reported(self, execute, func, tool, args, message):
        execute.return_value = {"error": "invalid API key"}

        assert await getattr(tools_mod, func)() == {"success": False, "error": "invalid API key"}

    @pytest.mark.parametrize(("func", "tool", "args", "message"), TOOL_TESTS)
    async def test_exception_is_reported(self, execute, func, tool, args, message):
        execute.side_effect = RuntimeError("network down")

        assert await getattr(tools_mod, func)() == {"success": False, "error": "network down"}


class TestGmailCheck:
    async def test_path_not_set(self, monkeypatch):
        monkeypatch.delenv("GMAIL_CREDENTIALS_PATH", raising=False)

        assert await _test_gmail() == {"success": False, "error": "GMAIL_CREDENTIALS_PATH not set"}

    async def test_file_missing(self, monkeypatch, tmp_path):
        missing = str(tmp_path / "creds.json")
        monkeypatch.setenv("GMAIL_CREDENTIALS_PATH", missing)

        # The path is not echoed back: the reply must not confirm which files exist on the host.
        assert await _test_gmail() == {"success": False, "error": "Credentials file not found"}

    async def test_file_found(self, monkeypatch, tmp_path):
        creds = tmp_path / "creds.json"
        creds.write_text("{}")
        monkeypatch.setenv("GMAIL_CREDENTIALS_PATH", str(creds))

        assert await _test_gmail() == {"success": True, "message": "Gmail credentials file found"}

    async def test_unexpected_error_is_reported(self, monkeypatch):
        monkeypatch.setenv("GMAIL_CREDENTIALS_PATH", "/some/path")
        monkeypatch.setattr(tools_mod.os.path, "exists", MagicMock(side_effect=PermissionError("denied")))

        assert await _test_gmail() == {"success": False, "error": "denied"}
