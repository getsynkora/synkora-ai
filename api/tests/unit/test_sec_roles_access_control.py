"""Access-control hardening: key scoping, tenant isolation and role gates on management routes."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.dialects import postgresql

from src.models import AccountRole


def _sql(stmt) -> str:
    return str(stmt.compile(dialect=postgresql.dialect()))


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


# ---------------------------------------------------------------------------
# Finding 1 / 2: API keys only reach their own tenant's (and agent's) agent
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestMcpHostKeyScope:
    @staticmethod
    def _agent(tenant_id):
        return SimpleNamespace(id=uuid4(), tenant_id=tenant_id, agent_metadata={"integrations_config": {}})

    async def _auth(self, monkeypatch, key, agent):
        from src.controllers.agents import mcp_server_host
        from src.middleware.agent_api_auth import AgentApiAuthMiddleware

        monkeypatch.setattr(AgentApiAuthMiddleware, "authenticate_request", AsyncMock(return_value=key))
        await mcp_server_host._authenticate(MagicMock(), agent, AsyncMock())

    async def test_other_tenant_key_rejected(self, monkeypatch):
        agent = self._agent(uuid4())
        key = SimpleNamespace(tenant_id=uuid4(), agent_id=None)
        with pytest.raises(HTTPException) as exc:
            await self._auth(monkeypatch, key, agent)
        assert exc.value.status_code == 403

    async def test_key_for_other_agent_rejected(self, monkeypatch):
        agent = self._agent(uuid4())
        key = SimpleNamespace(tenant_id=agent.tenant_id, agent_id=uuid4())
        with pytest.raises(HTTPException):
            await self._auth(monkeypatch, key, agent)

    async def test_tenant_wide_and_matching_agent_keys_pass(self, monkeypatch):
        agent = self._agent(uuid4())
        await self._auth(monkeypatch, SimpleNamespace(tenant_id=agent.tenant_id, agent_id=None), agent)
        await self._auth(monkeypatch, SimpleNamespace(tenant_id=agent.tenant_id, agent_id=agent.id), agent)


@pytest.mark.unit
def test_a2a_agent_scoped_key_limited_to_its_agent():
    from src.controllers.agents.a2a import _check_key_agent

    agent = SimpleNamespace(id=uuid4())
    _check_key_agent(SimpleNamespace(agent_id=None), agent)
    _check_key_agent(SimpleNamespace(agent_id=agent.id), agent)
    with pytest.raises(HTTPException) as exc:
        _check_key_agent(SimpleNamespace(agent_id=uuid4()), agent)
    assert exc.value.status_code == 403


# ---------------------------------------------------------------------------
# Finding 3: bot workers
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_bot_worker_routes_are_gated():
    from src.controllers import bot_workers

    for name in ["list_workers", "get_capacity", "get_worker", "get_worker_bots", "cleanup_dead_workers"]:
        assert "require_platform_admin" in _dep_names(_route(bot_workers.router, name)), name
    for name in [
        "get_bot_deployment_status",
        "activate_slack_bot",
        "deactivate_slack_bot",
        "activate_telegram_bot",
        "deactivate_telegram_bot",
        "restart_slack_bot",
        "restart_telegram_bot",
    ]:
        assert _required_roles(_route(bot_workers.router, name)) == [AccountRole.ADMIN], name


@pytest.mark.unit
async def test_bot_deployment_lookup_filters_by_tenant():
    from src.models.slack_bot import SlackBot
    from src.services.bot_worker.bot_deployment_service import BotDeploymentService

    db = AsyncMock()
    db.execute.return_value = MagicMock(scalar_one_or_none=lambda: None)
    service = BotDeploymentService(db, MagicMock())
    result = await service.activate_slack_bot(uuid4(), tenant_id=uuid4())
    assert result["success"] is False
    assert "slack_bots.tenant_id =" in _sql(db.execute.call_args.args[0])
    db.commit.assert_not_awaited()

    # Internal callers (no tenant) keep the id-only lookup
    await service._get_bot(SlackBot, uuid4())
    assert "slack_bots.tenant_id =" not in _sql(db.execute.call_args.args[0])

    assert await service.bot_belongs_to_tenant(uuid4(), uuid4()) is False


# ---------------------------------------------------------------------------
# Finding 4: server-managed agent metadata
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_sanitize_agent_metadata():
    from src.controllers.agents.index import sanitize_agent_metadata

    supplied = {"is_platform_engineer": True, "workspace_path": "/etc", "chat_config": {"a": 1}}
    assert sanitize_agent_metadata(supplied) == {"chat_config": {"a": 1}}
    assert sanitize_agent_metadata(None) == {}
    # Existing platform-engineer agents keep their stored values on update
    existing = {"is_platform_engineer": True, "workspace_path": "/srv/ws"}
    assert sanitize_agent_metadata({"is_platform_engineer": False, "x": 1}, existing) == {
        "x": 1,
        "is_platform_engineer": True,
        "workspace_path": "/srv/ws",
    }


# ---------------------------------------------------------------------------
# Findings 4/5: role gates
# ---------------------------------------------------------------------------


def _admin_gated():
    from src.controllers import (
        agent_api_keys,
        agent_domains,
        email_templates,
        human_contacts,
        mcp_servers,
        monitoring_integrations,
        platform_agent,
        projects,
        proxy_configs,
        scheduled_tasks,
        slack_bots,
        teams_bots,
        telegram_bots,
        voice,
        whatsapp_bots,
        widgets,
    )
    from src.controllers.agents import agent_lens, agent_public_profile, autonomous_agents, index
    from src.controllers.console import apps

    return [
        (index.agents_index_router, ["reset_agent", "reset_all_agents"]),
        (agent_api_keys.router, ["create_api_key", "update_api_key", "delete_api_key", "regenerate_api_key"]),
        (
            autonomous_agents.router,
            [
                "create_autonomous_config",
                "update_autonomous_config",
                "delete_autonomous_config",
                "clear_autonomous_memory",
            ],
        ),
        (agent_public_profile.router, ["upsert_public_profile", "publish_public_profile"]),
        (
            agent_domains.router,
            ["create_agent_domain", "update_agent_domain", "delete_agent_domain", "verify_domain_dns"],
        ),
        (
            email_templates.router,
            [
                "create_email_template",
                "update_email_template",
                "delete_email_template",
                "assign_email_template",
                "remove_email_template",
            ],
        ),
        (agent_lens.router, ["create_lens_alert", "update_lens_alert", "delete_lens_alert"]),
        (mcp_servers.router, ["create_mcp_server", "update_mcp_server", "delete_mcp_server"]),
        (
            proxy_configs.router,
            ["create_proxy_config", "update_proxy_config", "delete_proxy_config", "regenerate_api_key"],
        ),
        (
            monitoring_integrations.router,
            ["create_monitoring_integration", "update_monitoring_integration", "delete_monitoring_integration"],
        ),
        (voice.voice_router, ["save_api_key", "delete_api_key"]),
        (
            widgets.widgets_router,
            ["regenerate_api_key", "regenerate_identity_secret", "set_widget_routes", "delete_widget_route"],
        ),
        (slack_bots.router, ["create_slack_bot", "update_slack_bot", "delete_slack_bot"]),
        (telegram_bots.router, ["create_telegram_bot", "update_telegram_bot", "delete_telegram_bot"]),
        (
            whatsapp_bots.whatsapp_router,
            [
                "create_whatsapp_bot",
                "update_whatsapp_bot",
                "delete_whatsapp_bot",
                "unlink_whatsapp_device",
                "save_qr_bot",
            ],
        ),
        (teams_bots.teams_router, ["create_teams_bot", "update_teams_bot", "delete_teams_bot"]),
        (
            scheduled_tasks.router,
            [
                "create_scheduled_task",
                "update_scheduled_task",
                "delete_scheduled_task",
                "execute_scheduled_task",
                "toggle_scheduled_task",
            ],
        ),
        (apps.router, ["create_app", "update_app", "delete_app"]),
        (human_contacts.router, ["create_contact", "update_contact", "delete_contact", "deactivate_contact"]),
        (
            projects.router,
            [
                "delete_project",
                "update_project_context",
                "set_context_value",
                "delete_context_key",
                "add_agent_to_project",
                "remove_agent_from_project",
            ],
        ),
        (platform_agent.router, ["upsert_platform_agent_llm_config"]),
    ]


@pytest.mark.unit
def test_management_routes_require_admin():
    for router, names in _admin_gated():
        for name in names:
            assert _required_roles(_route(router, name)) == [AccountRole.ADMIN], name


@pytest.mark.unit
def test_read_routes_stay_open_to_members():
    from src.controllers import agent_api_keys, slack_bots, widgets

    for router, name in [
        (agent_api_keys.router, "list_api_keys"),
        (slack_bots.router, "list_slack_bots"),
        (widgets.widgets_router, "list_widgets"),
    ]:
        assert _required_roles(_route(router, name)) == [], name


@pytest.mark.unit
class TestAutonomousRunAccess:
    async def test_creator_may_run_without_admin(self, monkeypatch):
        from src.controllers.agents import autonomous_agents

        check = AsyncMock(return_value=False)
        monkeypatch.setattr(autonomous_agents.AuthService, "check_permission", check)
        account = SimpleNamespace(id=uuid4())
        await autonomous_agents._require_admin_or_creator(
            SimpleNamespace(created_by=account.id), account, uuid4(), None
        )
        check.assert_not_awaited()

    async def test_other_member_needs_admin(self, monkeypatch):
        from src.controllers.agents import autonomous_agents

        monkeypatch.setattr(autonomous_agents.AuthService, "check_permission", AsyncMock(return_value=False))
        account = SimpleNamespace(id=uuid4())
        with pytest.raises(HTTPException) as exc:
            await autonomous_agents._require_admin_or_creator(
                SimpleNamespace(created_by=uuid4()), account, uuid4(), None
            )
        assert exc.value.status_code == 403
        monkeypatch.setattr(autonomous_agents.AuthService, "check_permission", AsyncMock(return_value=True))
        await autonomous_agents._require_admin_or_creator(SimpleNamespace(created_by=uuid4()), account, uuid4(), None)


@pytest.mark.unit
class TestPlatformAgentLlmConfig:
    async def _upsert(self, monkeypatch, existing, **body):
        from src.controllers import platform_agent
        from src.services.billing import plan_restriction_service

        monkeypatch.setattr(
            plan_restriction_service.PlanRestrictionService,
            "check_feature_access",
            AsyncMock(return_value=True),
        )
        monkeypatch.setattr(
            platform_agent, "_get_platform_engineer_agent", AsyncMock(return_value=SimpleNamespace(id=uuid4()))
        )
        monkeypatch.setattr(platform_agent.LLMConfigService, "get_agent_configs", AsyncMock(return_value=[existing]))
        update = AsyncMock(return_value=SimpleNamespace())
        monkeypatch.setattr(platform_agent.LLMConfigService, "update_config", update)
        data = platform_agent.PlatformAgentLLMConfigUpsert(name="pe", model_name="m", **body)
        await platform_agent.upsert_platform_agent_llm_config(data, SimpleNamespace(), uuid4(), AsyncMock())
        return update

    async def test_changing_endpoint_without_key_rejected(self, monkeypatch):
        existing = SimpleNamespace(id=uuid4(), provider="openai", api_base=None)
        with pytest.raises(HTTPException) as exc:
            await self._upsert(monkeypatch, existing, provider="openai", api_base="https://evil.example")
        assert exc.value.status_code == 400
        with pytest.raises(HTTPException):
            await self._upsert(monkeypatch, existing, provider="anthropic")

    async def test_same_endpoint_or_new_key_allowed(self, monkeypatch):
        existing = SimpleNamespace(id=uuid4(), provider="openai", api_base=None)
        update = await self._upsert(monkeypatch, existing, provider="openai", api_base="")
        assert "api_key" not in update.call_args.kwargs
        update = await self._upsert(monkeypatch, existing, provider="openai", api_base="https://x", api_key="sk-new")
        assert update.call_args.kwargs["api_key"] == "sk-new"


# ---------------------------------------------------------------------------
# Finding 6: handoff visibility for logged-in members
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestHandoffMemberScope:
    def test_sql_scope(self):
        from src.controllers.agents import handoff
        from src.middleware.agent_api_auth import HandoffAccess
        from src.models.conversation import Conversation

        tenant, me, other = uuid4(), uuid4(), uuid4()
        my_agent, other_agent = uuid4(), uuid4()
        conv_my_agent, conv_mine_on_other, conv_other = uuid4(), uuid4(), uuid4()
        engine = create_engine("sqlite://")
        with engine.begin() as db:
            db.execute(text("CREATE TABLE agents(id CHAR(32), tenant_id CHAR(32), created_by CHAR(32))"))
            db.execute(text("CREATE TABLE conversations(id CHAR(32), agent_id CHAR(32), account_id CHAR(32))"))
            for agent, creator in [(my_agent, me), (other_agent, other)]:
                db.execute(
                    text("INSERT INTO agents VALUES (:id,:t,:c)"), {"id": agent.hex, "t": tenant.hex, "c": creator.hex}
                )
            for conv, agent, account in [
                (conv_my_agent, my_agent, None),
                (conv_mine_on_other, other_agent, me),
                (conv_other, other_agent, None),
            ]:
                db.execute(
                    text("INSERT INTO conversations VALUES (:id,:a,:acc)"),
                    {"id": conv.hex, "a": agent.hex, "acc": account.hex if account else None},
                )
            access = HandoffAccess(tenant)

            def ids(**kw):
                q = handoff._scoped_conversations(access, **kw).with_only_columns(Conversation.id)
                return set(db.execute(q).scalars())

            assert ids() == {conv_my_agent, conv_mine_on_other, conv_other}  # admins / API keys
            assert ids(account_id=me) == {conv_my_agent, conv_mine_on_other}
            assert ids(account_id=me, write=True) == {conv_my_agent}

    async def test_api_keys_skip_account_lookup(self, monkeypatch):
        from src.controllers.agents import handoff
        from src.middleware.agent_api_auth import HandoffAccess

        lookup = AsyncMock()
        monkeypatch.setattr(handoff, "authenticate_tenant_token", lookup)
        access = HandoffAccess(uuid4(), uuid4(), frozenset({"handoff:read"}))
        assert await handoff._non_admin_account_id(access, "Bearer sk_x", AsyncMock()) is None
        lookup.assert_not_awaited()

    async def test_member_limited_admin_not(self, monkeypatch):
        from src.controllers.agents import handoff
        from src.middleware.agent_api_auth import HandoffAccess

        account = SimpleNamespace(id=uuid4())
        monkeypatch.setattr(handoff, "authenticate_tenant_token", AsyncMock(return_value=(account, uuid4())))
        monkeypatch.setattr(handoff.AuthService, "check_permission", AsyncMock(return_value=False))
        access = HandoffAccess(uuid4())
        assert await handoff._non_admin_account_id(access, "Bearer jwt", AsyncMock()) == account.id
        monkeypatch.setattr(handoff.AuthService, "check_permission", AsyncMock(return_value=True))
        assert await handoff._non_admin_account_id(access, "Bearer jwt", AsyncMock()) is None


# ---------------------------------------------------------------------------
# Finding 7
# ---------------------------------------------------------------------------


def _agent_row(**kw):
    defaults = {
        "id": uuid4(),
        "agent_name": "a",
        "description": "d",
        "avatar": None,
        "system_prompt": "SECRET PROMPT",
        "category": None,
        "tags": [],
        "likes_count": 0,
        "dislikes_count": 0,
        "usage_count": 0,
        "llm_config": {},
        "allow_subscriptions": False,
        "created_at": MagicMock(isoformat=lambda: "t"),
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


@pytest.mark.unit
class TestPublicAgent:
    async def test_details_hide_system_prompt(self):
        from src.controllers.agents.public import get_public_agent_details

        agent = _agent_row()
        db = AsyncMock()
        db.execute.side_effect = [
            MagicMock(scalar_one_or_none=lambda: agent),
            MagicMock(scalars=lambda: MagicMock(all=lambda: [])),
        ]
        response = await get_public_agent_details(str(agent.id), db, None)
        assert "system_prompt" not in response.data

    async def test_rating_uses_signed_in_account(self):
        from src.controllers.agents.public import RateAgentRequest, rate_agent

        agent = _agent_row()
        db = AsyncMock()
        db.add = MagicMock()
        db.execute.side_effect = [
            MagicMock(scalar_one_or_none=lambda: agent),
            MagicMock(scalar_one_or_none=lambda: None),
        ]
        account = SimpleNamespace(id=uuid4())
        await rate_agent(str(agent.id), RateAgentRequest(rating="like", user_id="victim"), db, account)
        assert db.add.call_args.args[0].user_id == str(account.id)

    def test_rating_routes_require_login(self):
        from src.controllers.agents.public import agents_public_router

        for route in agents_public_router.routes:
            if route.path.endswith("/rate"):
                assert "get_current_account" in _dep_names(route)


@pytest.mark.unit
async def test_slug_resolution_only_for_reachable_agents():
    from src.services.domains.domain_resolver import DomainResolver

    db = AsyncMock()
    db.execute.return_value = MagicMock(scalar_one_or_none=lambda: None)
    assert await DomainResolver(db).resolve_agent_by_slug("private-agent") is None
    sql = _sql(db.execute.call_args.args[0])
    assert "agents.is_public" in sql and "agent_domains" in sql


@pytest.mark.unit
class TestEscalationReferences:
    async def test_foreign_project_rejected(self):
        from src.services.roles.human_escalation_service import HumanEscalationService

        db = AsyncMock()
        db.scalar.return_value = None
        with pytest.raises(ValueError, match="Project"):
            await HumanEscalationService(db)._validate_tenant_references(uuid4(), uuid4(), uuid4(), None)

    async def test_foreign_agent_and_conversation_rejected(self):
        from src.services.roles.human_escalation_service import HumanEscalationService

        db = AsyncMock()
        db.scalar.side_effect = [uuid4(), None]
        with pytest.raises(ValueError, match="Agent"):
            await HumanEscalationService(db)._validate_tenant_references(uuid4(), uuid4(), uuid4(), None)
        db.scalar.side_effect = [uuid4(), uuid4(), None]
        with pytest.raises(ValueError, match="Conversation"):
            await HumanEscalationService(db)._validate_tenant_references(uuid4(), uuid4(), uuid4(), uuid4())
        db.scalar.side_effect = [uuid4(), uuid4(), uuid4()]
        await HumanEscalationService(db)._validate_tenant_references(uuid4(), uuid4(), uuid4(), uuid4())


@pytest.mark.unit
async def test_compute_status_hides_service_url_from_tenants(monkeypatch):
    from src.config.settings import settings
    from src.controllers.tenant_compute_config import compute_status

    monkeypatch.setattr(settings, "sandbox_service_url", "http://127.0.0.1:9")
    tenant_user = await compute_status(uuid4(), SimpleNamespace(is_platform_admin=False))
    assert tenant_user["sandbox_service_url"] is None
    admin = await compute_status(uuid4(), SimpleNamespace(is_platform_admin=True))
    assert admin["sandbox_service_url"] == "http://127.0.0.1:9"


@pytest.mark.unit
async def test_life_audit_lookup_scoped_to_creator():
    from src.controllers.rate_my_life import _get_audit_session

    db = AsyncMock()
    db.execute.return_value = MagicMock(scalar_one_or_none=lambda: None)
    with pytest.raises(HTTPException) as exc:
        await _get_audit_session(db, uuid4(), uuid4(), uuid4())
    assert exc.value.status_code == 404
    assert "created_by" in _sql(db.execute.call_args.args[0])


@pytest.mark.unit
class TestServerlessHandlersFailClosed:
    @pytest.fixture(autouse=True)
    def _no_secrets(self, monkeypatch):
        for var in ["CLOUD_RUN_INVOCATION_SECRET", "DO_FUNCTIONS_INVOCATION_SECRET", "LAMBDA_INVOCATION_SECRET"]:
            monkeypatch.delenv(var, raising=False)

    def test_cloud_run(self):
        from src.handlers.cloud_run_handler import _process_task

        assert _process_task("t", "x", "", "")[0] == 503

    def test_do_functions(self):
        from src.handlers.do_functions_handler import main

        assert main({"task_id": "t", "task_type": "x"})["statusCode"] == 503

    def test_lambda(self):
        from src.handlers.lambda_handler import handler

        assert handler({"task_id": "t", "task_type": "x"}, None)["statusCode"] == 503
