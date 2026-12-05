"""Unit tests for src/services/agents/agent_loader_service.py (cache, registry, DB and routing mocked)."""

import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents import agent_loader_service as mod
from src.services.agents.agent_loader_service import _PLATFORM_TENANT_ID, AgentLoaderService, AgentLoadResult
from src.services.agents.implementations import ClaudeCodeAgent, LLMAgent, ResearchAgent
from src.services.agents.registry import DEFAULT_RUNTIME_ID
from src.services.agents.routing.jev_router import JevRoutingError

TENANT = str(uuid.uuid4())
OTHER_TENANT = str(uuid.uuid4())
NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


def _res(scalar=None, scalars=None):
    res = MagicMock()
    res.scalar_one_or_none.return_value = scalar
    res.scalars.return_value.all.return_value = scalars or []
    return res


def _db(*results):
    db = MagicMock()
    db.execute = AsyncMock(side_effect=list(results))
    return db


def _db_agent(**kw):
    defaults = {
        "id": uuid.uuid4(),
        "tenant_id": uuid.UUID(TENANT),
        "agent_name": "Helper",
        "slug": "helper",
        "agent_type": "llm",
        "description": "Helps",
        "avatar": None,
        "system_prompt": "be nice",
        "llm_config": {},
        "tools_config": None,
        "agent_metadata": {},
        "observability_config": None,
        "workflow_type": None,
        "workflow_config": None,
        "routing_mode": "fixed",
        "routing_config": None,
        "status": "ACTIVE",
        "email_template_id": None,
        "created_at": NOW,
        "updated_at": None,
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


def _llm_row(**kw):
    defaults = {
        "id": uuid.uuid4(),
        "provider": "openai",
        "model_name": "gpt-4o",
        "temperature": 0.3,
        "max_tokens": 2048,
        "top_p": 0.9,
        "api_key": "enc::sk-live",
        "api_base": None,
        "additional_params": None,
        "is_default": True,
        "enabled": True,
        "routing_rules": None,
        "routing_weight": None,
        "display_order": None,
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


def _fake_decrypt(value):
    return value[5:] if value.startswith("enc::") else value


@pytest.fixture
def cache():
    cache = MagicMock()
    cache.get_agent_config = AsyncMock(return_value=None)
    cache.set_agent_config = AsyncMock()
    cache._build_key = MagicMock(side_effect=lambda kind, ident: f"{kind}:{ident}")
    cache._get_redis = MagicMock(return_value=None)
    return cache


@pytest.fixture
def manager():
    manager = MagicMock()
    manager.registry.get.return_value = None
    manager.create_agent = AsyncMock()
    return manager


@pytest.fixture
def service(cache, manager):
    with patch.object(mod, "get_agent_cache", return_value=cache):
        svc = AgentLoaderService(manager)
    with patch.object(mod, "decrypt_value", side_effect=_fake_decrypt):
        yield svc


class TestSmallHelpers:
    def test_load_result_defaults(self):
        result = AgentLoadResult()
        assert result.fallback_config_ids == []
        assert result.allowed_tool_names is None
        assert result.cache_hit is False
        assert result.error is None

    def test_resolve_runtime_tenant_id(self):
        own = _db_agent()
        platform = _db_agent(tenant_id=uuid.UUID(_PLATFORM_TENANT_ID))
        assert AgentLoaderService._resolve_runtime_tenant_id(own, OTHER_TENANT) == TENANT
        assert AgentLoaderService._resolve_runtime_tenant_id(platform, OTHER_TENANT) == OTHER_TENANT
        assert AgentLoaderService._resolve_runtime_tenant_id(platform) == _PLATFORM_TENANT_ID
        assert AgentLoaderService._resolve_runtime_tenant_id(_db_agent(tenant_id=None)) == ""

    def test_runtime_cache_id(self):
        assert AgentLoaderService._runtime_cache_id(None) == DEFAULT_RUNTIME_ID
        assert AgentLoaderService._runtime_cache_id("cfg-1") == "cfg-1"

    def test_max_tokens_configured_value_wins(self):
        with patch.object(mod, "get_model_preset") as preset:
            assert AgentLoaderService._get_max_tokens_with_preset_default("openai", "gpt", 123) == 123
        preset.assert_not_called()

    def test_max_tokens_from_preset(self):
        with patch.object(mod, "get_model_preset", return_value=SimpleNamespace(default_max_tokens=8000)):
            assert AgentLoaderService._get_max_tokens_with_preset_default("openai", "gpt", None) == 8000

    def test_max_tokens_litellm_falls_back_to_other_providers(self):
        def preset(provider, model):
            return SimpleNamespace(default_max_tokens=4096) if provider == "openai" else None

        with patch.object(mod, "get_model_preset", side_effect=preset) as get_preset:
            assert AgentLoaderService._get_max_tokens_with_preset_default("litellm", "gpt", None) == 4096
        assert [c.args[0] for c in get_preset.call_args_list] == ["litellm", "anthropic", "openai"]

    def test_max_tokens_global_default(self):
        with patch.object(mod, "get_model_preset", return_value=None):
            assert AgentLoaderService._get_max_tokens_with_preset_default("litellm", "x", None) == 16384
        with patch.object(mod, "get_model_preset", return_value=SimpleNamespace(default_max_tokens=None)):
            assert AgentLoaderService._get_max_tokens_with_preset_default("openai", "x", None) == 16384

    def test_reconstruct_agent(self, service):
        agent_id, template_id = uuid.uuid4(), uuid.uuid4()
        agent = service._reconstruct_agent(
            {
                "id": str(agent_id),
                "tenant_id": TENANT,
                "email_template_id": str(template_id),
                "agent_name": "Helper",
                "slug": "helper",
                "created_at": NOW.isoformat(),
                "updated_at": None,
                "default_llm_config": {"provider": "openai"},
            }
        )
        assert agent.id == agent_id
        assert agent.tenant_id == uuid.UUID(TENANT)
        assert agent.email_template_id == template_id
        assert agent.created_at == NOW
        assert agent.agent_name == "Helper"

    def test_reconstruct_agent_keeps_malformed_uuid_strings(self, service):
        agent = service._reconstruct_agent({"id": "not-a-uuid", "agent_name": "Helper"})
        assert agent.id == "not-a-uuid"

    async def test_load_from_cache_returns_detached_agent(self, service):
        agent = await service._load_from_cache({"agent_name": "Helper", "slug": "helper"}, MagicMock())
        assert agent.slug == "helper"


class TestLoadFromDatabase:
    async def test_invalid_tenant_id_refused(self, service):
        db = _db()
        assert await service._load_from_database("helper", db, tenant_id="nope") is None
        db.execute.assert_not_awaited()

    async def test_found_in_tenant(self, service):
        agent = _db_agent()
        db = _db(_res(agent))
        assert await service._load_from_database("helper", db, tenant_id=TENANT) is agent
        params = db.execute.await_args.args[0].compile().params
        assert "helper" in params.values()
        assert uuid.UUID(TENANT) in params.values()

    async def test_falls_back_to_platform_agent_by_name(self, service):
        platform_agent = _db_agent(tenant_id=uuid.UUID(_PLATFORM_TENANT_ID))
        db = _db(_res(None), _res(platform_agent))
        assert await service._load_from_database("platform_engineer_agent", db, tenant_id=TENANT) is platform_agent
        params = db.execute.await_args_list[1].args[0].compile().params
        assert uuid.UUID(_PLATFORM_TENANT_ID) in params.values()

    async def test_no_platform_fallback_without_tenant(self, service):
        db = _db(_res(None))
        assert await service._load_from_database("helper", db) is None
        assert db.execute.await_count == 1

    async def test_no_second_lookup_for_platform_tenant(self, service):
        db = _db(_res(None))
        assert await service._load_from_database("helper", db, tenant_id=_PLATFORM_TENANT_ID) is None
        assert db.execute.await_count == 1


class TestCacheAgent:
    async def test_caches_agent_with_default_llm_config(self, service, cache):
        agent = _db_agent(email_template_id=uuid.uuid4())
        db = _db(_res(_llm_row()))
        await service._cache_agent(agent, db)
        kwargs = cache.set_agent_config.await_args.kwargs
        assert kwargs["slug"] == "helper"
        assert kwargs["tenant_id"] == TENANT
        config = kwargs["config"]
        assert config["id"] == str(agent.id)
        assert config["email_template_id"] == str(agent.email_template_id)
        assert config["created_at"] == NOW.isoformat()
        assert config["updated_at"] is None
        assert config["routing_mode"] == "fixed"
        assert config["default_llm_config"] == {
            "provider": "openai",
            "model_name": "gpt-4o",
            "temperature": 0.3,
            "max_tokens": 2048,
            "top_p": 0.9,
            "api_key": "enc::sk-live",
            "api_base": None,
            "additional_params": {},
        }
        cache.set_agent_config.assert_awaited_once()

    async def test_agent_without_llm_config_or_slug(self, service, cache):
        agent = _db_agent(slug=None, routing_mode=None)
        await service._cache_agent(agent, _db(_res(None)))
        kwargs = cache.set_agent_config.await_args.kwargs
        assert kwargs["slug"] == "Helper"
        assert kwargs["config"]["default_llm_config"] is None
        assert kwargs["config"]["routing_mode"] == "fixed"
        assert kwargs["config"]["email_template_id"] is None

    async def test_platform_agent_is_cached_for_requesting_tenant_too(self, service, cache):
        agent = _db_agent(tenant_id=uuid.UUID(_PLATFORM_TENANT_ID))
        db = _db(_res(_llm_row()))
        await service._cache_agent(agent, db, requesting_tenant_id=OTHER_TENANT)
        tenants = [c.kwargs["tenant_id"] for c in cache.set_agent_config.await_args_list]
        assert tenants == [_PLATFORM_TENANT_ID, OTHER_TENANT]
        # the LLM config lookup is scoped to the requesting tenant
        assert uuid.UUID(OTHER_TENANT) in db.execute.await_args.args[0].compile().params.values()

    async def test_platform_agent_with_malformed_requesting_tenant(self, service, cache):
        agent = _db_agent(tenant_id=uuid.UUID(_PLATFORM_TENANT_ID))
        await service._cache_agent(agent, _db(_res(None)), requesting_tenant_id="garbage")
        assert [c.kwargs["tenant_id"] for c in cache.set_agent_config.await_args_list] == [
            _PLATFORM_TENANT_ID,
            "garbage",
        ]


class TestResolveLlmConfig:
    async def test_cached_config_used_when_no_override(self, service):
        cached = {
            "default_llm_config": {
                "provider": "openai",
                "model_name": "gpt-4o",
                "temperature": 0.1,
                "max_tokens": 500,
                "top_p": None,
                "api_key": "enc::sk-cached",
                "api_base": "https://proxy",
                "additional_params": None,
            }
        }
        db = _db()
        config, api_key, error = await service._resolve_llm_config(_db_agent(), cached, None, db)
        assert error is None
        assert api_key == "sk-cached"
        assert (config.provider, config.model_name, config.max_tokens) == ("openai", "gpt-4o", 500)
        assert config.api_base == "https://proxy"
        assert config.additional_params == {}
        db.execute.assert_not_awaited()

    async def test_cached_config_without_api_key(self, service):
        cached = {
            "default_llm_config": {
                "provider": "openai",
                "model_name": "gpt-4o",
                "temperature": 0.1,
                "max_tokens": 500,
                "top_p": None,
                "api_key": None,
            }
        }
        _, api_key, error = await service._resolve_llm_config(_db_agent(), cached, None, _db())
        assert api_key == ""
        assert error is None

    async def test_explicit_config_id(self, service):
        row = _llm_row(model_name="gpt-4o-mini", max_tokens=None, additional_params={"seed": 1})
        db = _db(_res(row))
        with patch.object(mod, "get_model_preset", return_value=SimpleNamespace(default_max_tokens=9000)):
            config, api_key, error = await service._resolve_llm_config(
                _db_agent(), {"default_llm_config": {"provider": "x"}}, str(row.id), db
            )
        assert error is None
        assert api_key == "sk-live"
        assert config.model_name == "gpt-4o-mini"
        assert config.max_tokens == 9000
        assert config.additional_params == {"seed": 1}
        assert row.id in db.execute.await_args.args[0].compile().params.values()

    async def test_invalid_config_id_falls_back_to_default(self, service):
        row = _llm_row()
        db = _db(_res(row))
        config, _, error = await service._resolve_llm_config(_db_agent(), None, "not-a-uuid", db)
        assert error is None
        assert config.model_name == "gpt-4o"
        assert db.execute.await_count == 1

    async def test_falls_back_to_first_enabled_config(self, service):
        row = _llm_row(is_default=False)
        db = _db(_res(None), _res(row))
        config, _, error = await service._resolve_llm_config(_db_agent(), None, None, db)
        assert error is None
        assert config.provider == "openai"
        assert db.execute.await_count == 2

    async def test_no_config_at_all(self, service):
        db = _db(_res(None), _res(None))
        config, api_key, error = await service._resolve_llm_config(_db_agent(), None, None, db)
        assert config is None
        assert api_key is None
        assert 'No LLM model configured for agent "Helper"' in error

    @pytest.mark.parametrize("stored_key", [None, "", "enc::   "])
    async def test_missing_api_key(self, service, stored_key):
        db = _db(_res(_llm_row(api_key=stored_key)))
        config, _, error = await service._resolve_llm_config(_db_agent(), None, None, db)
        assert config is None
        assert "missing LLM API key" in error

    async def test_platform_agent_configs_are_scoped_to_requesting_tenant(self, service):
        agent = _db_agent(tenant_id=uuid.UUID(_PLATFORM_TENANT_ID))
        db = _db(_res(_llm_row()))
        await service._resolve_llm_config(agent, None, None, db, requesting_tenant_id=OTHER_TENANT)
        assert uuid.UUID(OTHER_TENANT) in db.execute.await_args.args[0].compile().params.values()

    async def test_platform_agent_with_malformed_requesting_tenant(self, service):
        agent = _db_agent(tenant_id=uuid.UUID(_PLATFORM_TENANT_ID))
        db = _db(_res(_llm_row()))
        config, _, error = await service._resolve_llm_config(agent, None, None, db, requesting_tenant_id="garbage")
        assert error is None
        assert config is not None


class TestLoadAgentToMemory:
    async def test_warm_agent_is_reused(self, service, manager):
        warm = SimpleNamespace(llm_client=object())
        manager.registry.get.return_value = warm
        result = await service._load_agent_to_memory("helper", _db_agent(), None, "cfg-1", _db())
        assert result is warm
        manager.registry.get.assert_called_once_with("helper", TENANT, runtime_id="cfg-1")
        manager.create_agent.assert_not_awaited()

    async def test_broken_agent_is_evicted_and_rebuilt(self, service, manager):
        manager.registry.get.return_value = SimpleNamespace(llm_client=None)
        manager.registry.unregister.side_effect = KeyError("gone")
        new_agent = object()
        manager.create_agent.return_value = new_agent
        resolved = (mod.ModelConfig(provider="openai", model_name="gpt-4o", api_key="sk"), "sk", None)
        with patch.object(service, "_resolve_llm_config", AsyncMock(return_value=resolved)):
            result = await service._load_agent_to_memory("helper", _db_agent(), None, None, _db())
        assert result is new_agent
        manager.registry.unregister.assert_called_once_with("helper", TENANT, runtime_id=DEFAULT_RUNTIME_ID)

    async def test_llm_config_error_is_returned(self, service, manager):
        with patch.object(service, "_resolve_llm_config", AsyncMock(return_value=(None, None, "no model"))):
            result = await service._load_agent_to_memory("helper", _db_agent(), None, None, _db())
        assert result == {"error": "no model"}
        manager.create_agent.assert_not_awaited()

    @pytest.mark.parametrize(
        ("agent_type", "expected_class"),
        [("Research", ResearchAgent), ("claude_code", ClaudeCodeAgent), (None, LLMAgent), ("unknown", LLMAgent)],
    )
    async def test_creates_agent_of_configured_type(self, service, manager, agent_type, expected_class):
        tools_config = {"tools": [{"name": "search", "description": "Search the web"}]}
        db_agent = _db_agent(
            agent_type=agent_type, tools_config=tools_config, observability_config={"langfuse": True}, description=None
        )
        resolved = (mod.ModelConfig(provider="openai", model_name="gpt-4o", api_key="sk"), "sk", None)
        with patch.object(service, "_resolve_llm_config", AsyncMock(return_value=resolved)):
            await service._load_agent_to_memory("helper", db_agent, None, "cfg-9", _db())
        kwargs = manager.create_agent.await_args.kwargs
        assert kwargs["agent_class"] is expected_class
        assert kwargs["api_key"] == "sk"
        assert kwargs["tenant_id"] == TENANT
        assert kwargs["runtime_id"] == "cfg-9"
        assert kwargs["observability_config"] == {"langfuse": True}
        assert kwargs["config"].name == "helper"
        assert kwargs["config"].description == ""
        assert [t.name for t in kwargs["config"].tools] == ["search"]

    async def test_creation_failure_is_reported(self, service, manager):
        manager.create_agent.side_effect = RuntimeError("bad key")
        resolved = (mod.ModelConfig(provider="openai", model_name="gpt-4o", api_key="sk"), "sk", None)
        with patch.object(service, "_resolve_llm_config", AsyncMock(return_value=resolved)):
            result = await service._load_agent_to_memory("helper", _db_agent(), None, None, _db())
        assert result == {"error": "Failed to create agent: bad key"}


class TestLlmConfigCache:
    async def test_redis_hit(self, service, cache):
        redis = AsyncMock()
        redis.get.return_value = json.dumps([{"id": "c1", "model_name": "gpt", "provider": "openai"}])
        cache._get_redis.return_value = redis
        db = _db()
        configs = await service._load_llm_configs_cached(_db_agent(), db)
        assert [(c.id, c.model_name) for c in configs] == [("c1", "gpt")]
        redis.get.assert_awaited_once_with(f"llm_configs:{TENANT}:helper")
        db.execute.assert_not_awaited()

    async def test_miss_loads_from_db_and_populates_cache(self, service, cache):
        redis = AsyncMock()
        redis.get.return_value = None
        cache._get_redis.return_value = redis
        row = _llm_row(routing_weight=2, display_order=3, routing_rules={"intent": "code"})
        configs = await service._load_llm_configs_cached(_db_agent(slug=None), _db(_res(scalars=[row])))
        assert len(configs) == 1
        assert configs[0].id == str(row.id)
        assert configs[0].routing_weight == 2.0
        assert configs[0].display_order == 3
        assert configs[0].routing_rules == {"intent": "code"}
        key, ttl, payload = redis.setex.await_args.args
        assert key == f"llm_configs:{TENANT}:Helper"
        assert ttl == 300
        assert json.loads(payload)[0]["model_name"] == "gpt-4o"

    async def test_redis_errors_are_tolerated(self, service, cache):
        redis = AsyncMock()
        redis.get.side_effect = ConnectionError("down")
        redis.setex.side_effect = ConnectionError("down")
        cache._get_redis.return_value = redis
        configs = await service._load_llm_configs_cached(_db_agent(), _db(_res(scalars=[_llm_row()])))
        assert configs[0].routing_weight is None
        assert configs[0].display_order == 0
        assert configs[0].routing_rules == {}

    async def test_empty_result_is_not_cached(self, service, cache):
        redis = AsyncMock()
        redis.get.return_value = None
        cache._get_redis.return_value = redis
        assert await service._load_llm_configs_cached(_db_agent(), _db(_res(scalars=[]))) == []
        redis.setex.assert_not_awaited()


class TestRunRouting:
    async def test_no_configs_means_no_decision(self, service):
        with patch.object(service, "_load_llm_configs_cached", AsyncMock(return_value=[])):
            assert await service._run_routing(_db_agent(), "hi", None, _db()) == (None, None, [])

    async def test_router_selects_config(self, service):
        configs = [SimpleNamespace(id="c1"), SimpleNamespace(id="c2")]
        classification = SimpleNamespace(intent="code", complexity=0.7, estimated_input_tokens=120)
        decision = SimpleNamespace(primary_config_id="c2", fallback_config_ids=["c1"])
        router = MagicMock()
        router.select.return_value = decision
        db_agent = _db_agent(routing_mode="cost_optimized", routing_config={"x": 1})
        history = [{"role": "user", "content": "earlier"}]
        with (
            patch.object(service, "_load_llm_configs_cached", AsyncMock(return_value=configs)),
            patch.object(mod, "classify_query", return_value=classification) as classify,
            patch.object(mod, "get_router", return_value=router),
        ):
            result = await service._run_routing(db_agent, "write code", history, _db())
        assert result == (decision, "c2", ["c1"])
        classify.assert_called_once_with("write code", history)
        router.select.assert_called_once_with(
            routing_mode="cost_optimized",
            routing_config={"x": 1},
            llm_configs=configs,
            classification=classification,
            explicit_config_id=None,
        )

    async def test_routing_errors_propagate(self, service):
        with patch.object(service, "_load_llm_configs_cached", AsyncMock(side_effect=RuntimeError("db"))):
            with pytest.raises(RuntimeError, match="db"):
                await service._run_routing(_db_agent(), "hi", None, _db())


class TestJevRouting:
    def _patches(self, credentials=None, credentials_error=None, jev_result=None, jev_error=None):
        resolver = MagicMock()
        resolver.get_typesafe_credentials = AsyncMock(return_value=credentials, side_effect=credentials_error)
        return (
            patch("src.services.agents.credential_resolver.CredentialResolver", return_value=resolver),
            patch("src.services.agents.runtime_context.RuntimeContext", MagicMock()),
            patch("src.core.typesafe_client.TypeSafeClient"),
            patch(
                "src.services.agents.routing.jev_router.run_jev_routing",
                AsyncMock(return_value=jev_result, side_effect=jev_error),
            ),
        )

    async def _run(self, service, db_agent=None, **kw):
        fallback = AsyncMock(return_value=("decision", "cfg-fallback", ["cfg-b"]))
        patches = self._patches(**kw)
        with (
            patches[0],
            patches[1],
            patches[2] as client_cls,
            patches[3] as run_jev,
            patch.object(service, "_run_routing", fallback),
            patch.object(service, "_load_llm_configs_cached", AsyncMock(return_value=["cfg"])),
        ):
            result = await service._run_jev_routing_with_fallback(
                db_agent or _db_agent(routing_mode="jev", routing_config={"jev": {"policy": "p1"}}),
                "question",
                None,
                _db(),
                requesting_tenant_id=TENANT,
            )
        return result, fallback, client_cls, run_jev

    async def test_no_credentials_falls_back(self, service):
        result, fallback, client_cls, run_jev = await self._run(service, credentials=None)
        assert result == ("decision", "cfg-fallback", ["cfg-b"], None, None)
        fallback.assert_awaited_once()
        client_cls.assert_not_called()
        run_jev.assert_not_awaited()

    async def test_credential_lookup_error_falls_back(self, service):
        result, fallback, _, _ = await self._run(service, credentials_error=RuntimeError("vault down"))
        assert result[1] == "cfg-fallback"
        assert result[3] is None
        fallback.assert_awaited_once()

    async def test_jev_success(self, service):
        jev_result = SimpleNamespace(
            config_id="cfg-jev",
            fallback_config_ids=["cfg-x"],
            allowed_tool_names={"search"},
            model_tier="fast",
            complexity="low",
        )
        result, fallback, client_cls, run_jev = await self._run(
            service, credentials={"api_key": "ts-key", "base_url": "https://ts"}, jev_result=jev_result
        )
        assert result == (None, "cfg-jev", ["cfg-x"], {"search"}, client_cls.return_value)
        client_cls.assert_called_once_with(api_key="ts-key", base_url="https://ts")
        assert run_jev.await_args.kwargs["jev_config"] == {"policy": "p1"}
        assert run_jev.await_args.kwargs["llm_configs"] == ["cfg"]
        fallback.assert_not_awaited()

    async def test_jev_success_without_tool_filter_or_config(self, service):
        jev_result = SimpleNamespace(
            config_id="", fallback_config_ids=[], allowed_tool_names=None, model_tier="smart", complexity="high"
        )
        result, _, _, run_jev = await self._run(
            service,
            db_agent=_db_agent(routing_mode="jev", routing_config="not-a-dict"),
            credentials={"api_key": "ts-key"},
            jev_result=jev_result,
        )
        assert result[1] is None
        assert result[3] is None
        assert run_jev.await_args.kwargs["jev_config"] == {}

    async def test_jev_failure_falls_back(self, service):
        result, fallback, _, _ = await self._run(
            service, credentials={"api_key": "ts-key"}, jev_error=JevRoutingError("policy timeout")
        )
        assert result == ("decision", "cfg-fallback", ["cfg-b"], None, None)
        fallback.assert_awaited_once()


class TestLoadAgent:
    async def test_fast_path_uses_registry_and_cache_only(self, service, cache, manager):
        warm = SimpleNamespace(llm_client=object())
        manager.registry.get.return_value = warm
        cache.get_agent_config.return_value = {"agent_name": "Helper", "slug": "helper", "workflow_type": None}
        db = _db()
        result = await service.load_agent("helper", db, tenant_id=TENANT)
        assert result.agent is warm
        assert result.cache_hit is True
        assert result.is_workflow is False
        assert result.db_agent.slug == "helper"
        manager.registry.get.assert_called_once_with("helper", TENANT, runtime_id=DEFAULT_RUNTIME_ID)
        db.execute.assert_not_awaited()

    async def test_fast_path_skipped_when_cache_is_cold(self, service, cache, manager):
        manager.registry.get.return_value = SimpleNamespace(llm_client=object())
        db_agent = _db_agent()
        loaded = object()
        with (
            patch.object(service, "_load_from_database", AsyncMock(return_value=db_agent)) as from_db,
            patch.object(service, "_cache_agent", AsyncMock()) as cache_agent,
            patch.object(service, "_load_agent_to_memory", AsyncMock(return_value=loaded)),
        ):
            result = await service.load_agent("helper", _db(), tenant_id=TENANT)
        assert result.agent is loaded
        assert result.cache_hit is False
        from_db.assert_awaited_once()
        cache_agent.assert_awaited_once()
        assert cache_agent.await_args.kwargs == {"requesting_tenant_id": TENANT}

    async def test_agent_not_found(self, service):
        with patch.object(service, "_load_from_database", AsyncMock(return_value=None)):
            result = await service.load_agent("ghost", _db(), query="hi")
        assert result.error == "Agent ghost not found in database"
        assert result.agent is None
        assert result.db_agent is None

    async def test_workflow_agent_is_not_loaded_into_memory(self, service, cache):
        cache.get_agent_config.return_value = {"agent_name": "Flow", "slug": "flow", "workflow_type": "sequential"}
        with patch.object(service, "_load_agent_to_memory", AsyncMock()) as to_memory:
            result = await service.load_agent("flow", _db(), query="hi")
        assert result.is_workflow is True
        assert result.cache_hit is True
        assert result.agent is None
        to_memory.assert_not_awaited()

    async def test_fixed_routing_uses_explicit_config(self, service, cache):
        cached = {"agent_name": "Helper", "slug": "helper", "routing_mode": "cost_optimized"}
        cache.get_agent_config.return_value = cached
        loaded = object()
        with (
            patch.object(service, "_run_routing", AsyncMock()) as routing,
            patch.object(service, "_load_agent_to_memory", AsyncMock(return_value=loaded)) as to_memory,
        ):
            result = await service.load_agent("helper", _db(), llm_config_id="cfg-1", query="hi", tenant_id=TENANT)
        routing.assert_not_awaited()
        assert result.agent is loaded
        assert result.routing_decision is None
        kwargs = to_memory.await_args.kwargs
        assert kwargs["llm_config_id"] == "cfg-1"
        assert kwargs["cached_data"] is cached
        assert kwargs["requesting_tenant_id"] == TENANT

    async def test_intelligent_routing_selects_config(self, service, cache):
        cache.get_agent_config.return_value = {"agent_name": "Helper", "slug": "helper", "routing_mode": "balanced"}
        history = [{"role": "user", "content": "x"}]
        with (
            patch.object(service, "_run_routing", AsyncMock(return_value=("decision", "cfg-r", ["cfg-f"]))) as routing,
            patch.object(service, "_load_agent_to_memory", AsyncMock(return_value=object())) as to_memory,
        ):
            result = await service.load_agent("helper", _db(), query="hi", conversation_history=history)
        assert routing.await_args.kwargs["query"] == "hi"
        assert routing.await_args.kwargs["conversation_history"] is history
        assert to_memory.await_args.kwargs["llm_config_id"] == "cfg-r"
        assert result.routing_decision == "decision"
        assert result.fallback_config_ids == ["cfg-f"]
        assert result.allowed_tool_names is None

    async def test_jev_routing_result_is_propagated(self, service, cache):
        cache.get_agent_config.return_value = {"agent_name": "Helper", "slug": "helper", "routing_mode": "jev"}
        client = object()
        jev = AsyncMock(return_value=(None, "cfg-j", ["cfg-f"], {"search"}, client))
        with (
            patch.object(service, "_run_jev_routing_with_fallback", jev),
            patch.object(service, "_load_agent_to_memory", AsyncMock(return_value={"error": "no key"})),
        ):
            result = await service.load_agent("helper", _db(), query="hi")
        assert result.allowed_tool_names == {"search"}
        assert result.jev_client is client
        assert result.fallback_config_ids == ["cfg-f"]
        # a failed in-memory load surfaces its error on the result
        assert result.error == "no key"
        assert result.agent == {"error": "no key"}
