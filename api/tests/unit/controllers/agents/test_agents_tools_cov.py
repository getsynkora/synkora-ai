"""Coverage tests for the agent tools / capabilities controller."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.controllers.agents import tools as tools_mod
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.models.agent_tool import AgentTool

TENANT_ID = uuid.uuid4()
AGENT_ID = uuid.uuid4()
REGISTRY_TOOLS = [
    {"name": "internal_slack_send_message"},
    {"name": "internal_search_slack_messages"},
    {"name": "internal_git_clone"},
    {"name": "spawn_agent"},
    {"name": "unrelated_tool"},
]


def _res(scalar=None, scalars=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = scalar
    result.scalars.return_value.all.return_value = scalars or []
    return result


class FakeDb:
    """Routes SELECT statements to canned results based on the table/filters used."""

    def __init__(self):
        self.agent = SimpleNamespace(id=AGENT_ID, tenant_id=TENANT_ID)
        self.oauth_ids = []
        self.slack_bot_id = None
        self.custom_tool = None
        self.tools = {}
        self.fail_on = None
        self.statements = []
        self.add = MagicMock()
        self.commit = AsyncMock()
        self.rollback = AsyncMock()
        self.delete = AsyncMock()

    async def execute(self, stmt):
        sql = str(stmt)
        self.statements.append(sql)
        if self.fail_on and self.fail_on in sql:
            raise RuntimeError("db down")
        if "FROM agents" in sql:
            return _res(scalar=self.agent)
        if "FROM oauth_apps" in sql:
            return _res(scalars=self.oauth_ids)
        if "FROM slack_bots" in sql:
            return _res(scalar=self.slack_bot_id)
        if "FROM custom_tools" in sql:
            return _res(scalar=self.custom_tool)
        if "FROM agent_tools" in sql:
            params = stmt.compile().params
            for key, value in params.items():
                if key.startswith("tool_name"):
                    return _res(scalar=self.tools.get(value))
            for key, value in params.items():
                if key.startswith("id"):
                    return _res(scalar=next((t for t in self.tools.values() if t.id == value), None))
            return _res(scalars=list(self.tools.values()))
        raise AssertionError(f"unexpected statement: {sql}")


def _tool(name, enabled=True, custom_tool=None):
    tool = MagicMock()
    tool.id = uuid.uuid4()
    tool.tool_name = name
    tool.enabled = enabled
    tool.oauth_app_id = None
    tool.operation_id = "op1"
    tool.custom_tool = custom_tool
    tool.to_dict.return_value = {"tool_name": name, "config": {}}
    return tool


@pytest.fixture
def db():
    return FakeDb()


@pytest.fixture
def registry():
    with patch.object(tools_mod, "tool_registry") as mock_registry:
        mock_registry.list_tools.return_value = REGISTRY_TOOLS
        yield mock_registry


@pytest.fixture
def client(db, registry):
    app = FastAPI()
    app.include_router(tools_mod.agents_tools_router)

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: TENANT_ID
    app.dependency_overrides[get_current_account] = lambda: SimpleNamespace(id=uuid.uuid4())
    with patch("src.middleware.auth_middleware.AuthService.check_permission", new=AsyncMock(return_value=True)):
        yield TestClient(app)


class TestListTools:
    def test_lists_registry_tools(self, client):
        resp = client.get("/tools")
        assert resp.status_code == 200
        assert resp.json()["message"] == "Found 5 available tools"
        assert resp.json()["data"]["tools"] == REGISTRY_TOOLS

    def test_registry_failure(self, client, registry):
        registry.list_tools.side_effect = RuntimeError("boom")
        resp = client.get("/tools")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to list tools"


class TestListAgentTools:
    def test_invalid_agent_id(self, client):
        resp = client.get("/not-a-uuid/tools")
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid agent ID format"

    def test_agent_not_found(self, client, db):
        db.agent = None
        assert client.get(f"/{AGENT_ID}/tools").status_code == 404

    def test_includes_custom_tool_details(self, client, db):
        custom = SimpleNamespace(id=uuid.uuid4(), name="Petstore", description="pets", server_url="https://p.example")
        db.tools = {"plain": _tool("plain"), "custom_op": _tool("custom_op", custom_tool=custom)}

        resp = client.get(f"/{AGENT_ID}/tools")

        assert resp.status_code == 200
        tools = resp.json()["data"]["tools"]
        assert "custom_tool" not in tools[0]
        assert tools[1]["custom_tool"] == {
            "id": str(custom.id),
            "name": "Petstore",
            "description": "pets",
            "server_url": "https://p.example",
            "operation_id": "op1",
        }
        db.tools["plain"].to_dict.assert_called_once_with(include_config=True)

    def test_unexpected_error(self, client, db):
        db.fail_on = "FROM agent_tools"
        resp = client.get(f"/{AGENT_ID}/tools")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to list agent tools"


class TestAuthorizeHelpers:
    async def test_oauth_no_ids_skips_query(self):
        db = AsyncMock()
        await tools_mod._authorize_oauth_connections(db, TENANT_ID, [None])
        db.execute.assert_not_awaited()

    async def test_oauth_unavailable(self):
        db = AsyncMock()
        db.execute.return_value = _res(scalars=[1])
        with pytest.raises(HTTPException) as exc:
            await tools_mod._authorize_oauth_connections(db, TENANT_ID, [1, 2])
        assert exc.value.status_code == 404

    async def test_oauth_all_available(self):
        db = AsyncMock()
        db.execute.return_value = _res(scalars=[1, 2])
        assert await tools_mod._authorize_oauth_connections(db, TENANT_ID, [1, 2, None]) is None

    async def test_tool_connections_invalid_uuid(self):
        request = SimpleNamespace(slack_bot_id="nope", custom_tool_id=None, operation_id=None)
        with pytest.raises(HTTPException) as exc:
            await tools_mod._authorize_tool_connections(AsyncMock(), TENANT_ID, request)
        assert exc.value.status_code == 400
        assert exc.value.detail == "Invalid connection ID"

    async def test_tool_connections_none_requested(self):
        db = AsyncMock()
        request = SimpleNamespace(slack_bot_id=None, custom_tool_id=None, operation_id=None)
        assert await tools_mod._authorize_tool_connections(db, TENANT_ID, request) == (None, None)
        db.execute.assert_not_awaited()


class TestSaveAgentTool:
    def _post(self, client, **extra):
        body = {"tool_name": "web_search", "config": {"k": "v"}}
        body.update(extra)
        return client.post(f"/{AGENT_ID}/tools", json=body)

    def test_invalid_agent_id(self, client):
        resp = client.post("/bad/tools", json={"tool_name": "t", "config": {}})
        assert resp.status_code == 400

    def test_agent_not_found(self, client, db):
        db.agent = None
        assert self._post(client).status_code == 404

    def test_creates_new_tool(self, client, db):
        resp = self._post(client, enabled=False)
        assert resp.status_code == 200
        assert resp.json()["message"] == "Tool 'web_search' configured successfully"
        assert resp.json()["data"] == {"tool_name": "web_search", "enabled": False}
        created = db.add.call_args.args[0]
        assert isinstance(created, AgentTool)
        assert created.agent_id == AGENT_ID
        assert created.config == {"k": "v"}
        assert created.enabled is False
        db.commit.assert_awaited_once()

    def test_updates_existing_tool_with_connections(self, client, db):
        existing = _tool("web_search")
        db.tools = {"web_search": existing}
        db.oauth_ids = [7]
        bot_id, custom_id = uuid.uuid4(), uuid.uuid4()
        db.slack_bot_id = bot_id
        db.custom_tool = SimpleNamespace(openapi_schema={"openapi": "3.0.0"}, server_url="https://p.example")
        with patch("src.services.custom_tools.OpenAPIParser") as mock_parser:
            mock_parser.return_value.get_tool_definition.return_value = {"name": "op"}
            resp = self._post(
                client, oauth_app_id=7, slack_bot_id=str(bot_id), custom_tool_id=str(custom_id), operation_id="listPets"
            )

        assert resp.status_code == 200
        assert resp.json()["message"] == "Tool 'web_search' updated successfully"
        assert existing.config == {"k": "v"}
        assert existing.oauth_app_id == 7
        assert existing.slack_bot_id == bot_id
        assert existing.custom_tool_id == custom_id
        assert existing.operation_id == "listPets"
        db.add.assert_not_called()
        mock_parser.assert_called_once_with(schema={"openapi": "3.0.0"}, server_url="https://p.example")
        mock_parser.return_value.get_tool_definition.assert_called_once_with("listPets")

    def test_oauth_app_not_available(self, client, db):
        resp = self._post(client, oauth_app_id=7)
        assert resp.status_code == 404
        assert resp.json()["detail"] == "OAuth connection not available"
        db.commit.assert_not_awaited()

    def test_slack_bot_not_available(self, client, db):
        resp = self._post(client, slack_bot_id=str(uuid.uuid4()))
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Slack connection not available"

    def test_custom_tool_not_available(self, client, db):
        resp = self._post(client, custom_tool_id=str(uuid.uuid4()), operation_id="x")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Custom tool not available"

    def test_custom_tool_operation_missing(self, client, db):
        db.custom_tool = SimpleNamespace(openapi_schema={}, server_url="https://p.example")
        with patch("src.services.custom_tools.OpenAPIParser") as mock_parser:
            mock_parser.return_value.get_tool_definition.return_value = None
            resp = self._post(client, custom_tool_id=str(uuid.uuid4()), operation_id="x")
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Custom tool operation not available"

    def test_custom_tool_requires_operation_id(self, client, db):
        db.custom_tool = SimpleNamespace(openapi_schema={}, server_url="https://p.example")
        with patch("src.services.custom_tools.OpenAPIParser") as mock_parser:
            resp = self._post(client, custom_tool_id=str(uuid.uuid4()))
        assert resp.status_code == 400
        mock_parser.return_value.get_tool_definition.assert_not_called()

    def test_commit_failure_rolls_back(self, client, db):
        db.commit.side_effect = RuntimeError("boom")
        resp = self._post(client)
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to save tool configuration"
        db.rollback.assert_awaited_once()


class TestTestAgentTool:
    def _post(self, client, tool_name, config):
        return client.post(f"/{AGENT_ID}/tools/{tool_name}/test", json={"config": config})

    def test_invalid_agent_id(self, client):
        assert client.post("/bad/tools/web_search/test", json={"config": {}}).status_code == 400

    def test_agent_not_found(self, client, db):
        db.agent = None
        assert self._post(client, "web_search", {"SERPAPI_KEY": "k"}).status_code == 404

    def test_internal_tool_needs_no_config(self, client):
        resp = self._post(client, "internal_git_clone", {})
        assert resp.status_code == 200
        assert "internal tool" in resp.json()["message"]
        assert resp.json()["data"] == {"tool_name": "internal_git_clone", "valid": True}

    def test_empty_config_rejected(self, client):
        resp = self._post(client, "web_search", {})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Configuration cannot be empty"

    @pytest.mark.parametrize(
        ("tool_name", "required"),
        [("web_search", "SERPAPI_KEY"), ("GMAIL", "GMAIL_CREDENTIALS_PATH"), ("youtube", "YOUTUBE_API_KEY")],
    )
    def test_required_key_validation(self, client, tool_name, required):
        missing = self._post(client, tool_name, {"other": "x"})
        assert missing.status_code == 400
        assert required in missing.json()["detail"]

        empty = self._post(client, tool_name, {required: ""})
        assert empty.status_code == 400

        ok = self._post(client, tool_name, {required: "value"})
        assert ok.status_code == 200
        assert ok.json()["data"]["valid"] is True

    def test_unknown_tool_with_config_is_valid(self, client):
        resp = self._post(client, "something_else", {"a": 1})
        assert resp.status_code == 200
        assert resp.json()["message"] == "Tool 'something_else' configuration is valid"

    def test_unexpected_error(self, client, db):
        db.fail_on = "FROM agents"
        resp = self._post(client, "web_search", {"SERPAPI_KEY": "k"})
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to test tool configuration"


class TestDeleteAgentTool:
    def test_invalid_ids(self, client):
        resp = client.delete(f"/{AGENT_ID}/tools/not-a-uuid")
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid agent ID or tool ID format"

    def test_agent_not_found(self, client, db):
        db.agent = None
        assert client.delete(f"/{AGENT_ID}/tools/{uuid.uuid4()}").status_code == 404

    def test_tool_not_found(self, client, db):
        resp = client.delete(f"/{AGENT_ID}/tools/{uuid.uuid4()}")
        assert resp.status_code == 404
        assert "not found for this agent" in resp.json()["detail"]
        db.delete.assert_not_awaited()

    def test_deletes_tool(self, client, db):
        tool = _tool("web_search")
        db.tools = {"web_search": tool}
        resp = client.delete(f"/{AGENT_ID}/tools/{tool.id}")
        assert resp.status_code == 200
        assert resp.json()["message"] == "Tool 'web_search' deleted successfully"
        db.delete.assert_awaited_once_with(tool)
        db.commit.assert_awaited_once()

    def test_delete_failure_rolls_back(self, client, db):
        tool = _tool("web_search")
        db.tools = {"web_search": tool}
        db.delete.side_effect = RuntimeError("boom")
        resp = client.delete(f"/{AGENT_ID}/tools/{tool.id}")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to delete tool"
        db.rollback.assert_awaited_once()


class TestCapabilityHelpers:
    def test_match_tool_pattern(self):
        assert tools_mod._match_tool_pattern("internal_git_clone", "internal_git_*") is True
        assert tools_mod._match_tool_pattern("spawn_agent", "spawn_agent") is True
        assert tools_mod._match_tool_pattern("internal_slack_x", "internal_git_*") is False

    def test_get_tools_for_capability(self):
        names = [t["name"] for t in REGISTRY_TOOLS]
        assert tools_mod._get_tools_for_capability("communication", names) == [
            "internal_slack_send_message",
            "internal_search_slack_messages",
        ]
        assert tools_mod._get_tools_for_capability("multi-agent", names) == ["spawn_agent"]

    def test_unknown_capability(self):
        assert tools_mod._get_tools_for_capability("nope", ["spawn_agent"]) == []


class TestListCapabilities:
    def test_lists_with_matched_tools(self, client):
        resp = client.get("/capabilities")
        assert resp.status_code == 200
        caps = {c["id"]: c for c in resp.json()["data"]["capabilities"]}
        assert len(caps) == len(tools_mod.CAPABILITIES)
        assert caps["code-github"]["tools"] == ["internal_git_clone"]
        assert caps["communication"]["tool_count"] == 2
        assert caps["email"]["tools"] == []

    def test_registry_failure(self, client, registry):
        registry.list_tools.side_effect = RuntimeError("boom")
        resp = client.get("/capabilities")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to list capabilities"


class TestEnableCapabilitiesBulk:
    def _post(self, client, ids, oauth=None, agent_id=AGENT_ID):
        body = {"capability_ids": ids}
        if oauth is not None:
            body["oauth_app_ids"] = oauth
        return client.post(f"/{agent_id}/capabilities/bulk", json=body)

    def test_invalid_agent_id(self, client):
        assert self._post(client, ["communication"], agent_id="bad").status_code == 400

    def test_agent_not_found(self, client, db):
        db.agent = None
        assert self._post(client, ["communication"]).status_code == 404

    def test_invalid_capability_ids(self, client):
        resp = self._post(client, ["communication", "bogus", "nah"])
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid capability IDs: bogus, nah"

    def test_enables_tools_and_maps_oauth_apps(self, client, db):
        existing = _tool("internal_git_clone", enabled=False)
        existing_slack = _tool("internal_slack_send_message", enabled=False)
        db.tools = {"internal_git_clone": existing, "internal_slack_send_message": existing_slack}
        db.oauth_ids = [22]

        resp = self._post(client, ["communication", "code-github", "multi-agent"], oauth={"SLACK": 22})

        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["total_tools_enabled"] == 4
        assert data["enabled_tools"] == [
            "internal_git_clone",
            "internal_search_slack_messages",
            "internal_slack_send_message",
            "spawn_agent",
        ]
        assert [c["capability_id"] for c in data["capabilities"]] == ["communication", "code-github", "multi-agent"]
        assert data["capabilities"][0] == {
            "capability_id": "communication",
            "capability_name": "Slack",
            "tool_count": 2,
            "requires_oauth": ["SLACK"],
        }
        assert data["capabilities"][2]["requires_oauth"] == []
        # Existing tools are re-enabled; only the Slack one gets the mapped OAuth app
        assert existing.enabled is True
        assert existing.oauth_app_id is None
        assert existing_slack.enabled is True
        assert existing_slack.oauth_app_id == 22
        created = {c.args[0].tool_name: c.args[0] for c in db.add.call_args_list}
        assert set(created) == {"internal_search_slack_messages", "spawn_agent"}
        assert created["internal_search_slack_messages"].oauth_app_id == 22
        assert created["spawn_agent"].oauth_app_id is None
        assert created["spawn_agent"].config == {}
        db.commit.assert_awaited_once()

    def test_unauthorized_oauth_app(self, client, db):
        resp = self._post(client, ["communication"], oauth={"SLACK": 22})
        assert resp.status_code == 404
        db.add.assert_not_called()

    def test_failure_rolls_back(self, client, db):
        db.commit.side_effect = RuntimeError("boom")
        resp = self._post(client, ["multi-agent"])
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to enable capabilities"
        db.rollback.assert_awaited_once()


class TestEnableCapability:
    def test_unknown_capability(self, client):
        resp = client.post(f"/{AGENT_ID}/capabilities/bogus")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Capability 'bogus' not found"

    def test_invalid_agent_id(self, client):
        assert client.post("/bad/capabilities/communication").status_code == 400

    def test_agent_not_found(self, client, db):
        db.agent = None
        assert client.post(f"/{AGENT_ID}/capabilities/communication").status_code == 404

    def test_no_matching_tools(self, client, db):
        resp = client.post(f"/{AGENT_ID}/capabilities/email")
        assert resp.status_code == 200
        assert resp.json()["data"] == {"enabled_tools": [], "capability": "email"}
        db.commit.assert_not_awaited()

    def test_enables_without_body(self, client, db):
        existing = _tool("internal_slack_send_message", enabled=False)
        db.tools = {"internal_slack_send_message": existing}

        resp = client.post(f"/{AGENT_ID}/capabilities/communication")

        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["enabled_tools"] == ["internal_slack_send_message", "internal_search_slack_messages"]
        assert data["capability_name"] == "Slack"
        assert data["requires_oauth"] == ["SLACK"]
        assert existing.enabled is True
        assert existing.oauth_app_id is None
        created = db.add.call_args.args[0]
        assert created.tool_name == "internal_search_slack_messages"
        assert created.oauth_app_id is None

    def test_enables_with_oauth_app(self, client, db):
        existing = _tool("internal_slack_send_message", enabled=False)
        db.tools = {"internal_slack_send_message": existing}
        db.oauth_ids = [5]

        resp = client.post(f"/{AGENT_ID}/capabilities/communication", json={"oauth_app_id": 5})

        assert resp.status_code == 200
        assert existing.oauth_app_id == 5
        assert db.add.call_args.args[0].oauth_app_id == 5

    def test_capability_without_oauth_requirement(self, client, db):
        resp = client.post(f"/{AGENT_ID}/capabilities/multi-agent")
        assert resp.json()["data"]["requires_oauth"] == []
        assert resp.json()["message"] == "Enabled 1 tools for capability 'Multi-Agent'"

    def test_failure_rolls_back(self, client, db):
        db.commit.side_effect = RuntimeError("boom")
        resp = client.post(f"/{AGENT_ID}/capabilities/multi-agent")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to enable capability"
        db.rollback.assert_awaited_once()


class TestDisableCapability:
    def test_unknown_capability(self, client):
        assert client.delete(f"/{AGENT_ID}/capabilities/bogus").status_code == 404

    def test_invalid_agent_id(self, client):
        assert client.delete("/bad/capabilities/communication").status_code == 400

    def test_agent_not_found(self, client, db):
        db.agent = None
        assert client.delete(f"/{AGENT_ID}/capabilities/communication").status_code == 404

    def test_disables_only_matching_tools(self, client, db):
        slack = _tool("internal_slack_send_message")
        git = _tool("internal_git_clone")
        db.tools = {"internal_slack_send_message": slack, "internal_git_clone": git}

        resp = client.delete(f"/{AGENT_ID}/capabilities/communication")

        assert resp.status_code == 200
        assert resp.json()["data"] == {
            "capability": "communication",
            "capability_name": "Slack",
            "disabled_tools": ["internal_slack_send_message"],
        }
        assert slack.enabled is False
        assert git.enabled is True
        db.commit.assert_awaited_once()

    def test_failure_rolls_back(self, client, db):
        db.commit.side_effect = RuntimeError("boom")
        resp = client.delete(f"/{AGENT_ID}/capabilities/communication")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to disable capability"
        db.rollback.assert_awaited_once()
