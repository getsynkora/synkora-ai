"""Additional coverage tests for clickup_tools."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.internal_tools import clickup_tools as ct

MOD = "src.services.agents.internal_tools.clickup_tools"
RESOLVER = "src.services.agents.credential_resolver.CredentialResolver"


@pytest.fixture
def api():
    """Patch token lookup and the HTTP helper; yields the request mock."""
    with (
        patch(f"{MOD}._get_clickup_token", AsyncMock(return_value="tok")) as token,
        patch(f"{MOD}._make_clickup_request", new_callable=AsyncMock) as request,
    ):
        request.token_mock = token
        yield request


class TestTypesafeClient:
    async def test_no_context(self):
        assert await ct._get_typesafe_client(None) is None

    async def test_no_credentials(self):
        resolver = MagicMock()
        resolver.get_typesafe_credentials = AsyncMock(return_value=None)
        with patch(RESOLVER, return_value=resolver):
            assert await ct._get_typesafe_client(MagicMock()) is None

    async def test_builds_client(self):
        resolver = MagicMock()
        resolver.get_typesafe_credentials = AsyncMock(return_value={"k": "v"})
        with (
            patch(RESOLVER, return_value=resolver),
            patch("src.core.typesafe_client.make_typesafe_client", return_value="client") as make,
        ):
            assert await ct._get_typesafe_client(MagicMock()) == "client"
        make.assert_called_once_with({"k": "v"})

    async def test_error_returns_none(self):
        with patch(RESOLVER, side_effect=RuntimeError("x")):
            assert await ct._get_typesafe_client(MagicMock()) is None


class TestToken:
    async def test_no_runtime_context_raises(self):
        with pytest.raises(ValueError, match="No runtime context"):
            await ct._get_clickup_token(None, "tool")

    async def test_returns_token(self):
        resolver = MagicMock()
        resolver.get_clickup_token = AsyncMock(return_value="pk_1")
        ctx = MagicMock()
        with patch(RESOLVER, return_value=resolver) as cls:
            assert await ct._get_clickup_token(ctx, "my_tool") == "pk_1"
        cls.assert_called_once_with(ctx)
        resolver.get_clickup_token.assert_awaited_once_with("my_tool")

    async def test_missing_token_raises(self):
        resolver = MagicMock()
        resolver.get_clickup_token = AsyncMock(return_value=None)
        with patch(RESOLVER, return_value=resolver), pytest.raises(ValueError, match="not configured"):
            await ct._get_clickup_token(MagicMock(), "my_tool")


class TestMakeRequest:
    async def test_sends_authenticated_request(self):
        response = MagicMock()
        response.json.return_value = {"ok": True}
        client = MagicMock()
        client.request = AsyncMock(return_value=response)
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=client)
        cm.__aexit__ = AsyncMock(return_value=False)
        with patch(f"{MOD}.httpx.AsyncClient", return_value=cm):
            result = await ct._make_clickup_request("POST", "/task/1", "tok", params={"a": 1}, json_data={"b": 2})
        assert result == {"ok": True}
        response.raise_for_status.assert_called_once()
        client.request.assert_awaited_once_with(
            method="POST",
            url="https://api.clickup.com/api/v2/task/1",
            headers={"Authorization": "tok", "Content-Type": "application/json"},
            params={"a": 1},
            json={"b": 2},
            timeout=30.0,
        )


class TestSearch:
    async def test_filters_passed_and_triage_applied(self, api):
        api.return_value = {
            "tasks": [
                {"id": "1", "name": "Bug A", "status": {"status": "open"}, "url": "u1"},
                {"id": "2", "name": "Bug B", "status": {"status": "open"}, "url": "u2", "tags": [{"name": "x"}]},
            ]
        }
        note = MagicMock()
        note.to_dict.return_value = {"kept": 1}
        triage = AsyncMock(return_value=([{"_id": "2"}], note))
        with (
            patch("src.services.agents.internal_tools.issue_triage.triage_issues", triage),
            patch(f"{MOD}._get_typesafe_client", AsyncMock(return_value=None)),
        ):
            result = await ct.internal_search_clickup_tasks(
                "L1", query="bug", status=["open"], assignees=["7"], tags=["x"], runtime_context=MagicMock()
            )
        assert result["success"] is True
        assert result["total"] == 1
        assert result["tasks"][0]["id"] == "2"
        assert result["tasks"][0]["tags"] == ["x"]
        assert result["triage"] == {"kept": 1}
        assert api.await_args.kwargs["params"] == {
            "search": "bug",
            "statuses": ["open"],
            "assignees": ["7"],
            "tags": ["x"],
        }
        assert triage.await_args.kwargs["query_context"] == "bug"


class TestSimpleTools:
    async def test_add_comment(self, api):
        api.return_value = {"id": "c1", "comment_text": "hi", "date": "123"}
        result = await ct.internal_add_clickup_comment("T1", "hi", notify_all=True, runtime_context=MagicMock())
        assert result == {"success": True, "comment_id": "c1", "comment_text": "hi", "date": "123"}
        api.assert_awaited_once_with(
            "POST", "/task/T1/comment", "tok", json_data={"comment_text": "hi", "notify_all": True}
        )

    async def test_update_task(self, api):
        api.return_value = {"id": "T1"}
        result = await ct.internal_update_clickup_task("T1", {"name": "n", "status": "done"}, runtime_context=1)
        assert result == {"success": True, "task_id": "T1", "updated_fields": ["name", "status"]}
        api.assert_awaited_once_with("PUT", "/task/T1", "tok", json_data={"name": "n", "status": "done"})

    async def test_get_workspace(self, api):
        api.return_value = {"teams": [{"id": "9", "name": "Team", "members": [{}, {}]}]}
        result = await ct.internal_get_clickup_workspace(runtime_context=1)
        assert result == {"success": True, "teams": [{"id": "9", "name": "Team", "avatar": None, "members": 2}]}
        api.assert_awaited_once_with("GET", "/team", "tok")

    async def test_get_spaces(self, api):
        api.return_value = {"spaces": [{"id": "s", "name": "S", "statuses": [{"status": "open"}]}]}
        result = await ct.internal_get_clickup_spaces("9", runtime_context=1)
        assert result == {
            "success": True,
            "spaces": [{"id": "s", "name": "S", "private": False, "statuses": ["open"]}],
            "total": 1,
        }
        api.assert_awaited_once_with("GET", "/team/9/space", "tok")

    async def test_get_folders(self, api):
        api.return_value = {"folders": [{"id": "f", "name": "F", "hidden": True, "lists": [1, 2, 3]}]}
        result = await ct.internal_get_clickup_folders("s", runtime_context=1)
        assert result == {
            "success": True,
            "folders": [{"id": "f", "name": "F", "hidden": True, "list_count": 3}],
            "total": 1,
        }
        api.assert_awaited_once_with("GET", "/space/s/folder", "tok")


class TestLists:
    async def test_requires_folder_or_space(self, api):
        result = await ct.internal_get_clickup_lists(runtime_context=1)
        assert result == {"success": False, "error": "Either folder_id or space_id must be provided"}
        api.assert_not_called()

    async def test_folder_lists(self, api):
        api.return_value = {"lists": [{"id": "l", "name": "L", "task_count": 4, "status": {"status": "green"}}]}
        result = await ct.internal_get_clickup_lists(folder_id="f", runtime_context=1)
        assert result["lists"] == [{"id": "l", "name": "L", "task_count": 4, "status": "green"}]
        assert result["total"] == 1
        api.assert_awaited_once_with("GET", "/folder/f/list", "tok")

    async def test_folderless_lists(self, api):
        api.return_value = {"lists": [{"id": "l", "name": "L"}]}
        result = await ct.internal_get_clickup_lists(space_id="s", runtime_context=1)
        assert result["lists"] == [{"id": "l", "name": "L", "task_count": 0, "status": None}]
        api.assert_awaited_once_with("GET", "/space/s/list", "tok")


class TestCreateTask:
    async def test_all_optional_fields_sent(self, api):
        api.return_value = {
            "id": "T9",
            "name": "New",
            "status": {"status": "todo"},
            "url": "u",
            "creator": {"username": "bob"},
        }
        result = await ct.internal_create_clickup_task(
            "L1",
            "New",
            description="d",
            status="todo",
            priority=0,
            assignees=[1],
            tags=["t"],
            due_date=1700000000000,
            runtime_context=1,
        )
        assert result == {
            "success": True,
            "task": {"id": "T9", "name": "New", "description": "", "status": "todo", "url": "u", "creator": "bob"},
        }
        api.assert_awaited_once_with(
            "POST",
            "/list/L1/task",
            "tok",
            json_data={
                "name": "New",
                "description": "d",
                "status": "todo",
                "priority": 0,
                "assignees": [1],
                "tags": ["t"],
                "due_date": 1700000000000,
            },
        )

    async def test_minimal_payload(self, api):
        api.return_value = {"id": "T", "name": "N", "status": {"status": "s"}, "url": "u", "creator": {"username": "x"}}
        await ct.internal_create_clickup_task("L1", "N", runtime_context=1)
        assert api.await_args.kwargs["json_data"] == {"name": "N"}


class TestMembers:
    async def test_members_of_matching_team(self, api):
        api.return_value = {
            "teams": [
                {"id": 1, "members": [{"user": {"id": 99, "username": "other"}}]},
                {
                    "id": 2,
                    "members": [{"user": {"id": 5, "username": "amy", "email": "a@e.com"}, "role": 3}, {}],
                },
            ]
        }
        result = await ct.internal_get_clickup_members("2", runtime_context=1)
        assert result["success"] is True
        assert result["total"] == 2
        assert result["members"][0] == {
            "id": 5,
            "username": "amy",
            "email": "a@e.com",
            "color": None,
            "profilePicture": None,
            "role": 3,
        }
        assert result["members"][1]["id"] is None

    async def test_no_matching_team(self, api):
        api.return_value = {"teams": [{"id": 1, "members": [{"user": {"id": 99}}]}]}
        result = await ct.internal_get_clickup_members("404", runtime_context=1)
        assert result == {"success": True, "members": [], "total": 0}


class TestListSummary:
    async def test_summary_counts(self, api):
        api.side_effect = [
            {"id": "L1", "name": "Sprint"},
            {
                "tasks": [
                    {"status": {"status": "open"}, "assignees": [{"username": "amy", "id": 1}]},
                    {"status": {"status": "open"}, "assignees": [{"username": "amy", "id": 1}, {"id": 2}]},
                    {"status": {"status": "done"}, "assignees": []},
                    {},
                ]
            },
        ]
        result = await ct.internal_get_clickup_list_summary("L1", runtime_context=1)
        assert result["success"] is True
        assert result["list"] == {"id": "L1", "name": "Sprint", "task_count": 4}
        assert result["summary"] == {
            "total_tasks": 4,
            "by_status": {"open": 2, "done": 1, "Unknown": 1},
            "by_assignee": {"amy": 2, "Unknown": 1},
            "unassigned": 2,
        }
        assert result["assignee_details"]["amy"] == {"count": 2, "id": 1}
        assert [c.args[1] for c in api.await_args_list] == ["/list/L1", "/list/L1/task"]


@pytest.mark.parametrize(
    "call",
    [
        lambda: ct.internal_add_clickup_comment("T", "x", runtime_context=1),
        lambda: ct.internal_update_clickup_task("T", {}, runtime_context=1),
        lambda: ct.internal_get_clickup_workspace(runtime_context=1),
        lambda: ct.internal_get_clickup_spaces("1", runtime_context=1),
        lambda: ct.internal_get_clickup_folders("1", runtime_context=1),
        lambda: ct.internal_get_clickup_lists(folder_id="1", runtime_context=1),
        lambda: ct.internal_create_clickup_task("L", "n", runtime_context=1),
        lambda: ct.internal_get_clickup_members("1", runtime_context=1),
        lambda: ct.internal_get_clickup_list_summary("L", runtime_context=1),
        lambda: ct.internal_search_clickup_tasks("L", runtime_context=1),
    ],
)
async def test_api_failure_is_reported(api, call):
    api.side_effect = RuntimeError("401 Unauthorized")
    assert await call() == {"success": False, "error": "401 Unauthorized"}
