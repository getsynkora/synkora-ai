"""Additional unit tests for platform_tools covering branches the original suite leaves out."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from src.services.agents.internal_tools import platform_tools as pt

MOD = "src.services.agents.internal_tools.platform_tools"
PLATFORM_TENANT = UUID("00000000-0000-0000-0000-000000000000")


@pytest.fixture(autouse=True)
def tenant_admin_caller():
    """Mutating platform tools require a tenant ADMIN/OWNER; treat the test caller as one."""
    with patch(
        "src.services.auth_service.AuthService.check_permission", new=AsyncMock(return_value=True)
    ) as check_permission:
        yield check_permission


@pytest.fixture(autouse=True)
def plan_allows_creation():
    """Creating tools check the tenant's plan first; these tests are about what happens once the plan allows it."""
    with patch(
        "src.services.billing.plan_restriction_service.PlanRestrictionService.enforce_creation", new=AsyncMock()
    ) as enforce_creation:
        yield enforce_creation


@pytest.fixture
def ctx():
    c = MagicMock()
    c.tenant_id = uuid4()
    c.user_id = uuid4()
    c.conversation_id = None
    c.db_session = AsyncMock(spec=AsyncSession)
    c.db_session.add = MagicMock()
    return c


def res(value=None, rows=None, first=None):
    """Build a mocked SQLAlchemy result."""
    r = MagicMock()
    r.scalar_one_or_none.return_value = value
    r.scalars.return_value.all.return_value = rows if rows is not None else []
    r.first.return_value = first
    return r


def make_agent(name="helper_agent", **kwargs):
    agent = MagicMock()
    agent.id = uuid4()
    agent.agent_name = name
    agent.slug = kwargs.pop("slug", name.replace("_", "-"))
    agent.agent_metadata = kwargs.pop("agent_metadata", {})
    agent.autonomous_enabled = False
    for key, value in kwargs.items():
        setattr(agent, key, value)
    return agent


def resolve_agent(*agents):
    """Patch _resolve_target_agent to return the given agents in order."""
    return patch(f"{MOD}._resolve_target_agent", new=AsyncMock(side_effect=list(agents)))


def added(db, cls_name):
    return [c.args[0] for c in db.add.call_args_list if type(c.args[0]).__name__ == cls_name]


# ---------------------------------------------------------------------------
# Guards
# ---------------------------------------------------------------------------


class TestTenantAdminGuard:
    async def test_no_runtime_context(self):
        assert await pt._tenant_admin_error(None) == "No tenant context available"

    async def test_no_tenant_id(self, ctx):
        ctx.tenant_id = None
        assert await pt._tenant_admin_error(ctx) == "No tenant context available"

    async def test_permission_check_failure_is_treated_as_not_allowed(self, ctx, tenant_admin_caller):
        tenant_admin_caller.side_effect = RuntimeError("db down")
        assert await pt._tenant_admin_error(ctx) == "Platform changes require the workspace Admin or Owner role."

    async def test_admin_is_allowed(self, ctx, tenant_admin_caller):
        assert await pt._tenant_admin_error(ctx) is None
        args = tenant_admin_caller.await_args.args
        assert args[1] == ctx.user_id
        assert args[2] == ctx.tenant_id

    async def test_decorator_returns_error_dict_without_tenant(self):
        result = await pt.platform_create_agent(name="a", description="d", system_prompt="p", runtime_context=None)
        assert result == {
            "success": False,
            "error": "No tenant context available",
            "message": "No tenant context available",
        }


# Inner "no tenant context" guards of the admin-decorated tools (defence in depth behind the decorator).
GUARDED_CALLS = [
    (pt.platform_create_agent, {"name": "a", "description": "d", "system_prompt": "p"}),
    (pt.platform_update_agent, {"agent_name": "a"}),
    (pt.platform_attach_database_connections, {"agent_name": "a", "connection_type": "x"}),
    (pt.platform_create_knowledge_base, {"name": "kb"}),
    (pt.platform_attach_knowledge_base, {"agent_name": "a", "knowledge_base_id": 1}),
    (pt.platform_create_mcp_server, {"name": "m", "description": "d"}),
    (pt.platform_attach_mcp_server, {"agent_name": "a", "mcp_server_id": str(uuid4())}),
    (pt.platform_set_agent_autonomous, {"agent_name": "a", "goal": "g", "schedule": "daily"}),
    (pt.platform_disable_agent_autonomous, {"agent_name": "a"}),
    (pt.platform_add_sub_agent, {"parent_agent_name": "a", "sub_agent_name": "b"}),
    (pt.platform_remove_sub_agent, {"parent_agent_name": "a", "sub_agent_name": "b"}),
    (pt.platform_create_slack_bot, {"agent_name": "a", "bot_name": "b", "bot_token": "t"}),
    (pt.platform_create_telegram_bot, {"agent_name": "a", "bot_name": "b", "bot_token": "t"}),
    (pt.platform_delete_agent_channel, {"channel": "slack", "bot_id": str(uuid4())}),
]

UNGUARDED_CALLS = [
    (pt.platform_list_database_connections, {}),
    (pt.platform_list_knowledge_bases, {}),
    (pt.platform_list_mcp_servers, {}),
    (pt.platform_get_agent_autonomous, {"agent_name": "a"}),
    (pt.platform_list_sub_agents, {"agent_name": "a"}),
]


class TestNoTenantContext:
    @pytest.mark.parametrize(("func", "kwargs"), GUARDED_CALLS, ids=lambda v: getattr(v, "__name__", ""))
    async def test_inner_guard_of_decorated_tools(self, func, kwargs):
        result = await func.__wrapped__(**kwargs, runtime_context=None)
        assert result == {"success": False, "message": "No tenant context available"}

    @pytest.mark.parametrize(("func", "kwargs"), UNGUARDED_CALLS, ids=lambda v: getattr(v, "__name__", ""))
    async def test_read_only_tools(self, func, kwargs, ctx):
        ctx.tenant_id = None
        result = await func(**kwargs, runtime_context=ctx)
        assert result == {"success": False, "message": "No tenant context available"}
        ctx.db_session.execute.assert_not_called()

    async def test_list_agents(self):
        assert await pt.platform_list_agents(runtime_context=None) == {"error": "No tenant context available"}

    async def test_list_agent_channels(self):
        assert await pt.platform_list_agent_channels("a", runtime_context=None) == {
            "error": "No tenant context available"
        }

    async def test_check_integration(self):
        assert await pt.platform_check_integration("github", runtime_context=None) == {
            "connected": False,
            "auth_method": None,
            "provider_email": None,
            "provider_username": None,
        }

    async def test_set_autonomous_requires_user(self, ctx):
        ctx.user_id = None
        result = await pt.platform_set_agent_autonomous.__wrapped__(
            agent_name="a", goal="g", schedule="daily", runtime_context=ctx
        )
        assert result == {"success": False, "message": "No user context available"}


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


class TestNormalizeAndImageConfig:
    def test_normalize_aliases_and_dedupes(self):
        assert pt.normalize_tool_categories(["web_search", "browser", "email", "slack_tools", "slack_tools"]) == [
            "browser_tools",
            "email_tools",
            "slack_tools",
        ]

    def test_normalize_none(self):
        assert pt.normalize_tool_categories(None) == []

    def test_image_config_not_wanted(self):
        assert pt.resolve_image_generation_config(tools_list=["slack_tools"]) is None

    def test_image_config_defaults_to_openai(self):
        assert pt.resolve_image_generation_config(tools_list=["image_generation"]) == {
            "provider": "openai",
            "model": "gpt-image-2",
        }

    def test_image_config_uses_fallback_provider_default_model(self):
        assert pt.resolve_image_generation_config(tools_list=["image_generation"], fallback_provider=" Google ") == {
            "provider": "google",
            "model": "imagen-3.0-generate-002",
        }

    def test_image_config_explicit_values_and_unknown_provider(self):
        assert pt.resolve_image_generation_config(image_llm_provider="XAI", image_llm_model=" custom ") == {
            "provider": "xai",
            "model": "custom",
        }
        assert pt.resolve_image_generation_config(image_llm_provider="mystery") == {
            "provider": "mystery",
            "model": "gpt-image-2",
        }


class TestUpsertImageGenerationLLMConfig:
    async def test_updates_existing_config(self):
        db = AsyncMock(spec=AsyncSession)
        db.add = MagicMock()
        cfg_id = uuid4()
        existing = MagicMock(id=cfg_id)
        db.execute = AsyncMock(return_value=res(existing))
        agent = make_agent(agent_metadata={"image_generation_llm_config_id": str(cfg_id), "keep": 1})

        await pt.upsert_image_generation_llm_config(
            db_session=db,
            agent=agent,
            tenant_id=uuid4(),
            encrypted_api_key="enc",
            api_base="http://base",
            additional_params=None,
            provider="google",
            model_name="imagen",
        )

        assert existing.name == "Image Generation"
        assert existing.provider == "google"
        assert existing.model_name == "imagen"
        assert existing.api_key == "enc"
        assert existing.api_base == "http://base"
        assert existing.additional_params == {}
        assert existing.enabled is True
        db.add.assert_not_called()
        assert agent.agent_metadata == {"image_generation_llm_config_id": str(cfg_id), "keep": 1}

    async def test_creates_config_when_missing(self):
        db = AsyncMock(spec=AsyncSession)
        db.add = MagicMock()
        db.execute = AsyncMock(return_value=res(None))
        agent = make_agent(agent_metadata={"image_generation_llm_config_id": "stale"})
        tenant_id = uuid4()

        await pt.upsert_image_generation_llm_config(
            db_session=db,
            agent=agent,
            tenant_id=tenant_id,
            encrypted_api_key="enc",
            api_base=None,
            additional_params={"a": 1},
            provider="openai",
            model_name="gpt-image-2",
        )

        cfg = db.add.call_args.args[0]
        assert cfg.provider == "openai"
        assert cfg.model_name == "gpt-image-2"
        assert cfg.additional_params == {"a": 1}
        assert cfg.is_default is False
        assert cfg.tenant_id == tenant_id
        db.flush.assert_awaited_once()
        assert agent.agent_metadata["image_generation_llm_config_id"] == str(cfg.id)

    async def test_creates_config_without_lookup_when_no_previous_id(self):
        db = AsyncMock(spec=AsyncSession)
        db.add = MagicMock()
        agent = make_agent(agent_metadata=None)

        await pt.upsert_image_generation_llm_config(
            db_session=db,
            agent=agent,
            tenant_id=uuid4(),
            encrypted_api_key="enc",
            api_base=None,
            additional_params=None,
            provider="openai",
            model_name="gpt-image-2",
        )

        db.execute.assert_not_called()
        assert db.add.call_args.args[0].additional_params == {}


# ---------------------------------------------------------------------------
# Listing agents / catalog / integrations
# ---------------------------------------------------------------------------


class TestListAgentsAndCatalog:
    async def test_list_agents_filters_platform_agents(self, ctx):
        created = datetime(2024, 1, 2, tzinfo=UTC)
        normal = SimpleNamespace(
            agent_name="a1",
            description="d",
            status="ACTIVE",
            agent_type="LLM",
            tools_config=[{"name": "x"}, {"name": "y"}],
            is_public=False,
            category="cat",
            tags=None,
            created_at=created,
            agent_metadata=None,
        )
        no_tools = SimpleNamespace(
            agent_name="a2",
            description=None,
            status="INACTIVE",
            agent_type="LLM",
            tools_config=None,
            is_public=True,
            category=None,
            tags=["t"],
            created_at=None,
            agent_metadata={},
        )
        platform = SimpleNamespace(agent_metadata={"is_platform_agent": True})
        ctx.db_session.execute = AsyncMock(return_value=res(rows=[normal, platform, no_tools]))

        result = await pt.platform_list_agents(runtime_context=ctx)

        assert result["count"] == 2
        assert result["agents"][0] == {
            "name": "a1",
            "description": "d",
            "status": "ACTIVE",
            "agent_type": "LLM",
            "tool_count": 2,
            "is_public": False,
            "category": "cat",
            "tags": [],
            "created_at": created.isoformat(),
        }
        assert result["agents"][1]["tool_count"] == 0
        assert result["agents"][1]["created_at"] is None
        assert result["agents"][1]["tags"] == ["t"]

    async def test_list_agents_error(self, ctx):
        ctx.db_session.execute = AsyncMock(side_effect=RuntimeError("boom"))
        assert await pt.platform_list_agents(runtime_context=ctx) == {"error": "boom"}

    async def test_get_available_tools(self):
        result = await pt.platform_get_available_tools()
        assert result["tool_categories"] is pt.PLATFORM_TOOL_CATALOG
        assert "platform_check_integration" in result["note"]


class TestCheckIntegration:
    async def test_personal_oauth_token(self, ctx):
        row = SimpleNamespace(provider_email="me@example.com", provider_username="me")
        ctx.db_session.execute = AsyncMock(return_value=res(first=row))

        result = await pt.platform_check_integration("GitHub", runtime_context=ctx)

        assert result == {
            "connected": True,
            "auth_method": "oauth",
            "provider_email": "me@example.com",
            "provider_username": "me",
        }
        assert ctx.db_session.execute.await_count == 1

    async def test_company_wide_clone_app_without_user(self, ctx):
        ctx.user_id = None
        ctx.db_session.execute = AsyncMock(return_value=res(SimpleNamespace(app_name="Company GitHub")))

        result = await pt.platform_check_integration("github", runtime_context=ctx)

        assert result == {
            "connected": True,
            "auth_method": "oauth",
            "provider_email": None,
            "provider_username": "Company GitHub",
            "scope": "company",
        }
        assert ctx.db_session.execute.await_count == 1

    async def test_api_token_app(self, ctx):
        ctx.db_session.execute = AsyncMock(
            side_effect=[res(first=None), res(None), res(SimpleNamespace(app_name="NewsAPI"))]
        )

        result = await pt.platform_check_integration("newsapi", runtime_context=ctx)

        assert result == {
            "connected": True,
            "auth_method": "api_token",
            "provider_email": None,
            "provider_username": "NewsAPI",
        }

    async def test_github_app(self, ctx):
        ctx.db_session.execute = AsyncMock(
            side_effect=[res(first=None), res(None), res(None), res(SimpleNamespace(app_name="GH App"))]
        )

        result = await pt.platform_check_integration("github", runtime_context=ctx)

        assert result == {
            "connected": True,
            "auth_method": "github_app",
            "provider_email": None,
            "provider_username": "GH App",
        }

    async def test_not_connected(self, ctx):
        ctx.db_session.execute = AsyncMock(side_effect=[res(first=None), res(None), res(None), res(None)])

        result = await pt.platform_check_integration("jira", runtime_context=ctx)

        assert result == {"connected": False, "auth_method": None, "provider_email": None, "provider_username": None}

    async def test_error(self, ctx):
        ctx.db_session.execute = AsyncMock(side_effect=RuntimeError("boom"))
        assert await pt.platform_check_integration("jira", runtime_context=ctx) == {
            "error": "boom",
            "connected": False,
        }


# ---------------------------------------------------------------------------
# platform_create_agent
# ---------------------------------------------------------------------------


@pytest.fixture
def restriction():
    with patch("src.services.billing.plan_restriction_service.PlanRestrictionService") as mock_cls:
        mock_cls.return_value.enforce_agent_limit = AsyncMock()
        yield mock_cls.return_value


@pytest.fixture
def registry_tools():
    names = [
        "internal_slack_send_message",
        "internal_search_slack_mentions",
        "internal_github_list_repos",
        "internal_browser_open",
        "internal_generate_image",
        "unrelated_tool",
    ]
    with patch("src.services.agents.adk_tools.tool_registry.list_tools", return_value=[{"name": n} for n in names]):
        yield names


class TestCreateAgent:
    async def test_plan_limit_blocks_creation(self, ctx, restriction):
        from src.services.billing.plan_restriction_service import PlanRestrictionError

        restriction.enforce_agent_limit.side_effect = PlanRestrictionError("Agent limit reached")

        result = await pt.platform_create_agent(
            name="x", description="d", system_prompt="p", api_key="k", runtime_context=ctx
        )

        assert result == {"success": False, "message": "Agent limit reached"}
        ctx.db_session.add.assert_not_called()

    async def test_blank_name_and_name_collision(self, ctx, restriction):
        ctx.db_session.execute = AsyncMock(side_effect=[res(MagicMock()), res(None)])

        result = await pt.platform_create_agent(
            name="!!!", description="d", system_prompt="p", api_key="sk-1", runtime_context=ctx
        )

        assert result["success"] is True
        assert result["agent_name"].startswith("agent_")
        assert len(result["agent_name"]) == len("agent_") + 4
        assert result["slug"] == "agent"
        agent = added(ctx.db_session, "Agent")[0]
        assert agent.llm_config["api_key"] != "sk-1"  # stored encrypted
        assert agent.tools_config == []

    async def test_inherits_llm_config_from_platform_engineer(self, ctx, restriction):
        pe_agent = MagicMock(id=uuid4())
        pe_cfg = MagicMock(
            provider="anthropic",
            model_name="claude-x",
            api_key="enc-pe-key",
            api_base="http://proxy",
            temperature=None,
            max_tokens=None,
            top_p=None,
            additional_params=None,
        )
        ctx.db_session.execute = AsyncMock(side_effect=[res(None), res(None), res(pe_agent), res(pe_cfg)])

        result = await pt.platform_create_agent(
            name="Inherit Me", description="d", system_prompt="p", tags=["x"], runtime_context=ctx
        )

        assert result["success"] is True
        assert result["agent_name"] == "inherit_me"
        agent = added(ctx.db_session, "Agent")[0]
        assert agent.llm_config == {
            "provider": "anthropic",
            "model_name": "claude-x",
            "temperature": 0.7,
            "max_tokens": 4096,
            "api_key": "enc-pe-key",
            "api_base": "http://proxy",
        }
        assert agent.tags == ["x"]
        llm_cfg = added(ctx.db_session, "AgentLLMConfig")[0]
        assert llm_cfg.api_key == "enc-pe-key"
        assert llm_cfg.top_p == 1.0
        assert llm_cfg.additional_params == {}
        assert llm_cfg.name == "Primary claude-x"

    async def test_inherits_explicit_sampling_params(self, ctx, restriction):
        pe_cfg = MagicMock(
            provider="openai",
            model_name="gpt-x",
            api_key="enc",
            api_base=None,
            temperature=0.1,
            max_tokens=99,
            top_p=0.5,
            additional_params={"k": "v"},
        )
        ctx.db_session.execute = AsyncMock(side_effect=[res(None), res(None), res(MagicMock(id=uuid4())), res(pe_cfg)])

        result = await pt.platform_create_agent(name="n", description="d", system_prompt="p", runtime_context=ctx)

        assert result["success"] is True
        llm_cfg = added(ctx.db_session, "AgentLLMConfig")[0]
        assert (llm_cfg.temperature, llm_cfg.max_tokens, llm_cfg.top_p) == (0.1, 99, 0.5)
        assert llm_cfg.additional_params == {"k": "v"}

    async def test_no_key_when_platform_engineer_has_no_config(self, ctx, restriction):
        ctx.db_session.execute = AsyncMock(
            side_effect=[res(None), res(None), res(MagicMock(id=uuid4())), res(MagicMock(api_key=""))]
        )

        result = await pt.platform_create_agent(name="n", description="d", system_prompt="p", runtime_context=ctx)

        assert result["success"] is True
        assert added(ctx.db_session, "AgentLLMConfig")[0].api_key == ""

    async def test_no_key_when_platform_engineer_missing(self, ctx, restriction):
        ctx.db_session.execute = AsyncMock(side_effect=[res(None), res(None), res(None)])

        result = await pt.platform_create_agent(name="n", description="d", system_prompt="p", runtime_context=ctx)

        assert result["success"] is True
        assert added(ctx.db_session, "Agent")[0].llm_config["api_key"] == ""

    async def test_tools_get_credentials_and_image_config(self, ctx, restriction, registry_tools):
        oauth_app_id = uuid4()
        bot_id = uuid4()
        ctx.db_session.execute = AsyncMock(side_effect=[res(None), res(None)])

        async def fake_oauth(db, provider, tenant_id, user_id):
            return oauth_app_id if provider == "github" else None

        with (
            patch(f"{MOD}._resolve_oauth_app_id", new=AsyncMock(side_effect=fake_oauth)) as resolve_oauth,
            patch(f"{MOD}._resolve_slack_bot_id", new=AsyncMock(return_value=bot_id)) as resolve_bot,
        ):
            result = await pt.platform_create_agent(
                name="Tooly",
                description="d",
                system_prompt="p",
                api_key="sk",
                tools_list=["slack_tools", "followup_tools", "github_tools", "web_search", "generate_image", "nope"],
                runtime_context=ctx,
            )

        assert result["success"] is True
        agent = added(ctx.db_session, "Agent")[0]
        assert [t["name"] for t in agent.tools_config] == [
            "slack_tools",
            "followup_tools",
            "github_tools",
            "browser_tools",
            "image_generation",
            "nope",
        ]
        tools = {t.tool_name: t for t in added(ctx.db_session, "AgentTool")}
        assert set(tools) == {
            "internal_slack_send_message",
            "internal_search_slack_mentions",
            "internal_github_list_repos",
            "internal_browser_open",
            "internal_generate_image",
        }
        assert tools["internal_slack_send_message"].slack_bot_id == bot_id
        assert tools["internal_slack_send_message"].oauth_app_id is None
        assert tools["internal_github_list_repos"].oauth_app_id == oauth_app_id
        assert tools["internal_github_list_repos"].slack_bot_id is None
        assert tools["internal_browser_open"].oauth_app_id is None
        # slack_tools + followup_tools (both slack) and github_tools need an OAuth lookup
        assert [c.kwargs["provider"] for c in resolve_oauth.await_args_list] == ["slack", "slack", "github"]
        assert resolve_bot.await_count == 2
        image_cfgs = [c for c in added(ctx.db_session, "AgentLLMConfig") if c.name == "Image Generation"]
        assert len(image_cfgs) == 1
        assert image_cfgs[0].model_name == "gpt-image-2"
        assert agent.agent_metadata["image_generation_llm_config_id"] == str(image_cfgs[0].id)

    async def test_attaches_knowledge_bases(self, ctx, restriction):
        kb = MagicMock()
        kb.name = "Docs"
        ctx.db_session.execute = AsyncMock(
            side_effect=[res(None), res(None), res(kb), res(None), RuntimeError("kb lookup failed")]
        )

        result = await pt.platform_create_agent(
            name="kb agent",
            description="d",
            system_prompt="p",
            api_key="sk",
            knowledge_base_ids=[1, 2, 3],
            runtime_context=ctx,
        )

        assert result["success"] is True
        assert result["knowledge_bases_attached"] == ["Docs"]
        assert result["message"].endswith("Knowledge bases attached: Docs.")
        links = added(ctx.db_session, "AgentKnowledgeBase")
        assert [link.knowledge_base_id for link in links] == [1]
        assert ctx.db_session.commit.await_count == 2

    async def test_no_second_commit_when_no_kb_found(self, ctx, restriction):
        ctx.db_session.execute = AsyncMock(side_effect=[res(None), res(None), res(None)])

        result = await pt.platform_create_agent(
            name="kb agent",
            description="d",
            system_prompt="p",
            api_key="sk",
            knowledge_base_ids=[9],
            runtime_context=ctx,
        )

        assert result["knowledge_bases_attached"] == []
        assert result["message"] == "Agent 'kb_agent' created successfully."
        assert ctx.db_session.commit.await_count == 1

    @pytest.mark.parametrize("rollback_fails", [False, True])
    async def test_error_rolls_back(self, ctx, restriction, rollback_fails):
        ctx.db_session.execute = AsyncMock(side_effect=RuntimeError("boom"))
        if rollback_fails:
            ctx.db_session.rollback = AsyncMock(side_effect=RuntimeError("rollback failed"))

        result = await pt.platform_create_agent(
            name="x", description="d", system_prompt="p", api_key="k", runtime_context=ctx
        )

        assert result == {"success": False, "message": "boom"}
        ctx.db_session.rollback.assert_awaited_once()


# ---------------------------------------------------------------------------
# platform_update_agent
# ---------------------------------------------------------------------------


class TestUpdateAgent:
    @staticmethod
    def _llm(api_key="enc", provider="openai"):
        return MagicMock(api_key=api_key, provider=provider, model_name="gpt-4o", api_base=None, additional_params={})

    async def test_agent_not_found(self, ctx):
        ctx.db_session.execute = AsyncMock(return_value=res(None))
        result = await pt.platform_update_agent(agent_name="ghost", runtime_context=ctx)
        assert result == {"success": False, "message": "Agent 'ghost' not found"}

    async def test_updates_simple_fields(self, ctx):
        agent = make_agent(slug="s")
        ctx.db_session.execute = AsyncMock(side_effect=[res(agent), res(self._llm())])

        result = await pt.platform_update_agent(
            agent_name="helper_agent",
            description="new desc",
            system_prompt="new prompt",
            status="inactive",
            runtime_context=ctx,
        )

        assert result == {
            "success": True,
            "message": "Agent 'helper_agent' updated successfully.",
            "tools_enabled": [],
            "slug": "s",
        }
        assert agent.description == "new desc"
        assert agent.system_prompt == "new prompt"
        assert agent.status == "INACTIVE"
        ctx.db_session.commit.assert_awaited_once()

    async def test_invalid_status(self, ctx):
        agent = make_agent(status="ACTIVE")
        ctx.db_session.execute = AsyncMock(return_value=res(agent))

        result = await pt.platform_update_agent(agent_name="helper_agent", status="paused", runtime_context=ctx)

        assert result == {"success": False, "message": "status must be ACTIVE or INACTIVE"}
        assert agent.status == "ACTIVE"
        ctx.db_session.commit.assert_not_awaited()

    async def test_empty_slug_rejected(self, ctx):
        agent = make_agent(slug=None)
        ctx.db_session.execute = AsyncMock(return_value=res(agent))

        result = await pt.platform_update_agent(agent_name="helper_agent", slug="!!!", runtime_context=ctx)

        assert result == {"success": False, "message": "slug must contain at least one letter or number"}
        assert agent.slug is None

    async def test_enables_tools_new_and_existing(self, ctx, registry_tools):
        agent = make_agent()
        oauth_app_id = uuid4()
        bot_id = uuid4()
        existing_tool = MagicMock(enabled=False, oauth_app_id=None, slack_bot_id=None)
        already_wired = MagicMock(enabled=False, oauth_app_id=uuid4(), slack_bot_id=uuid4())
        previous_app, previous_bot = already_wired.oauth_app_id, already_wired.slack_bot_id
        ctx.db_session.execute = AsyncMock(
            side_effect=[
                res(agent),
                res(existing_tool),  # slack: internal_slack_send_message exists
                res(None),  # slack: internal_search_slack_mentions is new
                res(already_wired),  # github: existing with credentials -> untouched
                res(None),  # browser: new
                res(self._llm()),
            ]
        )

        async def fake_oauth(db, provider, tenant_id, user_id):
            return oauth_app_id if provider == "github" else None

        with (
            patch(f"{MOD}._resolve_oauth_app_id", new=AsyncMock(side_effect=fake_oauth)),
            patch(f"{MOD}._resolve_slack_bot_id", new=AsyncMock(return_value=bot_id)) as resolve_bot,
        ):
            result = await pt.platform_update_agent(
                agent_name="helper_agent",
                tools_list=["slack_tools", "github_tools", "browser"],
                runtime_context=ctx,
            )

        assert result["success"] is True
        assert result["tools_enabled"] == [
            "internal_slack_send_message",
            "internal_search_slack_mentions",
            "internal_github_list_repos",
            "internal_browser_open",
        ]
        assert result["message"] == "Agent 'helper_agent' updated successfully. Enabled 4 tools."
        assert existing_tool.enabled is True
        assert existing_tool.slack_bot_id == bot_id
        assert existing_tool.oauth_app_id is None
        assert already_wired.enabled is True
        assert already_wired.oauth_app_id == previous_app
        assert already_wired.slack_bot_id == previous_bot
        new_tools = {t.tool_name: t for t in added(ctx.db_session, "AgentTool")}
        assert set(new_tools) == {"internal_search_slack_mentions", "internal_browser_open"}
        assert new_tools["internal_search_slack_mentions"].slack_bot_id == bot_id
        assert new_tools["internal_browser_open"].oauth_app_id is None
        resolve_bot.assert_awaited_once_with(ctx.db_session, ctx.tenant_id, agent.id)

    async def test_existing_tool_gets_oauth_app(self, ctx, registry_tools):
        agent = make_agent()
        oauth_app_id = uuid4()
        existing_tool = MagicMock(enabled=False, oauth_app_id=None, slack_bot_id=None)
        ctx.db_session.execute = AsyncMock(side_effect=[res(agent), res(existing_tool), res(self._llm())])

        with patch(f"{MOD}._resolve_oauth_app_id", new=AsyncMock(return_value=oauth_app_id)):
            result = await pt.platform_update_agent(
                agent_name="helper_agent", tools_list=["github_tools"], runtime_context=ctx
            )

        assert result["tools_enabled"] == ["internal_github_list_repos"]
        assert existing_tool.oauth_app_id == oauth_app_id
        assert existing_tool.slack_bot_id is None

    async def test_creates_llm_config_from_platform_engineer(self, ctx):
        agent = make_agent()
        pe_cfg = MagicMock(provider="anthropic", model_name="claude-x", api_key="enc-pe")
        ctx.db_session.execute = AsyncMock(side_effect=[res(agent), res(None), res(MagicMock(id=uuid4())), res(pe_cfg)])

        result = await pt.platform_update_agent(agent_name="helper_agent", runtime_context=ctx)

        assert result["success"] is True
        cfg = added(ctx.db_session, "AgentLLMConfig")[0]
        assert cfg.name == "Default"
        assert cfg.provider == "anthropic"
        assert cfg.model_name == "claude-x"
        assert cfg.api_key == "enc-pe"
        assert cfg.is_default is True
        assert cfg.agent_id == agent.id

    async def test_backfills_key_on_existing_llm_config(self, ctx):
        agent = make_agent()
        existing_llm = self._llm(api_key="")
        pe_cfg = MagicMock(provider="anthropic", model_name="claude-x", api_key="enc-pe")
        ctx.db_session.execute = AsyncMock(
            side_effect=[res(agent), res(existing_llm), res(MagicMock(id=uuid4())), res(pe_cfg)]
        )

        result = await pt.platform_update_agent(agent_name="helper_agent", runtime_context=ctx)

        assert result["success"] is True
        assert existing_llm.api_key == "enc-pe"
        assert existing_llm.provider == "anthropic"
        assert existing_llm.model_name == "claude-x"
        assert added(ctx.db_session, "AgentLLMConfig") == []

    async def test_no_platform_engineer_leaves_config_untouched(self, ctx):
        agent = make_agent()
        ctx.db_session.execute = AsyncMock(side_effect=[res(agent), res(None), res(None)])

        result = await pt.platform_update_agent(agent_name="helper_agent", runtime_context=ctx)

        assert result["success"] is True
        ctx.db_session.add.assert_not_called()

    async def test_image_config_upserted_from_existing_llm(self, ctx):
        agent = make_agent()
        existing_llm = MagicMock(
            api_key="enc", provider="google", model_name="gemini", api_base="http://b", additional_params={"p": 1}
        )
        ctx.db_session.execute = AsyncMock(side_effect=[res(agent), res(existing_llm)])

        with patch(f"{MOD}.upsert_image_generation_llm_config", new=AsyncMock()) as upsert:
            result = await pt.platform_update_agent(
                agent_name="helper_agent", image_llm_model="imagen-custom", runtime_context=ctx
            )

        assert result["success"] is True
        upsert.assert_awaited_once_with(
            db_session=ctx.db_session,
            agent=agent,
            tenant_id=ctx.tenant_id,
            encrypted_api_key="enc",
            api_base="http://b",
            additional_params={"p": 1},
            provider="google",
            model_name="imagen-custom",
        )

    async def test_error(self, ctx):
        ctx.db_session.execute = AsyncMock(side_effect=RuntimeError("boom"))
        result = await pt.platform_update_agent(agent_name="a", runtime_context=ctx)
        assert result == {"success": False, "message": "boom"}


# ---------------------------------------------------------------------------
# Database connections
# ---------------------------------------------------------------------------


def make_connection(db_type="POSTGRESQL"):
    conn = MagicMock()
    conn.id = uuid4()
    conn.name = f"{db_type} conn"
    conn.database_type = db_type
    conn.host = "localhost"
    conn.port = 5432
    conn.database_name = "app"
    conn.database_path = None
    return conn


class TestDatabaseConnections:
    async def test_list_without_filters(self, ctx):
        conn = make_connection()
        ctx.db_session.execute = AsyncMock(return_value=res(rows=[conn]))

        result = await pt.platform_list_database_connections(runtime_context=ctx)

        assert result["success"] is True
        assert result["connection_type"] is None
        assert result["connections"] == [
            {
                "id": str(conn.id),
                "name": "POSTGRESQL conn",
                "type": "POSTGRESQL",
                "host": "localhost",
                "port": 5432,
                "database": "app",
                "database_path": None,
                "attached": False,
            }
        ]

    async def test_list_agent_not_found(self, ctx):
        ctx.db_session.execute = AsyncMock(return_value=res(rows=[]))
        with resolve_agent(None):
            result = await pt.platform_list_database_connections(agent_name="ghost", runtime_context=ctx)
        assert result == {"success": False, "message": "Agent 'ghost' not found"}

    async def test_list_error(self, ctx):
        ctx.db_session.execute = AsyncMock(side_effect=RuntimeError("boom"))
        result = await pt.platform_list_database_connections(connection_type=" mysql ", runtime_context=ctx)
        assert result == {"success": False, "message": "boom"}

    async def test_attach_requires_selector(self, ctx):
        result = await pt.platform_attach_database_connections(agent_name="a", runtime_context=ctx)
        assert result == {"success": False, "message": "Provide connection_ids or connection_type"}

    async def test_attach_agent_not_found(self, ctx):
        with resolve_agent(None):
            result = await pt.platform_attach_database_connections(
                agent_name="ghost", connection_type="mysql", runtime_context=ctx
            )
        assert result == {"success": False, "message": "Agent 'ghost' not found"}

    async def test_attach_invalid_uuid(self, ctx):
        with resolve_agent(make_agent()):
            result = await pt.platform_attach_database_connections(
                agent_name="a", connection_ids=["not-a-uuid"], runtime_context=ctx
            )
        assert result == {"success": False, "message": "One or more connection_ids are invalid UUIDs"}
        ctx.db_session.execute.assert_not_called()

    async def test_attach_none_found_by_type(self, ctx):
        ctx.db_session.execute = AsyncMock(return_value=res(rows=[]))
        with resolve_agent(make_agent()):
            result = await pt.platform_attach_database_connections(
                agent_name="a", connection_type=" mysql ", runtime_context=ctx
            )
        assert result == {"success": False, "message": "No active MYSQL database connections found for this tenant"}

    async def test_attach_none_found_by_ids(self, ctx):
        ctx.db_session.execute = AsyncMock(return_value=res(rows=[]))
        with resolve_agent(make_agent()):
            result = await pt.platform_attach_database_connections(
                agent_name="a", connection_ids=[str(uuid4())], runtime_context=ctx
            )
        assert result == {"success": False, "message": "No matching active database connections found"}

    async def test_attach_partial_id_match_rejected(self, ctx):
        ctx.db_session.execute = AsyncMock(return_value=res(rows=[make_connection()]))
        with resolve_agent(make_agent()):
            result = await pt.platform_attach_database_connections(
                agent_name="a", connection_ids=[str(uuid4()), str(uuid4())], runtime_context=ctx
            )
        assert result == {"success": False, "message": "One or more connection_ids are invalid for this tenant"}
        ctx.db_session.commit.assert_not_awaited()

    async def test_attach_by_ids_replace(self, ctx):
        conn = make_connection()
        agent = make_agent(agent_metadata={"allowed_database_connections": ["old-id"], "other": 1})
        ctx.db_session.execute = AsyncMock(return_value=res(rows=[conn]))
        cache = MagicMock()
        cache.invalidate_agent = AsyncMock()

        with resolve_agent(agent), patch("src.services.cache.get_agent_cache", return_value=cache):
            result = await pt.platform_attach_database_connections(
                agent_name="a", connection_ids=[str(conn.id)], replace=True, runtime_context=ctx
            )

        assert result["success"] is True
        assert result["attached_connection_ids"] == [str(conn.id)]
        assert result["total_attached_count"] == 1
        assert result["replace"] is True
        assert agent.agent_metadata == {"allowed_database_connections": [str(conn.id)], "other": 1}
        cache.invalidate_agent.assert_awaited_once_with(
            slug=agent.slug, agent_id=str(agent.id), tenant_id=str(ctx.tenant_id)
        )

    @pytest.mark.parametrize("rollback_fails", [False, True])
    async def test_attach_error_rolls_back(self, ctx, rollback_fails):
        if rollback_fails:
            ctx.db_session.rollback = AsyncMock(side_effect=RuntimeError("rollback failed"))
        with patch(f"{MOD}._resolve_target_agent", new=AsyncMock(side_effect=RuntimeError("boom"))):
            result = await pt.platform_attach_database_connections(
                agent_name="a", connection_type="mysql", runtime_context=ctx
            )
        assert result == {"success": False, "message": "boom"}
        ctx.db_session.rollback.assert_awaited_once()


# ---------------------------------------------------------------------------
# Knowledge bases
# ---------------------------------------------------------------------------


class TestKnowledgeBases:
    @pytest.mark.parametrize(
        ("status", "expect_filter"),
        [("ready", "ACTIVE"), ("disabled", "INACTIVE"), ("error", "ERROR"), ("bogus", None), (None, None)],
    )
    async def test_list_status_normalisation(self, ctx, status, expect_filter):
        ctx.db_session.execute = AsyncMock(return_value=res(rows=[]))

        result = await pt.platform_list_knowledge_bases(status=status, runtime_context=ctx)

        assert result == {"success": True, "knowledge_bases": [], "count": 0, "agent_name": None}
        compiled = ctx.db_session.execute.await_args.args[0].compile()
        if expect_filter:
            assert expect_filter in compiled.params.values()
        else:
            assert list(compiled.params.values()) == [ctx.tenant_id]

    async def test_list_agent_not_found(self, ctx):
        ctx.db_session.execute = AsyncMock(return_value=res(rows=[]))
        with resolve_agent(None):
            result = await pt.platform_list_knowledge_bases(agent_name="ghost", runtime_context=ctx)
        assert result == {"success": False, "message": "Agent 'ghost' not found"}

    async def test_list_error(self, ctx):
        ctx.db_session.execute = AsyncMock(side_effect=RuntimeError("boom"))
        assert await pt.platform_list_knowledge_bases(runtime_context=ctx) == {"success": False, "message": "boom"}

    async def test_create_success(self, ctx):
        async def refresh(kb):
            kb.id = 42

        ctx.db_session.refresh = AsyncMock(side_effect=refresh)
        validate = AsyncMock()

        with patch("src.services.knowledge_base.vector_db_config_guard.validate_vector_db_config", new=validate):
            result = await pt.platform_create_knowledge_base(
                name="Docs",
                description="product docs",
                embedding_provider=" openai ",
                vector_db_provider="qdrant",
                chunking_strategy="semantic",
                vector_db_config={"collection": "c", "url": "https://qdrant.example.com"},
                runtime_context=ctx,
            )

        assert result["success"] is True
        assert result["knowledge_base_id"] == 42
        assert result["name"] == "Docs"
        assert result["message"] == "Knowledge base 'Docs' created successfully."
        kb = ctx.db_session.add.call_args.args[0]
        assert kb.tenant_id == ctx.tenant_id
        assert kb.embedding_provider.value == "OPENAI"
        assert kb.vector_db_provider.value == "QDRANT"
        assert kb.chunking_config == {}
        validate.assert_awaited_once_with(ctx.db_session, {"collection": "c", "url": "https://qdrant.example.com"})
        ctx.db_session.commit.assert_awaited_once()

    @pytest.mark.parametrize(
        ("kwargs", "message"),
        [
            ({"embedding_provider": "nope"}, "Invalid embedding provider: nope"),
            ({"vector_db_provider": "nope"}, "Invalid vector DB provider: nope"),
            ({"chunking_strategy": "nope"}, "Invalid chunking strategy: nope"),
        ],
    )
    async def test_create_invalid_enums(self, ctx, kwargs, message):
        result = await pt.platform_create_knowledge_base(name="Docs", runtime_context=ctx, **kwargs)
        assert result == {"success": False, "message": message}
        ctx.db_session.add.assert_not_called()

    async def test_create_rejects_bad_vector_db_config(self, ctx):
        from src.services.knowledge_base.vector_db_config_guard import VectorDBConfigError

        with patch(
            "src.services.knowledge_base.vector_db_config_guard.validate_vector_db_config",
            new=AsyncMock(side_effect=VectorDBConfigError("unsafe host")),
        ):
            result = await pt.platform_create_knowledge_base(
                name="Docs", runtime_context=ctx, vector_db_config={"url": "http://10.0.0.1:6333"}
            )

        assert result == {"success": False, "message": "unsafe host"}
        ctx.db_session.add.assert_not_called()

    async def test_create_without_its_own_vector_database_is_refused(self, ctx):
        result = await pt.platform_create_knowledge_base(name="Docs", runtime_context=ctx)
        assert result == {"success": False, "message": "Enter a Qdrant URL for this knowledge base."}
        ctx.db_session.add.assert_not_called()

    @pytest.mark.parametrize("rollback_fails", [False, True])
    async def test_create_error_rolls_back(self, ctx, rollback_fails):
        ctx.db_session.commit = AsyncMock(side_effect=RuntimeError("boom"))
        if rollback_fails:
            ctx.db_session.rollback = AsyncMock(side_effect=RuntimeError("rollback failed"))
        with patch("src.services.knowledge_base.vector_db_config_guard.validate_vector_db_config", new=AsyncMock()):
            result = await pt.platform_create_knowledge_base(
                name="Docs", runtime_context=ctx, vector_db_config={"url": "https://qdrant.example.com"}
            )
        assert result == {"success": False, "message": "boom"}
        ctx.db_session.rollback.assert_awaited_once()

    async def test_attach_agent_not_found(self, ctx):
        with resolve_agent(None):
            result = await pt.platform_attach_knowledge_base(
                agent_name="ghost", knowledge_base_id=1, runtime_context=ctx
            )
        assert result == {"success": False, "message": "Agent 'ghost' not found"}

    async def test_attach_kb_not_found(self, ctx):
        ctx.db_session.execute = AsyncMock(return_value=res(None))
        with resolve_agent(make_agent()):
            result = await pt.platform_attach_knowledge_base(agent_name="a", knowledge_base_id=7, runtime_context=ctx)
        assert result == {"success": False, "message": "Knowledge base '7' not found"}

    async def test_attach_reactivates_existing_link(self, ctx):
        kb = MagicMock(id=7)
        kb.name = "Docs"
        existing = MagicMock(is_active=False, retrieval_config={"old": 1})
        ctx.db_session.execute = AsyncMock(side_effect=[res(kb), res(existing)])

        with resolve_agent(make_agent()):
            result = await pt.platform_attach_knowledge_base(
                agent_name="a", knowledge_base_id=7, retrieval_config={"top_k": 3}, runtime_context=ctx
            )

        assert result["success"] is True
        assert result["knowledge_base_name"] == "Docs"
        assert existing.is_active is True
        assert existing.retrieval_config == {"top_k": 3}
        ctx.db_session.add.assert_not_called()

    @pytest.mark.parametrize("rollback_fails", [False, True])
    async def test_attach_error_rolls_back(self, ctx, rollback_fails):
        ctx.db_session.execute = AsyncMock(side_effect=RuntimeError("boom"))
        if rollback_fails:
            ctx.db_session.rollback = AsyncMock(side_effect=RuntimeError("rollback failed"))
        with resolve_agent(make_agent()):
            result = await pt.platform_attach_knowledge_base(agent_name="a", knowledge_base_id=7, runtime_context=ctx)
        assert result == {"success": False, "message": "boom"}
        ctx.db_session.rollback.assert_awaited_once()


# ---------------------------------------------------------------------------
# MCP servers
# ---------------------------------------------------------------------------


class TestMCPServers:
    async def test_list_marks_attached(self, ctx):
        attached = MagicMock(id=uuid4(), description="d", transport_type="http", server_type="http", auth_type="none")
        attached.name = "one"
        attached.status = "ACTIVE"
        attached.url = "https://one.example/mcp"
        other = MagicMock(id=uuid4())
        mcp_ids = MagicMock()
        mcp_ids.scalars.return_value.all.return_value = [attached.id]
        ctx.db_session.execute = AsyncMock(side_effect=[res(rows=[attached, other]), mcp_ids])

        with resolve_agent(make_agent()):
            result = await pt.platform_list_mcp_servers(status="active", agent_name="a", runtime_context=ctx)

        assert result["success"] is True
        assert result["count"] == 2
        assert result["agent_name"] == "a"
        assert result["mcp_servers"][0] == {
            "id": str(attached.id),
            "name": "one",
            "description": "d",
            "transport_type": "http",
            "server_type": "http",
            "auth_type": "none",
            "status": "ACTIVE",
            "url": "https://one.example/mcp",
            "attached": True,
        }
        assert result["mcp_servers"][1]["attached"] is False
        first_stmt = ctx.db_session.execute.await_args_list[0].args[0]
        assert "ACTIVE" in first_stmt.compile().params.values()

    async def test_list_without_agent(self, ctx):
        ctx.db_session.execute = AsyncMock(return_value=res(rows=[]))
        result = await pt.platform_list_mcp_servers(runtime_context=ctx)
        assert result == {"success": True, "mcp_servers": [], "count": 0, "agent_name": None}

    async def test_list_agent_not_found(self, ctx):
        ctx.db_session.execute = AsyncMock(return_value=res(rows=[]))
        with resolve_agent(None):
            result = await pt.platform_list_mcp_servers(agent_name="ghost", runtime_context=ctx)
        assert result == {"success": False, "message": "Agent 'ghost' not found"}

    async def test_list_error(self, ctx):
        ctx.db_session.execute = AsyncMock(side_effect=RuntimeError("boom"))
        assert await pt.platform_list_mcp_servers(runtime_context=ctx) == {"success": False, "message": "boom"}

    async def test_create_success(self, ctx):
        new_id = uuid4()

        async def refresh(server):
            server.id = new_id

        ctx.db_session.refresh = AsyncMock(side_effect=refresh)

        with patch("src.controllers.mcp_servers._validate_transport") as validate:
            result = await pt.platform_create_mcp_server(
                name="Search",
                description="search server",
                transport_type=" HTTP ",
                url="https://mcp.example/mcp",
                auth_type="bearer",
                auth_config={"token": "secret-token"},
                headers={"X-Key": "v"},
                runtime_context=ctx,
            )

        assert result == {
            "success": True,
            "mcp_server_id": str(new_id),
            "name": "Search",
            "transport_type": "http",
            "status": "ACTIVE",
            "message": "MCP server 'Search' created successfully.",
        }
        validate.assert_called_once_with("http", "https://mcp.example/mcp")
        server = ctx.db_session.add.call_args.args[0]
        assert server.tenant_id == ctx.tenant_id
        assert server.auth_config == {"token": "secret-token"}
        assert server.server_metadata == {}

    async def test_create_rejects_invalid_transport(self, ctx):
        with patch(
            "src.controllers.mcp_servers._validate_transport",
            side_effect=HTTPException(status_code=400, detail="HTTP only"),
        ):
            result = await pt.platform_create_mcp_server(
                name="Local", description="d", transport_type="stdio", command="npx", runtime_context=ctx
            )
        assert result == {"success": False, "message": "HTTP only"}
        ctx.db_session.add.assert_not_called()

    @pytest.mark.parametrize("rollback_fails", [False, True])
    async def test_create_error_rolls_back(self, ctx, rollback_fails):
        ctx.db_session.commit = AsyncMock(side_effect=RuntimeError("boom"))
        if rollback_fails:
            ctx.db_session.rollback = AsyncMock(side_effect=RuntimeError("rollback failed"))
        with patch("src.controllers.mcp_servers._validate_transport"):
            result = await pt.platform_create_mcp_server(
                name="Search", description="d", url="https://mcp.example/mcp", runtime_context=ctx
            )
        assert result == {"success": False, "message": "boom"}
        ctx.db_session.rollback.assert_awaited_once()

    async def test_attach_agent_not_found(self, ctx):
        with resolve_agent(None):
            result = await pt.platform_attach_mcp_server(
                agent_name="ghost", mcp_server_id=str(uuid4()), runtime_context=ctx
            )
        assert result == {"success": False, "message": "Agent 'ghost' not found"}

    async def test_attach_invalid_id(self, ctx):
        with resolve_agent(make_agent()):
            result = await pt.platform_attach_mcp_server(agent_name="a", mcp_server_id="nope", runtime_context=ctx)
        assert result == {"success": False, "message": "Invalid MCP server ID format"}

    async def test_attach_server_not_found(self, ctx):
        server_id = str(uuid4())
        ctx.db_session.execute = AsyncMock(return_value=res(None))
        with resolve_agent(make_agent()):
            result = await pt.platform_attach_mcp_server(agent_name="a", mcp_server_id=server_id, runtime_context=ctx)
        assert result == {"success": False, "message": f"MCP server '{server_id}' not found"}

    async def test_attach_reactivates_existing_link(self, ctx):
        server = MagicMock(id=uuid4())
        server.name = "Search"
        existing = MagicMock(is_active=False, mcp_config={"old": True})
        ctx.db_session.execute = AsyncMock(side_effect=[res(server), res(existing)])

        with resolve_agent(make_agent()):
            result = await pt.platform_attach_mcp_server(
                agent_name="a", mcp_server_id=str(server.id), runtime_context=ctx
            )

        assert result["success"] is True
        assert result["mcp_server_name"] == "Search"
        assert existing.is_active is True
        assert existing.mcp_config == {}
        ctx.db_session.add.assert_not_called()

    @pytest.mark.parametrize("rollback_fails", [False, True])
    async def test_attach_error_rolls_back(self, ctx, rollback_fails):
        ctx.db_session.execute = AsyncMock(side_effect=RuntimeError("boom"))
        if rollback_fails:
            ctx.db_session.rollback = AsyncMock(side_effect=RuntimeError("rollback failed"))
        with resolve_agent(make_agent()):
            result = await pt.platform_attach_mcp_server(
                agent_name="a", mcp_server_id=str(uuid4()), runtime_context=ctx
            )
        assert result == {"success": False, "message": "boom"}
        ctx.db_session.rollback.assert_awaited_once()


# ---------------------------------------------------------------------------
# Autonomous configuration
# ---------------------------------------------------------------------------


class TestAutonomous:
    async def test_get_agent_not_found(self, ctx):
        with resolve_agent(None):
            result = await pt.platform_get_agent_autonomous(agent_name="ghost", runtime_context=ctx)
        assert result == {"success": False, "message": "Agent 'ghost' not found"}

    async def test_get_not_configured(self, ctx):
        agent = make_agent()
        agent.autonomous_enabled = None
        ctx.db_session.execute = AsyncMock(return_value=res(None))
        with resolve_agent(agent):
            result = await pt.platform_get_agent_autonomous(agent_name="a", runtime_context=ctx)
        assert result == {"success": True, "agent_name": "helper_agent", "enabled": False, "configured": False}

    async def test_get_error(self, ctx):
        ctx.db_session.execute = AsyncMock(side_effect=RuntimeError("boom"))
        with resolve_agent(make_agent()):
            result = await pt.platform_get_agent_autonomous(agent_name="a", runtime_context=ctx)
        assert result == {"success": False, "message": "boom"}

    async def test_set_agent_not_found(self, ctx):
        with resolve_agent(None):
            result = await pt.platform_set_agent_autonomous(
                agent_name="ghost", goal="g", schedule="daily", runtime_context=ctx
            )
        assert result == {"success": False, "message": "Agent 'ghost' not found"}

    async def test_set_updates_existing_task(self, ctx):
        agent = make_agent()
        task = MagicMock(id=uuid4(), config={"autonomous_conversation_id": "conv-1"})
        ctx.db_session.execute = AsyncMock(return_value=res(task))
        goal = "g" * 300

        with resolve_agent(agent):
            result = await pt.platform_set_agent_autonomous(
                agent_name="a",
                goal=goal,
                schedule="0 9 * * *",
                max_steps=5,
                is_active=False,
                require_approval=True,
                approval_channel="slack",
                runtime_context=ctx,
            )

        assert result["success"] is True
        assert result["schedule"] == "0 9 * * *"
        assert result["schedule_type"] == "cron"
        assert result["is_active"] is False
        assert result["enabled"] is False
        assert task.description == "g" * 255
        assert task.interval_seconds is None
        assert task.config == {
            "agent_id": str(agent.id),
            "goal": goal,
            "max_steps": 5,
            "autonomous_conversation_id": "conv-1",
            "require_approval": True,
            "approval_mode": "smart",
            "require_approval_tools": [],
            "approval_channel": "slack",
            "approval_channel_config": {},
            "approval_timeout_minutes": 60,
        }
        assert agent.autonomous_enabled is False
        ctx.db_session.add.assert_not_called()
        ctx.db_session.refresh.assert_awaited_once_with(task)

    @pytest.mark.parametrize("rollback_fails", [False, True])
    async def test_set_invalid_schedule_rolls_back(self, ctx, rollback_fails):
        if rollback_fails:
            ctx.db_session.rollback = AsyncMock(side_effect=RuntimeError("rollback failed"))
        with resolve_agent(make_agent()):
            result = await pt.platform_set_agent_autonomous(
                agent_name="a", goal="g", schedule="whenever", runtime_context=ctx
            )
        assert result["success"] is False
        assert "Invalid schedule 'whenever'" in result["message"]
        ctx.db_session.rollback.assert_awaited_once()
        ctx.db_session.commit.assert_not_awaited()

    async def test_disable_agent_not_found(self, ctx):
        with resolve_agent(None):
            result = await pt.platform_disable_agent_autonomous(agent_name="ghost", runtime_context=ctx)
        assert result == {"success": False, "message": "Agent 'ghost' not found"}

    async def test_disable_keeps_task_when_not_deleting(self, ctx):
        agent = make_agent()
        agent.autonomous_enabled = True
        task = MagicMock(is_active=True)
        ctx.db_session.execute = AsyncMock(return_value=res(task))

        with resolve_agent(agent):
            result = await pt.platform_disable_agent_autonomous(agent_name="a", delete_task=False, runtime_context=ctx)

        assert result == {
            "success": True,
            "agent_name": "helper_agent",
            "enabled": False,
            "message": "Autonomous mode disabled for agent 'helper_agent'.",
        }
        assert task.is_active is False
        assert agent.autonomous_enabled is False
        ctx.db_session.delete.assert_not_called()

    async def test_disable_without_task(self, ctx):
        agent = make_agent()
        ctx.db_session.execute = AsyncMock(return_value=res(None))
        with resolve_agent(agent):
            result = await pt.platform_disable_agent_autonomous(agent_name="a", runtime_context=ctx)
        assert result["message"] == "Autonomous mode disabled for agent 'helper_agent'."
        ctx.db_session.commit.assert_awaited_once()

    @pytest.mark.parametrize("rollback_fails", [False, True])
    async def test_disable_error_rolls_back(self, ctx, rollback_fails):
        ctx.db_session.execute = AsyncMock(side_effect=RuntimeError("boom"))
        if rollback_fails:
            ctx.db_session.rollback = AsyncMock(side_effect=RuntimeError("rollback failed"))
        with resolve_agent(make_agent()):
            result = await pt.platform_disable_agent_autonomous(agent_name="a", runtime_context=ctx)
        assert result == {"success": False, "message": "boom"}
        ctx.db_session.rollback.assert_awaited_once()


# ---------------------------------------------------------------------------
# Sub-agents
# ---------------------------------------------------------------------------


class TestSubAgents:
    async def test_list(self, ctx):
        child = make_agent("child_agent", description="does things")
        rel = MagicMock(id=uuid4(), sub_agent=child, execution_order=2, is_active=True)
        orphan = MagicMock(id=uuid4(), sub_agent=None)
        ctx.db_session.execute = AsyncMock(return_value=res(rows=[rel, orphan]))

        with resolve_agent(make_agent("parent_agent")):
            result = await pt.platform_list_sub_agents(agent_name="parent_agent", runtime_context=ctx)

        assert result == {
            "success": True,
            "parent_agent": "parent_agent",
            "sub_agents": [
                {
                    "relationship_id": str(rel.id),
                    "sub_agent_id": str(child.id),
                    "sub_agent_name": "child_agent",
                    "description": "does things",
                    "execution_order": 2,
                    "is_active": True,
                }
            ],
            "count": 1,
        }

    async def test_list_parent_not_found(self, ctx):
        with resolve_agent(None):
            result = await pt.platform_list_sub_agents(agent_name="ghost", runtime_context=ctx)
        assert result == {"success": False, "message": "Agent 'ghost' not found"}

    async def test_list_error(self, ctx):
        ctx.db_session.execute = AsyncMock(side_effect=RuntimeError("boom"))
        with resolve_agent(make_agent()):
            result = await pt.platform_list_sub_agents(agent_name="a", runtime_context=ctx)
        assert result == {"success": False, "message": "boom"}

    async def test_add_parent_not_found(self, ctx):
        with resolve_agent(None):
            result = await pt.platform_add_sub_agent(parent_agent_name="p", sub_agent_name="c", runtime_context=ctx)
        assert result == {"success": False, "message": "Parent agent 'p' not found"}

    async def test_add_child_not_found(self, ctx):
        with resolve_agent(make_agent("p"), None):
            result = await pt.platform_add_sub_agent(parent_agent_name="p", sub_agent_name="c", runtime_context=ctx)
        assert result == {"success": False, "message": "Sub-agent 'c' not found"}

    async def test_add_self_rejected(self, ctx):
        agent = make_agent("p")
        with resolve_agent(agent, agent):
            result = await pt.platform_add_sub_agent(parent_agent_name="p", sub_agent_name="p", runtime_context=ctx)
        assert result == {"success": False, "message": "An agent cannot be its own sub-agent"}
        ctx.db_session.execute.assert_not_called()

    async def test_add_reactivates_existing(self, ctx):
        existing = MagicMock(id=uuid4(), is_active=False, execution_order=0)
        ctx.db_session.execute = AsyncMock(return_value=res(existing))

        with resolve_agent(make_agent("p"), make_agent("c")):
            result = await pt.platform_add_sub_agent(
                parent_agent_name="p", sub_agent_name="c", execution_order=3, runtime_context=ctx
            )

        assert result == {
            "success": True,
            "message": "Sub-agent 'c' is already linked to 'p' (reactivated).",
            "relationship_id": str(existing.id),
            "parent_agent": "p",
            "sub_agent": "c",
        }
        assert existing.is_active is True
        assert existing.execution_order == 3
        ctx.db_session.add.assert_not_called()
        ctx.db_session.commit.assert_awaited_once()

    async def test_add_creates_link(self, ctx):
        parent, child = make_agent("p"), make_agent("c")
        rel_id = uuid4()

        async def refresh(rel):
            rel.id = rel_id

        ctx.db_session.execute = AsyncMock(return_value=res(None))
        ctx.db_session.refresh = AsyncMock(side_effect=refresh)

        with resolve_agent(parent, child):
            result = await pt.platform_add_sub_agent(
                parent_agent_name="p", sub_agent_name="c", execution_order=1, runtime_context=ctx
            )

        assert result == {
            "success": True,
            "message": "Sub-agent 'c' wired to 'p'.",
            "relationship_id": str(rel_id),
            "parent_agent": "p",
            "sub_agent": "c",
            "execution_order": 1,
        }
        rel = ctx.db_session.add.call_args.args[0]
        assert rel.parent_agent_id == parent.id
        assert rel.sub_agent_id == child.id
        assert rel.is_active is True

    @pytest.mark.parametrize("rollback_fails", [False, True])
    async def test_add_error_rolls_back(self, ctx, rollback_fails):
        ctx.db_session.execute = AsyncMock(side_effect=RuntimeError("boom"))
        if rollback_fails:
            ctx.db_session.rollback = AsyncMock(side_effect=RuntimeError("rollback failed"))
        with resolve_agent(make_agent("p"), make_agent("c")):
            result = await pt.platform_add_sub_agent(parent_agent_name="p", sub_agent_name="c", runtime_context=ctx)
        assert result == {"success": False, "message": "boom"}
        ctx.db_session.rollback.assert_awaited_once()

    async def test_remove_parent_not_found(self, ctx):
        with resolve_agent(None):
            result = await pt.platform_remove_sub_agent(parent_agent_name="p", sub_agent_name="c", runtime_context=ctx)
        assert result == {"success": False, "message": "Parent agent 'p' not found"}

    async def test_remove_child_not_found(self, ctx):
        with resolve_agent(make_agent("p"), None):
            result = await pt.platform_remove_sub_agent(parent_agent_name="p", sub_agent_name="c", runtime_context=ctx)
        assert result == {"success": False, "message": "Sub-agent 'c' not found"}

    async def test_remove_no_link(self, ctx):
        ctx.db_session.execute = AsyncMock(return_value=res(None))
        with resolve_agent(make_agent("p"), make_agent("c")):
            result = await pt.platform_remove_sub_agent(parent_agent_name="p", sub_agent_name="c", runtime_context=ctx)
        assert result == {"success": False, "message": "No link found between 'p' and 'c'"}
        ctx.db_session.delete.assert_not_called()

    async def test_remove_deletes_link(self, ctx):
        rel = MagicMock()
        ctx.db_session.execute = AsyncMock(return_value=res(rel))
        with resolve_agent(make_agent("p"), make_agent("c")):
            result = await pt.platform_remove_sub_agent(parent_agent_name="p", sub_agent_name="c", runtime_context=ctx)
        assert result == {
            "success": True,
            "message": "Sub-agent 'c' removed from 'p'.",
            "parent_agent": "p",
            "sub_agent": "c",
        }
        ctx.db_session.delete.assert_awaited_once_with(rel)
        ctx.db_session.commit.assert_awaited_once()

    @pytest.mark.parametrize("rollback_fails", [False, True])
    async def test_remove_error_rolls_back(self, ctx, rollback_fails):
        ctx.db_session.execute = AsyncMock(side_effect=RuntimeError("boom"))
        if rollback_fails:
            ctx.db_session.rollback = AsyncMock(side_effect=RuntimeError("rollback failed"))
        with resolve_agent(make_agent("p"), make_agent("c")):
            result = await pt.platform_remove_sub_agent(parent_agent_name="p", sub_agent_name="c", runtime_context=ctx)
        assert result == {"success": False, "message": "boom"}
        ctx.db_session.rollback.assert_awaited_once()


# ---------------------------------------------------------------------------
# Internal resolution / scrubbing helpers
# ---------------------------------------------------------------------------


class TestScrubTokens:
    async def test_no_conversation_is_noop(self):
        db = AsyncMock(spec=AsyncSession)
        await pt._scrub_tokens_from_conversation(db, None, ["secret"])
        db.execute.assert_not_called()

    async def test_no_sensitive_values_is_noop(self):
        db = AsyncMock(spec=AsyncSession)
        await pt._scrub_tokens_from_conversation(db, "conv", ["", None])
        db.execute.assert_not_called()

    async def test_redacts_matching_messages(self):
        db = AsyncMock(spec=AsyncSession)
        leaked = MagicMock(content="token xoxb-123 and xapp-9 here")
        clean = MagicMock(content="nothing to see")
        empty = MagicMock(content=None)
        db.execute = AsyncMock(return_value=res(rows=[leaked, clean, empty]))

        await pt._scrub_tokens_from_conversation(db, "conv", ["xoxb-123", "", "xapp-9"])

        assert leaked.content == "token [REDACTED] and [REDACTED] here"
        assert clean.content == "nothing to see"
        assert empty.content is None
        db.commit.assert_awaited_once()

    async def test_errors_are_swallowed(self):
        db = AsyncMock(spec=AsyncSession)
        db.execute = AsyncMock(side_effect=RuntimeError("boom"))

        assert await pt._scrub_tokens_from_conversation(db, "conv", ["secret"]) is None

        db.commit.assert_not_awaited()


class TestResolveHelpers:
    async def test_oauth_app_prefers_personal_token(self):
        db = AsyncMock(spec=AsyncSession)
        app_id = uuid4()
        db.execute = AsyncMock(return_value=res(app_id))

        assert await pt._resolve_oauth_app_id(db, "GitHub", uuid4(), user_id=uuid4()) == app_id
        assert db.execute.await_count == 1

    async def test_oauth_app_falls_back_to_tenant_app(self):
        db = AsyncMock(spec=AsyncSession)
        app_id = uuid4()
        db.execute = AsyncMock(side_effect=[res(None), res(app_id)])

        assert await pt._resolve_oauth_app_id(db, "github", uuid4(), user_id=uuid4()) == app_id
        assert db.execute.await_count == 2

    async def test_oauth_app_without_user_only_checks_tenant(self):
        db = AsyncMock(spec=AsyncSession)
        db.execute = AsyncMock(return_value=res(None))

        assert await pt._resolve_oauth_app_id(db, "github", uuid4()) is None
        assert db.execute.await_count == 1

    async def test_target_agent_found_in_tenant(self):
        db = AsyncMock(spec=AsyncSession)
        agent = make_agent()
        db.execute = AsyncMock(return_value=res(agent))

        assert await pt._resolve_target_agent(db, "helper_agent", uuid4()) is agent
        assert db.execute.await_count == 1

    async def test_target_agent_missing(self):
        db = AsyncMock(spec=AsyncSession)
        db.execute = AsyncMock(return_value=res(None))

        assert await pt._resolve_target_agent(db, "ghost", uuid4()) is None
        assert db.execute.await_count == 1

    async def test_platform_engineer_falls_back_to_platform_tenant(self):
        db = AsyncMock(spec=AsyncSession)
        pe = make_agent("platform_engineer_agent")
        db.execute = AsyncMock(side_effect=[res(None), res(pe)])

        assert await pt._resolve_target_agent(db, "platform_engineer_agent", uuid4()) is pe
        fallback_stmt = db.execute.await_args_list[1].args[0]
        assert PLATFORM_TENANT in fallback_stmt.compile().params.values()


# ---------------------------------------------------------------------------
# Channels
# ---------------------------------------------------------------------------


@pytest.fixture
def slack_manager():
    with patch("src.services.slack.slack_bot_manager.SlackBotManager") as cls:
        manager = cls.return_value
        manager.create_bot = AsyncMock()
        manager.start_bot = AsyncMock()
        manager.stop_bot = AsyncMock()
        yield manager


@pytest.fixture
def telegram_manager():
    with patch("src.services.telegram.telegram_bot_manager.TelegramBotManager") as cls:
        manager = cls.return_value
        manager.create_bot = AsyncMock()
        manager.start_bot = AsyncMock()
        manager.stop_bot = AsyncMock()
        yield manager


class TestSlackBot:
    async def test_agent_not_found(self, ctx, slack_manager):
        with resolve_agent(None):
            result = await pt.platform_create_slack_bot(
                agent_name="ghost", bot_name="b", bot_token="xoxb-1", runtime_context=ctx
            )
        assert result == {"success": False, "message": "Agent 'ghost' not found"}
        slack_manager.create_bot.assert_not_called()

    async def test_creates_and_starts_bot_then_scrubs_tokens(self, ctx, slack_manager):
        agent = make_agent()
        bot = MagicMock(id=uuid4(), slack_workspace_name="Acme", webhook_url="https://hook", slack_bot_user_id="U123")
        slack_manager.create_bot.return_value = bot
        ctx.conversation_id = uuid4()

        with resolve_agent(agent), patch(f"{MOD}._scrub_tokens_from_conversation", new=AsyncMock()) as scrub:
            result = await pt.platform_create_slack_bot(
                agent_name="a",
                bot_name="Helper",
                bot_token="xoxb-1",
                connection_mode="event",
                signing_secret="sign",
                runtime_context=ctx,
            )

        assert result == {
            "success": True,
            "bot_id": str(bot.id),
            "workspace_name": "Acme",
            "webhook_url": "https://hook",
            "slack_bot_user_id": "U123",
        }
        slack_manager.create_bot.assert_awaited_once_with(
            agent_id=agent.id,
            tenant_id=ctx.tenant_id,
            bot_name="Helper",
            slack_app_id="auto",
            slack_bot_token="xoxb-1",
            slack_app_token=None,
            connection_mode="event",
            signing_secret="sign",
            created_by=ctx.user_id,
        )
        slack_manager.start_bot.assert_awaited_once_with(bot.id)
        scrub.assert_awaited_once_with(
            db=ctx.db_session, conversation_id=str(ctx.conversation_id), sensitive_values=["xoxb-1", "", "sign"]
        )

    async def test_socket_mode_result_omits_optional_fields(self, ctx, slack_manager):
        bot = MagicMock(id=uuid4(), slack_workspace_name="Acme", webhook_url=None, slack_bot_user_id=None)
        slack_manager.create_bot.return_value = bot

        with resolve_agent(make_agent()):
            result = await pt.platform_create_slack_bot(
                agent_name="a",
                bot_name="Helper",
                bot_token="xoxb-1",
                app_token="xapp-1",
                app_id="A1",
                runtime_context=ctx,
            )

        assert result == {"success": True, "bot_id": str(bot.id), "workspace_name": "Acme"}
        assert slack_manager.create_bot.await_args.kwargs["slack_app_id"] == "A1"
        ctx.db_session.execute.assert_not_called()  # no conversation -> nothing to scrub

    @pytest.mark.parametrize("rollback_fails", [False, True])
    async def test_error_rolls_back(self, ctx, slack_manager, rollback_fails):
        slack_manager.create_bot.side_effect = RuntimeError("invalid_auth")
        if rollback_fails:
            ctx.db_session.rollback = AsyncMock(side_effect=RuntimeError("rollback failed"))
        with resolve_agent(make_agent()):
            result = await pt.platform_create_slack_bot(
                agent_name="a", bot_name="b", bot_token="xoxb-1", runtime_context=ctx
            )
        assert result == {"success": False, "message": "invalid_auth"}
        slack_manager.start_bot.assert_not_called()
        ctx.db_session.rollback.assert_awaited_once()


class TestTelegramBot:
    async def test_agent_not_found(self, ctx, telegram_manager):
        with resolve_agent(None):
            result = await pt.platform_create_telegram_bot(
                agent_name="ghost", bot_name="b", bot_token="123:abc", runtime_context=ctx
            )
        assert result == {"success": False, "message": "Agent 'ghost' not found"}
        telegram_manager.create_bot.assert_not_called()

    async def test_creates_and_starts_bot(self, ctx, telegram_manager):
        agent = make_agent()
        bot = MagicMock(id=uuid4(), bot_username="helper_bot")
        telegram_manager.create_bot.return_value = bot
        ctx.conversation_id = uuid4()

        with resolve_agent(agent), patch(f"{MOD}._scrub_tokens_from_conversation", new=AsyncMock()) as scrub:
            result = await pt.platform_create_telegram_bot(
                agent_name="a", bot_name="Helper", bot_token="123:abc", runtime_context=ctx
            )

        assert result == {"success": True, "bot_id": str(bot.id), "bot_username": "helper_bot"}
        telegram_manager.create_bot.assert_awaited_once_with(
            agent_id=agent.id,
            tenant_id=ctx.tenant_id,
            bot_name="Helper",
            bot_token="123:abc",
            created_by=ctx.user_id,
        )
        telegram_manager.start_bot.assert_awaited_once_with(bot.id)
        scrub.assert_awaited_once_with(
            db=ctx.db_session, conversation_id=str(ctx.conversation_id), sensitive_values=["123:abc"]
        )

    @pytest.mark.parametrize("rollback_fails", [False, True])
    async def test_error_rolls_back(self, ctx, telegram_manager, rollback_fails):
        telegram_manager.create_bot.side_effect = RuntimeError("bad token")
        if rollback_fails:
            ctx.db_session.rollback = AsyncMock(side_effect=RuntimeError("rollback failed"))
        with resolve_agent(make_agent()):
            result = await pt.platform_create_telegram_bot(
                agent_name="a", bot_name="b", bot_token="123:abc", runtime_context=ctx
            )
        assert result == {"success": False, "message": "bad token"}
        ctx.db_session.rollback.assert_awaited_once()


class TestAgentChannels:
    async def test_list_channels(self, ctx):
        slack_bot = MagicMock(
            id=uuid4(),
            bot_name="S",
            slack_workspace_name="Acme",
            connection_status="connected",
            is_active=True,
            connection_mode="socket",
            slack_bot_user_id="U1",
        )
        telegram_bot = MagicMock(
            id=uuid4(), bot_name="T", bot_username="t_bot", connection_status="polling", is_active=False
        )
        ctx.db_session.execute = AsyncMock(side_effect=[res(rows=[slack_bot]), res(rows=[telegram_bot])])

        with resolve_agent(make_agent()):
            result = await pt.platform_list_agent_channels(agent_name="a", runtime_context=ctx)

        assert result == {
            "agent_name": "a",
            "slack": [
                {
                    "bot_id": str(slack_bot.id),
                    "bot_name": "S",
                    "workspace_name": "Acme",
                    "status": "connected",
                    "is_active": True,
                    "connection_mode": "socket",
                    "slack_bot_user_id": "U1",
                }
            ],
            "telegram": [
                {
                    "bot_id": str(telegram_bot.id),
                    "bot_name": "T",
                    "bot_username": "t_bot",
                    "status": "polling",
                    "is_active": False,
                }
            ],
        }

    async def test_list_agent_not_found(self, ctx):
        with resolve_agent(None):
            result = await pt.platform_list_agent_channels(agent_name="ghost", runtime_context=ctx)
        assert result == {"error": "Agent 'ghost' not found"}

    async def test_list_error(self, ctx):
        ctx.db_session.execute = AsyncMock(side_effect=RuntimeError("boom"))
        with resolve_agent(make_agent()):
            result = await pt.platform_list_agent_channels(agent_name="a", runtime_context=ctx)
        assert result == {"error": "boom"}

    async def test_delete_invalid_channel(self, ctx):
        result = await pt.platform_delete_agent_channel(channel="discord", bot_id=str(uuid4()), runtime_context=ctx)
        assert result == {"success": False, "message": "channel must be 'slack' or 'telegram'"}

    async def test_delete_invalid_bot_id(self, ctx):
        result = await pt.platform_delete_agent_channel(channel="slack", bot_id="nope", runtime_context=ctx)
        assert result["success"] is False
        assert result["message"].startswith("Invalid bot_id:")
        ctx.db_session.execute.assert_not_called()

    async def test_delete_slack_bot_not_found(self, ctx, slack_manager):
        ctx.db_session.execute = AsyncMock(return_value=res(None))
        result = await pt.platform_delete_agent_channel(channel="slack", bot_id=str(uuid4()), runtime_context=ctx)
        assert result == {"success": False, "message": "Slack bot not found"}
        slack_manager.stop_bot.assert_not_called()

    async def test_delete_slack_bot(self, ctx, slack_manager):
        bot = MagicMock(id=uuid4(), is_active=True, deleted_at=None)
        ctx.db_session.execute = AsyncMock(return_value=res(bot))

        result = await pt.platform_delete_agent_channel(channel="slack", bot_id=str(bot.id), runtime_context=ctx)

        assert result == {"success": True, "message": "Slack bot disconnected"}
        slack_manager.stop_bot.assert_awaited_once_with(bot.id)
        assert bot.is_active is False
        assert isinstance(bot.deleted_at, datetime)
        ctx.db_session.commit.assert_awaited_once()

    async def test_delete_telegram_bot_not_found(self, ctx, telegram_manager):
        ctx.db_session.execute = AsyncMock(return_value=res(None))
        result = await pt.platform_delete_agent_channel(channel="telegram", bot_id=str(uuid4()), runtime_context=ctx)
        assert result == {"success": False, "message": "Telegram bot not found"}
        telegram_manager.stop_bot.assert_not_called()

    async def test_delete_telegram_bot(self, ctx, telegram_manager):
        bot = MagicMock(id=uuid4(), is_active=True, deleted_at=None)
        ctx.db_session.execute = AsyncMock(return_value=res(bot))

        result = await pt.platform_delete_agent_channel(channel="telegram", bot_id=str(bot.id), runtime_context=ctx)

        assert result == {"success": True, "message": "Telegram bot disconnected"}
        telegram_manager.stop_bot.assert_awaited_once_with(bot.id)
        assert bot.is_active is False
        assert isinstance(bot.deleted_at, datetime)
        ctx.db_session.commit.assert_awaited_once()

    @pytest.mark.parametrize("rollback_fails", [False, True])
    async def test_delete_error_rolls_back(self, ctx, slack_manager, rollback_fails):
        ctx.db_session.execute = AsyncMock(side_effect=RuntimeError("boom"))
        if rollback_fails:
            ctx.db_session.rollback = AsyncMock(side_effect=RuntimeError("rollback failed"))
        result = await pt.platform_delete_agent_channel(channel="slack", bot_id=str(uuid4()), runtime_context=ctx)
        assert result == {"success": False, "message": "boom"}
        ctx.db_session.rollback.assert_awaited_once()
