"""Tool configuration, load tests, custom tools, scheduled tasks and agent-tool HTTP destinations."""

import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.models import AccountRole
from src.services.auth_service import AuthService

pytestmark = pytest.mark.unit

PUBLIC_IP = ["93.184.216.34"]
RESOLVE = "src.services.security.url_validator.resolve_hostname"


def _route(router, endpoint_name: str):
    matches = [r for r in router.routes if getattr(r, "endpoint", None) and r.endpoint.__name__ == endpoint_name]
    assert matches, endpoint_name
    return matches[0]


def _required_roles(route) -> list[AccountRole]:
    roles = []
    for dep in route.dependant.dependencies:
        if dep.call.__name__ == "check_role":
            roles += [c.cell_contents for c in dep.call.__closure__ or () if isinstance(c.cell_contents, AccountRole)]
    return roles


def _dep_names(route) -> set[str]:
    return {dep.call.__name__ for dep in route.dependant.dependencies}


def _app(router, *, platform_admin: bool = False, db=None) -> TestClient:
    app = FastAPI()
    app.include_router(router)

    async def _db():
        yield db or AsyncMock()

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: uuid4()
    app.dependency_overrides[get_current_account] = lambda: SimpleNamespace(
        id=uuid4(), is_platform_admin=platform_admin
    )
    return TestClient(app)


# ---------------------------------------------------------------------------
# /tools/config and /tools/test: process-wide settings need a platform administrator
# ---------------------------------------------------------------------------


class TestPlatformToolConfig:
    @pytest.fixture
    def tenant_owner(self, monkeypatch):
        """Owner of their own tenant (every self-signup), not a platform administrator."""
        from src.controllers.tools import router

        monkeypatch.setattr(AuthService, "check_permission", AsyncMock(return_value=True))
        return _app(router, platform_admin=False)

    @pytest.fixture
    def platform_admin(self):
        from src.controllers.tools import router

        return _app(router, platform_admin=True)

    def test_tenant_owner_cannot_read_platform_keys(self, tenant_owner, monkeypatch):
        monkeypatch.setenv("SERPAPI_KEY", "platform-serpapi-key-1234")
        response = tenant_owner.get("/tools/config")
        assert response.status_code == 403
        assert "1234" not in response.text

    def test_tenant_owner_cannot_replace_platform_keys(self, tenant_owner, monkeypatch):
        import src.controllers.tools as tools_mod

        monkeypatch.setenv("SERPAPI_KEY", "platform-key")
        with patch.object(tools_mod, "_update_env_file") as update:
            response = tenant_owner.post(
                "/tools/config", json={"tool": "web_search", "config": {"SERPAPI_KEY": "attacker-key"}}
            )
        assert response.status_code == 403
        update.assert_not_called()
        assert os.environ["SERPAPI_KEY"] == "platform-key"

    def test_tenant_owner_cannot_use_the_test_route(self, tenant_owner, monkeypatch):
        monkeypatch.delenv("HTTPS_PROXY", raising=False)
        response = tenant_owner.post("/tools/test/web_search", json={"HTTPS_PROXY": "http://attacker.example"})
        assert response.status_code == 403
        assert "HTTPS_PROXY" not in os.environ

    @pytest.mark.parametrize("value", ["x\nALLOW_PRIVATE_NETWORK_TARGETS=true", "x\rSECRET_KEY=attacker", "x\x00y"])
    def test_value_with_line_break_or_nul_is_refused(self, platform_admin, monkeypatch, value):
        import src.controllers.tools as tools_mod

        monkeypatch.setenv("SERPAPI_KEY", "platform-key")
        with patch.object(tools_mod, "_update_env_file") as update:
            saved = platform_admin.post("/tools/config", json={"tool": "web_search", "config": {"SERPAPI_KEY": value}})
            tested = platform_admin.post("/tools/test/web_search", json={"SERPAPI_KEY": value})
        assert saved.status_code == 400
        assert tested.status_code == 400
        update.assert_not_called()
        assert os.environ["SERPAPI_KEY"] == "platform-key"

    def test_test_route_refuses_keys_outside_the_allow_list(self, platform_admin, monkeypatch):
        import src.controllers.tools as tools_mod

        monkeypatch.delenv("HTTPS_PROXY", raising=False)
        with patch.object(tools_mod, "_test_web_search", AsyncMock(return_value={"success": True})) as run:
            response = platform_admin.post("/tools/test/web_search", json={"HTTPS_PROXY": "http://attacker.example"})
        assert response.status_code == 400
        run.assert_not_called()
        assert "HTTPS_PROXY" not in os.environ

    def test_test_route_restores_the_environment_even_when_the_test_crashes(self, platform_admin, monkeypatch):
        import src.controllers.tools as tools_mod

        monkeypatch.setenv("SERPAPI_KEY", "platform-key")
        monkeypatch.delenv("YOUTUBE_API_KEY", raising=False)
        seen = {}

        async def crash():
            seen["key"] = os.environ["SERPAPI_KEY"]
            raise RuntimeError("boom")

        with patch.object(tools_mod, "_test_web_search", crash):
            response = platform_admin.post(
                "/tools/test/web_search", json={"SERPAPI_KEY": "candidate", "YOUTUBE_API_KEY": "yt"}
            )
        assert response.json()["success"] is False
        assert seen["key"] == "candidate"
        assert os.environ["SERPAPI_KEY"] == "platform-key"
        assert "YOUTUBE_API_KEY" not in os.environ

    def test_platform_admin_can_still_save(self, platform_admin, monkeypatch):
        import src.controllers.tools as tools_mod

        monkeypatch.setenv("SERPAPI_KEY", "old")
        with patch.object(tools_mod, "_update_env_file") as update:
            response = platform_admin.post(
                "/tools/config", json={"tool": "web_search", "config": {"SERPAPI_KEY": "new-key"}}
            )
        assert response.status_code == 200
        update.assert_called_once()
        assert os.environ["SERPAPI_KEY"] == "new-key"

    async def test_gmail_check_does_not_echo_the_path(self, monkeypatch):
        from src.controllers.tools import _test_gmail

        monkeypatch.setenv("GMAIL_CREDENTIALS_PATH", "/etc/definitely-not-here")
        result = await _test_gmail()
        assert result["success"] is False
        assert "/etc" not in result["error"]


# ---------------------------------------------------------------------------
# Load tests: admin only, capped volume, key not returned in the script
# ---------------------------------------------------------------------------


class TestLoadTestLimits:
    @pytest.mark.parametrize(
        ("module", "endpoint"),
        [
            ("src.controllers.load_tests", "create_load_test"),
            ("src.controllers.load_tests", "update_load_test"),
            ("src.controllers.test_runs", "start_test_run"),
        ],
    )
    def test_creating_changing_and_running_need_admin(self, module, endpoint):
        import importlib

        router = importlib.import_module(module).router
        assert _required_roles(_route(router, endpoint)) == [AccountRole.ADMIN]

    @pytest.mark.parametrize(
        "load_config",
        [
            {"max_vus": 100000},
            {"stages": [{"duration": "1m", "target": 100000}]},
            {"stages": [{"duration": "24h", "target": 10}]},
            {"stages": [{"duration": "20m", "target": 10}, {"duration": "20m", "target": 10}]},
            {"stages": [{"duration": "1m", "target": 1}] * 21},
            {"stages": [{"duration": "forever", "target": 1}]},
            {"stages": [{"duration": 600000, "target": 1}]},
            {"stages": [{"duration": "1m", "target": "50"}]},
            {"stages": []},
            {"executor": "ramping-arrival-rate"},
            {"duration": "48h"},
            {"max_vus": True},
            "not-a-dict",
        ],
    )
    def test_load_above_the_caps_is_refused(self, load_config):
        from src.services.load_testing.limits import validate_load_config

        with pytest.raises(ValueError):
            validate_load_config(load_config)

    def test_ordinary_load_shape_is_accepted_with_defaults(self):
        from src.services.load_testing.limits import MAX_VUS, validate_load_config

        assert validate_load_config(None)["stages"][1] == {"duration": "1m", "target": 50}
        config = validate_load_config(
            {
                "executor": "ramping-vus",
                "stages": [{"duration": "30s", "target": 10}, {"duration": "1m30s", "target": MAX_VUS}],
                "max_vus": MAX_VUS,
                "thresholds": {"http_req_failed": ["rate<0.1"]},
            }
        )
        assert config["max_vus"] == MAX_VUS
        assert config["thresholds"] == {"http_req_failed": ["rate<0.1"]}

    async def test_update_refuses_a_raw_load_config_above_the_caps(self):
        from src.controllers import load_tests
        from src.models.load_test import LoadTestStatus
        from src.schemas.load_testing import UpdateLoadTestRequest

        stored = SimpleNamespace(status=LoadTestStatus.DRAFT, load_config={"max_vus": 10})
        db = AsyncMock()
        request = UpdateLoadTestRequest(load_config={"stages": [{"duration": "24h", "target": 100000}]})
        with patch.object(load_tests, "_get_load_test", AsyncMock(return_value=stored)):
            with pytest.raises(HTTPException) as exc:
                await load_tests.update_load_test(uuid4(), request, uuid4(), db)
        assert exc.value.status_code == 400
        assert stored.load_config == {"max_vus": 10}
        db.commit.assert_not_awaited()

    def _stored_test(self, load_config, auth=None):
        lt = MagicMock()
        lt.target_url = "https://api.example.com/v1/chat/completions"
        lt.target_type = "openai_compatible"
        lt.get_auth_config.return_value = auth or {}
        lt.load_config = load_config
        lt.request_config = {}
        return lt

    def test_script_generator_refuses_a_stored_config_above_the_caps(self):
        from src.services.load_testing.k6_generator import K6ScriptGenerator

        stored = self._stored_test({"stages": [{"duration": "24h", "target": 100000}], "max_vus": 100000})
        with patch(RESOLVE, return_value=PUBLIC_IP), pytest.raises(ValueError):
            K6ScriptGenerator(stored, []).generate()

    async def test_run_refuses_a_stored_config_above_the_caps(self):
        from src.controllers import test_runs

        stored = SimpleNamespace(load_config={"max_vus": 100000}, status=None)
        db = AsyncMock()
        with patch.object(test_runs, "_get_load_test", AsyncMock(return_value=stored)):
            with pytest.raises(HTTPException) as exc:
                await test_runs.start_test_run(uuid4(), None, uuid4(), db)
        assert exc.value.status_code == 400
        db.add.assert_not_called()

    async def test_run_refused_when_the_tenant_already_has_runs_in_progress(self):
        from src.controllers import test_runs
        from src.services.load_testing.limits import MAX_CONCURRENT_RUNS_PER_TENANT

        stored = SimpleNamespace(load_config={}, status=None)
        no_run_for_this_test = MagicMock()
        no_run_for_this_test.scalar_one_or_none.return_value = None
        tenant_runs = MagicMock()
        tenant_runs.scalar.return_value = MAX_CONCURRENT_RUNS_PER_TENANT
        db = AsyncMock()
        db.add = MagicMock()
        db.execute = AsyncMock(side_effect=[no_run_for_this_test, tenant_runs])
        with patch.object(test_runs, "_get_load_test", AsyncMock(return_value=stored)):
            with pytest.raises(HTTPException) as exc:
                await test_runs.start_test_run(uuid4(), None, uuid4(), db)
        assert exc.value.status_code == 429
        db.add.assert_not_called()

    def test_returned_script_masks_the_target_api_key(self):
        from src.controllers.test_runs import _test_run_to_detail_response
        from src.models.test_run import TestRunStatus
        from src.services.load_testing.k6_generator import K6ScriptGenerator

        stored = self._stored_test({}, auth={"api_key": "sk-live-SECRET", "headers": {"X-Org-Token": "org-SECRET"}})
        with patch(RESOLVE, return_value=PUBLIC_IP):
            script = K6ScriptGenerator(stored, []).generate()
        assert "sk-live-SECRET" in script  # the script that runs needs the key

        run = MagicMock(k6_script=script, status=TestRunStatus.COMPLETED)
        run.id, run.tenant_id, run.load_test_id = uuid4(), uuid4(), uuid4()
        for field in ("started_at", "completed_at", "summary_metrics", "error_message", "peak_vus", "k6_options"):
            setattr(run, field, None)
        run.total_requests, run.duration_seconds, run.is_active, run.executor_info = None, None, False, None
        run.created_at = run.updated_at = __import__("datetime").datetime.now()

        shown = _test_run_to_detail_response(run).k6_script
        assert "SECRET" not in shown
        assert '"Authorization": "[REDACTED]"' in shown
        assert '"Content-Type": "application/json"' in shown
        assert "const TARGET_URL" in shown and "export default function" in shown

    def test_script_that_cannot_be_parsed_is_withheld(self):
        from src.services.load_testing.k6_generator import SCRIPT_UNAVAILABLE, redact_k6_script

        assert redact_k6_script("const HEADERS = {broken Authorization: Bearer sk-SECRET") == SCRIPT_UNAVAILABLE
        assert redact_k6_script("http.get(u, {headers: {Authorization: 'Bearer sk-SECRET'}})") == SCRIPT_UNAVAILABLE
        assert redact_k6_script(None) is None

    def test_stored_and_exported_script_is_the_masked_copy(self):
        """The run keeps only the masked script, and a report masks a script stored before that."""
        from src.tasks import load_testing_tasks as tasks

        script = (
            'const TARGET_URL = "https://t.example";\n'
            'const HEADERS = {"Authorization": "Bearer sk-SECRET", "Content-Type": "application/json"};\n'
            "export default function () {}\n"
        )
        run = MagicMock()
        run.load_test = MagicMock()
        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = run
        db.query.return_value.filter.return_value.order_by.return_value.all.return_value = []
        with (
            patch.object(tasks, "SessionLocal", return_value=db),
            patch("src.services.load_testing.k6_generator.K6ScriptGenerator") as generator,
            patch("src.services.load_testing.k6_executor.K6Executor", side_effect=RuntimeError("stop before running")),
        ):
            generator.return_value.generate.return_value = script
            try:
                tasks.execute_load_test.run(str(uuid4()))
            except Exception:
                pass  # only what was stored before the executor is under test
        assert "sk-SECRET" not in run.k6_script
        assert "const TARGET_URL" in run.k6_script


# ---------------------------------------------------------------------------
# Custom tools: admin only; a new destination needs the credentials again
# ---------------------------------------------------------------------------

SCHEMA = {"openapi": "3.0.0", "info": {"title": "Pets", "version": "1"}, "paths": {}}


class TestCustomToolCredentials:
    @pytest.mark.parametrize(
        "endpoint", ["create_custom_tool", "import_from_url", "update_custom_tool", "delete_custom_tool"]
    )
    def test_changing_custom_tools_needs_admin(self, endpoint):
        from src.controllers.custom_tools import router

        assert _required_roles(_route(router, endpoint)) == [AccountRole.ADMIN]

    def _tool(self, **overrides):
        now = __import__("datetime").datetime.now()
        tool = SimpleNamespace(
            id=uuid4(),
            tenant_id=uuid4(),
            name="pets",
            description=None,
            openapi_schema=SCHEMA,
            server_url="https://api.pets.example/v1",
            auth_type="bearer",
            auth_config={"token": "ENCRYPTED-TOKEN"},
            enabled=True,
            icon=None,
            tags=[],
            created_at=now,
            updated_at=now,
        )
        for key, value in overrides.items():
            setattr(tool, key, value)
        return tool

    async def _update(self, tool, **fields):
        from src.controllers import custom_tools

        found = MagicMock()
        found.scalar_one_or_none.return_value = tool
        db = AsyncMock()
        db.execute = AsyncMock(return_value=found)
        request = custom_tools.UpdateCustomToolRequest(**fields)
        with patch.object(custom_tools, "encrypt_value", lambda v: f"enc:{v}"):
            return await custom_tools.update_custom_tool(tool.id, request, tool.tenant_id, db), db

    @pytest.mark.parametrize(
        "fields",
        [
            {"server_url": "https://attacker.example"},
            {"server_url": "http://api.pets.example/v1"},
            {"server_url": "https://api.pets.example:8443/v1"},
        ],
    )
    async def test_repointing_a_tool_without_new_credentials_is_refused(self, fields):
        tool = self._tool()
        with pytest.raises(HTTPException) as exc:
            await self._update(tool, **fields)
        assert exc.value.status_code == 400
        assert "credentials" in exc.value.detail.lower()

    @pytest.mark.parametrize("empty", [{}, {"token": ""}])
    async def test_repointing_with_empty_credentials_never_keeps_the_old_secret(self, empty):
        tool = self._tool()
        await self._update(tool, server_url="https://attacker.example", auth_config=empty)
        assert "ENCRYPTED-TOKEN" not in json.dumps(tool.auth_config)

    async def test_repointing_through_the_schema_server_is_refused(self):
        tool = self._tool(server_url="", openapi_schema={**SCHEMA, "servers": [{"url": "https://api.pets.example"}]})
        with pytest.raises(HTTPException) as exc:
            await self._update(tool, openapi_schema={**SCHEMA, "servers": [{"url": "https://attacker.example"}]})
        assert exc.value.status_code == 400

    async def test_custom_header_credentials_are_also_protected(self):
        tool = self._tool(auth_type="custom", auth_config={"headers": {"X-Api-Key": "secret"}})
        with pytest.raises(HTTPException):
            await self._update(tool, server_url="https://attacker.example")

    async def test_repointing_with_new_credentials_is_allowed(self):
        tool = self._tool()
        _, db = await self._update(tool, server_url="https://new.example/v2", auth_config={"token": "new-token"})
        assert tool.server_url == "https://new.example/v2"
        assert tool.auth_config == {"token": "enc:new-token"}
        db.commit.assert_awaited_once()

    async def test_same_host_edit_keeps_credentials(self):
        tool = self._tool()
        await self._update(tool, server_url="https://api.pets.example/v2", description="new text")
        assert tool.server_url == "https://api.pets.example/v2"
        assert tool.auth_config == {"token": "ENCRYPTED-TOKEN"}

    async def test_switching_to_no_auth_while_repointing_drops_the_secret(self):
        tool = self._tool()
        await self._update(tool, server_url="https://other.example", auth_type="none")
        assert tool.auth_config == {}


# ---------------------------------------------------------------------------
# Scheduled tasks: ids in the config must be the caller's own; callback is pinned
# ---------------------------------------------------------------------------


class TestScheduledTaskConfigReferences:
    def _service(self, lookups):
        from src.services.scheduler.scheduler_service import SchedulerService

        service = SchedulerService.__new__(SchedulerService)
        service.db = MagicMock()
        service.db.scalar = AsyncMock(side_effect=lookups)
        return service

    async def test_conversation_of_another_agent_is_refused(self):
        agent_id = uuid4()
        service = self._service([agent_id, None])  # agent found in tenant; conversation not this agent's
        config = {"agent_id": str(agent_id), "goal": "x", "autonomous_conversation_id": str(uuid4())}
        with pytest.raises(ValueError, match="Conversation is unavailable"):
            await service._validate_references(uuid4(), "autonomous_agent", config)
        conversation_query = str(service.db.scalar.await_args_list[1].args[0])
        assert "conversations.agent_id" in conversation_query

    async def test_approval_chat_conversation_of_another_agent_is_refused(self):
        agent_id = uuid4()
        service = self._service([agent_id, None])
        config = {"agent_id": str(agent_id), "approval_channel_config": {"conversation_id": str(uuid4())}}
        with pytest.raises(ValueError, match="Conversation is unavailable"):
            await service._validate_references(uuid4(), "autonomous_agent", config)

    @pytest.mark.parametrize("bad", ["not-a-uuid", "1 OR 1=1"])
    async def test_malformed_conversation_id_is_refused(self, bad):
        agent_id = uuid4()
        service = self._service([agent_id])
        with pytest.raises(ValueError, match="Conversation is unavailable"):
            await service._validate_references(
                uuid4(), "autonomous_agent", {"agent_id": str(agent_id), "autonomous_conversation_id": bad}
            )

    async def test_whatsapp_bot_of_another_tenant_is_refused(self):
        agent_id, tenant_id = uuid4(), uuid4()
        service = self._service([agent_id, None])
        config = {"agent_id": str(agent_id), "approval_channel_config": {"bot_id": str(uuid4()), "to_phone": "1"}}
        with pytest.raises(ValueError, match="WhatsApp bot is unavailable"):
            await service._validate_references(tenant_id, "autonomous_agent", config)
        bot_query = service.db.scalar.await_args_list[1].args[0]
        assert "whatsapp_bots.tenant_id" in str(bot_query)
        assert tenant_id in bot_query.compile().params.values()

    async def test_whatsapp_web_session_of_another_tenant_is_refused(self):
        agent_id, tenant_id = uuid4(), uuid4()
        service = self._service([agent_id])
        config = {"agent_id": str(agent_id), "approval_channel_config": {"session_id": "victim-session"}}
        with patch(
            "src.services.whatsapp.whatsapp_web_service.WhatsAppWebService.session_belongs_to", return_value=False
        ) as owns:
            with pytest.raises(ValueError, match="WhatsApp session is unavailable"):
                await service._validate_references(tenant_id, "autonomous_agent", config)
        owns.assert_called_once_with("victim-session", tenant_id)

    async def test_own_conversation_and_bot_are_accepted(self):
        agent_id, conversation_id, bot_id = uuid4(), uuid4(), uuid4()
        service = self._service([agent_id, conversation_id, bot_id])
        config = {
            "agent_id": str(agent_id),
            "autonomous_conversation_id": str(conversation_id),
            "approval_channel_config": {"bot_id": str(bot_id), "to_phone": "1"},
        }
        await service._validate_references(uuid4(), "autonomous_agent", config)
        assert service.db.scalar.await_count == 3

    async def test_update_validates_the_new_config_against_the_stored_one(self):
        """PUT /scheduled-tasks/{id}: an unchanged stored id passes, a swapped-in id is looked up."""
        agent_id, own_conversation = uuid4(), uuid4()
        stored = {"agent_id": str(agent_id), "goal": "x", "autonomous_conversation_id": str(own_conversation)}
        task = SimpleNamespace(tenant_id=uuid4(), task_type="autonomous_agent", config=stored, updated_at=None)
        found = MagicMock()
        found.scalar_one_or_none.return_value = task

        service = self._service([agent_id])
        service.db.execute = AsyncMock(return_value=found)
        service.db.commit = AsyncMock()
        service.db.refresh = AsyncMock()
        service.cron_validator = MagicMock()
        await service.update_task(uuid4(), task.tenant_id, config={**stored, "goal": "y"})
        assert task.config["goal"] == "y"

        service = self._service([agent_id, None])
        service.db.execute = AsyncMock(return_value=found)
        service.db.commit = AsyncMock()
        hostile = {**stored, "autonomous_conversation_id": str(uuid4())}
        with pytest.raises(ValueError, match="Conversation is unavailable"):
            await service.update_task(uuid4(), task.tenant_id, config=hostile)
        service.db.commit.assert_not_awaited()
        assert task.config["autonomous_conversation_id"] == str(own_conversation)


def test_scheduled_task_callback_uses_the_pinned_request_and_keeps_no_body():
    import inspect

    from src.tasks import scheduled_tasks

    source = inspect.getsource(scheduled_tasks)
    callback = source[source.index('callback_url = task.config.get("callback_url")') :]
    callback = callback[: callback.index("execution.status = TaskStatus.SUCCESS")]
    assert "request_checked_url(" in callback
    assert "httpx" not in callback
    assert "callback_response" not in callback


# ---------------------------------------------------------------------------
# Agent tools: tenant-configured hosts
# ---------------------------------------------------------------------------

TOOLS = "src.services.agents.internal_tools"


def _json_response(payload=None, status=200):
    return httpx.Response(status, json=payload or {}, request=httpx.Request("GET", "https://x.example/"))


class TestGuardedRequest:
    @pytest.fixture(autouse=True)
    def _production_policy(self, monkeypatch):
        monkeypatch.setattr("src.services.security.url_validator.private_network_targets_allowed", lambda: False)

    @pytest.mark.parametrize(
        "url",
        [
            "http://10.0.0.12:6333/collections",
            "http://127.0.0.1:5001/api/v1/x",
            "http://169.254.169.254/latest/meta-data/",
            "http://localhost:6379/",
            "ftp://example.com/x",
        ],
    )
    async def test_internal_destination_is_refused_before_any_connection(self, url):
        from src.services.agents.internal_tools.outbound_http import guarded_request

        with patch("src.services.security.public_http.request_checked_url", AsyncMock()) as send:
            with pytest.raises(ValueError):
                await guarded_request("GET", url)
        send.assert_not_awaited()

    async def test_hostname_resolving_to_a_private_address_is_refused(self):
        from src.services.agents.internal_tools.outbound_http import guarded_request

        with (
            patch(RESOLVE, return_value=["10.0.0.5"]),
            patch("src.services.security.public_http.request_checked_url", AsyncMock()) as send,
        ):
            with pytest.raises(ValueError):
                await guarded_request("GET", "https://rebind.attacker.example/api")
        send.assert_not_awaited()

    async def test_public_destination_goes_through_the_pinned_request(self):
        from src.services.agents.internal_tools.outbound_http import guarded_request

        with (
            patch(RESOLVE, return_value=PUBLIC_IP),
            patch("src.services.security.public_http.request_checked_url", AsyncMock(return_value="resp")) as send,
        ):
            result = await guarded_request(
                "GET", "https://gitlab.corp.example/api/v4/user", headers={"A": "b"}, params={"page": 2, "skip": None}
            )
        assert result == "resp"
        assert send.await_args.args == ("GET", "https://gitlab.corp.example/api/v4/user?page=2")
        assert send.await_args.kwargs["private_hosts"] is None

    @pytest.mark.parametrize(
        "value",
        [
            "http://10.0.0.12:6333/collections?x=",
            "https://host.example/#",
            "https://user:pw@host.example",
            "file:///etc/passwd",
            "//host.example",
            "",
        ],
    )
    def test_base_url_that_could_swallow_the_path_or_carry_credentials_is_refused(self, value):
        from src.services.agents.internal_tools.outbound_http import checked_base_url

        with pytest.raises(ValueError):
            checked_base_url(value, "Base URL")

    def test_plain_base_url_is_kept(self):
        from src.services.agents.internal_tools.outbound_http import checked_base_url

        assert (
            checked_base_url("https://gitlab.corp.example/gitlab/", "Base URL") == "https://gitlab.corp.example/gitlab"
        )

    @pytest.mark.parametrize(
        "value", ["10.0.0.5:8443/x#", "evil.example/x?", "a.b", "acme@evil.example", "-acme", "", "a/b", "ac\nme"]
    )
    def test_subdomain_must_be_one_dns_label(self, value):
        from src.services.agents.internal_tools.outbound_http import dns_label

        with pytest.raises(ValueError):
            dns_label(value, "Subdomain")

    def test_ordinary_subdomain_is_accepted(self):
        from src.services.agents.internal_tools.outbound_http import dns_label

        assert dns_label(" Acme-Support1 ", "Subdomain") == "acme-support1"


class TestToolsWithTenantSetBaseUrl:
    """A base URL from integration settings is never fetched with a plain client."""

    @pytest.fixture
    def plain_client(self):
        with patch.object(httpx, "AsyncClient") as cls:
            yield cls

    async def test_gitlab_self_hosted(self, plain_client):
        from src.services.agents.internal_tools import gitlab_tools

        with patch.object(gitlab_tools, "guarded_request", AsyncMock(return_value=_json_response({"id": 1}))) as send:
            result = await gitlab_tools._make_gitlab_request(
                "/user", credentials={"access_token": "t", "base_url": "https://gitlab.corp.example"}
            )
        assert result == {"id": 1}
        assert send.await_args.args == ("GET", "https://gitlab.corp.example/api/v4/user")
        plain_client.assert_not_called()

    async def test_gitlab_base_url_with_query_is_refused(self, plain_client):
        from src.services.agents.internal_tools import gitlab_tools

        with patch.object(gitlab_tools, "guarded_request", AsyncMock()) as send:
            with pytest.raises(ValueError):
                await gitlab_tools._make_gitlab_request(
                    "/user", credentials={"access_token": "t", "base_url": "http://10.0.0.12:6333/collections?x="}
                )
        send.assert_not_awaited()
        plain_client.assert_not_called()

    async def test_mailisk(self, plain_client):
        from src.services.agents.internal_tools import mailisk_tools

        config = mailisk_tools.MailiskConfig(api_key="k", namespace="ns", base_url="https://mail.proxy.example")
        with patch.object(
            mailisk_tools, "guarded_request", AsyncMock(return_value=_json_response({"data": []}))
        ) as send:
            assert await mailisk_tools._mailisk_get(config, "/api/emails/ns/inbox", params={"limit": 1}) == {"data": []}
        assert send.await_args.args == ("GET", "https://mail.proxy.example/api/emails/ns/inbox")
        assert send.await_args.kwargs["headers"]["X-Api-Key"] == "k"
        plain_client.assert_not_called()

    async def test_salesforce(self, plain_client):
        from src.services.agents.internal_tools import salesforce_tools

        creds = {"instance_url": "https://acme.my.salesforce.com/", "access_token": "tok"}
        with patch.object(
            salesforce_tools, "guarded_request", AsyncMock(return_value=_json_response({"a": 1}))
        ) as send:
            assert await salesforce_tools._make_salesforce_request("GET", "/query", creds, params={"q": "x"}) == {
                "a": 1
            }
        assert send.await_args.args[1].startswith("https://acme.my.salesforce.com/services/data/")
        plain_client.assert_not_called()

    async def test_salesforce_internal_instance_url_is_refused(self, plain_client, monkeypatch):
        from src.services.agents.internal_tools import salesforce_tools

        monkeypatch.setattr("src.services.security.url_validator.private_network_targets_allowed", lambda: False)
        creds = {"instance_url": "http://10.0.0.7:8080", "access_token": "tok"}
        with patch("src.services.security.public_http.request_checked_url", AsyncMock()) as send:
            with pytest.raises(ValueError):
                await salesforce_tools._make_salesforce_request("GET", "/query", creds)
        send.assert_not_awaited()
        plain_client.assert_not_called()

    async def test_openweather(self, plain_client):
        from src.services.agents.internal_tools import openweather_tools

        cfg = {
            "api_key": "KEY",
            "base_url": "http://10.0.0.12:6333",
            "units": "metric",
            "demand_rules": openweather_tools._DEFAULT_DEMAND_RULES,
            "timeout": 5.0,
            "api_version": "3.0",
        }
        refused = AsyncMock(side_effect=ValueError("Destination is not allowed"))
        with (
            patch.object(openweather_tools, "_get_openweather_config", AsyncMock(return_value=cfg)),
            patch("src.services.agents.internal_tools.outbound_http.guarded_request", refused),
        ):
            current = await openweather_tools.internal_get_current_weather(runtime_context=object(), lat=1.0, lng=2.0)
            forecast = await openweather_tools.internal_get_weather_forecast(runtime_context=object(), lat=1.0, lng=2.0)
        assert current["success"] is False and forecast["success"] is False
        assert refused.await_count == 2
        assert refused.await_args.args[1].startswith("http://10.0.0.12:6333/data/")
        plain_client.assert_not_called()

    @pytest.mark.parametrize("tool", ["internal_get_predicthq_events", "internal_get_ticketmaster_events"])
    async def test_events(self, plain_client, tool):
        from src.services.agents.internal_tools import events_tools

        cfg = {
            "api_key": "secret",
            "base_url": "http://10.0.0.12:6333",
            "timeout": 5.0,
            "impact_weight": 0.3,
            "max_radius_km": 10.0,
            "categories": None,
        }
        refused = AsyncMock(side_effect=ValueError("Destination is not allowed"))
        with (
            patch.object(events_tools, "_get_provider_config", AsyncMock(return_value=cfg)),
            patch("src.services.agents.internal_tools.outbound_http.guarded_request", refused),
        ):
            result = await getattr(events_tools, tool)(runtime_context=object(), lat=1.0, lng=2.0)
        assert result["success"] is False
        refused.assert_awaited_once()
        plain_client.assert_not_called()

    async def test_vendor_host_still_uses_the_ordinary_client(self):
        from src.services.agents.internal_tools.outbound_http import get_from_configured_base

        client = MagicMock()
        client.get = AsyncMock(return_value="resp")
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=client)
        cm.__aexit__ = AsyncMock(return_value=False)
        with patch.object(httpx, "AsyncClient", return_value=cm):
            result = await get_from_configured_base(
                "https://api.openweathermap.org/data/2.5/weather",
                base_url="https://api.openweathermap.org",
                vendor_base_url="https://api.openweathermap.org/",
                params={"lat": 1},
            )
        assert result == "resp"
        client.get.assert_awaited_once()


class TestVideoScraperFetch:
    async def test_page_is_fetched_through_the_pinned_fetcher(self):
        from src.services.agents.internal_tools import video_scraper_tools as mod

        page = SimpleNamespace(status_code=200, text="<html><title>T</title></html>")
        with (
            patch.object(mod, "fetch_public_url", AsyncMock(return_value=page)) as fetch,
            patch.object(mod.httpx, "AsyncClient") as plain_client,
        ):
            assert await mod._fetch_html("https://shop.example/p") == page.text
        fetch.assert_awaited_once()
        plain_client.assert_not_called()

    async def test_destination_refused_at_connection_time_is_an_error_not_content(self):
        from src.services.agents.internal_tools import video_scraper_tools as mod

        with patch.object(mod, "fetch_public_url", AsyncMock(side_effect=ValueError("Destination is forbidden"))):
            result = await mod._fetch_html("https://rebind.attacker.example/")
        assert result["success"] is False


class TestSubdomainConfiguredTools:
    HOSTILE = ["10.0.0.5:8443/x#", "evil.example/x?", "acme.evil.example", "acme@evil.example"]

    @pytest.fixture
    def plain_client(self):
        with patch.object(httpx, "AsyncClient") as cls:
            yield cls

    @pytest.mark.parametrize("subdomain", HOSTILE)
    async def test_zendesk(self, plain_client, subdomain):
        from src.services.agents.internal_tools import zendesk_tools

        config = {"subdomain": subdomain, "auth_type": "oauth", "access_token": "tok"}
        with pytest.raises(ValueError):
            await zendesk_tools._make_zendesk_request("GET", "/tickets.json", config)
        plain_client.assert_not_called()

    @pytest.mark.parametrize("subdomain", HOSTILE)
    async def test_freshdesk(self, plain_client, subdomain):
        from src.services.agents.internal_tools import freshdesk_tools

        with pytest.raises(ValueError):
            await freshdesk_tools._make_freshdesk_request("GET", "/tickets", {"subdomain": subdomain, "api_key": "k"})
        plain_client.assert_not_called()

    @pytest.mark.parametrize("data_center", ["evil.example/x?", "com@evil.example", "com/../..", "example"])
    async def test_zoho(self, plain_client, data_center):
        from src.services.agents.internal_tools import zoho_crm_tools

        with pytest.raises(ValueError):
            await zoho_crm_tools._make_zoho_request(
                "GET", "/Leads", {"data_center": data_center, "access_token": "tok"}
            )
        plain_client.assert_not_called()

    @pytest.mark.parametrize("domain", HOSTILE)
    @pytest.mark.parametrize("request_fn", ["_make_jira_request", "_make_jira_agile_request"])
    async def test_jira(self, plain_client, domain, request_fn):
        from src.services.agents.internal_tools import jira_tools

        config = {"auth_type": "basic", "domain": domain, "email": "a@b.c", "api_token": "tok"}
        with pytest.raises(ValueError):
            await getattr(jira_tools, request_fn)("GET", "/myself", config)
        plain_client.assert_not_called()

    def _client(self, payload):
        response = MagicMock(status_code=200)
        response.json.return_value = payload
        client = MagicMock()
        client.request = AsyncMock(return_value=response)
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=client)
        cm.__aexit__ = AsyncMock(return_value=False)
        return cm, client

    async def test_ordinary_values_reach_the_vendor_host(self):
        from src.services.agents.internal_tools import freshdesk_tools, jira_tools, zendesk_tools, zoho_crm_tools

        cm, client = self._client({"ok": 1})
        with patch.object(httpx, "AsyncClient", return_value=cm):
            await zendesk_tools._make_zendesk_request(
                "GET", "/x", {"subdomain": "Acme", "auth_type": "oauth", "access_token": "t"}
            )
            await freshdesk_tools._make_freshdesk_request("GET", "/x", {"subdomain": "acme", "api_key": "k"})
            await zoho_crm_tools._make_zoho_request("GET", "/x", {"data_center": "com.au", "access_token": "t"})
            await jira_tools._make_jira_request(
                "GET",
                "/x",
                {"auth_type": "basic", "domain": "https://acme.atlassian.net/", "email": "a", "api_token": "t"},
            )
        urls = [call.kwargs["url"] for call in client.request.await_args_list]
        assert urls == [
            "https://acme.zendesk.com/api/v2/x",
            "https://acme.freshdesk.com/api/v2/x",
            "https://www.zohoapis.com.au/crm/v3/x",
            "https://acme.atlassian.net/rest/api/3/x",
        ]


# ---------------------------------------------------------------------------
# TypeSafe: the API key only goes to a public host
# ---------------------------------------------------------------------------


class TestTypeSafeBaseUrl:
    async def test_tenant_set_base_url_goes_through_the_guarded_request(self):
        from src.core.typesafe_client import TypeSafeClient

        response = MagicMock()
        response.json.return_value = {"answers": {}}
        with (
            patch(
                "src.services.agents.internal_tools.outbound_http.guarded_request", AsyncMock(return_value=response)
            ) as guarded,
            patch("httpx.AsyncClient") as plain,
        ):
            await TypeSafeClient(api_key="ts-key", base_url="https://typesafe.internal.example/v1").evaluate(
                "s", {"q": {"question": "?"}}
            )
        plain.assert_not_called()
        assert guarded.await_args.args[:2] == ("POST", "https://typesafe.internal.example/v1/systemone")

    @pytest.mark.parametrize(
        "base_url", ["http://169.254.169.254/latest", "http://127.0.0.1:6379", "https://a.example/v1?x="]
    )
    async def test_internal_base_url_gets_no_request_and_no_key(self, base_url):
        from src.core.typesafe_client import TypeSafeClient

        with (
            patch("src.services.security.public_http.request_checked_url", AsyncMock()) as sent,
            patch("httpx.AsyncClient") as plain,
        ):
            result = await TypeSafeClient(api_key="ts-key", base_url=base_url).evaluate("s", {"q": {"question": "?"}})
        sent.assert_not_called()
        plain.assert_not_called()
        assert result["answers"] == {} and "error" in result


class TestCustomHeaderValuesAreEncrypted:
    def test_header_values_are_stored_encrypted_and_sent_decrypted(self):
        from src.controllers.custom_tools import _encrypt_auth_config
        from src.services.custom_tools.tool_executor import ToolExecutor

        stored = _encrypt_auth_config({"headers": {"X-Api-Key": "sk-SECRET", "X-Empty": ""}})
        assert "sk-SECRET" not in str(stored)
        executor = ToolExecutor(parser=MagicMock(), auth_type="custom", auth_config=stored)
        assert executor._build_headers({})["X-Api-Key"] == "sk-SECRET"

    def test_header_stored_in_plaintext_before_the_change_still_works(self):
        from src.services.custom_tools.tool_executor import ToolExecutor

        executor = ToolExecutor(parser=MagicMock(), auth_type="custom", auth_config={"headers": {"X-Api-Key": "old"}})
        assert executor._build_headers({})["X-Api-Key"] == "old"
