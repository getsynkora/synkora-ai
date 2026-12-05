"""Coverage tests for speckit_tools.py validation and GitHub error branches."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.internal_tools import speckit_tools as sk

MOD = "src.services.agents.internal_tools.speckit_tools"
S3_KEY = "speckit/tenant-abc/FEAT-0001/spec.md"


def _resp(status, payload=None, text=""):
    resp = MagicMock(status_code=status, text=text)
    resp.json.return_value = payload or {}
    return resp


def _client(get=None, post=None, put=None):
    client = MagicMock()
    client.get = AsyncMock(side_effect=get or [])
    client.post = AsyncMock(side_effect=post or [])
    client.put = AsyncMock(side_effect=put or [])
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=client)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return ctx, client


@pytest.fixture
def s3():
    storage = MagicMock()
    storage.download_file.return_value = b"# spec"
    storage.generate_presigned_url.return_value = "https://signed"
    with patch(f"{MOD}.get_s3_storage", return_value=storage):
        yield storage


@pytest.fixture
def token():
    with patch(f"{MOD}.get_github_token_from_context", AsyncMock(return_value="gh-token")) as mock:
        yield mock


async def _commit(ctx, **kwargs):
    with patch(f"{MOD}.httpx.AsyncClient", return_value=ctx):
        return await sk.internal_speckit_commit(filename="spec.md", s3_key=S3_KEY, repo="acme/proj", **kwargs)


class TestValidation:
    async def test_feature_id_required(self):
        assert await sk.internal_speckit_specify("  ", "content") == {"error": "feature_id is required"}
        assert await sk.internal_speckit_plan("", "content") == {"error": "feature_id is required"}
        assert await sk.internal_speckit_tasks("", "content") == {"error": "feature_id is required"}

    async def test_plan_storage_failure_returns_content(self):
        with patch(f"{MOD}._upload_markdown", AsyncMock(side_effect=RuntimeError("s3 down"))):
            result = await sk.internal_speckit_plan("FEAT-1", "plan body")
        assert result == {
            "filename": "plan.md",
            "feature_id": "FEAT-1",
            "content": "plan body",
            "storage_error": True,
            "storage_error_message": "s3 down",
        }

    async def test_tasks_storage_failure_returns_content(self):
        with patch(f"{MOD}._upload_markdown", AsyncMock(side_effect=RuntimeError("s3 down"))) as upload:
            result = await sk.internal_speckit_tasks("FEAT-1", "tasks body")
        assert result["storage_error"] is True
        assert result["filename"] == "tasks.md"
        assert result["content"] == "tasks body"
        upload.assert_awaited_once_with("unknown", "FEAT-1", "tasks.md", "tasks body")

    async def test_commit_requires_filename_and_key(self):
        assert await sk.internal_speckit_commit("", S3_KEY, "a/b") == {"error": "filename is required"}
        assert await sk.internal_speckit_commit("spec.md", " ", "a/b") == {"error": "s3_key is required"}


class TestCommitBranches:
    async def test_repo_lookup_failure(self, s3, token):
        ctx, _ = _client(get=[_resp(404), _resp(403, text="forbidden")])
        assert await _commit(ctx) == {"error": "GitHub repo not found or no access: forbidden"}

    async def test_default_branch_sha_failure(self, s3, token):
        ctx, client = _client(get=[_resp(404), _resp(200, {"default_branch": "develop"}), _resp(500, text="oops")])
        assert await _commit(ctx) == {"error": "Could not get SHA for default branch: oops"}
        assert client.get.await_args_list[2].args[0].endswith("/git/ref/heads/develop")

    async def test_branch_creation_failure(self, s3, token):
        ctx, client = _client(
            get=[_resp(404), _resp(200, {}), _resp(200, {"object": {"sha": "abc"}})],
            post=[_resp(422, text="exists")],
        )
        assert await _commit(ctx, branch="specs") == {"error": "Failed to create branch 'specs': exists"}
        assert client.post.await_args.kwargs["json"] == {"ref": "refs/heads/specs", "sha": "abc"}

    async def test_branch_check_error(self, s3, token):
        ctx, _ = _client(get=[_resp(500, text="server error")])
        assert await _commit(ctx) == {"error": "GitHub API error checking branch: server error"}

    async def test_updates_existing_file_with_sha(self, s3, token):
        ctx, client = _client(
            get=[_resp(200), _resp(200, {"sha": "old-sha"})],
            put=[_resp(200, {"commit": {"html_url": "c"}, "content": {"html_url": "f"}})],
        )
        result = await _commit(ctx, path="/docs/specs/")
        assert result["commit_url"] == "c"
        assert result["file_url"] == "f"
        assert result["s3_url"] == "https://signed"
        assert client.put.await_args.kwargs["json"]["sha"] == "old-sha"
        assert client.put.await_args.args[0].endswith("/contents/docs/specs/spec.md")

    async def test_commit_put_failure(self, s3, token):
        ctx, _ = _client(get=[_resp(200), _resp(404)], put=[_resp(409, text="conflict")])
        assert await _commit(ctx) == {"error": "GitHub commit failed: conflict"}

    async def test_presign_failure_is_non_fatal(self, s3, token):
        s3.generate_presigned_url.side_effect = RuntimeError("no presign")
        ctx, client = _client(get=[_resp(200), _resp(404)], put=[_resp(201, {})])
        result = await _commit(ctx)
        assert result["s3_url"] is None
        assert result["commit_url"] == ""
        assert "sha" not in client.put.await_args.kwargs["json"]
        assert client.put.await_args.args[0].endswith("/contents/specs/FEAT-0001/spec.md")
