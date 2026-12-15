"""Role gates, owner checks and resource limits on member-reachable and anonymous routes."""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql

from src.models import AccountRole

pytestmark = pytest.mark.unit

TENANT = uuid.uuid4()


def _sql(stmt) -> str:
    return str(stmt.compile(dialect=postgresql.dialect()))


def _res(scalar=None, items=None, count=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = scalar
    result.scalars.return_value.all.return_value = items or []
    result.scalar.return_value = count
    return result


def _db(*results):
    db = AsyncMock()
    db.add = MagicMock()
    if results:
        db.execute.side_effect = list(results)
    return db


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


def _permission(allowed: bool):
    return patch("src.services.auth_service.AuthService.check_permission", new=AsyncMock(return_value=allowed))


# ---------------------------------------------------------------------------
# Live Lab: executions are for admins and the agent's creator
# ---------------------------------------------------------------------------


class TestLiveLabVisibility:
    MINE = str(uuid.uuid4())
    OTHERS = str(uuid.uuid4())

    def _registry(self):
        own = {"id": "e-own", "agent_id": self.MINE, "message_preview": "mine", "status": "complete"}
        foreign = {"id": "e-foreign", "agent_id": self.OTHERS, "message_preview": "private", "status": "complete"}
        registry = MagicMock()
        registry.list_active = AsyncMock(return_value=[own, foreign])
        registry.list_recent = AsyncMock(return_value=[foreign, own])
        registry.get_execution = AsyncMock(side_effect=lambda _tenant, eid: {"e-own": own, "e-foreign": foreign}[eid])
        registry.get_events = AsyncMock(return_value=[{"type": "chunk", "content": "secret"}])
        return registry

    def _member_db(self):
        # The agents this member created
        return _db(*[_res(items=[uuid.UUID(self.MINE)]) for _ in range(3)])

    async def test_member_lists_only_executions_of_agents_they_created(self):
        from src.controllers.agents import live_lab as mod

        account = SimpleNamespace(id=uuid.uuid4())
        db = self._member_db()
        with _permission(False), patch.object(mod, "execution_registry", self._registry()):
            result = await mod.list_executions("all", 50, 0, TENANT, account, db)

        assert [e["id"] for e in result["active"]] == ["e-own"]
        assert [e["id"] for e in result["recent"]] == ["e-own"]
        query = _sql(db.execute.await_args.args[0])
        assert "agents.created_by" in query and "agents.tenant_id" in query

    async def test_member_cannot_open_or_stream_another_agents_execution(self):
        from src.controllers.agents import live_lab as mod

        account = SimpleNamespace(id=uuid.uuid4())
        registry = self._registry()
        with _permission(False), patch.object(mod, "execution_registry", registry):
            for handler in (mod.get_execution, mod.stream_execution):
                with pytest.raises(HTTPException) as exc:
                    await handler("e-foreign", TENANT, account, self._member_db())
                assert exc.value.status_code == 404
            own = await mod.get_execution("e-own", TENANT, account, self._member_db())

        assert own["events"] == [{"type": "chunk", "content": "secret"}]
        # The foreign execution's events were never read
        registry.get_events.assert_awaited_once_with("e-own")

    async def test_admin_sees_every_execution(self):
        from src.controllers.agents import live_lab as mod

        db = _db()
        with _permission(True), patch.object(mod, "execution_registry", self._registry()):
            result = await mod.list_executions("all", 50, 0, TENANT, SimpleNamespace(id=uuid.uuid4()), db)
            detail = await mod.get_execution("e-foreign", TENANT, SimpleNamespace(id=uuid.uuid4()), db)

        assert len(result["active"]) == 2 and len(result["recent"]) == 2
        assert detail["id"] == "e-foreign"


# ---------------------------------------------------------------------------
# Role gates
# ---------------------------------------------------------------------------


class TestRoleGates:
    def test_buying_agent_access_with_workspace_credits_requires_admin(self):
        from src.controllers.agents.monetization import router

        assert _required_roles(_route(router, "subscribe_with_credits")) == [AccountRole.ADMIN]

    @pytest.mark.parametrize("endpoint", ["cancel_my_subscription", "list_agent_paid_subscribers"])
    def test_paid_subscription_management_requires_admin(self, endpoint):
        from src.controllers.agent_user_subscriptions import router

        assert _required_roles(_route(router, endpoint)) == [AccountRole.ADMIN]

    def test_members_can_still_see_the_workspace_subscriptions(self):
        from src.controllers.agent_user_subscriptions import router

        assert _required_roles(_route(router, "list_my_subscriptions")) == []

    @pytest.mark.parametrize("endpoint", ["create_role", "update_role", "delete_role", "clone_role"])
    def test_agent_role_writes_require_admin(self, endpoint):
        from src.controllers.agent_roles import router

        assert _required_roles(_route(router, endpoint)) == [AccountRole.ADMIN]

    def test_seeding_templates_shown_to_every_tenant_needs_a_platform_admin(self):
        from src.controllers.agent_roles import router

        assert "require_platform_admin" in _dep_names(_route(router, "seed_system_roles"))

    async def test_tenant_admin_is_not_a_platform_admin(self):
        from src.middleware.auth_middleware import require_platform_admin

        with pytest.raises(HTTPException) as exc:
            await require_platform_admin(SimpleNamespace(is_platform_admin="false"))
        assert exc.value.status_code == 403
        await require_platform_admin(SimpleNamespace(is_platform_admin="true"))

    @pytest.mark.parametrize("endpoint", ["list_roles", "get_role", "list_role_types"])
    def test_agent_role_reads_stay_open_to_members(self, endpoint):
        from src.controllers.agent_roles import router

        route = _route(router, endpoint)
        assert _required_roles(route) == []
        assert "require_platform_admin" not in _dep_names(route)

    @pytest.mark.parametrize("endpoint", ["delete_load_test", "create_scenario", "update_scenario", "delete_scenario"])
    def test_load_test_writes_require_admin(self, endpoint):
        from src.controllers.load_tests import router

        assert _required_roles(_route(router, endpoint)) == [AccountRole.ADMIN]

    @pytest.mark.parametrize("endpoint", ["cancel_test_run", "export_test_results"])
    def test_cancelling_and_exporting_a_run_require_admin(self, endpoint):
        from src.controllers.test_runs import router

        assert _required_roles(_route(router, endpoint)) == [AccountRole.ADMIN]

    @pytest.mark.parametrize(
        ("module", "endpoint"),
        [("load_tests", "list_load_tests"), ("load_tests", "list_scenarios"), ("test_runs", "get_test_run")],
    )
    def test_load_test_reads_stay_open_to_members(self, module, endpoint):
        import importlib

        router = importlib.import_module(f"src.controllers.{module}").router
        assert _required_roles(_route(router, endpoint)) == []

    def test_listing_an_agents_meetings_requires_admin(self):
        from src.controllers.agents.voice_meetings import router

        assert _required_roles(_route(router, "list_meetings")) == [AccountRole.ADMIN]

    def test_life_audit_stays_a_member_feature(self):
        from src.controllers.rate_my_life import router

        assert _required_roles(_route(router, "create_life_audit")) == []


# ---------------------------------------------------------------------------
# War room: a life audit belongs to the account that created it
# ---------------------------------------------------------------------------


def _debate(created_by, life_audit: bool):
    return SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id=TENANT,
        created_by=created_by,
        status="pending",
        debate_metadata={"type": "life-audit", "answers": [{"dimension": "health", "score": 2}]} if life_audit else {},
    )


class TestLifeAuditThroughWarRoom:
    async def test_another_members_life_audit_is_not_found(self):
        from src.controllers.agents import war_room as mod

        audit = _debate(created_by=uuid.uuid4(), life_audit=True)
        with pytest.raises(HTTPException) as exc:
            await mod._get_debate_session(_db(_res(scalar=audit)), audit.id, TENANT, uuid.uuid4())
        assert exc.value.status_code == 404

    async def test_owner_opens_their_own_life_audit(self):
        from src.controllers.agents import war_room as mod

        owner = uuid.uuid4()
        audit = _debate(created_by=owner, life_audit=True)
        assert await mod._get_debate_session(_db(_res(scalar=audit)), audit.id, TENANT, owner) is audit

    async def test_ordinary_debates_stay_shared_in_the_workspace(self):
        from src.controllers.agents import war_room as mod

        debate = _debate(created_by=uuid.uuid4(), life_audit=False)
        assert await mod._get_debate_session(_db(_res(scalar=debate)), debate.id, TENANT, uuid.uuid4()) is debate

    @pytest.mark.parametrize(
        "endpoint", ["get_debate", "update_debate", "start_debate", "stop_debate", "delete_debate", "join_debate"]
    )
    async def test_every_debate_route_refuses_another_members_life_audit(self, endpoint):
        from src.controllers.agents import war_room as mod

        audit = _debate(created_by=uuid.uuid4(), life_audit=True)
        db = _db(_res(scalar=audit))
        kwargs = {
            "debate_id": audit.id,
            "tenant_id": TENANT,
            "current_account": SimpleNamespace(id=uuid.uuid4()),
            "db": db,
        }
        if endpoint in ("update_debate", "join_debate"):
            kwargs["request"] = MagicMock()
        with pytest.raises(HTTPException) as exc:
            await getattr(mod, endpoint)(**kwargs)

        assert exc.value.status_code == 404
        db.delete.assert_not_called()
        db.commit.assert_not_called()

    async def test_list_leaves_out_other_members_life_audits(self):
        from src.controllers.agents import war_room as mod

        me = SimpleNamespace(id=uuid.uuid4())
        db = _db(_res(items=[]))
        await mod.list_debates(None, 50, TENANT, me, db)

        stmt = db.execute.await_args.args[0]
        query = _sql(stmt)
        assert "IS DISTINCT FROM" in query and "debate_sessions.created_by" in query
        params = stmt.compile(dialect=postgresql.dialect()).params.values()
        assert "life-audit" in params and me.id in params


# ---------------------------------------------------------------------------
# Rate My Life: its agents count against the plan
# ---------------------------------------------------------------------------


class TestLifeAuditAgentLimit:
    @staticmethod
    def _plan(max_agents):
        service = MagicMock()
        service.get_tenant_plan = AsyncMock(return_value=SimpleNamespace(max_agents=max_agents))
        return patch("src.services.billing.PlanRestrictionService", return_value=service)

    async def test_provisioning_past_the_plan_limit_is_refused(self):
        from src.controllers import rate_my_life as mod

        # No life-audit agent yet; the tenant has 8 agents on a 10-agent plan and five more are needed
        db = _db(_res(items=[]), _res(count=8))
        with self._plan(10), pytest.raises(HTTPException) as exc:
            await mod._ensure_life_audit_agents(db, TENANT)

        assert exc.value.status_code == 403
        assert "Agent limit reached" in exc.value.detail
        db.add.assert_not_called()
        db.commit.assert_not_called()

    async def test_provisioning_within_the_limit_creates_the_agents(self):
        from src.controllers import rate_my_life as mod

        db = _db(_res(items=[]), _res(count=5))
        llm = SimpleNamespace(
            provider="openai", model_name="m", api_key="k", api_base=None, top_p=None, additional_params=None
        )
        with self._plan(10), patch.object(mod, "_get_pe_llm_config", AsyncMock(return_value=llm)):
            agents = await mod._ensure_life_audit_agents(db, TENANT)

        assert len(agents) == len(mod.LIFE_AUDIT_AGENTS)
        db.commit.assert_awaited_once()

    async def test_unlimited_plan_and_already_provisioned_tenants_are_not_blocked(self):
        from src.controllers import rate_my_life as mod

        with self._plan(None):
            await mod._enforce_agent_limit(_db(), TENANT, new_agents=5)

        existing = [SimpleNamespace(slug=d["slug"]) for d in mod.LIFE_AUDIT_AGENTS]
        db = _db(_res(items=existing))
        with self._plan(0):
            assert len(await mod._ensure_life_audit_agents(db, TENANT)) == len(existing)
        assert db.execute.await_count == 1


# ---------------------------------------------------------------------------
# Autonomous config: ids in approval_channel_config must be the tenant's own
# ---------------------------------------------------------------------------


class TestAutonomousApprovalChannel:
    @staticmethod
    def _agent():
        return SimpleNamespace(id=uuid.uuid4(), agent_name="Bot", autonomous_enabled=False, created_by=None)

    @staticmethod
    def _body(model, **fields):
        return model(**fields)

    async def test_create_with_another_tenants_whatsapp_bot_is_refused(self):
        from src.controllers.agents import autonomous_agents as mod
        from src.schemas.autonomous_agent import AutonomousConfigCreate

        agent = self._agent()
        db = _db(_res(scalar=agent), _res(scalar=None))
        # agent is the tenant's; the bot id is not found in the tenant
        db.scalar = AsyncMock(side_effect=[agent.id, None])
        body = AutonomousConfigCreate(
            goal="Summarise the inbox every day",
            schedule="hourly",
            require_approval=True,
            approval_channel="whatsapp",
            approval_channel_config={"bot_id": str(uuid.uuid4()), "to_phone": "15550001"},
        )
        with pytest.raises(HTTPException) as exc:
            await mod.create_autonomous_config("bot", body, TENANT, SimpleNamespace(id=uuid.uuid4()), db, None)

        assert exc.value.status_code == 400
        assert "WhatsApp bot is unavailable" in exc.value.detail
        bot_query = db.scalar.await_args_list[1].args[0]
        assert "whatsapp_bots.tenant_id" in _sql(bot_query)
        assert TENANT in bot_query.compile().params.values()
        db.add.assert_not_called()
        db.commit.assert_not_called()

    async def test_update_with_another_tenants_bot_or_session_is_refused(self):
        from src.controllers.agents import autonomous_agents as mod
        from src.schemas.autonomous_agent import AutonomousConfigUpdate

        for channel_config, lookups, message in (
            ({"bot_id": str(uuid.uuid4()), "to_phone": "1"}, [None], "WhatsApp bot is unavailable"),
            ({"session_id": "victim-session"}, [], "WhatsApp session is unavailable"),
        ):
            agent = self._agent()
            stored = {"agent_id": str(agent.id), "goal": "g", "approval_channel_config": {}}
            task = SimpleNamespace(id=uuid.uuid4(), config=dict(stored), description="d")
            db = _db(_res(scalar=agent), _res(scalar=task))
            db.scalar = AsyncMock(side_effect=[agent.id, *lookups])
            body = AutonomousConfigUpdate(approval_channel="whatsapp", approval_channel_config=channel_config)
            with (
                patch(
                    "src.services.whatsapp.whatsapp_web_service.WhatsAppWebService.session_belongs_to",
                    return_value=False,
                ),
                pytest.raises(HTTPException) as exc,
            ):
                await mod.update_autonomous_config("bot", body, TENANT, db, None)

            assert exc.value.status_code == 400
            assert message in exc.value.detail
            assert task.config == stored
            db.commit.assert_not_called()

    async def test_own_bot_is_accepted(self):
        from src.controllers.agents import autonomous_agents as mod
        from src.schemas.autonomous_agent import AutonomousConfigCreate

        agent = self._agent()
        bot_id = uuid.uuid4()
        db = _db(_res(scalar=agent), _res(scalar=None))
        db.scalar = AsyncMock(side_effect=[agent.id, bot_id])
        body = AutonomousConfigCreate(
            goal="Summarise the inbox every day",
            schedule="hourly",
            approval_channel="whatsapp",
            approval_channel_config={"bot_id": str(bot_id), "to_phone": "15550001"},
        )
        with (
            patch.object(mod, "_task_to_status", return_value={"enabled": True}),
            patch.object(mod, "_enforce_scheduled_task_limit", AsyncMock()),  # the plan allows another schedule
        ):
            await mod.create_autonomous_config("bot", body, TENANT, SimpleNamespace(id=uuid.uuid4()), db, None)

        created = db.add.call_args.args[0]
        assert created.config["approval_channel_config"]["bot_id"] == str(bot_id)
        db.commit.assert_awaited_once()


# ---------------------------------------------------------------------------
# Scheduler: the memory conversation has no user
# ---------------------------------------------------------------------------


class TestAutonomousMemoryConversationHasNoUser:
    @staticmethod
    def _service(lookups):
        from src.services.scheduler.scheduler_service import SchedulerService

        service = SchedulerService.__new__(SchedulerService)
        service.db = MagicMock()
        service.db.scalar = AsyncMock(side_effect=lookups)
        return service

    async def test_a_members_conversation_is_refused_as_memory(self):
        agent_id = uuid.uuid4()
        # The agent is the tenant's; no account-less conversation of it has this id
        service = self._service([agent_id, None])
        config = {"agent_id": str(agent_id), "autonomous_conversation_id": str(uuid.uuid4())}
        with pytest.raises(ValueError, match="Conversation is unavailable"):
            await service._validate_references(TENANT, "autonomous_agent", config)

        query = _sql(service.db.scalar.await_args_list[1].args[0])
        assert "conversations.agent_id" in query
        assert "conversations.account_id IS NULL" in query

    async def test_an_id_accepted_as_approval_chat_cannot_be_moved_into_memory(self):
        agent_id, member_conversation = uuid.uuid4(), uuid.uuid4()
        stored = {
            "agent_id": str(agent_id),
            "autonomous_conversation_id": None,
            "approval_channel_config": {"conversation_id": str(member_conversation)},
        }
        service = self._service([agent_id, None])
        config = {**stored, "autonomous_conversation_id": str(member_conversation)}
        with pytest.raises(ValueError, match="Conversation is unavailable"):
            await service._validate_references(TENANT, "autonomous_agent", config, previous_config=stored)

        assert "conversations.account_id IS NULL" in _sql(service.db.scalar.await_args_list[1].args[0])

    async def test_the_runs_own_memory_and_a_users_approval_chat_are_accepted(self):
        agent_id, memory, chat = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        service = self._service([agent_id, memory, chat])
        config = {
            "agent_id": str(agent_id),
            "autonomous_conversation_id": str(memory),
            "approval_channel_config": {"conversation_id": str(chat)},
        }
        await service.validate_autonomous_config(TENANT, config)

        memory_query, chat_query = (_sql(c.args[0]) for c in service.db.scalar.await_args_list[1:])
        assert "account_id IS NULL" in memory_query
        # Approval prompts go to a person's chat, which does have an account
        assert "account_id" not in chat_query

    async def test_unchanged_stored_memory_is_not_looked_up_again(self):
        agent_id, memory = uuid.uuid4(), uuid.uuid4()
        stored = {"agent_id": str(agent_id), "autonomous_conversation_id": str(memory)}
        service = self._service([agent_id])
        await service._validate_references(TENANT, "autonomous_agent", {**stored, "goal": "new"}, stored)
        assert service.db.scalar.await_count == 1


# ---------------------------------------------------------------------------
# Recall.ai: only the agent's own meeting bots
# ---------------------------------------------------------------------------


def _recall_http(status_code=200, body=None):
    response = MagicMock()
    response.status = status_code
    response.json = AsyncMock(return_value=body if body is not None else {})
    get_ctx = MagicMock()
    get_ctx.__aenter__ = AsyncMock(return_value=response)
    get_ctx.__aexit__ = AsyncMock(return_value=False)
    session = MagicMock()
    session.get = MagicMock(return_value=get_ctx)
    session_ctx = MagicMock()
    session_ctx.__aenter__ = AsyncMock(return_value=session)
    session_ctx.__aexit__ = AsyncMock(return_value=False)
    return patch("aiohttp.ClientSession", return_value=session_ctx), session


def _recall_service(**methods):
    service = MagicMock()
    service.base_url = "https://us-east-1.recall.ai/api/v1"
    service.headers = {"Authorization": "Token k"}
    for name in ("get_bot", "get_transcript", "get_recording", "remove_bot", "list_bots"):
        setattr(service, name, methods.get(name, AsyncMock(return_value={"success": True, "data": {"secret": 1}})))
    return service


class TestRecallBotsBelongToTheAgent:
    AGENT = str(uuid.uuid4())
    OTHER_AGENT = str(uuid.uuid4())

    def _bot(self, owner, name="bot"):
        return {
            "id": str(uuid.uuid4()),
            "bot_name": name,
            "status": {"code": "done"},
            "meeting_url": {"url": f"https://zoom.us/j/{name}?pwd=secret"},
            "created_at": "2026-01-01T00:00:00Z",
            "metadata": {"synkora_agent_id": owner} if owner else {},
        }

    async def test_listing_returns_only_this_agents_bots(self):
        from src.services.agents.internal_tools import recall_tools as mod

        mine, foreign, untagged = self._bot(self.AGENT, "mine"), self._bot(self.OTHER_AGENT, "x"), self._bot(None, "y")
        client, session = _recall_http(body={"results": [foreign, mine, untagged]})
        with client:
            result = await mod.list_agent_bots(_recall_service(), self.AGENT, status="done", limit=20)

        assert result["success"] is True
        assert [b["bot_id"] for b in result["data"]["bots"]] == [mine["id"]]
        assert result["data"]["total"] == 1
        assert "pwd=secret" not in json.dumps(result).replace(mine["meeting_url"]["url"], "")
        assert session.get.call_args.kwargs["allow_redirects"] is False

    async def test_listing_without_an_agent_returns_nothing(self):
        from src.services.agents.internal_tools import recall_tools as mod

        client, session = _recall_http(body={"results": [self._bot(self.OTHER_AGENT)]})
        with client:
            result = await mod.list_agent_bots(_recall_service(), None)

        assert result["success"] is False
        session.get.assert_not_called()

    async def test_list_tool_is_bound_to_the_running_agent(self):
        from src.services.agents.internal_tools import recall_tools as mod

        service = _recall_service()
        mine, foreign = self._bot(self.AGENT, "mine"), self._bot(self.OTHER_AGENT, "x")
        client, _ = _recall_http(body={"results": [foreign, mine]})
        with client, patch.object(mod, "_get_recall_service", AsyncMock(return_value=service)):
            result = await mod.internal_recall_list_bots(runtime_context=SimpleNamespace(agent_id=self.AGENT))

        assert [b["bot_id"] for b in result["data"]["bots"]] == [mine["id"]]
        # The key-wide listing is not used
        service.list_bots.assert_not_awaited()

    @pytest.mark.parametrize(
        ("tool", "method"),
        [
            ("internal_recall_get_bot_status", "get_bot"),
            ("internal_recall_get_transcript", "get_transcript"),
            ("internal_recall_get_recording", "get_recording"),
            ("internal_recall_remove_bot", "remove_bot"),
        ],
    )
    async def test_tools_refuse_another_agents_bot(self, tool, method):
        from src.services.agents.internal_tools import recall_tools as mod

        service = _recall_service()
        bot_id = str(uuid.uuid4())
        context = SimpleNamespace(agent_id=self.AGENT)
        for client, _ in (
            _recall_http(body={"metadata": {"synkora_agent_id": self.OTHER_AGENT}}),
            _recall_http(body={}),
            _recall_http(status_code=404),
        ):
            with client, patch.object(mod, "_get_recall_service", AsyncMock(return_value=service)):
                result = await getattr(mod, tool)(bot_id, runtime_context=context)
            assert result == {"success": False, "error": "Meeting bot not found for this agent."}

        getattr(service, method).assert_not_awaited()

    async def test_summary_of_another_agents_meeting_is_refused(self):
        from src.services.agents.internal_tools import recall_tools as mod

        service = _recall_service()
        client, _ = _recall_http(body={"metadata": {"synkora_agent_id": self.OTHER_AGENT}})
        with client, patch.object(mod, "_get_recall_service", AsyncMock(return_value=service)):
            result = await mod.internal_recall_summarize_meeting(
                str(uuid.uuid4()), runtime_context=SimpleNamespace(agent_id=self.AGENT)
            )

        assert result["success"] is False
        service.get_transcript.assert_not_awaited()

    async def test_bot_id_that_is_not_an_id_never_reaches_recall(self):
        from src.services.agents.internal_tools import recall_tools as mod

        client, session = _recall_http(body={"metadata": {"synkora_agent_id": self.AGENT}})
        with client:
            assert await mod.bot_belongs_to_agent(_recall_service(), "../recording?x=1", self.AGENT) is False
            assert await mod.bot_belongs_to_agent(_recall_service(), str(uuid.uuid4()), None) is False
        session.get.assert_not_called()

    async def test_own_bot_is_served(self):
        from src.services.agents.internal_tools import recall_tools as mod

        service = _recall_service()
        bot_id = str(uuid.uuid4())
        client, session = _recall_http(body={"metadata": {"synkora_agent_id": self.AGENT}})
        with client, patch.object(mod, "_get_recall_service", AsyncMock(return_value=service)):
            result = await mod.internal_recall_get_transcript(bot_id, runtime_context={"agent_id": self.AGENT})

        assert result == {"success": True, "data": {"secret": 1}}
        service.get_transcript.assert_awaited_once_with(bot_id)
        assert session.get.call_args.args[0] == f"https://us-east-1.recall.ai/api/v1/bot/{bot_id}/"

    async def test_meetings_route_lists_only_the_agents_bots(self):
        from src.controllers.agents import voice_meetings as mod

        agent = SimpleNamespace(
            id=uuid.UUID(self.AGENT), agent_metadata={"voice_meetings_config": {"meeting_bot": {"enabled": True}}}
        )
        resolver = MagicMock()
        resolver.get_recall_credentials = AsyncMock(return_value=("key", "us-east-1", None))
        mine, foreign = self._bot(self.AGENT, "mine"), self._bot(self.OTHER_AGENT, "x")
        client, _ = _recall_http(body={"results": [foreign, mine]})
        with (
            client,
            patch.object(mod, "_get_agent", AsyncMock(return_value=agent)),
            patch("src.services.agents.credential_resolver.CredentialResolver", return_value=resolver),
            patch("src.utils.config_helper.get_app_base_url", new=MagicMock(return_value="https://api.example.test")),
        ):
            result = await mod.list_meetings(self.AGENT, None, 20, AsyncMock(), SimpleNamespace(), TENANT)

        assert [b["bot_id"] for b in result["bots"]] == [mine["id"]]


# ---------------------------------------------------------------------------
# Anonymous streams hold no database connection
# ---------------------------------------------------------------------------


class TestAnonymousStreamsReleaseTheDatabase:
    @staticmethod
    def _poll_factory(rows, events):
        def factory():
            poll_db = AsyncMock()
            poll_db.execute = AsyncMock(return_value=_res(scalar=rows.pop(0)))
            ctx = MagicMock()

            async def _enter():
                events.append("poll-open")
                return poll_db

            async def _exit(*_):
                events.append("poll-close")
                return False

            ctx.__aenter__ = AsyncMock(side_effect=_enter)
            ctx.__aexit__ = AsyncMock(side_effect=_exit)
            return ctx

        return factory

    async def test_public_debate_stream_polls_with_short_sessions(self):
        from src.controllers.agents import war_room as mod

        events: list[str] = []
        running = SimpleNamespace(messages=[{"id": "m1"}], status="active", verdict=None)
        done = SimpleNamespace(messages=[{"id": "m1"}, {"id": "m2"}], status="completed", verdict=None)
        db = _db(_res(scalar=running))
        db.close = AsyncMock(side_effect=lambda: events.append("request-session-closed"))

        async def _sleep(_):
            events.append("sleep")

        with (
            patch.object(mod, "get_async_session_factory", return_value=self._poll_factory([running, done], events)),
            patch.object(mod.asyncio, "sleep", new=_sleep),
        ):
            response = await mod.stream_public_debate("tok", db)
            # Released before a single byte is streamed
            assert events == ["request-session-closed"]
            chunks = [chunk async for chunk in response.body_iterator]

        assert [json.loads(c[len("data: ") :])["type"] for c in chunks] == ["message", "message", "debate_end"]
        # Every poll closed its session before the stream waited
        assert events == ["request-session-closed", "poll-open", "poll-close", "sleep", "poll-open", "poll-close"]
        # The request session is not used again
        assert db.execute.await_count == 1
        db.refresh.assert_not_awaited()

    async def test_public_debate_stream_ends_when_sharing_is_withdrawn(self):
        from src.controllers.agents import war_room as mod

        running = SimpleNamespace(messages=[], status="pending", verdict=None)
        with (
            patch.object(mod, "get_async_session_factory", return_value=self._poll_factory([running, None], [])),
            patch.object(mod.asyncio, "sleep", new=AsyncMock()),
        ):
            response = await mod.stream_public_debate("tok", _db(_res(scalar=running)))
            chunks = [chunk async for chunk in response.body_iterator]

        assert [json.loads(c[len("data: ") :]) for c in chunks] == [{"type": "debate_end", "status": "error"}]

    async def test_public_debate_stream_has_a_maximum_lifetime(self):
        from src.controllers.agents import war_room as mod

        pending = SimpleNamespace(messages=[], status="pending", verdict=None)
        with (
            patch.object(mod, "get_async_session_factory", return_value=self._poll_factory([pending] * 3, [])),
            patch.object(mod, "_LIVE_MAX_SECONDS", 0),
            patch.object(mod.asyncio, "sleep", new=AsyncMock()) as sleep,
        ):
            response = await mod.stream_public_debate("tok", _db(_res(scalar=pending)))
            chunks = [chunk async for chunk in response.body_iterator]

        assert [json.loads(c[len("data: ") :]) for c in chunks] == [{"type": "stream_timeout"}]
        sleep.assert_not_awaited()

    async def test_unknown_share_token_is_still_404(self):
        from src.controllers.agents import war_room as mod

        with pytest.raises(HTTPException) as exc:
            await mod.stream_public_debate("nope", _db(_res(scalar=None)))
        assert exc.value.status_code == 404

    async def test_mcp_listening_stream_releases_the_session_after_the_auth_check(self):
        from src.controllers.agents import mcp_server_host as mod

        order: list[str] = []
        db = AsyncMock()
        db.close = AsyncMock(side_effect=lambda: order.append("closed"))

        async def _authorized(*_):
            order.append("authorized")

        with patch.object(mod, "_authorized_agent", new=_authorized):
            response = await mod.mcp_get(str(uuid.uuid4()), MagicMock(), db)

        assert order == ["authorized", "closed"]
        first = await anext(response.body_iterator)
        await response.body_iterator.aclose()
        assert json.loads(first.removeprefix("data: "))["method"] == "ping"

    async def test_mcp_listening_stream_keeps_its_auth_check(self):
        from src.controllers.agents import mcp_server_host as mod

        denied = HTTPException(status_code=401, detail="Authorization header is required")
        db = AsyncMock()
        with patch.object(mod, "_authorized_agent", new=AsyncMock(side_effect=denied)), pytest.raises(HTTPException):
            await mod.mcp_get(str(uuid.uuid4()), MagicMock(), db)


# ---------------------------------------------------------------------------
# Portal config: featured members-only agents
# ---------------------------------------------------------------------------


class TestPortalFeaturedAgents:
    @staticmethod
    def _portal():
        return SimpleNamespace(
            tenant_id=TENANT,
            portal_enabled=True,
            subdomain="acme",
            branding_config=None,
            seo_config=None,
            featured_agent_slugs=["public-bot", "staff-bot"],
        )

    async def _config(self, member: bool):
        from src.controllers import portal as mod

        db = _db(_res(items=[]))
        request = MagicMock()
        with (
            patch.object(mod, "_get_portal_by_slug", AsyncMock(return_value=self._portal())),
            patch.object(mod, "_is_portal_member", AsyncMock(return_value=member)) as is_member,
        ):
            await mod.get_portal_config("acme", request, db)
        is_member.assert_awaited_once_with(request, TENANT, db)
        stmt = db.execute.await_args.args[0]
        return [v for v in stmt.compile(dialect=postgresql.dialect()).params.values() if isinstance(v, list)]

    async def test_anonymous_visitor_gets_only_public_featured_agents(self):
        lists = await self._config(member=False)
        assert ["public"] in lists
        assert not any("members_only" in values for values in lists)

    async def test_portal_member_also_gets_members_only_featured_agents(self):
        assert ["public", "members_only"] in await self._config(member=True)

    async def test_a_token_of_another_tenant_is_not_a_member(self):
        from src.controllers import portal as mod

        request = MagicMock()
        request.headers = {"Authorization": "Bearer t"}
        with patch.object(mod, "authenticate_tenant_token", AsyncMock(return_value=(MagicMock(), uuid.uuid4()))):
            assert await mod._is_portal_member(request, TENANT, AsyncMock()) is False


# ---------------------------------------------------------------------------
# GitHub disconnect needs the permission that connecting needs
# ---------------------------------------------------------------------------


class TestGitHubDisconnectPermission:
    @staticmethod
    def _request():
        from src.controllers.oauth.base import GitHubDisconnectRequest

        return GitHubDisconnectRequest(agent_id=str(uuid.uuid4()), tool_name="github")

    @staticmethod
    def _account():
        from src.models import AccountStatus

        return SimpleNamespace(id=uuid.uuid4(), status=AccountStatus.ACTIVE)

    async def test_member_without_the_permission_cannot_disconnect(self):
        from src.controllers.oauth import github as mod

        tool = SimpleNamespace(config={"GITHUB_OAUTH_TOKEN": "enc"}, enabled=True)
        # Membership found; the tool row must never be reached
        db = _db(_res(scalar=SimpleNamespace()), _res(scalar=tool))
        with (
            patch(
                "src.services.permissions.permission_service.PermissionService.check_permission",
                new=AsyncMock(return_value=False),
            ) as check,
            pytest.raises(HTTPException) as exc,
        ):
            await mod.github_disconnect(self._request(), self._account(), TENANT, db)

        assert exc.value.status_code == 403
        assert check.await_args.args[-2:] == ("oauth_apps", "update")
        assert tool.config == {"GITHUB_OAUTH_TOKEN": "enc"}
        assert db.execute.await_count == 1
        db.commit.assert_not_called()

    async def test_permitted_account_disconnects(self):
        from src.controllers.oauth import github as mod

        tool = SimpleNamespace(config={"GITHUB_USER": "octo"}, enabled=True)
        db = _db(_res(scalar=SimpleNamespace()), _res(scalar=tool))
        with patch(
            "src.services.permissions.permission_service.PermissionService.check_permission",
            new=AsyncMock(return_value=True),
        ):
            result = await mod.github_disconnect(self._request(), self._account(), TENANT, db)

        assert result["success"] is True
        assert tool.config == {} and tool.enabled is False
        db.commit.assert_awaited_once()


# ---------------------------------------------------------------------------
# Load tests: the concurrent-run cap cannot be raced
# ---------------------------------------------------------------------------


class TestConcurrentRunCapIsSerialised:
    async def test_tenant_lock_is_taken_before_the_runs_are_counted(self):
        from src.controllers import test_runs as mod

        order: list[str] = []
        tenant_id = uuid.uuid4()
        db = AsyncMock()

        async def _scalar(stmt):
            order.append(_sql(stmt))
            return None

        async def _execute(stmt):
            order.append(_sql(stmt))
            return _res(scalar=None, count=mod.MAX_CONCURRENT_RUNS_PER_TENANT)

        async def _load_test(*_):
            order.append("load test read")
            return SimpleNamespace(load_config={})

        db.scalar = _scalar
        db.execute = _execute
        with (
            patch.object(mod, "_get_load_test", new=_load_test),
            patch.object(mod, "validate_load_config"),
            pytest.raises(HTTPException) as exc,
        ):
            await mod.start_test_run(uuid.uuid4(), None, tenant_id, db)

        # Still refused at the cap, and the lock came first
        assert exc.value.status_code == 429
        assert "pg_advisory_xact_lock" in order[0]
        assert order[1] == "load test read"
        assert any("count(" in statement for statement in order[2:])

    async def test_lock_is_per_tenant_and_ends_with_the_transaction(self):
        from src.controllers import test_runs as mod

        keys = []
        for tenant_id in (uuid.uuid4(), uuid.uuid4()):
            db = AsyncMock()
            db.scalar = AsyncMock(return_value=None)
            with (
                patch.object(mod, "_get_load_test", AsyncMock(side_effect=HTTPException(status_code=404))),
                pytest.raises(HTTPException),
            ):
                await mod.start_test_run(uuid.uuid4(), None, tenant_id, db)
            stmt = db.scalar.await_args.args[0]
            # Transaction-scoped: released by commit or rollback, never left behind on a pooled connection
            assert "pg_advisory_xact_lock(hashtext(" in _sql(stmt)
            keys.append(next(iter(stmt.compile(dialect=postgresql.dialect()).params.values())))
            assert str(tenant_id) in keys[-1]

        assert keys[0] != keys[1]
