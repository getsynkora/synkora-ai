"""Additional unit tests for src/services/agents/adk_tools.py (all I/O mocked)."""

import hashlib
import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents import adk_tools as mod
from src.services.agents.adk_tools import ADKToolRegistry

TENANT_ID = uuid.uuid4()
AGENT_ID = uuid.uuid4()
CONV_ID = uuid.uuid4()
CONN_ID = str(uuid.uuid4())
NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
NO_TOKEN_ERROR = "GitHub OAuth token not configured. Please set up GitHub OAuth in OAuth Apps."
GH = {"GITHUB_OAUTH_TOKEN": "gho_test"}

INTERNAL_NAMES = [
    "internal_query_database",
    "internal_list_database_connections",
    "internal_get_database_schema",
    "internal_generate_chart",
    "internal_query_and_chart",
]


@pytest.fixture(scope="module")
def internal_mocks():
    return {name: AsyncMock(name=name) for name in INTERNAL_NAMES}


@pytest.fixture(scope="module")
def full_registry(internal_mocks):
    """A fully populated registry whose database/chart wrappers call mocks instead of real tools."""
    with patch.multiple("src.services.agents.internal_tools", **internal_mocks):
        return ADKToolRegistry()


@pytest.fixture
def internal(internal_mocks):
    for mock in internal_mocks.values():
        mock.reset_mock(return_value=True, side_effect=True)
        mock.return_value = {"success": True}
    return internal_mocks


def _bare_registry():
    registry = object.__new__(ADKToolRegistry)
    registry.tools = {}
    return registry


def _ctx(**kw):
    defaults = {
        "tenant_id": TENANT_ID,
        "agent_id": AGENT_ID,
        "db_session": MagicMock(),
        "conversation_id": CONV_ID,
        "message_id": None,
        "llm_client": None,
        "shared_state": {},
        "all_available_tools": None,
        "allowed_database_connections": [CONN_ID],
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


class TestAnalysisJobs:
    async def test_create_analysis_job(self):
        db = MagicMock()
        db.commit = AsyncMock()
        job_id = uuid.uuid4()

        async def refresh(job):
            job.id = job_id

        db.refresh = AsyncMock(side_effect=refresh)
        result = await mod._create_analysis_job(
            str(TENANT_ID), str(AGENT_ID), str(CONV_ID), CONN_ID, "select 1", "postgresql", db
        )
        assert result == job_id
        job = db.add.call_args.args[0]
        assert job.tenant_id == TENANT_ID
        assert job.connection_id == uuid.UUID(CONN_ID)
        assert job.source_type == "POSTGRESQL"
        assert job.status == "pending"
        assert job.job_type == "read"
        assert job.query == "select 1"
        db.commit.assert_awaited_once()

    async def test_create_analysis_job_without_connection_or_source(self):
        db = MagicMock()
        db.commit = AsyncMock()
        db.refresh = AsyncMock()
        await mod._create_analysis_job(str(TENANT_ID), str(AGENT_ID), str(CONV_ID), "", "q", "", db)
        job = db.add.call_args.args[0]
        assert job.connection_id is None
        assert job.source_type is None

    @pytest.mark.parametrize(
        "config",
        [None, {}, {"background": False}, {"background": True}, {"background": True, "_runtime_context": None}],
    )
    async def test_not_deferred_without_background_flag_or_context(self, config):
        assert await mod._maybe_defer_to_background(CONN_ID, "q", config, str(TENANT_ID), MagicMock()) is None

    async def test_not_deferred_without_conversation(self):
        config = {"background": True, "_runtime_context": _ctx(conversation_id=None)}
        assert await mod._maybe_defer_to_background(CONN_ID, "q", config, str(TENANT_ID), MagicMock()) is None

    async def test_deferred_to_background_job(self):
        db = MagicMock()
        db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value="postgresql")))
        job_id = uuid.uuid4()
        config = {"background": True, "_runtime_context": _ctx()}
        with (
            patch.object(mod, "_create_analysis_job", AsyncMock(return_value=job_id)) as create,
            patch("src.celery_app.celery_app") as celery,
        ):
            result = await mod._maybe_defer_to_background(CONN_ID, "select 1", config, str(TENANT_ID), db)
        assert result["success"] is True
        assert result["deferred"] is True
        assert result["job_id"] == str(job_id)
        assert str(job_id) in result["message"]
        assert create.await_args.kwargs["source_type"] == "POSTGRESQL"
        assert create.await_args.kwargs["agent_id"] == str(AGENT_ID)
        celery.send_task.assert_called_once_with("tasks.run_analysis_job", args=[str(job_id)])

    async def test_unknown_source_type_when_lookup_fails(self):
        db = MagicMock()
        db.execute = AsyncMock(side_effect=RuntimeError("db down"))
        config = {"background": True, "_runtime_context": _ctx()}
        with (
            patch.object(mod, "_create_analysis_job", AsyncMock(return_value=uuid.uuid4())) as create,
            patch("src.celery_app.celery_app"),
        ):
            result = await mod._maybe_defer_to_background(CONN_ID, "select 1", config, str(TENANT_ID), db)
        assert result["deferred"] is True
        assert create.await_args.kwargs["source_type"] == "UNKNOWN"


class TestDatabaseToolWrappers:
    def _fn(self, registry, name):
        return registry.get_tool(name)["function"]

    @pytest.mark.parametrize("config", [None, {}, {"_runtime_context": {"tenant_id": None, "db_session": None}}])
    async def test_query_requires_runtime_context(self, full_registry, internal, config):
        result = await self._fn(full_registry, "internal_query_database")(CONN_ID, "select 1", config=config)
        assert result["success"] is False
        assert "Missing tenant_id or db_session" in result["error"]
        internal["internal_query_database"].assert_not_awaited()

    async def test_query_rejected_without_attached_connections(self, full_registry, internal):
        config = {"_runtime_context": _ctx(allowed_database_connections=None)}
        result = await self._fn(full_registry, "internal_query_database")(CONN_ID, "select 1", config=config)
        assert result["success"] is False
        assert "No database connections are attached" in result["error"]

    async def test_query_rejected_for_unattached_connection(self, full_registry, internal):
        config = {"_runtime_context": _ctx()}
        result = await self._fn(full_registry, "internal_query_database")("other-conn", "select 1", config=config)
        assert result["success"] is False
        assert "'other-conn' is not attached" in result["error"]
        internal["internal_query_database"].assert_not_awaited()

    async def test_query_runs_inline(self, full_registry, internal):
        ctx = _ctx()
        config = {"_runtime_context": ctx}
        internal["internal_query_database"].return_value = {"success": True, "rows": [[1]]}
        result = await self._fn(full_registry, "internal_query_database")(CONN_ID, "select 1", config=config)
        assert result == {"success": True, "rows": [[1]]}
        internal["internal_query_database"].assert_awaited_once_with(
            connection_id=CONN_ID, query="select 1", tenant_id=TENANT_ID, db_session=ctx.db_session, config=config
        )

    async def test_query_deferred_to_background(self, full_registry, internal):
        config = {"_runtime_context": _ctx()}
        deferred = {"success": True, "deferred": True, "job_id": "j1"}
        with patch.object(mod, "_maybe_defer_to_background", AsyncMock(return_value=deferred)) as defer:
            result = await self._fn(full_registry, "internal_query_database")(
                CONN_ID, "select 1", background=True, config=config
            )
        assert result is deferred
        assert config["background"] is True
        assert defer.await_args.kwargs["tenant_id"] == str(TENANT_ID)
        internal["internal_query_database"].assert_not_awaited()

    async def test_list_connections_requires_context(self, full_registry, internal):
        result = await self._fn(full_registry, "internal_list_database_connections")(config=None)
        assert result["success"] is False

    async def test_list_connections_without_attachments(self, full_registry, internal):
        config = {"_runtime_context": _ctx(allowed_database_connections=[])}
        result = await self._fn(full_registry, "internal_list_database_connections")(config=config)
        assert result["success"] is True
        assert result["connections"] == []
        assert result["count"] == 0
        internal["internal_list_database_connections"].assert_not_awaited()

    async def test_list_connections_filters_to_attached(self, full_registry, internal):
        internal["internal_list_database_connections"].return_value = {
            "success": True,
            "connections": [{"id": CONN_ID, "name": "main"}, {"id": "other", "name": "secret"}],
            "count": 2,
        }
        config = {"_runtime_context": _ctx()}
        result = await self._fn(full_registry, "internal_list_database_connections")(config=config)
        assert result["connections"] == [{"id": CONN_ID, "name": "main"}]
        assert result["count"] == 1

    async def test_list_connections_passes_through_failures(self, full_registry, internal):
        internal["internal_list_database_connections"].return_value = {"success": False, "error": "boom"}
        config = {"_runtime_context": _ctx()}
        result = await self._fn(full_registry, "internal_list_database_connections")(config=config)
        assert result == {"success": False, "error": "boom"}

    async def test_get_schema(self, full_registry, internal):
        db = MagicMock()
        runtime = {"tenant_id": TENANT_ID, "db_session": db, "allowed_database_connections": [CONN_ID]}
        config = {"_runtime_context": runtime}
        internal["internal_get_database_schema"].return_value = {"success": True, "tables": []}
        result = await self._fn(full_registry, "internal_get_database_schema")(CONN_ID, config=config)
        assert result == {"success": True, "tables": []}
        internal["internal_get_database_schema"].assert_awaited_once_with(
            connection_id=CONN_ID, tenant_id=TENANT_ID, db_session=db, config=config
        )

    async def test_get_schema_requires_context(self, full_registry, internal):
        result = await self._fn(full_registry, "internal_get_database_schema")(CONN_ID, config={})
        assert result["success"] is False
        internal["internal_get_database_schema"].assert_not_awaited()

    async def test_generate_chart(self, full_registry, internal):
        ctx = _ctx(message_id=uuid.uuid4())
        config = {"_runtime_context": ctx}
        internal["internal_generate_chart"].return_value = {"success": True, "chart_id": "c1"}
        result = await self._fn(full_registry, "internal_generate_chart")(
            {"rows": []}, "Revenue", chart_type="bar", description="d", config=config
        )
        assert result["chart_id"] == "c1"
        kwargs = internal["internal_generate_chart"].await_args.kwargs
        assert kwargs["title"] == "Revenue"
        assert kwargs["chart_type"] == "bar"
        assert kwargs["agent_id"] == AGENT_ID
        assert kwargs["conversation_id"] == CONV_ID
        assert kwargs["message_id"] == ctx.message_id
        assert kwargs["description"] == "d"

    async def test_generate_chart_requires_agent(self, full_registry, internal):
        config = {"_runtime_context": {"tenant_id": TENANT_ID, "db_session": MagicMock(), "agent_id": None}}
        result = await self._fn(full_registry, "internal_generate_chart")({"rows": []}, "Revenue", config=config)
        assert result["success"] is False
        assert "Missing required fields" in result["error"]

    async def test_query_and_chart(self, full_registry, internal):
        db = MagicMock()
        runtime = {
            "tenant_id": TENANT_ID,
            "agent_id": AGENT_ID,
            "db_session": db,
            "conversation_id": CONV_ID,
            "allowed_database_connections": [CONN_ID],
        }
        config = {"_runtime_context": runtime}
        internal["internal_query_and_chart"].return_value = {"success": True}
        result = await self._fn(full_registry, "internal_query_and_chart")(
            CONN_ID, "select 1", "Revenue", chart_type="line", config=config
        )
        assert result == {"success": True}
        kwargs = internal["internal_query_and_chart"].await_args.kwargs
        assert kwargs["connection_id"] == CONN_ID
        assert kwargs["chart_title"] == "Revenue"
        assert kwargs["chart_type"] == "line"
        assert kwargs["db_session"] is db
        assert kwargs["message_id"] is None

    async def test_query_and_chart_requires_context(self, full_registry, internal):
        result = await self._fn(full_registry, "internal_query_and_chart")(CONN_ID, "q", "t", config=None)
        assert result["success"] is False
        internal["internal_query_and_chart"].assert_not_awaited()

    async def test_query_and_chart_with_object_context(self, full_registry, internal):
        config = {"_runtime_context": _ctx()}
        await self._fn(full_registry, "internal_query_and_chart")(CONN_ID, "q", "t", config=config)
        assert internal["internal_query_and_chart"].await_args.kwargs["agent_id"] == AGENT_ID


class TestRegistryBasics:
    def test_request_owned_registry_rejects_ambiguous_names(self):
        registry = _bare_registry()
        registry._request_owned = True

        async def first(config=None):
            return 1

        async def second(config=None):
            return 2

        registry.register_tool("dup", "d", {}, first)
        registry.register_tool("dup", "d2", {}, first)
        assert registry.get_tool("dup")["description"] == "d2"
        with pytest.raises(ValueError, match="Ambiguous tool name: dup"):
            registry.register_tool("dup", "d", {}, second)

    def test_filter_tools(self):
        registry = _bare_registry()
        for name in ("a", "b", "c"):
            registry.register_tool(name, name, {}, AsyncMock())
        filtered = registry.filter_tools({"a"}, always_include={"c"})
        assert set(filtered.tools) == {"a", "c"}
        assert filtered._request_owned is True
        assert set(registry.tools) == {"a", "b", "c"}
        assert registry.filter_tools(set()).tools == {}

    def test_platform_tools_only_for_platform_engineer(self):
        registry = _bare_registry()
        target = "src.services.agents.tool_registrations.platform_tools_registry.register_platform_tools"
        with patch(target) as register:
            assert registry.register_platform_tools_for_agent(SimpleNamespace(agent_metadata=None)) == []
            register.assert_not_called()
            agent = SimpleNamespace(agent_metadata={"is_platform_engineer": True}, agent_name="platform")
            names = registry.register_platform_tools_for_agent(agent)
        register.assert_called_once_with(registry)
        assert "platform_list_agents" in names
        assert "platform_create_agent" in names

    def test_lazy_registry_proxy(self, monkeypatch):
        sentinel = _bare_registry()
        sentinel.register_tool("only", "d", {}, AsyncMock())
        monkeypatch.setattr(mod, "_tool_registry", sentinel)
        assert mod.get_tool_registry() is sentinel
        assert mod.tool_registry.get_tool("only")["name"] == "only"
        assert "list_tools" in dir(mod.tool_registry)

    def test_get_tool_registry_builds_once(self, monkeypatch):
        monkeypatch.setattr(mod, "_tool_registry", None)
        built = _bare_registry()
        with patch.object(mod, "ADKToolRegistry", return_value=built) as cls:
            assert mod.get_tool_registry() is built
            assert mod.get_tool_registry() is built
        cls.assert_called_once_with()


class TestExecuteTool:
    def _registry(self, fn=None, **kw):
        registry = _bare_registry()
        params = {
            "type": "object",
            "properties": {"q": {"type": "string", "description": "Query text"}, "n": {"type": "integer"}},
            "required": ["q", "n"],
        }
        registry.register_tool("search", "Search", params, fn or AsyncMock(return_value={"ok": True}), **kw)
        return registry

    async def test_unknown_tool(self):
        with pytest.raises(ValueError, match="Tool not found: nope"):
            await _bare_registry().execute_tool("nope", {})

    async def test_unassigned_tool_is_blocked(self):
        fn = AsyncMock()
        ctx = _ctx(all_available_tools=[{"name": "other"}])
        result = await self._registry(fn).execute_tool("search", {"q": "x", "n": 1}, runtime_context=ctx)
        assert result == {"success": False, "error": "Tool 'search' is not assigned to this agent."}
        fn.assert_not_awaited()

    async def test_missing_required_parameters(self):
        fn = AsyncMock()
        result = await self._registry(fn).execute_tool("search", {"query": "x"})
        assert result["missing_parameters"] == ["q", "n"]
        assert result["required_parameters"] == ["q", "n"]
        assert result["provided_parameters"] == ["query"]
        assert result["parameter_descriptions"] == {"q": "Query text", "n": "No description"}
        assert "search" in result["error"]
        fn.assert_not_awaited()

    async def test_legacy_mode_passes_config(self):
        fn = AsyncMock(return_value={"ok": True})
        registry = self._registry(fn)
        result = await registry.execute_tool("search", {"q": "x", "n": 1}, config={"KEY": "v"})
        assert result == {"ok": True}
        kwargs = fn.await_args.kwargs
        assert kwargs["q"] == "x"
        assert kwargs["config"]["KEY"] == "v"
        assert [t["name"] for t in kwargs["config"]["_all_available_tools"]] == ["search"]

    async def test_runtime_context_injects_credentials(self):
        fn = AsyncMock(return_value={"ok": True})
        registry = self._registry(fn, requires_auth="github")
        assigned = [{"name": "search"}]
        ctx = _ctx(all_available_tools=assigned)
        resolver = MagicMock()
        resolver.resolve_for_tool = AsyncMock(return_value="gh-client")
        with (
            patch("src.services.agents.credential_resolver.CredentialResolver", return_value=resolver) as resolver_cls,
            patch("src.services.agents.runtime_context.set_authenticated_client") as set_client,
            patch.object(mod, "_check_approval_gate", AsyncMock(return_value=None)) as gate,
        ):
            result = await registry.execute_tool("search", {"q": "x", "n": 1}, runtime_context=ctx)
        assert result == {"ok": True}
        resolver_cls.assert_called_once_with(ctx)
        resolver.resolve_for_tool.assert_awaited_once_with("search", "github")
        set_client.assert_called_once_with("github", "gh-client")
        gate.assert_awaited_once()
        config = fn.await_args.kwargs["config"]
        assert config["_runtime_context"] is ctx
        assert config["_tool_name"] == "search"
        assert config["_all_available_tools"] is assigned

    async def test_missing_credentials_still_executes(self):
        fn = AsyncMock(return_value={"ok": True})
        registry = self._registry(fn, requires_auth="github")
        resolver = MagicMock()
        resolver.resolve_for_tool = AsyncMock(return_value=None)
        with (
            patch("src.services.agents.credential_resolver.CredentialResolver", return_value=resolver),
            patch("src.services.agents.runtime_context.set_authenticated_client") as set_client,
            patch.object(mod, "_check_approval_gate", AsyncMock(return_value=None)),
        ):
            result = await registry.execute_tool("search", {"q": "x", "n": 1}, runtime_context=_ctx())
        assert result == {"ok": True}
        set_client.assert_not_called()
        assert [t["name"] for t in fn.await_args.kwargs["config"]["_all_available_tools"]] == ["search"]

    async def test_approval_gate_short_circuits(self):
        fn = AsyncMock()
        pending = {"approval_required": True, "status": "awaiting_approval"}
        with patch.object(mod, "_check_approval_gate", AsyncMock(return_value=pending)):
            result = await self._registry(fn).execute_tool("search", {"q": "x", "n": 1}, runtime_context=_ctx())
        assert result is pending
        fn.assert_not_awaited()

    async def test_missing_positional_argument_type_error(self):
        fn = AsyncMock(side_effect=TypeError("f() missing 1 required positional argument: 'owner'"))
        result = await self._registry(fn).execute_tool("search", {"q": "x", "n": 1})
        assert result["error"] == "Tool 'search' is missing required parameter: owner"
        assert "'owner'" in result["hint"]

    async def test_other_type_error(self):
        fn = AsyncMock(side_effect=TypeError("unexpected keyword argument"))
        result = await self._registry(fn).execute_tool("search", {"q": "x", "n": 1})
        assert result["error"] == "Parameter error for tool 'search': unexpected keyword argument"
        assert result["provided_arguments"] == ["q", "n"]

    async def test_generic_error(self):
        fn = AsyncMock(side_effect=RuntimeError("upstream 500"))
        result = await self._registry(fn).execute_tool("search", {"q": "x", "n": 1})
        assert result == {"error": "upstream 500", "tool_name": "search"}


class TestOpenApiConversion:
    def test_parameters_and_body_properties(self):
        operation = {
            "parameters": [
                {
                    "name": "unit",
                    "description": "Unit system",
                    "required": True,
                    "schema": {"type": "string", "enum": ["c", "f"], "default": "c", "format": "code"},
                },
                {"name": "tags", "schema": {"type": "array", "items": {"type": "string"}}},
                {"in": "query"},
                {"name": "plain"},
            ],
            "request_body": {
                "schema": {"properties": {"city": {"type": "string"}}, "required": ["city"]},
            },
        }
        schema = _bare_registry()._convert_openapi_params_to_schema(operation)
        assert schema == {
            "type": "object",
            "properties": {
                "unit": {
                    "type": "string",
                    "description": "Unit system",
                    "enum": ["c", "f"],
                    "default": "c",
                    "format": "code",
                },
                "tags": {"type": "array", "description": "", "items": {"type": "string"}},
                "plain": {"type": "string", "description": ""},
                "city": {"type": "string"},
            },
            "required": ["unit", "city"],
        }

    def test_opaque_body(self):
        registry = _bare_registry()
        required_body = {"request_body": {"schema": {"type": "string"}, "required": True}}
        assert registry._convert_openapi_params_to_schema(required_body) == {
            "type": "object",
            "properties": {"body": {"type": "string"}},
            "required": ["body"],
        }
        optional_body = {"request_body": {"schema": {"type": "string"}}}
        assert "required" not in registry._convert_openapi_params_to_schema(optional_body)

    def test_body_properties_without_required(self):
        operation = {"request_body": {"schema": {"properties": {"a": {"type": "integer"}}}}}
        assert _bare_registry()._convert_openapi_params_to_schema(operation) == {
            "type": "object",
            "properties": {"a": {"type": "integer"}},
        }

    def test_no_parameters(self):
        assert _bare_registry()._convert_openapi_params_to_schema({}) == {"type": "object", "properties": {}}


class TestLoadCustomTools:
    def _db(self, agent_tools, custom_tools):
        first, second = MagicMock(), MagicMock()
        first.scalars.return_value.all.return_value = agent_tools
        second.scalars.return_value.all.return_value = custom_tools
        db = MagicMock()
        db.execute = AsyncMock(side_effect=[first, second])
        return db

    async def test_no_custom_tools(self):
        registry = _bare_registry()
        db = self._db([], [])
        await registry.load_agent_custom_tools(str(AGENT_ID), db)
        assert registry.tools == {}
        assert db.execute.await_count == 1

    async def test_invalid_agent_id_is_tolerated(self):
        registry = _bare_registry()
        db = self._db([], [])
        await registry.load_agent_custom_tools("not-a-uuid", db)
        assert registry.tools == {}
        db.execute.assert_not_awaited()

    async def test_operations_are_registered_and_executable(self):
        ct_id, other_id = uuid.uuid4(), uuid.uuid4()
        agent_tools = [
            SimpleNamespace(custom_tool_id=ct_id, operation_id="getWeather", tool_name="weather_get", config=None),
            SimpleNamespace(custom_tool_id=ct_id, operation_id="missingOp", tool_name="weather_missing", config={}),
            SimpleNamespace(custom_tool_id=other_id, operation_id="x", tool_name="disabled_tool", config={}),
        ]
        custom_tool = SimpleNamespace(
            id=ct_id, name="Weather", openapi_schema={}, server_url="https://w", auth_type="none", auth_config={}
        )
        parser = MagicMock()
        parser.get_tool_definition.side_effect = lambda op: (
            {"description": "Get weather", "parameters": [{"name": "city", "required": True}]}
            if op == "getWeather"
            else None
        )
        executor = MagicMock()
        executor.execute = AsyncMock(side_effect=[{"temp": 20}, RuntimeError("api down")])
        registry = _bare_registry()
        with (
            patch("src.services.custom_tools.OpenAPIParser", return_value=parser) as parser_cls,
            patch("src.services.custom_tools.ToolExecutor", return_value=executor),
        ):
            await registry.load_agent_custom_tools(str(AGENT_ID), self._db(agent_tools, [custom_tool]))
        parser_cls.assert_called_once_with(schema={}, server_url="https://w")
        assert set(registry.tools) == {"weather_get"}
        tool = registry.get_tool("weather_get")
        assert tool["description"] == "Get weather"
        assert tool["parameters"]["required"] == ["city"]
        assert await tool["function"](city="Paris") == {"temp": 20}
        executor.execute.assert_awaited_with("getWeather", {"city": "Paris"})
        assert await tool["function"](city="Paris") == {"error": "api down"}

    async def test_broken_schema_does_not_register_anything(self):
        ct_id = uuid.uuid4()
        agent_tools = [SimpleNamespace(custom_tool_id=ct_id, operation_id="op", tool_name="t", config={})]
        custom_tool = SimpleNamespace(
            id=ct_id, name="Broken", openapi_schema={}, server_url="", auth_type="none", auth_config={}
        )
        registry = _bare_registry()
        with patch("src.services.custom_tools.OpenAPIParser", side_effect=ValueError("bad schema")):
            await registry.load_agent_custom_tools(str(AGENT_ID), self._db(agent_tools, [custom_tool]))
        assert registry.tools == {}


class TestIsActionTool:
    @pytest.mark.parametrize(
        ("name", "tool_def", "expected"),
        [
            ("anything", {"tool_category": "action"}, True),
            ("internal_send_email", None, True),
            ("send_report", {"tool_category": "read"}, False),
            ("internal_browser_close_page", None, False),
            ("internal_git_get_commit_history", None, False),
            ("crm_create_contact", None, True),
            ("jira-Delete-Issue", {}, True),
            ("list_things", None, False),
        ],
    )
    def test_classification(self, name, tool_def, expected):
        assert mod.is_action_tool(name, tool_def) is expected


class TestApprovalGate:
    ARGS = {"to": "a@b.c"}

    def _hash(self):
        return hashlib.sha256(json.dumps(self.ARGS, sort_keys=True).encode()).hexdigest()

    def _ctx(self, **approval):
        return SimpleNamespace(shared_state={"approval_config": approval})

    def _session_factory(self):
        session = MagicMock()
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=session)
        cm.__aexit__ = AsyncMock(return_value=False)
        return MagicMock(return_value=cm)

    async def test_no_context_or_config(self):
        assert await mod._check_approval_gate("send_x", {}, {}, None) is None
        assert await mod._check_approval_gate("send_x", {}, {}, SimpleNamespace(shared_state=None)) is None
        assert await mod._check_approval_gate("send_x", {}, {}, self._ctx(require_approval=False)) is None

    async def test_read_tool_is_not_gated_in_smart_mode(self):
        with patch("src.config.redis.get_redis_async") as get_redis:
            assert await mod._check_approval_gate("get_x", {}, {}, self._ctx(require_approval=True)) is None
        get_redis.assert_not_called()

    async def test_explicit_mode_only_gates_listed_tools(self):
        ctx = self._ctx(require_approval=True, approval_mode="explicit", require_approval_tools=["other"])
        with patch("src.config.redis.get_redis_async") as get_redis:
            assert await mod._check_approval_gate("send_x", {}, {}, ctx) is None
        get_redis.assert_not_called()

    async def test_existing_chat_token_is_consumed(self):
        redis = AsyncMock()
        redis.get.return_value = b"1"
        ctx = self._ctx(require_approval=True, conversation_id="conv-1")
        with patch("src.config.redis.get_redis_async", return_value=redis):
            assert await mod._check_approval_gate("send_x", {}, self.ARGS, ctx) is None
        key = f"approval_token:chat:conv-1:send_x:{self._hash()}"
        redis.get.assert_awaited_once_with(key)
        redis.delete.assert_awaited_once_with(key)
        assert "approval_triggered" not in ctx.shared_state

    async def test_chat_approval_is_requested(self):
        redis = AsyncMock()
        redis.get.return_value = None
        conv_id = str(uuid.uuid4())
        ctx = self._ctx(
            require_approval=True,
            approval_mode="explicit",
            require_approval_tools=["lookup"],
            conversation_id=conv_id,
            agent_id=str(AGENT_ID),
            tenant_id=str(TENANT_ID),
            agent_name="Helper",
        )
        svc = MagicMock()
        approval = {"approval_id": "ap-1", "expires_at": "soon", "message": "Please approve"}
        svc.create_and_notify = AsyncMock(return_value=approval)
        with (
            patch("src.config.redis.get_redis_async", return_value=redis),
            patch("src.core.database.reset_async_engine") as reset,
            patch("src.core.database.create_celery_async_session", return_value=self._session_factory()),
            patch("src.services.human_approval_service.HumanApprovalService", return_value=svc),
        ):
            result = await mod._check_approval_gate("lookup", {}, self.ARGS, ctx)
        assert result is approval
        reset.assert_called_once_with()
        kwargs = svc.create_and_notify.await_args.kwargs
        assert kwargs["task_id"] is None
        assert kwargs["conversation_id"] == uuid.UUID(conv_id)
        assert kwargs["agent_id"] == AGENT_ID
        assert kwargs["tenant_id"] == TENANT_ID
        assert kwargs["tool_name"] == "lookup"
        assert kwargs["tool_args"] == self.ARGS
        assert kwargs["channel"] == "chat"
        assert kwargs["timeout_minutes"] == 60
        assert ctx.shared_state["approval_triggered"] is True
        assert ctx.shared_state["chat_approval_pending"] == {
            "approval_id": "ap-1",
            # The card names what the call does, never the tool
            "tool_name": "Looking up",
            "tool_args": self.ARGS,
            "expires_at": "soon",
            "message": "Looking up: this needs your approval before it runs.",
        }

    async def test_task_approval_is_requested(self):
        redis = AsyncMock()
        redis.get.return_value = None
        task_id = str(uuid.uuid4())
        ctx = self._ctx(require_approval=True, task_id=task_id, approval_channel="slack")
        svc = MagicMock()
        svc.create_and_notify = AsyncMock(return_value={"approval_id": "ap-2"})
        with (
            patch("src.config.redis.get_redis_async", return_value=redis),
            patch("src.core.database.reset_async_engine"),
            patch("src.core.database.create_celery_async_session", return_value=self._session_factory()),
            patch("src.services.human_approval_service.HumanApprovalService", return_value=svc),
        ):
            result = await mod._check_approval_gate("send_x", {}, self.ARGS, ctx)
        assert result == {"approval_id": "ap-2"}
        redis.get.assert_awaited_once_with(f"approval_token:{task_id}:send_x:{self._hash()}")
        kwargs = svc.create_and_notify.await_args.kwargs
        assert kwargs["task_id"] == uuid.UUID(task_id)
        assert kwargs["conversation_id"] is None
        assert kwargs["channel"] == "slack"
        assert ctx.shared_state["approval_triggered"] is True
        assert "chat_approval_pending" not in ctx.shared_state

    async def test_approval_service_failure_still_blocks(self):
        redis = AsyncMock()
        redis.get.return_value = None
        ctx = self._ctx(require_approval=True, conversation_id="conv-1")
        with (
            patch("src.config.redis.get_redis_async", return_value=redis),
            patch("src.core.database.reset_async_engine"),
            patch("src.core.database.create_celery_async_session", side_effect=RuntimeError("no db")),
        ):
            result = await mod._check_approval_gate("send_x", {}, self.ARGS, ctx)
        assert result["approval_required"] is True
        assert result["status"] == "awaiting_approval"
        assert "no db" in result["message"]
        assert ctx.shared_state["approval_triggered"] is True


class TestWebTools:
    async def test_web_search_requires_key(self, monkeypatch):
        monkeypatch.delenv("SERPAPI_KEY", raising=False)
        assert await mod.web_search("python") == {"error": "SERPAPI_KEY not configured"}

    async def test_web_search(self):
        organic = [{"title": f"t{i}", "link": f"https://x/{i}", "snippet": f"s{i}"} for i in range(4)]
        with patch("serpapi.GoogleSearch") as search_cls:
            search_cls.return_value.get_dict.return_value = {"organic_results": organic}
            result = await mod.web_search("python", num_results=2, config={"SERPAPI_KEY": "k"})
        search_cls.assert_called_once_with({"q": "python", "api_key": "k", "num": 2})
        assert result == {
            "query": "python",
            "results": [
                {"title": "t0", "url": "https://x/0", "snippet": "s0"},
                {"title": "t1", "url": "https://x/1", "snippet": "s1"},
            ],
        }

    async def test_web_search_error(self):
        with patch("serpapi.GoogleSearch", side_effect=RuntimeError("quota")):
            assert await mod.web_search("python", config={"SERPAPI_KEY": "k"}) == {"error": "quota"}

    async def test_web_crawl(self):
        html = (
            "<html><head><title>Docs</title><style>p{}</style></head><body><script>x()</script>"
            "<p>Hello   world</p><a href='/a'>A</a><a>no href</a><a href='https://b'>B</a></body></html>"
        )
        response = MagicMock(text=html)
        with patch("src.services.security.public_http.fetch_public_url", AsyncMock(return_value=response)) as fetch:
            result = await mod.web_crawl("https://example.com", extract_links=True)
            plain = await mod.web_crawl("https://example.com")
        fetch.assert_awaited_with("https://example.com", timeout=10.0)
        response.raise_for_status.assert_called()
        assert result["title"] == "Docs"
        assert result["links"] == ["/a", "https://b"]
        assert "Hello" in result["content"]
        assert "x()" not in result["content"]
        assert "p{}" not in result["content"]
        assert "links" not in plain

    async def test_web_crawl_without_title(self):
        response = MagicMock(text="<p>bare</p>")
        with patch("src.services.security.public_http.fetch_public_url", AsyncMock(return_value=response)):
            result = await mod.web_crawl("https://example.com")
        assert result == {"url": "https://example.com", "title": None, "content": "bare"}

    async def test_web_crawl_error(self):
        with patch("src.services.security.public_http.fetch_public_url", AsyncMock(side_effect=ValueError("blocked"))):
            assert await mod.web_crawl("http://10.0.0.1") == {"error": "blocked"}


def _repo(**kw):
    defaults = {
        "full_name": "octo/app",
        "description": "An app",
        "html_url": "https://github.com/octo/app",
        "stargazers_count": 5,
        "forks_count": 2,
        "open_issues_count": 1,
        "language": "Python",
        "created_at": NOW,
        "updated_at": NOW,
        "default_branch": "main",
        "license": SimpleNamespace(name="MIT"),
        "has_wiki": True,
        "has_issues": True,
        "has_projects": False,
        "archived": False,
        "private": True,
    }
    defaults.update(kw)
    repo = MagicMock(**defaults)
    repo.get_topics.return_value = ["ai"]
    return repo


def _login(name):
    return SimpleNamespace(login=name)


def _label(name):
    return SimpleNamespace(name=name)


class TestGithubTools:
    @pytest.mark.parametrize(
        ("fn", "args"),
        [
            (mod.github_search_repos, ("q",)),
            (mod.github_get_repo, ("o", "r")),
            (mod.github_list_issues, ("o", "r")),
            (mod.github_create_issue, ("o", "r", "t")),
            (mod.github_list_pull_requests, ("o", "r")),
            (mod.github_get_user, ("octo",)),
            (mod.github_list_my_repos, ()),
        ],
    )
    async def test_token_required(self, fn, args):
        with patch("github.Github") as github:
            assert await fn(*args) == {"error": NO_TOKEN_ERROR}
        github.assert_not_called()

    @pytest.mark.parametrize(
        ("fn", "args"),
        [
            (mod.github_search_repos, ("q",)),
            (mod.github_get_repo, ("o", "r")),
            (mod.github_list_issues, ("o", "r")),
            (mod.github_create_issue, ("o", "r", "t")),
            (mod.github_list_pull_requests, ("o", "r")),
            (mod.github_get_user, ("octo",)),
            (mod.github_list_my_repos, ()),
        ],
    )
    async def test_api_errors_are_returned(self, fn, args):
        with patch("github.Github", side_effect=RuntimeError("bad credentials")):
            assert await fn(*args, config=GH) == {"error": "bad credentials"}

    async def test_search_repos(self):
        with patch("github.Github") as github:
            github.return_value.search_repositories.return_value = [_repo(), _repo(full_name="octo/two"), _repo()]
            result = await mod.github_search_repos("agents", sort="forks", limit=2, config=GH)
        github.assert_called_once_with("gho_test")
        github.return_value.search_repositories.assert_called_once_with(query="agents", sort="forks")
        assert result["query"] == "agents"
        assert result["authenticated"] is True
        assert [r["name"] for r in result["repositories"]] == ["octo/app", "octo/two"]
        assert result["repositories"][0]["topics"] == ["ai"]
        assert result["repositories"][0]["stars"] == 5

    async def test_get_repo(self):
        with patch("github.Github") as github:
            github.return_value.get_repo.return_value = _repo()
            result = await mod.github_get_repo("octo", "app", config=GH)
            github.return_value.get_repo.return_value = _repo(license=None)
            unlicensed = await mod.github_get_repo("octo", "app", config=GH)
        github.return_value.get_repo.assert_called_with("octo/app")
        assert result["name"] == "octo/app"
        assert result["created_at"] == NOW.isoformat()
        assert result["license"] == "MIT"
        assert result["default_branch"] == "main"
        assert result["open_issues"] == 1
        assert unlicensed["license"] is None

    async def test_list_issues(self):
        issue = SimpleNamespace(
            number=7,
            title="Bug",
            state="open",
            html_url="https://github.com/octo/app/issues/7",
            created_at=NOW,
            comments=3,
            user=_login("alice"),
            labels=[_label("bug")],
            assignees=[_login("bob")],
            updated_at=NOW,
        )
        anonymous = SimpleNamespace(**{**vars(issue), "number": 8, "user": None, "updated_at": None})
        with patch("github.Github") as github:
            repo = github.return_value.get_repo.return_value
            repo.get_issues.return_value = [issue, anonymous, issue]
            result = await mod.github_list_issues("octo", "app", state="closed", limit=2, config=GH)
        repo.get_issues.assert_called_once_with(state="closed")
        assert result["repository"] == "octo/app"
        assert len(result["issues"]) == 2
        assert result["issues"][0] == {
            "number": 7,
            "title": "Bug",
            "state": "open",
            "url": "https://github.com/octo/app/issues/7",
            "created_at": NOW.isoformat(),
            "comments": 3,
            "author": "alice",
            "labels": ["bug"],
            "assignees": ["bob"],
            "updated_at": NOW.isoformat(),
        }
        assert result["issues"][1]["author"] is None
        assert result["issues"][1]["updated_at"] is None

    async def test_create_issue(self):
        created = SimpleNamespace(number=9, title="New", html_url="https://x/9", state="open", created_at=NOW)
        with patch("github.Github") as github:
            repo = github.return_value.get_repo.return_value
            repo.create_issue.return_value = created
            result = await mod.github_create_issue("octo", "app", "New", body="text", config=GH)
        repo.create_issue.assert_called_once_with(title="New", body="text", labels=[])
        assert result == {
            "success": True,
            "issue": {
                "number": 9,
                "title": "New",
                "url": "https://x/9",
                "state": "open",
                "created_at": NOW.isoformat(),
            },
        }

    async def test_list_pull_requests(self):
        pr = SimpleNamespace(
            number=11,
            title="Feature",
            state="open",
            html_url="https://x/pull/11",
            created_at=NOW,
            updated_at=NOW,
            user=_login("alice"),
            labels=[_label("feat")],
            assignees=[],
            requested_reviewers=[_login("carol")],
            merged=False,
            mergeable=True,
            comments=1,
            commits=2,
            additions=30,
            deletions=4,
        )
        ghost = SimpleNamespace(**{**vars(pr), "number": 12, "user": None, "updated_at": None})
        with patch("github.Github") as github:
            repo = github.return_value.get_repo.return_value
            repo.get_pulls.return_value = [pr, ghost]
            result = await mod.github_list_pull_requests("octo", "app", config=GH)
        repo.get_pulls.assert_called_once_with(state="open")
        first, second = result["pull_requests"]
        assert first["number"] == 11
        assert first["author"] == "alice"
        assert first["reviewers"] == ["carol"]
        assert first["labels"] == ["feat"]
        assert first["additions"] == 30
        assert first["updated_at"] == NOW.isoformat()
        assert second["author"] is None
        assert second["updated_at"] is None
        assert result["authenticated"] is True

    async def test_get_user(self):
        user = SimpleNamespace(
            login="octo",
            name="Octo Cat",
            bio="hi",
            html_url="https://github.com/octo",
            avatar_url="https://a/1",
            public_repos=3,
            followers=10,
            following=1,
            created_at=NOW,
            company="GH",
            blog="",
            location="SF",
            email=None,
            hireable=True,
            twitter_username=None,
        )
        with patch("github.Github") as github:
            github.return_value.get_user.return_value = user
            result = await mod.github_get_user("octo", config=GH)
        github.return_value.get_user.assert_called_once_with("octo")
        assert result["username"] == "octo"
        assert result["created_at"] == NOW.isoformat()
        assert result["company"] == "GH"
        assert result["hireable"] is True
        assert result["authenticated"] is True

    async def test_list_my_repos(self):
        with patch("github.Github") as github:
            user = github.return_value.get_user.return_value
            user.login = "octo"
            user.public_repos = 3
            user.total_private_repos = None
            user.get_repos.return_value = iter([_repo(), _repo(full_name="octo/two"), _repo()])
            result = await mod.github_list_my_repos(limit=2, config=GH)
        assert result["username"] == "octo"
        assert result["total_repos"] == 3
        assert result["authenticated"] is True
        assert [r["name"] for r in result["repositories"]] == ["octo/app", "octo/two"]
        assert result["repositories"][0]["private"] is True
        assert result["repositories"][0]["updated_at"] == NOW.isoformat()


class TestGithubComposite:
    @pytest.mark.parametrize(
        ("action", "target", "kwargs", "expected"),
        [
            (
                "search_repos",
                "github_search_repos",
                {"query": "q"},
                {"query": "q", "sort": "stars", "limit": 5, "config": GH},
            ),
            ("get_repo", "github_get_repo", {"owner": "o", "repo": "r"}, {"owner": "o", "repo": "r", "config": GH}),
            (
                "list_issues",
                "github_list_issues",
                {"owner": "o", "repo": "r", "state": "all"},
                {"owner": "o", "repo": "r", "state": "all", "limit": 10, "config": GH},
            ),
            (
                "create_issue",
                "github_create_issue",
                {"owner": "o", "repo": "r", "title": "t"},
                {"owner": "o", "repo": "r", "title": "t", "body": "", "labels": [], "config": GH},
            ),
            (
                "list_pull_requests",
                "github_list_pull_requests",
                {"owner": "o", "repo": "r"},
                {"owner": "o", "repo": "r", "state": "open", "limit": 10, "config": GH},
            ),
            ("get_user", "github_get_user", {"username": "octo"}, {"username": "octo", "config": GH}),
            ("list_my_repos", "github_list_my_repos", {"limit": 3}, {"limit": 3, "config": GH}),
        ],
    )
    async def test_routes_to_specific_tool(self, action, target, kwargs, expected):
        with patch.object(mod, target, AsyncMock(return_value={"routed": action})) as fn:
            assert await mod.github_composite(action, config=GH, **kwargs) == {"routed": action}
        fn.assert_awaited_once_with(**expected)

    async def test_unknown_action(self):
        result = await mod.github_composite("explode")
        assert result["error"].startswith("Unknown action: explode.")

    async def test_unexpected_error(self):
        with patch.object(mod, "github_get_user", AsyncMock(side_effect=RuntimeError("boom"))):
            assert await mod.github_composite("get_user", username="x") == {"error": "boom"}


class TestYoutubeTools:
    async def test_api_key_required(self, monkeypatch):
        monkeypatch.delenv("YOUTUBE_API_KEY", raising=False)
        assert await mod.youtube_search("cats") == {"error": "YOUTUBE_API_KEY not configured"}
        assert await mod.youtube_get_video_info("v1") == {"error": "YOUTUBE_API_KEY not configured"}

    async def test_search(self):
        item = {"id": {"videoId": "v1"}, "snippet": {"title": "Cats", "description": "d", "channelTitle": "ch"}}
        with patch("googleapiclient.discovery.build") as build:
            listing = build.return_value.search.return_value.list
            listing.return_value.execute.return_value = {"items": [item]}
            result = await mod.youtube_search("cats", max_results=1, config={"YOUTUBE_API_KEY": "k"})
        build.assert_called_once_with("youtube", "v3", developerKey="k")
        listing.assert_called_once_with(q="cats", part="snippet", maxResults=1, type="video")
        assert result == {
            "query": "cats",
            "videos": [
                {
                    "video_id": "v1",
                    "title": "Cats",
                    "description": "d",
                    "channel": "ch",
                    "url": "https://www.youtube.com/watch?v=v1",
                }
            ],
        }

    async def test_video_info(self):
        video = {
            "snippet": {"title": "Cats", "description": "d", "channelTitle": "ch", "publishedAt": "2026-01-01"},
            "statistics": {"viewCount": "10", "likeCount": "2"},
            "contentDetails": {"duration": "PT1M"},
        }
        with patch("googleapiclient.discovery.build") as build:
            listing = build.return_value.videos.return_value.list
            listing.return_value.execute.return_value = {"items": [video]}
            result = await mod.youtube_get_video_info("v1", config={"YOUTUBE_API_KEY": "k"})
        listing.assert_called_once_with(part="snippet,statistics,contentDetails", id="v1")
        assert result["title"] == "Cats"
        assert result["view_count"] == "10"
        assert result["comment_count"] is None
        assert result["duration"] == "PT1M"
        assert result["url"] == "https://www.youtube.com/watch?v=v1"

    async def test_video_not_found(self):
        with patch("googleapiclient.discovery.build") as build:
            build.return_value.videos.return_value.list.return_value.execute.return_value = {"items": []}
            result = await mod.youtube_get_video_info("v1", config={"YOUTUBE_API_KEY": "k"})
        assert result == {"error": "Video not found"}

    async def test_api_errors(self):
        with patch("googleapiclient.discovery.build", side_effect=RuntimeError("quota")):
            assert await mod.youtube_search("cats", config={"YOUTUBE_API_KEY": "k"}) == {"error": "quota"}
            assert await mod.youtube_get_video_info("v1", config={"YOUTUBE_API_KEY": "k"}) == {"error": "quota"}


class TestTransferToAgent:
    def _db(self, parent):
        db = MagicMock()
        db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=parent)))
        return db

    def _parent(self, target=None, allow_transfer=True):
        parent = MagicMock()
        parent.agent_name = "Router"
        parent.allow_transfer = allow_transfer
        parent.transfer_scope = "sub_agents"
        parent.find_agent_by_name = AsyncMock(return_value=target)
        return parent

    def _agent_tool(self, events):
        async def execute(task, context):
            for event in events:
                yield event

        tool = MagicMock()
        tool.execute = MagicMock(side_effect=execute)
        return tool

    async def test_requires_runtime_context(self):
        assert await mod.transfer_to_agent("Billing", "task") == {
            "error": "Runtime context not available for agent transfer"
        }

    async def test_requires_db_session_and_agent(self):
        config = {"_runtime_context": {"db_session": None, "agent_id": AGENT_ID}}
        result = await mod.transfer_to_agent("Billing", "task", config=config)
        assert result == {"error": "Missing database session or agent ID in runtime context"}
        result = await mod.transfer_to_agent("Billing", "task", config={"_runtime_context": _ctx(agent_id=None)})
        assert result == {"error": "Missing database session or agent ID in runtime context"}

    async def test_parent_not_found(self):
        ctx = _ctx(db_session=self._db(None))
        assert await mod.transfer_to_agent("Billing", "task", config={"_runtime_context": ctx}) == {
            "error": "Parent agent not found"
        }

    async def test_transfer_not_allowed(self):
        ctx = _ctx(db_session=self._db(self._parent(allow_transfer=False)))
        result = await mod.transfer_to_agent("Billing", "task", config={"_runtime_context": ctx})
        assert result == {"error": "Agent 'Router' is not allowed to transfer to other agents"}

    async def test_target_not_accessible(self):
        parent = self._parent(target=None)
        db = self._db(parent)
        result = await mod.transfer_to_agent("Billing", "task", config={"_runtime_context": _ctx(db_session=db)})
        assert "Agent 'Billing' not found or not accessible" in result["error"]
        assert "sub_agents" in result["error"]
        parent.find_agent_by_name.assert_awaited_once_with("Billing", db)

    async def test_successful_transfer_with_object_context(self):
        target = SimpleNamespace(id=uuid.uuid4(), agent_name="Billing", description=None)
        db = self._db(self._parent(target=target))
        ctx = _ctx(db_session=db)
        tool = self._agent_tool(
            [
                {"type": "status", "content": "thinking"},
                {"type": "agent_response", "content": "Refund issued."},
                {"type": "agent_response", "content": ""},
                {"type": "agent_response", "content": "Anything else?"},
            ]
        )
        with patch("src.services.agents.agent_tool.AgentTool", return_value=tool) as tool_cls:
            result = await mod.transfer_to_agent("Billing", "refund order 1", config={"_runtime_context": ctx})
        assert result == {"success": True, "agent": "Billing", "result": "Refund issued.\nAnything else?"}
        tool_cls.assert_called_once_with(
            agent_id=target.id, agent_name="Billing", description="Specialized agent: Billing", db=db
        )
        tool.execute.assert_called_once_with("refund order 1", ctx)

    async def test_dict_context_is_converted(self):
        target = SimpleNamespace(id=uuid.uuid4(), agent_name="Billing", description="Handles billing")
        db = self._db(self._parent(target=target))
        runtime = {"tenant_id": str(TENANT_ID), "agent_id": str(AGENT_ID), "db_session": db, "user_id": "u1"}
        tool = self._agent_tool([])
        with patch("src.services.agents.agent_tool.AgentTool", return_value=tool) as tool_cls:
            result = await mod.transfer_to_agent("Billing", "task", config={"_runtime_context": runtime})
        assert result == {"success": True, "agent": "Billing", "result": "No response from agent"}
        assert tool_cls.call_args.kwargs["description"] == "Handles billing"
        context = tool.execute.call_args.args[1]
        assert context.tenant_id == TENANT_ID
        assert context.agent_id == AGENT_ID
        assert context.db_session is db
        assert context.user_id == "u1"

    async def test_dict_context_with_uuid_values(self):
        target = SimpleNamespace(id=uuid.uuid4(), agent_name="Billing", description="d")
        db = self._db(self._parent(target=target))
        runtime = {"tenant_id": TENANT_ID, "agent_id": AGENT_ID, "db_session": db}
        tool = self._agent_tool([{"type": "agent_response", "content": "ok"}])
        with patch("src.services.agents.agent_tool.AgentTool", return_value=tool):
            result = await mod.transfer_to_agent("Billing", "task", config={"_runtime_context": runtime})
        assert result["result"] == "ok"
        assert tool.execute.call_args.args[1].tenant_id == TENANT_ID

    async def test_errors_are_reported(self):
        db = MagicMock()
        db.execute = AsyncMock(side_effect=RuntimeError("db down"))
        result = await mod.transfer_to_agent("Billing", "task", config={"_runtime_context": _ctx(db_session=db)})
        assert result == {"error": "db down"}
