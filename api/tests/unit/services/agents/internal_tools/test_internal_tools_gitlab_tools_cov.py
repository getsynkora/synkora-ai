"""Coverage tests for gitlab_tools (validation, error and less common success paths)."""

import base64
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.internal_tools import gitlab_tools as mod

CTX = {"tenant_id": "t"}
CREDS = {"access_token": "tok", "base_url": "https://gitlab.com"}
MR_REQUIRED = "project_id and merge_request_iid are required"
ISSUE_REQUIRED = "project_id and issue_iid are required"

# (function, valid kwargs)
API_TOOLS = [
    (mod.internal_gitlab_get_user, {}),
    (mod.internal_gitlab_list_projects, {}),
    (mod.internal_gitlab_get_project, {"project_id": "g/p"}),
    (
        mod.internal_gitlab_create_merge_request,
        {"project_id": "g/p", "source_branch": "f", "target_branch": "main", "title": "T"},
    ),
    (mod.internal_gitlab_list_merge_requests, {"project_id": "g/p"}),
    (mod.internal_gitlab_get_merge_request, {"project_id": "g/p", "merge_request_iid": 1}),
    (mod.internal_gitlab_list_issues, {"project_id": "g/p"}),
    (mod.internal_gitlab_create_issue, {"project_id": "g/p", "title": "T"}),
    (mod.internal_gitlab_list_branches, {"project_id": "g/p"}),
    (mod.internal_gitlab_create_branch, {"project_id": "g/p", "branch_name": "b"}),
    (
        mod.internal_gitlab_create_file,
        {"project_id": "g/p", "file_path": "a/b.py", "content": "x", "commit_message": "m"},
    ),
    (
        mod.internal_gitlab_update_file,
        {"project_id": "g/p", "file_path": "a/b.py", "content": "x", "commit_message": "m"},
    ),
    (mod.internal_gitlab_delete_file, {"project_id": "g/p", "file_path": "a/b.py", "commit_message": "m"}),
    (mod.internal_gitlab_get_file, {"project_id": "g/p", "file_path": "a/b.py"}),
    (mod.internal_gitlab_post_mr_comment, {"project_id": "g/p", "merge_request_iid": 1, "body": "hi"}),
    (mod.internal_gitlab_post_issue_comment, {"project_id": "g/p", "issue_iid": 2, "body": "hi"}),
    (
        mod.internal_gitlab_update_note,
        {"project_id": "g/p", "noteable_type": "issues", "noteable_iid": 2, "note_id": 9, "body": "hi"},
    ),
    (mod.internal_gitlab_list_mr_comments, {"project_id": "g/p", "merge_request_iid": 1}),
    (mod.internal_gitlab_list_issue_comments, {"project_id": "g/p", "issue_iid": 2}),
    (mod.internal_gitlab_merge_mr, {"project_id": "g/p", "merge_request_iid": 1}),
    (mod.internal_gitlab_close_mr, {"project_id": "g/p", "merge_request_iid": 1}),
    (mod.internal_gitlab_reopen_mr, {"project_id": "g/p", "merge_request_iid": 1}),
    (mod.internal_gitlab_approve_mr, {"project_id": "g/p", "merge_request_iid": 1}),
    (mod.internal_gitlab_unapprove_mr, {"project_id": "g/p", "merge_request_iid": 1}),
    (mod.internal_gitlab_update_mr, {"project_id": "g/p", "merge_request_iid": 1, "title": "T"}),
    (mod.internal_gitlab_get_issue, {"project_id": "g/p", "issue_iid": 2}),
    (mod.internal_gitlab_update_issue, {"project_id": "g/p", "issue_iid": 2, "title": "T"}),
    (mod.internal_gitlab_close_issue, {"project_id": "g/p", "issue_iid": 2}),
    (mod.internal_gitlab_reopen_issue, {"project_id": "g/p", "issue_iid": 2}),
    (mod.internal_gitlab_search_users, {"project_id": "g/p", "search": "al"}),
    (mod.internal_gitlab_get_mr_diff, {"project_id": "g/p", "merge_request_iid": 1}),
]
IDS = [f.__name__ for f, _ in API_TOOLS]

# (function, invalid kwargs, expected error)
VALIDATION_CASES = [
    (mod.internal_gitlab_get_project, {"project_id": ""}, "Project ID is required"),
    (
        mod.internal_gitlab_create_merge_request,
        {"project_id": "g/p", "source_branch": "", "target_branch": "main", "title": "T"},
        "project_id, source_branch, target_branch, and title are required",
    ),
    (mod.internal_gitlab_list_merge_requests, {"project_id": ""}, "Project ID is required"),
    (mod.internal_gitlab_get_merge_request, {"project_id": "g/p", "merge_request_iid": 0}, MR_REQUIRED),
    (mod.internal_gitlab_list_issues, {"project_id": ""}, "Project ID is required"),
    (mod.internal_gitlab_create_issue, {"project_id": "g/p", "title": ""}, "project_id and title are required"),
    (mod.internal_gitlab_list_branches, {"project_id": ""}, "Project ID is required"),
    (
        mod.internal_gitlab_create_branch,
        {"project_id": "g/p", "branch_name": ""},
        "project_id and branch_name are required",
    ),
    (
        mod.internal_gitlab_create_file,
        {"project_id": "g/p", "file_path": "a", "content": "", "commit_message": "m"},
        "project_id, file_path, content, and commit_message are required",
    ),
    (
        mod.internal_gitlab_update_file,
        {"project_id": "g/p", "file_path": "", "content": "x", "commit_message": "m"},
        "project_id, file_path, content, and commit_message are required",
    ),
    (
        mod.internal_gitlab_delete_file,
        {"project_id": "g/p", "file_path": "a", "commit_message": ""},
        "project_id, file_path, and commit_message are required",
    ),
    (mod.internal_gitlab_get_file, {"project_id": "g/p", "file_path": ""}, "project_id and file_path are required"),
    (
        mod.internal_gitlab_post_mr_comment,
        {"project_id": "g/p", "merge_request_iid": 1, "body": ""},
        "project_id, merge_request_iid, and body are required",
    ),
    (
        mod.internal_gitlab_post_issue_comment,
        {"project_id": "g/p", "issue_iid": 0, "body": "hi"},
        "project_id, issue_iid, and body are required",
    ),
    (
        mod.internal_gitlab_update_note,
        {"project_id": "g/p", "noteable_type": "snippets", "noteable_iid": 2, "note_id": 9, "body": "hi"},
        "noteable_type must be 'merge_requests' or 'issues'",
    ),
    (mod.internal_gitlab_list_mr_comments, {"project_id": "", "merge_request_iid": 1}, MR_REQUIRED),
    (mod.internal_gitlab_list_issue_comments, {"project_id": "g/p", "issue_iid": 0}, ISSUE_REQUIRED),
    (mod.internal_gitlab_merge_mr, {"project_id": "", "merge_request_iid": 1}, MR_REQUIRED),
    (mod.internal_gitlab_close_mr, {"project_id": "g/p", "merge_request_iid": 0}, MR_REQUIRED),
    (mod.internal_gitlab_reopen_mr, {"project_id": "g/p", "merge_request_iid": 0}, MR_REQUIRED),
    (mod.internal_gitlab_approve_mr, {"project_id": "", "merge_request_iid": 1}, MR_REQUIRED),
    (mod.internal_gitlab_unapprove_mr, {"project_id": "", "merge_request_iid": 1}, MR_REQUIRED),
    (mod.internal_gitlab_update_mr, {"project_id": "", "merge_request_iid": 1, "title": "T"}, MR_REQUIRED),
    (mod.internal_gitlab_get_issue, {"project_id": "g/p", "issue_iid": 0}, ISSUE_REQUIRED),
    (mod.internal_gitlab_update_issue, {"project_id": "", "issue_iid": 2, "title": "T"}, ISSUE_REQUIRED),
    (mod.internal_gitlab_search_users, {"project_id": "g/p", "search": ""}, "project_id and search are required"),
    (mod.internal_gitlab_get_mr_diff, {"project_id": "", "merge_request_iid": 1}, MR_REQUIRED),
]


@pytest.fixture
def creds():
    with patch.object(mod, "_get_gitlab_credentials", AsyncMock(return_value=dict(CREDS))) as m:
        yield m


@pytest.fixture
def request_mock():
    with patch.object(mod, "_make_gitlab_request", AsyncMock(return_value={})) as m:
        yield m


@pytest.mark.parametrize(("func", "kwargs"), API_TOOLS, ids=IDS)
async def test_runtime_context_required(func, kwargs, creds, request_mock):
    result = await func(**kwargs, runtime_context=None)
    assert result == {"success": False, "error": "Runtime context is required"}
    creds.assert_not_awaited()
    request_mock.assert_not_awaited()


@pytest.mark.parametrize(("func", "kwargs", "error"), VALIDATION_CASES, ids=[c[0].__name__ for c in VALIDATION_CASES])
async def test_required_arguments_validated(func, kwargs, error, creds, request_mock):
    result = await func(**kwargs, runtime_context=CTX)
    assert result == {"success": False, "error": error}
    request_mock.assert_not_awaited()


@pytest.mark.parametrize(("func", "kwargs"), API_TOOLS, ids=IDS)
async def test_credential_failure_is_reported(func, kwargs, request_mock):
    with patch.object(mod, "_get_gitlab_credentials", AsyncMock(side_effect=ValueError("No GitLab access token"))):
        result = await func(**kwargs, runtime_context=CTX)
    assert result == {"success": False, "error": "No GitLab access token"}
    request_mock.assert_not_awaited()


@pytest.mark.parametrize(("func", "kwargs"), API_TOOLS, ids=IDS)
async def test_tool_name_from_config_used_for_credentials(func, kwargs, creds, request_mock):
    # request returns an unusable payload for some tools; only the credential lookup matters here
    request_mock.side_effect = RuntimeError("stop")
    result = await func(**kwargs, config={"_tool_name": "custom_tool"}, runtime_context=CTX)
    assert result == {"success": False, "error": "stop"}
    creds.assert_awaited_once_with(CTX, "custom_tool")


class TestCredentials:
    async def test_returns_token_and_default_base_url(self):
        with patch("src.services.agents.credential_resolver.CredentialResolver") as resolver_cls:
            resolver_cls.return_value.get_gitlab_token = AsyncMock(return_value=("tok", None))
            result = await mod._get_gitlab_credentials(CTX, "tool_x")
        assert result == {"access_token": "tok", "base_url": "https://gitlab.com"}
        resolver_cls.assert_called_once_with(CTX)
        resolver_cls.return_value.get_gitlab_token.assert_awaited_once_with("tool_x")

    async def test_custom_base_url(self):
        with patch("src.services.agents.credential_resolver.CredentialResolver") as resolver_cls:
            resolver_cls.return_value.get_gitlab_token = AsyncMock(return_value=("tok", "https://gl.corp"))
            result = await mod._get_gitlab_credentials(CTX)
        assert result["base_url"] == "https://gl.corp"

    async def test_missing_token_raises(self):
        with patch("src.services.agents.credential_resolver.CredentialResolver") as resolver_cls:
            resolver_cls.return_value.get_gitlab_token = AsyncMock(return_value=(None, None))
            with pytest.raises(ValueError, match="No GitLab access token available"):
                await mod._get_gitlab_credentials(CTX)


class TestMakeRequest:
    def _client(self, response):
        client = MagicMock()
        for verb in ("get", "post", "put", "delete"):
            setattr(client, verb, AsyncMock(return_value=response))
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=client)
        cm.__aexit__ = AsyncMock(return_value=False)
        return patch.object(mod.httpx, "AsyncClient", return_value=cm), client

    async def test_put_sends_json(self):
        # A self-hosted instance goes through the guarded request, not a plain client.
        response = MagicMock(status_code=200, content=b"{}")
        response.json.return_value = {"ok": 1}
        with patch.object(mod, "guarded_request", AsyncMock(return_value=response)) as guarded:
            result = await mod._make_gitlab_request(
                "/x",
                method="PUT",
                credentials={"access_token": "t", "base_url": "https://gl.corp/"},
                json_data={"a": 1},
            )
        assert result == {"ok": 1}
        assert guarded.await_args.args == ("PUT", "https://gl.corp/api/v4/x")
        assert guarded.await_args.kwargs["json"] == {"a": 1}
        assert guarded.await_args.kwargs["headers"]["Authorization"] == "Bearer t"

    async def test_put_to_gitlab_com_sends_json(self):
        response = MagicMock(status_code=200, content=b"{}")
        response.json.return_value = {"ok": 1}
        patcher, client = self._client(response)
        with patcher:
            result = await mod._make_gitlab_request(
                "/x",
                method="PUT",
                credentials={"access_token": "t", "base_url": "https://gitlab.com/"},
                json_data={"a": 1},
            )
        assert result == {"ok": 1}
        assert client.put.await_args.args[0] == "https://gitlab.com/api/v4/x"
        assert client.put.await_args.kwargs["json"] == {"a": 1}
        assert client.put.await_args.kwargs["headers"]["Authorization"] == "Bearer t"

    async def test_delete_with_empty_body(self):
        patcher, client = self._client(MagicMock(status_code=204, content=b""))
        with patcher:
            result = await mod._make_gitlab_request("/x", method="DELETE", credentials=CREDS)
        assert result == {"success": True}
        client.delete.assert_awaited_once()

    async def test_unsupported_method(self):
        patcher, _ = self._client(MagicMock(status_code=200))
        with patcher, pytest.raises(ValueError, match="Unsupported HTTP method: PATCH"):
            await mod._make_gitlab_request("/x", method="PATCH", credentials=CREDS)

    @pytest.mark.parametrize(
        ("status", "message"),
        [(401, "authentication failed"), (403, "forbidden"), (404, "not found"), (429, "rate limit")],
    )
    async def test_error_statuses(self, status, message):
        patcher, _ = self._client(MagicMock(status_code=status))
        with patcher, pytest.raises(ValueError, match=message):
            await mod._make_gitlab_request("/x", credentials=CREDS)


class TestSuccessPaths:
    async def test_list_projects_filters(self, creds, request_mock):
        request_mock.return_value = [{"id": 1, "name": "p"}]
        result = await mod.internal_gitlab_list_projects(
            owned=True, membership=True, search="foo", per_page=500, runtime_context=CTX
        )
        assert result["count"] == 1
        assert request_mock.await_args.kwargs["params"] == {
            "per_page": 100,
            "order_by": "last_activity_at",
            "sort": "desc",
            "owned": "true",
            "membership": "true",
            "search": "foo",
        }

    async def test_list_issues_with_labels(self, creds, request_mock):
        request_mock.return_value = [
            {"iid": 1, "author": {"username": "a"}, "assignee": {"username": "b"}, "labels": ["bug"]},
            {"iid": 2, "author": {"username": "a"}, "assignee": None},
        ]
        result = await mod.internal_gitlab_list_issues("g/p", labels="bug", runtime_context=CTX)
        assert [i["assignee"] for i in result["issues"]] == ["b", None]
        assert request_mock.await_args.kwargs["params"]["labels"] == "bug"
        assert request_mock.await_args.args[0] == "/projects/g%2Fp/issues"

    async def test_create_issue_with_labels_and_assignees(self, creds, request_mock):
        request_mock.return_value = {"iid": 5, "author": {"username": "a"}}
        result = await mod.internal_gitlab_create_issue(
            "g/p", "T", description="D", labels="bug,p1", assignee_ids=[3], runtime_context=CTX
        )
        assert result["message"] == "Issue #5 created successfully"
        assert request_mock.await_args.kwargs["json_data"] == {
            "title": "T",
            "description": "D",
            "labels": "bug,p1",
            "assignee_ids": [3],
        }

    async def test_list_branches_with_search(self, creds, request_mock):
        request_mock.return_value = [{"name": "main", "commit": {"id": "c1", "author_name": "A"}}]
        result = await mod.internal_gitlab_list_branches("g/p", search="ma", runtime_context=CTX)
        assert result["branches"][0]["commit"]["id"] == "c1"
        assert request_mock.await_args.kwargs["params"] == {"per_page": 20, "search": "ma"}

    async def test_create_branch(self, creds, request_mock):
        request_mock.return_value = {"name": "feat", "commit": {"id": "c1", "message": "m"}, "protected": False}
        result = await mod.internal_gitlab_create_branch("g/p", "feat", ref="dev", runtime_context=CTX)
        assert result["success"] is True
        assert result["branch"]["name"] == "feat"
        assert result["branch"]["commit"]["id"] == "c1"
        assert result["message"] == "Branch 'feat' created successfully from 'dev'"
        request_mock.assert_awaited_once_with(
            "/projects/g%2Fp/repository/branches",
            method="POST",
            credentials=CREDS,
            json_data={"branch": "feat", "ref": "dev"},
        )

    async def test_create_file(self, creds, request_mock):
        request_mock.return_value = {"file_path": "a/b.py", "branch": "dev"}
        result = await mod.internal_gitlab_create_file(
            "g/p", "a/b.py", "print(1)", "add", branch="dev", runtime_context=CTX
        )
        assert result["file"] == {"file_path": "a/b.py", "branch": "dev"}
        assert result["message"] == "File 'a/b.py' created successfully on branch 'dev'"
        request_mock.assert_awaited_once_with(
            "/projects/g%2Fp/repository/files/a%2Fb.py",
            method="POST",
            credentials=CREDS,
            json_data={"branch": "dev", "content": "print(1)", "commit_message": "add", "encoding": "text"},
        )

    async def test_update_file(self, creds, request_mock):
        request_mock.return_value = {"file_path": "a/b.py", "branch": "main"}
        result = await mod.internal_gitlab_update_file(
            "g/p", "a/b.py", "eA==", "upd", encoding="base64", runtime_context=CTX
        )
        assert result["message"] == "File 'a/b.py' updated successfully on branch 'main'"
        assert request_mock.await_args.kwargs["method"] == "PUT"
        assert request_mock.await_args.kwargs["json_data"]["encoding"] == "base64"

    async def test_delete_file(self, creds, request_mock):
        result = await mod.internal_gitlab_delete_file("g/p", "a/b.py", "rm", runtime_context=CTX)
        assert result == {"success": True, "message": "File 'a/b.py' deleted successfully from branch 'main'"}
        request_mock.assert_awaited_once_with(
            "/projects/g%2Fp/repository/files/a%2Fb.py",
            method="DELETE",
            credentials=CREDS,
            json_data={"branch": "main", "commit_message": "rm"},
        )

    async def test_get_file_binary_content(self, creds, request_mock):
        request_mock.return_value = {"file_name": "x.bin", "content": base64.b64encode(b"\xff\xfe").decode()}
        result = await mod.internal_gitlab_get_file("g/p", "x.bin", runtime_context=CTX)
        assert result["file"]["content"] == "[Binary file - cannot decode]"

    async def test_update_note(self, creds, request_mock):
        request_mock.return_value = {"id": 9, "body": "new", "author": {"username": "a"}}
        result = await mod.internal_gitlab_update_note("g/p", "merge_requests", 1, 9, "new", runtime_context=CTX)
        assert result["comment"]["author"] == "a"
        assert result["message"] == "Comment 9 updated"
        request_mock.assert_awaited_once_with(
            "/projects/g%2Fp/merge_requests/1/notes/9", method="PUT", credentials=CREDS, json_data={"body": "new"}
        )

    async def test_list_mr_comments(self, creds, request_mock):
        request_mock.return_value = [{"id": 1, "body": "a", "author": {"username": "u"}}, {"id": 2, "system": True}]
        result = await mod.internal_gitlab_list_mr_comments("g/p", 1, per_page=300, runtime_context=CTX)
        assert result["count"] == 2
        assert [c["system"] for c in result["comments"]] == [False, True]
        assert result["comments"][0]["author"] == "u"
        assert request_mock.await_args.kwargs["params"] == {"per_page": 100, "sort": "asc"}

    async def test_list_issue_comments(self, creds, request_mock):
        request_mock.return_value = [{"id": 1, "body": "a", "author": {"username": "u"}}]
        result = await mod.internal_gitlab_list_issue_comments("g/p", 2, runtime_context=CTX)
        assert result["count"] == 1
        assert result["comments"][0]["author"] == "u"
        assert request_mock.await_args.args[0] == "/projects/g%2Fp/issues/2/notes"

    async def test_list_comments_non_list_payload(self, creds, request_mock):
        request_mock.return_value = {"message": "odd"}
        assert (await mod.internal_gitlab_list_mr_comments("g/p", 1, runtime_context=CTX))["comments"] == []
        assert (await mod.internal_gitlab_list_issue_comments("g/p", 1, runtime_context=CTX))["comments"] == []

    async def test_merge_mr_with_commit_message(self, creds, request_mock):
        request_mock.return_value = {"iid": 1, "state": "merged", "merged_by": {"username": "m"}}
        result = await mod.internal_gitlab_merge_mr(
            "g/p", 1, squash=True, should_remove_source_branch=True, merge_commit_message="msg", runtime_context=CTX
        )
        assert result["merge_request"]["merged_by"] == "m"
        assert request_mock.await_args.kwargs["json_data"] == {
            "squash": True,
            "should_remove_source_branch": True,
            "merge_commit_message": "msg",
        }

    async def test_reopen_mr(self, creds, request_mock):
        request_mock.return_value = {"iid": 1, "state": "opened"}
        result = await mod.internal_gitlab_reopen_mr("g/p", 1, runtime_context=CTX)
        assert result["message"] == "MR !1 reopened"
        assert result["merge_request"]["state"] == "opened"
        assert request_mock.await_args.kwargs["json_data"] == {"state_event": "reopen"}

    async def test_unapprove_mr(self, creds, request_mock):
        result = await mod.internal_gitlab_unapprove_mr("g/p", 1, runtime_context=CTX)
        assert result == {"success": True, "message": "Approval removed from MR !1"}
        request_mock.assert_awaited_once_with(
            "/projects/g%2Fp/merge_requests/1/unapprove", method="POST", credentials=CREDS
        )

    async def test_update_mr_all_fields(self, creds, request_mock):
        request_mock.return_value = {"iid": 1, "title": "T", "labels": ["a"]}
        result = await mod.internal_gitlab_update_mr(
            "g/p",
            1,
            title="T",
            description="D",
            target_branch="dev",
            labels="a",
            assignee_ids=[1],
            reviewer_ids=[2],
            runtime_context=CTX,
        )
        assert result["message"] == "MR !1 updated"
        assert result["merge_request"]["labels"] == ["a"]
        assert request_mock.await_args.kwargs["json_data"] == {
            "title": "T",
            "description": "D",
            "target_branch": "dev",
            "labels": "a",
            "assignee_ids": [1],
            "reviewer_ids": [2],
        }

    async def test_update_mr_nothing_to_update(self, creds, request_mock):
        result = await mod.internal_gitlab_update_mr("g/p", 1, runtime_context=CTX)
        assert result == {"success": False, "error": "No fields to update"}
        request_mock.assert_not_awaited()

    async def test_update_issue_all_fields(self, creds, request_mock):
        request_mock.return_value = {"iid": 2, "assignees": [{"username": "a"}]}
        result = await mod.internal_gitlab_update_issue(
            "g/p",
            2,
            title="T",
            description="D",
            labels="x",
            assignee_ids=[1],
            milestone_id=0,
            state_event="close",
            runtime_context=CTX,
        )
        assert result["issue"]["assignees"] == ["a"]
        assert request_mock.await_args.kwargs["json_data"] == {
            "title": "T",
            "description": "D",
            "labels": "x",
            "assignee_ids": [1],
            "milestone_id": None,
            "state_event": "close",
        }

    async def test_update_issue_nothing_to_update(self, creds, request_mock):
        result = await mod.internal_gitlab_update_issue("g/p", 2, runtime_context=CTX)
        assert result == {"success": False, "error": "No fields to update"}

    async def test_close_and_reopen_issue(self, creds, request_mock):
        request_mock.return_value = {"iid": 2}
        closed = await mod.internal_gitlab_close_issue("g/p", 2, runtime_context=CTX)
        assert closed["success"] is True
        assert request_mock.await_args.kwargs["json_data"] == {"state_event": "close"}
        reopened = await mod.internal_gitlab_reopen_issue("g/p", 2, runtime_context=CTX)
        assert reopened["message"] == "Issue #2 updated"
        assert request_mock.await_args.kwargs["json_data"] == {"state_event": "reopen"}

    async def test_search_users(self, creds, request_mock):
        request_mock.return_value = [{"id": 1, "username": "alice", "name": "Alice"}]
        result = await mod.internal_gitlab_search_users("g/p", "al", per_page=500, runtime_context=CTX)
        assert result["count"] == 1
        assert result["users"][0]["username"] == "alice"
        request_mock.assert_awaited_once_with(
            "/projects/g%2Fp/members/all", credentials=CREDS, params={"search": "al", "per_page": 100}
        )

    async def test_search_users_non_list(self, creds, request_mock):
        request_mock.return_value = {}
        result = await mod.internal_gitlab_search_users("g/p", "al", runtime_context=CTX)
        assert result == {"success": True, "users": [], "count": 0}


class TestCloneRepo:
    @pytest.fixture
    def git(self):
        with (
            patch.object(mod, "_get_workspace_path", return_value="/ws"),
            patch.object(mod, "async_makedirs", AsyncMock()) as makedirs,
            patch.object(mod, "async_rmtree", AsyncMock()) as rmtree,
            patch.object(mod, "async_get_repo_size", AsyncMock(return_value=1.234)) as size,
            patch.object(mod, "async_run_git_command", AsyncMock(return_value={"success": True})) as run,
        ):
            yield MagicMock(makedirs=makedirs, rmtree=rmtree, size=size, run=run)

    async def test_requires_url(self):
        result = await mod.internal_gitlab_clone_repo("")
        assert result == {"success": False, "error": "Repository URL is required", "repo_path": None}

    async def test_requires_workspace(self):
        with patch.object(mod, "_get_workspace_path", return_value=None):
            result = await mod.internal_gitlab_clone_repo("https://gitlab.com/g/p.git")
        assert result["success"] is False
        assert "No workspace path configured" in result["error"]

    async def test_clone_with_token(self, git):
        target = "src.services.agents.internal_tools.gitlab_auth_helper.prepare_authenticated_gitlab_url"
        with patch(target, AsyncMock(return_value=("https://oauth2:T@gitlab.com/g/p.git", True))) as prep:
            result = await mod.internal_gitlab_clone_repo(
                "https://gitlab.com/g/p.git", branch="dev", config={"_tool_name": "tn"}, runtime_context=CTX
            )
        assert result["success"] is True
        assert result["repo_path"].startswith("/ws/repos/gitlab_")
        assert result["size_mb"] == 1.23
        prep.assert_awaited_once_with("https://gitlab.com/g/p.git", CTX, tool_name="tn")
        cmd = git.run.await_args.args[0]
        assert cmd[:6] == ["git", "clone", "--depth", "1", "--branch", "dev"]
        assert cmd[6:8] == ["--", "https://oauth2:T@gitlab.com/g/p.git"]
        git.makedirs.assert_awaited_once()

    async def test_clone_ssh_converts_https_url_and_full_depth(self, git):
        result = await mod.internal_gitlab_clone_repo("https://gitlab.com/g/p.git", use_ssh=True, depth=0)
        assert result["success"] is True
        cmd = git.run.await_args.args[0]
        assert "--depth" not in cmd
        assert cmd[2:4] == ["--", "git@gitlab.com:g/p.git"]

    async def test_invalid_branch_ref(self, git):
        result = await mod.internal_gitlab_clone_repo("https://gitlab.com/g/p.git", branch="--upload-pack=x")
        assert result["success"] is False
        assert result["repo_path"] is None
        git.run.assert_not_awaited()

    async def test_url_starting_with_dash_rejected(self, git):
        result = await mod.internal_gitlab_clone_repo("--upload-pack=evil")
        assert result == {"success": False, "error": "Invalid repository URL", "repo_path": None}
        git.run.assert_not_awaited()

    async def test_clone_failure_cleans_up(self, git):
        git.run.return_value = {"success": False, "error": "auth failed"}
        result = await mod.internal_gitlab_clone_repo("https://gitlab.com/g/p.git")
        assert result == {"success": False, "error": "Failed to clone repository: auth failed", "repo_path": None}
        git.rmtree.assert_awaited_once()

    async def test_oversized_repo_removed(self, git):
        git.size.return_value = mod.MAX_REPO_SIZE_MB + 1
        result = await mod.internal_gitlab_clone_repo("https://gitlab.com/g/p.git")
        assert result["success"] is False
        assert "exceeds maximum" in result["error"]
        git.rmtree.assert_awaited_once()

    async def test_unexpected_error(self, git):
        git.makedirs.side_effect = OSError("disk full")
        result = await mod.internal_gitlab_clone_repo("https://gitlab.com/g/p.git")
        assert result == {"success": False, "error": "disk full", "repo_path": None}
