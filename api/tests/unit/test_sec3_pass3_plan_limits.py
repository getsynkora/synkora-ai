"""
Plan limits and plan features on the ways of creating a resource that do not go through its REST route.

The plan middleware is keyed on the request path. The Platform Engineer's tools and the autonomous-mode route
create the same rows by another path, so each must ask the plan service itself: a tenant at its limit, or without
the feature, is refused and nothing is created; a tenant within its plan still succeeds.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.subscription_plan import PlanTier
from src.models.tenant import TenantType
from src.models.tenant_subscription import SubscriptionStatus
from src.services.agents.internal_tools import platform_tools as pt
from src.services.billing.plan_restriction_service import (
    PlanRestrictionError,
    PlanRestrictionService,
    SubscriptionExpiredError,
)

pytestmark = pytest.mark.unit

MOD = "src.services.agents.internal_tools.platform_tools"
SERVICE = "src.services.billing.plan_restriction_service.PlanRestrictionService"
TENANT = uuid.uuid4()


def _plan(**overrides):
    """A plan with room for everything and every feature on, unless overridden."""
    fields = {
        "name": "Free",
        "tier": PlanTier.FREE,
        "max_agents": 5,
        "max_team_members": 5,
        "max_knowledge_bases": 5,
        "max_mcp_servers": 5,
        "max_custom_tools": 5,
        "max_database_connections": 5,
        "max_data_sources": 5,
        "max_scheduled_tasks": 5,
        "max_widgets": 5,
        "max_slack_bots": 5,
        "max_api_calls_per_month": 1000,
        "credits_monthly": 100,
        "credits_rollover": False,
        "features": {"knowledge_bases": True, "mcp_servers": True},
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def _plan_db(*, existing: int = 0, tenant_type=TenantType.EXTERNAL, other=None):
    """
    A session that answers the plan service's own queries: the tenant's type and "how many does it have".

    Any other statement (the tool's own lookups) gets ``other``. Every statement is kept in ``db.statements``.
    """
    db = AsyncMock(spec=AsyncSession)
    db.add = MagicMock()
    db.statements = []

    async def execute(statement, *_args, **_kwargs):
        sql = str(statement)
        db.statements.append(sql)
        result = MagicMock()
        if "count(" in sql:
            result.scalar.return_value = existing
        elif "tenants.tenant_type" in sql:
            result.scalar_one_or_none.return_value = tenant_type
        else:
            result.scalar_one_or_none.return_value = other
        return result

    db.execute = AsyncMock(side_effect=execute)
    return db


def _tenant_plan(plan, subscription=None):
    """The tenant is on ``plan``; everything else in the plan service runs for real."""
    return (
        patch(f"{SERVICE}.get_tenant_plan", new=AsyncMock(return_value=plan)),
        patch(f"{SERVICE}.get_tenant_subscription", new=AsyncMock(return_value=subscription)),
    )


def _ctx(db):
    return SimpleNamespace(tenant_id=TENANT, user_id=uuid.uuid4(), conversation_id=None, db_session=db)


def _admin():
    return patch("src.services.auth_service.AuthService.check_permission", new=AsyncMock(return_value=True))


def _counted(db) -> str:
    """The tables the plan service counted, as SQL text."""
    return " ".join(sql for sql in db.statements if "count(" in sql)


# ---------------------------------------------------------------------------
# The shared check: what the middleware does for a REST create, as one call
# ---------------------------------------------------------------------------


class TestEnforceCreation:
    async def test_a_tenant_at_its_limit_is_refused(self):
        db = _plan_db(existing=5)
        plan, sub = _tenant_plan(_plan())
        with plan, sub, pytest.raises(PlanRestrictionError, match="Knowledge base limit reached"):
            await PlanRestrictionService(db).enforce_creation(TENANT, "knowledge_base", "knowledge_bases")

    async def test_a_plan_without_the_feature_is_refused_even_under_the_limit(self):
        db = _plan_db(existing=0)
        plan, sub = _tenant_plan(_plan(features={"mcp_servers": False}))
        with plan, sub, pytest.raises(PlanRestrictionError, match="not available in your current plan"):
            await PlanRestrictionService(db).enforce_creation(TENANT, "mcp_server", "mcp_servers")

    async def test_a_tenant_within_its_plan_passes(self):
        db = _plan_db(existing=4)
        plan, sub = _tenant_plan(_plan())
        with plan, sub:
            await PlanRestrictionService(db).enforce_creation(TENANT, "knowledge_base", "knowledge_bases")
        assert "knowledge_bases" in _counted(db)

    async def test_an_expired_subscription_is_refused_before_any_limit(self):
        db = _plan_db(existing=0)
        expired = SimpleNamespace(status=SubscriptionStatus.EXPIRED, current_period_end=None)
        plan, sub = _tenant_plan(_plan(), subscription=expired)
        with plan, sub, pytest.raises(SubscriptionExpiredError):
            await PlanRestrictionService(db).enforce_creation(TENANT, "scheduled_task")
        assert _counted(db) == ""

    async def test_the_platform_tenant_is_exempt_as_in_the_middleware(self):
        db = _plan_db(existing=99, tenant_type=TenantType.PLATFORM)
        plan, sub = _tenant_plan(_plan(max_knowledge_bases=0, features={}))
        with plan, sub:
            await PlanRestrictionService(db).enforce_creation(TENANT, "knowledge_base", "knowledge_bases")

    async def test_an_unknown_resource_type_is_an_error_not_no_limit(self):
        db = _plan_db()
        plan, sub = _tenant_plan(_plan())
        with plan, sub, pytest.raises(ValueError, match="No plan limit is defined"):
            await PlanRestrictionService(db).enforce_creation(TENANT, "knowlege_base")


class TestToolPlanCheckFailsClosed:
    async def test_an_error_while_checking_the_plan_refuses(self):
        db = _plan_db()
        with patch(f"{SERVICE}.enforce_creation", new=AsyncMock(side_effect=RuntimeError("database is down"))):
            refusal = await pt._plan_refusal(_ctx(db), "knowledge_base", "knowledge_bases")
        assert refusal == "Unable to verify your plan. Please try again later."


# ---------------------------------------------------------------------------
# platform_create_knowledge_base: the knowledge base limit and the knowledge_bases feature
# ---------------------------------------------------------------------------


class TestPlatformCreateKnowledgeBase:
    KWARGS = {
        "name": "Docs",
        "vector_db_provider": "qdrant",
        "vector_db_config": {"collection": "c", "url": "https://qdrant.example.com"},
    }

    async def _create(self, db):
        with (
            _admin(),
            patch("src.services.knowledge_base.vector_db_config_guard.validate_vector_db_config", new=AsyncMock()),
        ):
            return await pt.platform_create_knowledge_base(**self.KWARGS, runtime_context=_ctx(db))

    async def test_at_the_limit_nothing_is_created(self):
        db = _plan_db(existing=5)
        plan, sub = _tenant_plan(_plan(max_knowledge_bases=5))
        with plan, sub:
            result = await self._create(db)

        assert result["success"] is False
        assert "Knowledge base limit reached" in result["message"]
        assert "knowledge_bases" in _counted(db)
        db.add.assert_not_called()
        db.commit.assert_not_called()

    async def test_without_the_feature_nothing_is_created(self):
        db = _plan_db(existing=0)
        plan, sub = _tenant_plan(_plan(features={"knowledge_bases": False}))
        with plan, sub:
            result = await self._create(db)

        assert result["success"] is False
        assert "not available in your current plan" in result["message"]
        db.add.assert_not_called()

    async def test_within_the_plan_it_is_created(self):
        db = _plan_db(existing=4)
        plan, sub = _tenant_plan(_plan(max_knowledge_bases=5))
        with plan, sub:
            result = await self._create(db)

        assert result["success"] is True
        assert type(db.add.call_args.args[0]).__name__ == "KnowledgeBase"
        db.commit.assert_awaited_once()


# ---------------------------------------------------------------------------
# platform_create_mcp_server: the MCP server limit and the mcp_servers feature
# ---------------------------------------------------------------------------


class TestPlatformCreateMcpServer:
    async def _create(self, db):
        with _admin(), patch("src.services.mcp.http_transport.validate_mcp_url", return_value=None):
            return await pt.platform_create_mcp_server(
                name="x", description="d", url="https://example.com/mcp", runtime_context=_ctx(db)
            )

    async def test_a_plan_without_mcp_servers_gets_none(self):
        db = _plan_db(existing=0)
        plan, sub = _tenant_plan(_plan(features={"mcp_servers": False}))
        with plan, sub:
            result = await self._create(db)

        assert result["success"] is False
        assert "Mcp Servers is not available in your current plan" in result["message"]
        db.add.assert_not_called()
        db.commit.assert_not_called()

    async def test_at_the_limit_nothing_is_created(self):
        db = _plan_db(existing=3)
        plan, sub = _tenant_plan(_plan(max_mcp_servers=3))
        with plan, sub:
            result = await self._create(db)

        assert result["success"] is False
        assert "MCP server limit reached" in result["message"]
        assert "mcp_servers" in _counted(db)
        db.add.assert_not_called()

    async def test_within_the_plan_it_is_created(self):
        db = _plan_db(existing=2)
        plan, sub = _tenant_plan(_plan(max_mcp_servers=3))
        with plan, sub:
            result = await self._create(db)

        assert result["success"] is True
        assert type(db.add.call_args.args[0]).__name__ == "MCPServer"
        db.commit.assert_awaited_once()


# ---------------------------------------------------------------------------
# platform_set_agent_autonomous: a new schedule counts against the scheduled-task limit
# ---------------------------------------------------------------------------


class TestPlatformSetAgentAutonomous:
    @staticmethod
    def _agent():
        return SimpleNamespace(id=uuid.uuid4(), agent_name="helper", autonomous_enabled=False)

    async def _set(self, db, agent):
        with _admin(), patch(f"{MOD}._resolve_target_agent", new=AsyncMock(return_value=agent)):
            return await pt.platform_set_agent_autonomous(
                agent_name="helper", goal="Summarise the inbox", schedule="hourly", runtime_context=_ctx(db)
            )

    async def test_at_the_limit_no_schedule_is_created(self):
        agent = self._agent()
        db = _plan_db(existing=5)  # no schedule yet for this agent, and the tenant already has five
        plan, sub = _tenant_plan(_plan(max_scheduled_tasks=5))
        with plan, sub:
            result = await self._set(db, agent)

        assert result["success"] is False
        assert "Scheduled task limit reached" in result["message"]
        assert "scheduled_tasks" in _counted(db)
        db.add.assert_not_called()
        db.commit.assert_not_called()
        assert agent.autonomous_enabled is False

    async def test_within_the_plan_the_schedule_is_created(self):
        agent = self._agent()
        db = _plan_db(existing=4)
        plan, sub = _tenant_plan(_plan(max_scheduled_tasks=5))
        with plan, sub:
            result = await self._set(db, agent)

        assert result["success"] is True
        created = db.add.call_args.args[0]
        assert type(created).__name__ == "ScheduledTask"
        assert created.tenant_id == TENANT
        assert agent.autonomous_enabled is True

    async def test_changing_an_existing_schedule_is_not_a_create(self):
        agent = self._agent()
        task = MagicMock(id=uuid.uuid4(), config={}, cron_expression=None, interval_seconds=3600)
        db = _plan_db(existing=5, other=task)  # at the limit, but this agent's schedule already exists
        plan, sub = _tenant_plan(_plan(max_scheduled_tasks=5))
        with plan, sub:
            result = await self._set(db, agent)

        assert result["success"] is True
        assert _counted(db) == ""
        db.add.assert_not_called()
        db.commit.assert_awaited_once()


# ---------------------------------------------------------------------------
# platform_create_slack_bot: the Slack bot limit
# ---------------------------------------------------------------------------


class TestPlatformCreateSlackBot:
    async def _create(self, db, manager):
        agent = SimpleNamespace(id=uuid.uuid4(), agent_name="helper")
        with (
            _admin(),
            patch(f"{MOD}._resolve_target_agent", new=AsyncMock(return_value=agent)),
            patch("src.services.slack.slack_bot_manager.SlackBotManager", return_value=manager),
            patch(f"{MOD}._scrub_tokens_from_conversation", new=AsyncMock()),
        ):
            return await pt.platform_create_slack_bot(
                agent_name="helper", bot_name="Helper", bot_token="xoxb-1", app_token="xapp-1", runtime_context=_ctx(db)
            )

    @staticmethod
    def _manager():
        manager = MagicMock()
        manager.create_bot = AsyncMock(
            return_value=SimpleNamespace(
                id=uuid.uuid4(), slack_workspace_name="Acme", webhook_url=None, slack_bot_user_id=None
            )
        )
        manager.start_bot = AsyncMock()
        return manager

    async def test_at_the_limit_no_bot_is_created_or_started(self):
        db = _plan_db(existing=2)
        manager = self._manager()
        plan, sub = _tenant_plan(_plan(max_slack_bots=2))
        with plan, sub:
            result = await self._create(db, manager)

        assert result["success"] is False
        assert "Slack bot limit reached" in result["message"]
        assert "slack_bots" in _counted(db)
        manager.create_bot.assert_not_called()
        manager.start_bot.assert_not_called()

    async def test_within_the_plan_the_bot_is_created(self):
        db = _plan_db(existing=1)
        manager = self._manager()
        plan, sub = _tenant_plan(_plan(max_slack_bots=2))
        with plan, sub:
            result = await self._create(db, manager)

        assert result["success"] is True
        manager.create_bot.assert_awaited_once()
        manager.start_bot.assert_awaited_once()


# ---------------------------------------------------------------------------
# POST /api/v1/agents/{slug}/autonomous: the scheduled-task limit, with the middleware's status codes
# ---------------------------------------------------------------------------


class TestAutonomousRoute:
    @staticmethod
    def _body():
        from src.schemas.autonomous_agent import AutonomousConfigCreate

        return AutonomousConfigCreate(goal="Summarise the inbox every day", schedule="hourly")

    async def _create(self, db, agent):
        from src.controllers.agents import autonomous_agents as mod

        with (
            patch.object(mod, "_get_agent", new=AsyncMock(return_value=agent)),
            patch.object(mod, "_get_task", new=AsyncMock(return_value=None)),
            patch.object(mod, "_validate_task_config", new=AsyncMock()),
            patch.object(mod, "_task_to_status", return_value={"enabled": True}),
        ):
            return await mod.create_autonomous_config(
                "helper", self._body(), TENANT, SimpleNamespace(id=uuid.uuid4()), db, None
            )

    @staticmethod
    def _agent():
        return SimpleNamespace(id=uuid.uuid4(), agent_name="helper", autonomous_enabled=False)

    async def test_at_the_limit_it_is_403_and_no_schedule_is_created(self):
        agent = self._agent()
        db = _plan_db(existing=5)
        plan, sub = _tenant_plan(_plan(max_scheduled_tasks=5))
        with plan, sub, pytest.raises(HTTPException) as exc:
            await self._create(db, agent)

        assert exc.value.status_code == 403
        assert "Scheduled task limit reached" in exc.value.detail
        assert "scheduled_tasks" in _counted(db)
        db.add.assert_not_called()
        db.commit.assert_not_called()
        assert agent.autonomous_enabled is False

    async def test_an_expired_subscription_is_402_as_in_the_middleware(self):
        agent = self._agent()
        db = _plan_db(existing=0)
        expired = SimpleNamespace(status=SubscriptionStatus.EXPIRED, current_period_end=None)
        plan, sub = _tenant_plan(_plan(), subscription=expired)
        with plan, sub, pytest.raises(HTTPException) as exc:
            await self._create(db, agent)

        assert exc.value.status_code == 402
        db.add.assert_not_called()

    async def test_within_the_plan_the_schedule_is_created(self):
        agent = self._agent()
        db = _plan_db(existing=4)
        plan, sub = _tenant_plan(_plan(max_scheduled_tasks=5))
        with plan, sub:
            await self._create(db, agent)

        created = db.add.call_args.args[0]
        assert type(created).__name__ == "ScheduledTask"
        assert created.tenant_id == TENANT
        db.commit.assert_awaited_once()
        assert agent.autonomous_enabled is True
