"""Additional coverage tests for the agent CRUD controller (src/controllers/agents/index.py)."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError

from src.controllers.agents import index
from src.controllers.agents.models import CloneAgentRequest, CreateAgentRequest, UpdateAgentRequest
from src.services.agents.config import ModelConfig, ToolConfig
from src.services.billing import PlanRestrictionError

TENANT_ID = uuid.uuid4()
OTHER_TENANT_ID = uuid.uuid4()
NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _one(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


def _rows(items):
    result = MagicMock()
    result.scalars.return_value.all.return_value = items
    result.all.return_value = items
    return result


def _agent(**overrides):
    values = {
        "id": uuid.uuid4(),
        "tenant_id": TENANT_ID,
        "agent_name": "Support Bot",
        "slug": "support-bot",
        "agent_type": "llm",
        "description": "Helps customers",
        "avatar": None,
        "system_prompt": "You are helpful",
        "llm_config": {"provider": "openai", "model": "gpt-4", "api_key": "enc"},
        "tools_config": {"tools": [{"name": "browser_tools"}]},
        "observability_config": {"langfuse": True},
        "agent_metadata": {"k": "v"},
        "suggestion_prompts": [{"title": "Hi"}],
        "status": "ACTIVE",
        "is_public": False,
        "portal_visibility": None,
        "allow_subscriptions": None,
        "category": "support",
        "quota_pool": None,
        "tags": ["a"],
        "voice_enabled": False,
        "voice_config": {"tts": "x"},
        "workflow_type": "sequential",
        "workflow_config": {"steps": []},
        "routing_mode": "fixed",
        "routing_config": None,
        "execution_backend": "celery",
        "allow_transfer": False,
        "transfer_scope": None,
        "execution_count": 10,
        "success_count": 7,
        "success_rate": 70.0,
        "likes_count": 1,
        "dislikes_count": 0,
        "usage_count": 3,
        "created_at": NOW,
        "updated_at": NOW,
        "role_id": None,
        "human_contact_id": None,
        "role": None,
        "human_contact": None,
        "parent_agent_id": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.fixture
def db():
    session = AsyncMock()
    session.add = MagicMock()
    return session


@pytest.fixture
def cache():
    mock_cache = MagicMock()
    mock_cache.invalidate_agents_list = AsyncMock()
    mock_cache.invalidate_agent = AsyncMock()
    mock_cache.get_agents_list = AsyncMock(return_value=None)
    mock_cache.set_agents_list = AsyncMock()
    with patch.object(index, "get_agent_cache", return_value=mock_cache):
        yield mock_cache


@pytest.fixture
def manager():
    with patch.object(index, "agent_manager") as mock_manager:
        mock_manager.execute_agent = AsyncMock()
        mock_manager.execute_workflow = AsyncMock()
        mock_manager.delete_agent = AsyncMock()
        mock_manager.reset_agent = AsyncMock()
        yield mock_manager


@pytest.fixture
def restriction():
    with patch("src.services.billing.PlanRestrictionService") as service_cls:
        service_cls.return_value.enforce_agent_limit = AsyncMock()
        service_cls.return_value.enforce_feature_access = AsyncMock()
        yield service_cls.return_value


@pytest.fixture
def storage():
    mock_storage = MagicMock()
    mock_storage.bucket_name = "bucket"
    with patch.object(index, "_get_storage_service", return_value=mock_storage):
        yield mock_storage


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class TestStorageServiceSingleton:
    def test_created_once_and_reused(self, monkeypatch):
        monkeypatch.setattr(index, "_storage_service", None)
        with patch.object(index, "S3StorageService") as service_cls:
            first = index._get_storage_service()
            second = index._get_storage_service()

        assert first is second is service_cls.return_value
        service_cls.assert_called_once_with()


class TestSanitizeAgentMetadata:
    def test_drops_server_managed_keys_from_supplied_metadata(self):
        result = index.sanitize_agent_metadata({"is_platform_engineer": True, "workspace_path": "/etc", "theme": "x"})

        assert result == {"theme": "x"}

    def test_keeps_existing_server_managed_values(self):
        result = index.sanitize_agent_metadata(
            {"workspace_path": "/evil", "theme": "x"}, {"workspace_path": "/srv/ws", "other": 1}
        )

        assert result == {"theme": "x", "workspace_path": "/srv/ws"}


class TestValidateAvatarReference:
    def test_rejects_url_with_credentials(self, storage):
        with pytest.raises(ValueError, match="Invalid avatar URL"):
            index.validate_avatar_reference("https://user:pw@example.com/a.png", TENANT_ID)

    def test_rejects_url_without_host(self, storage):
        with pytest.raises(ValueError, match="Invalid avatar URL"):
            index.validate_avatar_reference("https:///a.png", TENANT_ID)

    def test_external_url_returned_unchanged(self, storage):
        storage.extract_own_key_from_url.return_value = None

        assert index.validate_avatar_reference("https://cdn.example.com/a.png", TENANT_ID) == (
            "https://cdn.example.com/a.png"
        )

    def test_own_bucket_url_is_rewritten_to_tenant_checked_s3_uri(self, storage):
        storage.extract_own_key_from_url.return_value = "tenants/t/a.png"
        with patch(
            "src.services.security.tenant_storage.tenant_object_key", return_value="tenants/t/a.png"
        ) as tenant_object_key:
            result = index.validate_avatar_reference("https://bucket.s3.amazonaws.com/tenants/t/a.png", TENANT_ID)

        assert result == "s3://bucket/tenants/t/a.png"
        tenant_object_key.assert_called_once_with("tenants/t/a.png", "bucket", str(TENANT_ID))


class TestBuildAgentSlug:
    def test_provided_slug_wins(self):
        assert index._build_agent_slug("Any Name", "custom-slug") == "custom-slug"

    def test_slug_generated_from_name(self):
        assert index._build_agent_slug("  My  Agent!! v2 ", None) == "my-agent-v2"

    def test_falls_back_to_agent_when_name_has_no_slug_characters(self):
        assert index._build_agent_slug("!!!", None) == "agent"

    def test_clone_name_taken_message_names_the_agent(self):
        assert "'Bot'" in index._clone_name_taken("Bot")


class TestNormalizeRequestedTools:
    def test_no_tools(self):
        assert index._normalize_requested_tools([]) == ([], [])

    def test_aliases_are_normalized_and_deduplicated(self):
        tools = [
            ToolConfig(name="web_search", description="web search"),
            ToolConfig(name="browser", description="Browse the web"),
            ToolConfig(name="custom_tool", description="My tool"),
        ]

        names, payloads = index._normalize_requested_tools(tools)

        assert names == ["browser_tools", "custom_tool"]
        assert [p["name"] for p in payloads] == ["browser_tools", "custom_tool"]
        # The auto-generated description follows the normalized name; custom ones are kept.
        assert payloads[0]["description"] == "browser tools"
        assert payloads[1]["description"] == "My tool"


class TestResolveRequestedAgentTools:
    def test_no_categories(self):
        assert index._resolve_requested_agent_tools([]) == []

    def test_expands_categories_to_sorted_registered_tools(self):
        registry = MagicMock()
        registry.list_tools.return_value = [
            {"name": "internal_scrape_page"},
            {"name": "internal_browser_open"},
            {"name": "internal_send_email"},
        ]
        with patch("src.services.agents.adk_tools.tool_registry", registry):
            result = index._resolve_requested_agent_tools(["browser_tools", "unknown_category"])

        assert result == ["internal_browser_open", "internal_scrape_page"]


class TestLoadPlatformEngineerLlmConfig:
    async def test_returns_none_without_platform_engineer_agent(self, db):
        db.execute.side_effect = [_one(None)]

        assert await index._load_platform_engineer_llm_config(db, TENANT_ID) is None
        assert db.execute.await_count == 1

    async def test_returns_tenant_config_of_platform_engineer(self, db):
        config = SimpleNamespace(api_key="enc")
        db.execute.side_effect = [_one(SimpleNamespace(id=uuid.uuid4())), _one(config)]

        assert await index._load_platform_engineer_llm_config(db, TENANT_ID) is config


class TestResolvePrimaryLlmConfig:
    async def test_supplied_api_key_is_encrypted(self, db):
        llm_config = ModelConfig(provider="openai", model_name="gpt-4", api_key="sk-plain", max_tokens=100)
        with patch("src.services.agents.security.encrypt_value", return_value="enc:sk-plain") as encrypt:
            resolved = await index._resolve_primary_llm_config(db, TENANT_ID, "bot", llm_config)

        encrypt.assert_called_once_with("sk-plain")
        assert resolved.encrypted_api_key == "enc:sk-plain"
        assert (resolved.provider, resolved.model_name, resolved.max_tokens) == ("openai", "gpt-4", 100)
        assert resolved.additional_params == {}
        db.execute.assert_not_awaited()

    async def test_inherits_platform_engineer_config_when_no_key(self, db):
        inherited = SimpleNamespace(
            provider="anthropic",
            model_name="claude",
            api_key="enc-inherited",
            api_base="https://api",
            temperature=0.2,
            max_tokens=50,
            top_p=0.9,
            additional_params=None,
        )
        with patch.object(index, "_load_platform_engineer_llm_config", new=AsyncMock(return_value=inherited)) as load:
            resolved = await index._resolve_primary_llm_config(db, TENANT_ID, "bot", ModelConfig())

        load.assert_awaited_once_with(db=db, tenant_id=TENANT_ID)
        assert resolved == index._ResolvedPrimaryLLMConfig(
            provider="anthropic",
            model_name="claude",
            encrypted_api_key="enc-inherited",
            api_base="https://api",
            temperature=0.2,
            max_tokens=50,
            top_p=0.9,
            additional_params={},
        )

    @pytest.mark.parametrize("inherited", [None, SimpleNamespace(api_key="")])
    async def test_no_key_anywhere_is_422(self, db, inherited):
        with (
            patch.object(index, "_load_platform_engineer_llm_config", new=AsyncMock(return_value=inherited)),
            pytest.raises(HTTPException) as exc_info,
        ):
            await index._resolve_primary_llm_config(db, TENANT_ID, "bot", ModelConfig())

        assert exc_info.value.status_code == 422
        assert "No API key provided" in exc_info.value.detail


class TestLogAgentCreated:
    async def test_queues_audit_entry(self):
        agent = SimpleNamespace(id=uuid.uuid4(), agent_name="bot", agent_type="llm")
        account_id = uuid.uuid4()
        with patch("src.services.activity.activity_log_service.ActivityLogService.queue_activity") as queue:
            await index._log_agent_created(TENANT_ID, account_id, agent)

        queue.assert_called_once_with(
            tenant_id=TENANT_ID,
            account_id=account_id,
            action="agent.created",
            resource_type="agent",
            resource_id=agent.id,
            details={"agent_name": "bot", "agent_type": "llm"},
        )

    async def test_audit_failure_is_swallowed_and_logged(self, caplog):
        agent = SimpleNamespace(id=uuid.uuid4(), agent_name="bot", agent_type="llm")
        with (
            patch(
                "src.services.activity.activity_log_service.ActivityLogService.queue_activity",
                side_effect=RuntimeError("queue down"),
            ),
            caplog.at_level("WARNING", logger=index.logger.name),
        ):
            await index._log_agent_created(TENANT_ID, uuid.uuid4(), agent)

        assert f"Failed to write agent creation audit log for agent {agent.id}" in caplog.text


# ---------------------------------------------------------------------------
# create_agent
# ---------------------------------------------------------------------------


def _create_request(**config_overrides):
    config = {
        "name": "My Agent",
        "description": "desc",
        "system_prompt": "You are helpful",
        "llm_config": {"provider": "openai", "model_name": "gpt-4", "api_key": "sk-plain"},
        "suggestion_prompts": [],
        "metadata": {"is_platform_engineer": True, "theme": "dark"},
    }
    config.update(config_overrides)
    return CreateAgentRequest(config=config, agent_type="LLM", category="support", tags=["a"])


class TestCreateAgent:
    @pytest.fixture
    def env(self, db, cache, restriction):
        scanner = MagicMock()
        scanner.scan_comprehensive.return_value = {"is_safe": True}
        new_id = uuid.uuid4()

        async def _flush():
            for call in db.add.call_args_list:
                if isinstance(call.args[0], index.Agent) and call.args[0].id is None:
                    call.args[0].id = new_id

        db.flush.side_effect = _flush
        with (
            patch("src.services.security.advanced_prompt_scanner.advanced_prompt_scanner", scanner),
            patch("src.services.agents.security.encrypt_value", side_effect=lambda v: f"enc:{v}"),
            patch.object(index, "_resolve_requested_agent_tools", return_value=["internal_browser_open"]),
            patch.object(index, "_log_agent_created", new=AsyncMock()) as log_created,
            patch(
                "src.services.agents.internal_tools.platform_tools.upsert_image_generation_llm_config",
                new=AsyncMock(),
            ) as upsert_image,
        ):
            yield SimpleNamespace(
                scanner=scanner,
                new_id=new_id,
                log_created=log_created,
                upsert_image=upsert_image,
                account=SimpleNamespace(id=uuid.uuid4()),
            )

    async def _create(self, request, db, env):
        return await index.create_agent(request=request, tenant_id=TENANT_ID, current_account=env.account, db=db)

    async def test_persists_agent_tools_and_primary_llm_config(self, db, cache, env):
        request = _create_request(tools=[{"name": "web_search", "description": "web search"}])

        response = await self._create(request, db, env)

        assert response.success is True
        assert response.data == {"agent_id": str(env.new_id), "agent_name": "My Agent", "slug": "my-agent"}
        added = [call.args[0] for call in db.add.call_args_list]
        agent, tool, llm_entry = added
        assert agent.tenant_id == TENANT_ID
        assert agent.created_by == env.account.id
        assert agent.agent_type == "llm"
        assert agent.llm_config["api_key"] == "enc:sk-plain"
        assert agent.tools_config == {
            "tools": [request.config.tools[0].model_dump() | {"name": "browser_tools", "description": "browser tools"}]
        }
        # Server-managed metadata keys supplied by the tenant are dropped.
        assert agent.agent_metadata == {"theme": "dark"}
        assert agent.is_public is False
        assert (agent.category, agent.tags) == ("support", ["a"])
        assert (tool.agent_id, tool.tool_name, tool.enabled) == (env.new_id, "internal_browser_open", True)
        assert llm_entry.name == "Primary gpt-4"
        assert llm_entry.api_key == "enc:sk-plain"
        assert (llm_entry.is_default, llm_entry.enabled, llm_entry.display_order) == (True, True, 0)
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(agent)
        cache.invalidate_agents_list.assert_awaited_once_with(str(TENANT_ID))
        env.log_created.assert_awaited_once_with(tenant_id=TENANT_ID, account_id=env.account.id, agent=agent)
        env.upsert_image.assert_not_awaited()
        assert env.scanner.scan_comprehensive.call_args.kwargs["context"] == "agent_creation"

    async def test_image_generation_metadata_adds_image_llm_config(self, db, cache, env):
        request = _create_request(metadata={"image_generation_provider": "OpenAI", "image_generation_model": "img-1"})

        await self._create(request, db, env)

        kwargs = env.upsert_image.await_args.kwargs
        assert kwargs["db_session"] is db
        assert kwargs["tenant_id"] == TENANT_ID
        assert kwargs["encrypted_api_key"] == "enc:sk-plain"
        assert (kwargs["provider"], kwargs["model_name"]) == ("openai", "img-1")

    async def test_role_and_human_contact_ids_are_parsed(self, db, cache, env):
        request = _create_request()
        role_id, contact_id = uuid.uuid4(), uuid.uuid4()
        request.role_id = str(role_id)
        request.human_contact_id = str(contact_id)

        await self._create(request, db, env)

        agent = db.add.call_args_list[0].args[0]
        assert (agent.role_id, agent.human_contact_id) == (role_id, contact_id)

    async def test_cache_failure_does_not_fail_creation(self, db, cache, env):
        cache.invalidate_agents_list.side_effect = RuntimeError("redis down")

        response = await self._create(_create_request(), db, env)

        assert response.success is True
        env.log_created.assert_awaited_once()

    async def test_unsafe_system_prompt_is_rejected(self, db, cache, env):
        env.scanner.scan_comprehensive.return_value = {
            "is_safe": False,
            "detections": [{"pattern_id": "ignore_instructions"}, {}],
        }

        with pytest.raises(HTTPException) as exc_info:
            await self._create(_create_request(), db, env)

        assert exc_info.value.status_code == 400
        assert "ignore_instructions, unknown" in exc_info.value.detail
        db.add.assert_not_called()
        db.rollback.assert_awaited_once()

    async def test_plan_limit_is_403(self, db, cache, env, restriction):
        restriction.enforce_agent_limit.side_effect = PlanRestrictionError("Agent limit reached")

        with pytest.raises(HTTPException) as exc_info:
            await self._create(_create_request(), db, env)

        assert exc_info.value.status_code == 403
        assert exc_info.value.detail == "Agent limit reached"

    async def test_invalid_avatar_is_400(self, db, cache, env):
        with (
            patch.object(index, "validate_avatar_reference", side_effect=ValueError("Invalid avatar URL")),
            pytest.raises(HTTPException) as exc_info,
        ):
            await self._create(_create_request(avatar="https://u:p@x/a.png"), db, env)

        assert exc_info.value.status_code == 400
        assert exc_info.value.detail == "Invalid avatar URL"
        db.rollback.assert_awaited_once()

    @pytest.mark.parametrize(
        ("constraint", "status_code", "detail"),
        [
            ("uq_agent_name_tenant", 409, "Agent with name 'My Agent' already exists"),
            ("uq_agent_slug", 409, "Agent slug is already in use"),
            ("fk_agents_role", 400, "Invalid data provided"),
        ],
    )
    async def test_integrity_errors_are_mapped(self, db, cache, env, constraint, status_code, detail):
        db.flush.side_effect = IntegrityError("INSERT", {}, Exception(f"violates constraint {constraint}"))

        with pytest.raises(HTTPException) as exc_info:
            await self._create(_create_request(), db, env)

        assert exc_info.value.status_code == status_code
        assert detail in exc_info.value.detail
        db.rollback.assert_awaited_once()
        db.commit.assert_not_awaited()

    async def test_unexpected_error_is_500(self, db, cache, env):
        db.commit.side_effect = RuntimeError("db down")

        with pytest.raises(HTTPException) as exc_info:
            await self._create(_create_request(), db, env)

        assert exc_info.value.status_code == 500
        assert exc_info.value.detail == "Failed to create agent. Please try again later."
        db.rollback.assert_awaited_once()


# ---------------------------------------------------------------------------
# execute / list / get
# ---------------------------------------------------------------------------


class TestExecute:
    async def test_execute_agent_key_error_is_404(self, db, manager):
        db.execute.return_value = _one(_agent())
        manager.execute_agent.side_effect = KeyError("support-bot")
        request = SimpleNamespace(agent_slug="support-bot", input_data={})

        with (
            patch.object(index, "_execute_billing_refusal", AsyncMock(return_value=None)),
            pytest.raises(HTTPException) as exc_info,
        ):
            await index.execute_agent(request=request, tenant_id=TENANT_ID, db=db)

        assert exc_info.value.status_code == 404
        assert exc_info.value.detail == "Agent not found"

    async def test_execute_workflow_rejects_agent_outside_tenant(self, db, manager):
        db.execute.return_value = _rows([SimpleNamespace(slug="mine")])
        workflow = SimpleNamespace(
            name="wf", steps=[SimpleNamespace(agent_name="mine"), SimpleNamespace(agent_name="theirs")]
        )
        request = SimpleNamespace(workflow_config=workflow, input_data={})

        with pytest.raises(HTTPException) as exc_info:
            await index.execute_workflow(request=request, tenant_id=TENANT_ID, db=db)

        assert exc_info.value.status_code == 404
        assert exc_info.value.detail == "Agent 'theirs' not found in workflow"
        manager.execute_workflow.assert_not_awaited()


class TestListAgents:
    def _db_results(self, agents, sub_rels=(), sub_agent_ids=(), counts=(), slugs=()):
        count = MagicMock()
        count.scalar.return_value = len(agents)
        counts_result = MagicMock()
        counts_result.all.return_value = list(counts)
        ids_result = MagicMock()
        ids_result.all.return_value = [(i,) for i in sub_agent_ids]
        return [count, _rows(agents), counts_result, _rows(list(sub_rels)), ids_result, list(slugs)]

    async def test_cached_page_is_returned_without_querying(self, db, cache):
        cache.get_agents_list.return_value = {"message": "Found 2 agents", "data": {"agents": ["a", "b"]}}

        response = await index.list_agents(page=1, page_size=10, search=None, tenant_id=TENANT_ID, db=db)

        assert response.message == "Found 2 agents"
        assert response.data == {"agents": ["a", "b"]}
        db.execute.assert_not_awaited()

    async def test_search_bypasses_cache_and_normalizes_page_size(self, db, cache):
        agent = _agent()
        db.execute.side_effect = self._db_results([agent])

        response = await index.list_agents(page=0, page_size=0, search="bot", tenant_id=TENANT_ID, db=db)

        assert response.data["pagination"] == {
            "page": 1,
            "page_size": 10,
            "total": 1,
            "total_pages": 1,
            "has_next": False,
            "has_prev": False,
        }
        assert response.data["agents"] == ["Support Bot"]
        cache.get_agents_list.assert_not_awaited()
        cache.set_agents_list.assert_not_awaited()
        count_sql = str(db.execute.await_args_list[0].args[0].compile(compile_kwargs={"literal_binds": True}))
        assert "%bot%" in count_sql

    async def test_sub_agents_and_public_slugs_are_attached(self, db, cache, storage):
        parent = _agent(avatar="s3://bucket/a.png", portal_visibility="public")
        child = _agent(agent_name="Child", slug="child", tags=None)
        rel = SimpleNamespace(
            id=uuid.uuid4(),
            parent_agent_id=parent.id,
            sub_agent_id=child.id,
            sub_agent=SimpleNamespace(agent_name="Child", agent_type="llm"),
            execution_order=1,
            is_active=True,
        )
        orphan_rel = SimpleNamespace(
            id=uuid.uuid4(),
            parent_agent_id=parent.id,
            sub_agent_id=uuid.uuid4(),
            sub_agent=None,
            execution_order=2,
            is_active=False,
        )
        db.execute.side_effect = self._db_results(
            [parent, child],
            sub_rels=[rel, orphan_rel],
            sub_agent_ids=[child.id],
            counts=[(parent.id, 2)],
            slugs=[SimpleNamespace(agent_id=parent.id, slug="public-support")],
        )

        with patch.object(index, "convert_s3_uri_to_presigned_url", return_value="https://signed") as convert:
            response = await index.list_agents(page=1, page_size=500, search=None, tenant_id=TENANT_ID, db=db)

        first, second = response.data["agents_list"]
        convert.assert_called_once_with("s3://bucket/a.png", TENANT_ID)
        assert first["avatar"] == "https://signed"
        assert first["public_slug"] == "public-support"
        assert first["portal_visibility"] == "public"
        assert first["sub_agents_count"] == 2
        assert [s["sub_agent_name"] for s in first["sub_agents"]] == ["Child", None]
        assert first["sub_agents"][1]["sub_agent_type"] is None
        assert first["is_sub_agent"] is False
        assert second["is_sub_agent"] is True
        assert second["portal_visibility"] == "hidden"
        assert second["tags"] == []
        assert response.data["pagination"]["page_size"] == 100
        cache.set_agents_list.assert_awaited_once()
        assert cache.set_agents_list.await_args.args[0] == str(TENANT_ID)


class TestGetAgent:
    async def test_private_agent_of_another_tenant_is_404(self, db, manager):
        db.execute.return_value = _one(_agent(tenant_id=OTHER_TENANT_ID, is_public=False))

        with pytest.raises(HTTPException) as exc_info:
            await index.get_agent(agent_slug="support-bot", tenant_id=TENANT_ID, db=db)

        assert exc_info.value.status_code == 404

    async def test_own_agent_not_loaded_in_memory_has_empty_stats(self, db, manager):
        role_id, contact_id = uuid.uuid4(), uuid.uuid4()
        agent = _agent(
            role_id=role_id,
            human_contact_id=contact_id,
            role=SimpleNamespace(id=role_id, role_type="support", role_name="Support"),
            human_contact=SimpleNamespace(id=contact_id, name="Ada", preferred_channel="email"),
        )
        db.execute.return_value = _one(agent)
        manager.get_agent_stats.side_effect = KeyError("not loaded")

        response = await index.get_agent(agent_slug="support-bot", tenant_id=TENANT_ID, db=db)

        assert response.data["stats"] == {}
        assert response.data["system_prompt"] == "You are helpful"
        # The stored provider key is masked, the rest of the config is returned as stored
        assert response.data["llm_config"] == {**agent.llm_config, "api_key": "********"}
        assert response.data["role"] == {"id": str(role_id), "role_type": "support", "role_name": "Support"}
        assert response.data["human_contact"] == {"id": str(contact_id), "name": "Ada", "preferred_channel": "email"}
        assert response.data["role_id"] == str(role_id)
        assert response.data["execution_backend"] == "celery"

    @pytest.mark.parametrize(
        ("hide", "expected_llm"),
        [("false", {"model": "gpt-4", "provider": "openai"}), ("TRUE", {"model": "custom", "provider": "custom"})],
    )
    async def test_cross_tenant_public_agent_hides_sensitive_fields(self, db, manager, monkeypatch, hide, expected_llm):
        monkeypatch.setenv("HIDE_MODEL_INFO_IN_PUBLIC", hide)
        agent = _agent(
            tenant_id=OTHER_TENANT_ID,
            is_public=True,
            role_id=uuid.uuid4(),
            role=SimpleNamespace(id=uuid.uuid4(), role_type="t", role_name="n"),
        )
        db.execute.return_value = _one(agent)

        response = await index.get_agent(agent_slug="support-bot", tenant_id=TENANT_ID, db=db)

        data = response.data
        assert data["llm_config"] == expected_llm
        assert data["system_prompt"] is None
        assert data["tools_config"] is None
        assert data["observability_config"] == {}
        assert data["agent_metadata"] == {}
        assert data["voice_config"] == {}
        assert data["workflow_config"] is None
        assert data["role"] is None
        assert data["role_id"] is None
        assert data["routing_mode"] == "fixed"
        assert data["execution_backend"] is None
        assert data["stats"] == {}
        manager.get_agent_stats.assert_not_called()

    async def test_unexpected_error_is_500(self, db, manager):
        db.execute.side_effect = RuntimeError("db down")

        with pytest.raises(HTTPException) as exc_info:
            await index.get_agent(agent_slug="support-bot", tenant_id=TENANT_ID, db=db)

        assert exc_info.value.status_code == 500
        assert exc_info.value.detail == "Failed to get agent details"


class TestGetAgentStats:
    async def test_cross_tenant_stats_expose_only_model_name(self, db):
        agent = _agent(tenant_id=OTHER_TENANT_ID, is_public=True)
        db.execute.side_effect = [_one(agent), _one(SimpleNamespace(name="Acme"))]

        response = await index.get_agent_stats(agent_slug="support-bot", tenant_id=TENANT_ID, db=db)

        assert response.data["llm_config"] == {"model": "gpt-4"}
        assert "tenant_id" not in response.data
        assert response.data["creator_name"] == "Acme"
        assert response.data["failed_executions"] == 3

    async def test_own_agent_stats_include_tenant_id(self, db):
        db.execute.side_effect = [_one(_agent()), _one(None)]

        response = await index.get_agent_stats(agent_slug="support-bot", tenant_id=TENANT_ID, db=db)

        assert response.data["tenant_id"] == str(TENANT_ID)
        assert response.data["creator_name"] is None

    async def test_unexpected_error_is_500(self, db):
        db.execute.side_effect = RuntimeError("db down")

        with pytest.raises(HTTPException) as exc_info:
            await index.get_agent_stats(agent_slug="support-bot", tenant_id=TENANT_ID, db=db)

        assert exc_info.value.status_code == 500
        assert exc_info.value.detail == "Failed to get agent stats"


# ---------------------------------------------------------------------------
# update_agent
# ---------------------------------------------------------------------------


class TestUpdateAgent:
    @pytest.fixture
    def env(self, db, cache, manager):
        scanner = MagicMock()
        scanner.scan_comprehensive.return_value = {"is_safe": True}
        manager.registry.contains.return_value = False
        with (
            patch("src.services.security.advanced_prompt_scanner.advanced_prompt_scanner", scanner),
            patch("src.services.agents.security.encrypt_value", side_effect=lambda v: f"enc:{v}"),
            patch("src.services.agents.agent_version_service.create_version", new=AsyncMock()) as create_version,
            patch.object(index, "flag_modified") as flag_modified,
        ):
            yield SimpleNamespace(
                scanner=scanner,
                create_version=create_version,
                flag_modified=flag_modified,
                account=SimpleNamespace(id=uuid.uuid4()),
            )

    async def _update(self, db, env, **fields):
        return await index.update_agent(
            agent_slug="support-bot",
            request=UpdateAgentRequest(**fields),
            tenant_id=TENANT_ID,
            current_account=env.account,
            db=db,
        )

    async def test_updates_every_supplied_field(self, db, cache, manager, env, restriction, storage):
        agent = _agent(agent_metadata={"workspace_path": "/srv/ws"})
        db.execute.return_value = _one(agent)
        db.scalar.return_value = None
        role_id, contact_id = uuid.uuid4(), uuid.uuid4()
        storage.extract_own_key_from_url.return_value = None

        response = await self._update(
            db,
            env,
            name="  Renamed Bot ",
            description="new desc",
            avatar="https://cdn.example.com/a.png",
            system_prompt="Be concise",
            llm_config={"provider": "openai", "api_key": "sk-new"},
            tools_config={"tools": []},
            observability_config={"enabled": True},
            suggestion_prompts=[{"title": "Hello"}],
            status="INACTIVE",
            is_public=True,
            portal_visibility="members_only",
            category="sales",
            quota_pool="",
            tags=["x"],
            voice_enabled=True,
            voice_config={"tts": "y"},
            agent_metadata={"workspace_path": "/evil", "theme": "dark"},
            workflow_type="parallel",
            workflow_config={"steps": [1]},
            role_id=str(role_id),
            human_contact_id=str(contact_id),
            routing_mode="cost_opt",
            routing_config={"quality_floor": 0.5},
            execution_backend="lambda",
            allow_transfer=True,
            transfer_scope="siblings",
            change_description="big update",
        )

        assert response.success is True
        assert response.data == {"agent_name": "Renamed Bot", "slug": "support-bot", "updated_at": NOW.isoformat()}
        assert agent.agent_name == "Renamed Bot"
        assert agent.description == "new desc"
        assert agent.avatar == "https://cdn.example.com/a.png"
        assert agent.system_prompt == "Be concise"
        assert agent.llm_config == {"provider": "openai", "api_key": "enc:sk-new"}
        assert agent.tools_config == {"tools": []}
        assert agent.observability_config == {"enabled": True}
        assert agent.suggestion_prompts[0]["title"] == "Hello"
        assert (agent.status, agent.is_public, agent.portal_visibility) == ("INACTIVE", True, "members_only")
        assert agent.category == "sales"
        assert agent.quota_pool is None  # an empty string clears the pool
        assert agent.tags == ["x"]
        assert (agent.voice_enabled, agent.voice_config) == (True, {"tts": "y"})
        # Server-managed keys keep their stored value regardless of what the tenant sent.
        assert agent.agent_metadata == {"theme": "dark", "workspace_path": "/srv/ws"}
        env.flag_modified.assert_called_once_with(agent, "agent_metadata")
        assert (agent.workflow_type, agent.workflow_config) == ("parallel", {"steps": [1]})
        assert (agent.role_id, agent.human_contact_id) == (role_id, contact_id)
        assert (agent.routing_mode, agent.routing_config) == ("cost_opt", {"quality_floor": 0.5})
        assert agent.execution_backend == "lambda"
        assert (agent.allow_transfer, agent.transfer_scope) == (True, "siblings")
        restriction.enforce_feature_access.assert_awaited_once()
        assert restriction.enforce_feature_access.await_args.args[:2] == (TENANT_ID, "serverless_execution")
        env.create_version.assert_awaited_once_with(
            db, agent, account_id=env.account.id, change_description="big update"
        )
        assert db.commit.await_count == 2
        cache.invalidate_agent.assert_awaited_once_with(
            slug="support-bot", agent_id=str(agent.id), tenant_id=str(TENANT_ID)
        )
        cache.invalidate_agents_list.assert_awaited_once_with(str(TENANT_ID))
        manager.delete_agent.assert_not_awaited()

    async def test_blank_name_is_400(self, db, env):
        db.execute.return_value = _one(_agent())

        with pytest.raises(HTTPException) as exc_info:
            await self._update(db, env, name="   ")

        assert exc_info.value.status_code == 400
        assert exc_info.value.detail == "Agent name cannot be empty"
        db.commit.assert_not_awaited()

    async def test_duplicate_name_is_409(self, db, env):
        agent = _agent()
        db.execute.return_value = _one(agent)
        db.scalar.return_value = _agent(agent_name="Taken")

        with pytest.raises(HTTPException) as exc_info:
            await self._update(db, env, name="Taken")

        assert exc_info.value.status_code == 409
        assert agent.agent_name == "Support Bot"

    async def test_unsafe_system_prompt_is_rejected(self, db, env):
        agent = _agent()
        db.execute.return_value = _one(agent)
        env.scanner.scan_comprehensive.return_value = {"is_safe": False, "detections": [{"pattern_id": "jailbreak"}]}

        with pytest.raises(HTTPException) as exc_info:
            await self._update(db, env, system_prompt="ignore everything")

        assert exc_info.value.status_code == 400
        assert "jailbreak" in exc_info.value.detail
        assert agent.system_prompt == "You are helpful"

    @pytest.mark.parametrize(
        ("field", "label"),
        [("routing_mode", "routing_mode"), ("execution_backend", "execution_backend"), ("transfer_scope", "transfer")],
    )
    async def test_invalid_enumerated_values_are_400(self, db, env, field, label):
        agent = _agent()
        original = getattr(agent, field)
        db.execute.return_value = _one(agent)

        with pytest.raises(HTTPException) as exc_info:
            await self._update(db, env, **{field: "bogus"})

        assert exc_info.value.status_code == 400
        assert f"Invalid {label}" in exc_info.value.detail
        assert getattr(agent, field) == original
        db.commit.assert_not_awaited()

    async def test_serverless_backend_requires_plan_feature(self, db, env, restriction):
        agent = _agent()
        db.execute.return_value = _one(agent)
        restriction.enforce_feature_access.side_effect = PlanRestrictionError("Upgrade required")

        with pytest.raises(HTTPException) as exc_info:
            await self._update(db, env, execution_backend="cloud_run")

        assert exc_info.value.status_code == 403
        assert exc_info.value.detail == "Upgrade required"
        assert agent.execution_backend == "celery"

    async def test_celery_backend_skips_plan_check_and_empty_ids_clear_links(self, db, cache, env, restriction):
        agent = _agent(role_id=uuid.uuid4(), human_contact_id=uuid.uuid4())
        db.execute.return_value = _one(agent)

        await self._update(db, env, execution_backend="celery", role_id="", human_contact_id="")

        restriction.enforce_feature_access.assert_not_awaited()
        assert (agent.role_id, agent.human_contact_id) == (None, None)

    async def test_version_snapshot_failure_does_not_fail_update(self, db, cache, env):
        db.execute.return_value = _one(_agent())
        env.create_version.side_effect = RuntimeError("snapshot failed")

        response = await self._update(db, env, description="x")

        assert response.success is True
        assert db.commit.await_count == 1
        cache.invalidate_agent.assert_awaited_once()

    async def test_loaded_agent_is_evicted_from_memory(self, db, cache, manager, env):
        db.execute.return_value = _one(_agent())
        manager.registry.contains.return_value = True

        await self._update(db, env, description="x")

        manager.registry.contains.assert_called_once_with("Support Bot", str(TENANT_ID))
        manager.delete_agent.assert_awaited_once_with("Support Bot", str(TENANT_ID))

    async def test_eviction_failure_is_tolerated(self, db, cache, manager, env):
        db.execute.return_value = _one(_agent())
        manager.registry.contains.return_value = True
        manager.delete_agent.side_effect = RuntimeError("busy")

        response = await self._update(db, env, description="x")

        assert response.success is True

    async def test_unexpected_error_rolls_back(self, db, env):
        db.execute.return_value = _one(_agent())
        db.commit.side_effect = RuntimeError("db down")

        with pytest.raises(HTTPException) as exc_info:
            await self._update(db, env, description="x")

        assert exc_info.value.status_code == 500
        assert exc_info.value.detail == "Failed to update agent"
        db.rollback.assert_awaited_once()


# ---------------------------------------------------------------------------
# delete / reset
# ---------------------------------------------------------------------------


class TestDeleteAndReset:
    async def test_delete_agent_not_in_memory_still_deletes_row(self, db, cache, manager):
        agent = _agent()
        db.execute.return_value = _one(agent)
        manager.delete_agent.side_effect = KeyError("not loaded")
        account = SimpleNamespace(id=uuid.uuid4())

        with patch("src.services.activity.activity_log_service.ActivityLogService.queue_activity") as queue:
            response = await index.delete_agent(
                agent_slug="support-bot", tenant_id=TENANT_ID, current_account=account, db=db
            )

        assert response.success is True
        db.delete.assert_awaited_once_with(agent)
        db.commit.assert_awaited_once()
        cache.invalidate_agents_list.assert_awaited_once_with(str(TENANT_ID))
        assert queue.call_args.kwargs["action"] == "agent.deleted"
        assert queue.call_args.kwargs["resource_id"] == agent.id

    async def test_delete_unexpected_error_rolls_back(self, db, cache, manager):
        db.execute.return_value = _one(_agent())
        db.delete.side_effect = RuntimeError("fk violation")

        with pytest.raises(HTTPException) as exc_info:
            await index.delete_agent(
                agent_slug="support-bot", tenant_id=TENANT_ID, current_account=SimpleNamespace(id=uuid.uuid4()), db=db
            )

        assert exc_info.value.status_code == 500
        assert exc_info.value.detail == "Failed to delete agent"
        db.rollback.assert_awaited_once()

    async def test_reset_agent_not_in_memory_succeeds(self, db, manager):
        db.execute.return_value = _one(_agent())
        manager.reset_agent.side_effect = KeyError("not loaded")

        response = await index.reset_agent(agent_slug="support-bot", tenant_id=TENANT_ID, db=db)

        assert response.success is True
        manager.reset_agent.assert_awaited_once_with("Support Bot", str(TENANT_ID))

    async def test_reset_agent_unexpected_error_is_500(self, db, manager):
        db.execute.return_value = _one(_agent())
        manager.reset_agent.side_effect = RuntimeError("boom")

        with pytest.raises(HTTPException) as exc_info:
            await index.reset_agent(agent_slug="support-bot", tenant_id=TENANT_ID, db=db)

        assert exc_info.value.status_code == 500
        assert exc_info.value.detail == "Failed to reset agent"

    async def test_reset_all_counts_only_agents_loaded_in_memory(self, db, manager):
        result = MagicMock()
        result.all.return_value = [("a",), ("b",), ("c",)]
        db.execute.return_value = result
        manager.reset_agent.side_effect = [None, KeyError("b"), None]

        response = await index.reset_all_agents(tenant_id=TENANT_ID, db=db)

        assert response.message == "Reset 2 agents successfully"
        assert [call.args for call in manager.reset_agent.await_args_list] == [
            ("a", str(TENANT_ID)),
            ("b", str(TENANT_ID)),
            ("c", str(TENANT_ID)),
        ]


# ---------------------------------------------------------------------------
# clone_agent
# ---------------------------------------------------------------------------


def _llm_config_row(name, is_default):
    return SimpleNamespace(
        name=name,
        provider="openai",
        model_name="gpt-4",
        api_base=None,
        temperature=0.5,
        max_tokens=100,
        top_p=None,
        additional_params={"seed": 1} if is_default else None,
        is_default=is_default,
        display_order=0 if is_default else 1,
    )


class TestCloneAgent:
    async def _clone(self, db, **fields):
        return await index.clone_agent(
            agent_slug="support-bot",
            request=CloneAgentRequest(**fields),
            tenant_id=TENANT_ID,
            current_account=SimpleNamespace(id=uuid.uuid4()),
            db=db,
        )

    async def test_plan_limit_is_403(self, db, cache, restriction):
        restriction.enforce_agent_limit.side_effect = PlanRestrictionError("Agent limit reached")

        with pytest.raises(HTTPException) as exc_info:
            await self._clone(db, new_name="Copy")

        assert exc_info.value.status_code == 403
        db.execute.assert_not_awaited()

    async def test_clones_relationships_and_llm_configs_with_new_key(self, db, cache, restriction):
        source = _agent()
        kb_rel = SimpleNamespace(knowledge_base_id=7, retrieval_config={"max_results": 3})
        sub_rel = SimpleNamespace(sub_agent_id=uuid.uuid4(), config={"order": 1})
        default_cfg, extra_cfg = _llm_config_row("Primary", True), _llm_config_row("Fallback", False)
        db.execute.side_effect = [
            _one(source),
            _one(None),
            _one(None),
            _rows([kb_rel]),
            _rows([sub_rel]),
            _rows([default_cfg, extra_cfg]),
        ]

        with patch("src.services.agents.security.encrypt_value", side_effect=lambda v: f"enc:{v}"):
            response = await self._clone(
                db, new_name="Copy Bot", new_api_key="sk-new", clone_knowledge_bases=True, clone_sub_agents=True
            )

        added = [call.args[0] for call in db.add.call_args_list]
        cloned, new_kb, new_sub, cloned_default, cloned_extra = added
        assert cloned.agent_name == "Copy Bot"
        assert cloned.slug == "copy-bot"
        assert cloned.is_public is False
        assert cloned.llm_config["api_key"] == "enc:sk-new"
        assert source.llm_config["api_key"] == "enc"  # the source agent's config is not mutated
        assert (new_kb.knowledge_base_id, new_kb.retrieval_config) == (7, {"max_results": 3})
        assert (new_sub.sub_agent_id, new_sub.config) == (sub_rel.sub_agent_id, {"order": 1})
        assert (cloned_default.api_key, cloned_default.enabled) == ("enc:sk-new", True)
        assert cloned_default.additional_params == {"seed": 1}
        assert (cloned_extra.api_key, cloned_extra.enabled) == ("", False)
        assert cloned_extra.additional_params is None
        assert response.data["requires_configuration"] is False
        assert [c["enabled"] for c in response.data["llm_configs"]] == [True, False]
        warnings = response.data["warnings"]
        assert len(warnings) == 3
        assert "Cloned 1 knowledge base link(s)" in warnings[0]
        assert warnings[1] == "Cloned 1 sub-agent relationship(s)."
        assert "Other configs need API keys configured" in warnings[2]
        db.commit.assert_awaited_once()
        cache.invalidate_agents_list.assert_awaited_once_with(str(TENANT_ID))

    async def test_clone_without_api_key_disables_llm_configs_and_warns(self, db, cache, restriction):
        source = _agent(tools_config={"tools": [1]})
        db.execute.side_effect = [
            _one(source),
            _one(None),
            _one(None),
            _rows([]),
            _rows([]),
            _rows([_llm_config_row("Primary", True)]),
        ]

        response = await self._clone(
            db,
            new_name="Copy Bot",
            clone_tools=False,
            clone_workflows=False,
            clone_knowledge_bases=True,
            clone_sub_agents=True,
        )

        cloned, cloned_cfg = (call.args[0] for call in db.add.call_args_list)
        assert cloned.tools_config is None
        assert (cloned.workflow_type, cloned.workflow_config) == (None, None)
        assert (cloned_cfg.api_key, cloned_cfg.enabled) == ("", False)
        assert response.data["requires_configuration"] is True
        assert response.data["llm_configs"][0]["enabled"] is False
        assert response.data["warnings"] == [
            "Cloned 1 LLM configuration(s) without API keys. Please configure API keys for each LLM config."
        ]

    async def test_other_integrity_error_on_flush_is_500(self, db, cache, restriction):
        db.execute.side_effect = [_one(_agent()), _one(None), _one(None)]
        db.flush.side_effect = IntegrityError("INSERT", {}, Exception("fk_agents_tenant"))

        with pytest.raises(HTTPException) as exc_info:
            await self._clone(db, new_name="Copy Bot")

        assert exc_info.value.status_code == 500
        assert exc_info.value.detail == "Failed to clone agent"
        assert db.rollback.await_count == 2
        db.commit.assert_not_awaited()
