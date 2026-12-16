"""Agent area hardening: tenant isolation, conversation ownership, role gates and stored secrets."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql

from src.models import AccountRole

pytestmark = pytest.mark.unit

TENANT = uuid.uuid4()
OTHER_TENANT = uuid.uuid4()
NOW = datetime(2026, 1, 1, tzinfo=UTC)
MASK = "********"
DENIED = "Conversation not found or access denied"


def _sql(stmt) -> str:
    return str(stmt.compile(dialect=postgresql.dialect()))


def _one(value=None, items=None, first=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    result.scalars.return_value.all.return_value = items or []
    result.first.return_value = first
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


def _agent(**overrides):
    values = {
        "id": uuid.uuid4(),
        "tenant_id": TENANT,
        "created_by": None,
        "agent_name": "Support Bot",
        "slug": "support-bot",
        "agent_type": "llm",
        "description": "Helps customers",
        "avatar": None,
        "system_prompt": "You are helpful",
        "llm_config": {"provider": "openai", "model": "gpt-4", "api_base": None, "api_key": "gAAAA-encrypted-blob"},
        "tools_config": None,
        "observability_config": {
            "langfuse_enabled": True,
            "langfuse_host": "https://cloud.langfuse.com",
            "langfuse_public_key": "pk-lf-1",
            "langfuse_secret_key": "sk-lf-secret",
        },
        "agent_metadata": {"k": "v"},
        "suggestion_prompts": [],
        "status": "ACTIVE",
        "is_public": False,
        "portal_visibility": None,
        "allow_subscriptions": None,
        "category": None,
        "quota_pool": None,
        "tags": [],
        "voice_enabled": False,
        "voice_config": None,
        "workflow_type": None,
        "workflow_config": None,
        "routing_mode": "fixed",
        "routing_config": None,
        "execution_backend": "celery",
        "allow_transfer": False,
        "transfer_scope": None,
        "execution_count": 4,
        "success_count": 3,
        "success_rate": 75.0,
        "likes_count": 0,
        "dislikes_count": 0,
        "usage_count": 0,
        "created_at": NOW,
        "updated_at": NOW,
        "role_id": None,
        "human_contact_id": None,
        "role": None,
        "human_contact": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


# ---------------------------------------------------------------------------
# Agent stats / details: secrets of a public agent, and secrets for plain members
# ---------------------------------------------------------------------------


class TestAgentSecretsInResponses:
    async def test_stats_of_another_tenants_public_agent_has_no_observability_config(self):
        from src.controllers.agents import index

        agent = _agent(tenant_id=OTHER_TENANT, is_public=True)
        db = _db(_one(agent), _one(SimpleNamespace(name="Owner Inc")))

        response = await index.get_agent_stats(agent_slug="support-bot", tenant_id=TENANT, db=db)

        assert response.data["observability_config"] == {}
        assert response.data["llm_config"] == {"model": "gpt-4"}
        assert "sk-lf-secret" not in str(response.data)
        assert "tenant_id" not in response.data

    async def test_stats_of_own_agent_masks_stored_secrets(self):
        from src.controllers.agents import index

        db = _db(_one(_agent()), _one(SimpleNamespace(name="Us")))

        response = await index.get_agent_stats(agent_slug="support-bot", tenant_id=TENANT, db=db)

        observability = response.data["observability_config"]
        assert observability["langfuse_secret_key"] == MASK
        assert observability["langfuse_public_key"] == "pk-lf-1"
        assert response.data["llm_config"]["api_key"] == MASK
        assert response.data["llm_config"]["model"] == "gpt-4"
        assert "sk-lf-secret" not in str(response.data) and "gAAAA" not in str(response.data)

    async def test_get_agent_masks_stored_secrets_for_own_tenant(self):
        from src.controllers.agents import index

        agent = _agent()
        with patch.object(index, "agent_manager") as manager:
            manager.get_agent_stats.side_effect = KeyError("not loaded")
            response = await index.get_agent(agent_slug="support-bot", tenant_id=TENANT, db=_db(_one(agent)))

        assert response.data["observability_config"]["langfuse_secret_key"] == MASK
        assert response.data["observability_config"]["langfuse_host"] == "https://cloud.langfuse.com"
        assert response.data["llm_config"]["api_key"] == MASK
        assert "sk-lf-secret" not in str(response.data) and "gAAAA" not in str(response.data)
        # the stored row is untouched
        assert agent.observability_config["langfuse_secret_key"] == "sk-lf-secret"
        assert agent.llm_config["api_key"] == "gAAAA-encrypted-blob"

    def test_version_snapshot_masks_stored_secrets(self):
        from src.controllers.agents.versions import _version_to_detail

        version = SimpleNamespace(
            id=uuid.uuid4(),
            version_number=3,
            change_description=None,
            created_by=None,
            created_at=NOW,
            changed_fields=None,
            snapshot={
                "agent_name": "Bot",
                "llm_config": {"provider": "openai", "api_key": "gAAAA-old-blob"},
                "observability_config": {"langfuse_host": "https://h", "langfuse_secret_key": "sk-lf-old"},
            },
        )

        detail = _version_to_detail(version)

        assert detail.snapshot["llm_config"] == {"provider": "openai", "api_key": MASK}
        assert detail.snapshot["observability_config"] == {"langfuse_host": "https://h", "langfuse_secret_key": MASK}
        assert detail.snapshot["agent_name"] == "Bot"
        # restoring a version still uses the real stored snapshot
        assert version.snapshot["llm_config"]["api_key"] == "gAAAA-old-blob"


class TestMaskedSecretsOnUpdate:
    @pytest.fixture
    def env(self):
        from src.controllers.agents import index

        cache = MagicMock()
        cache.invalidate_agents_list = AsyncMock()
        cache.invalidate_agent = AsyncMock()
        with (
            patch.object(index, "get_agent_cache", return_value=cache),
            patch.object(index, "agent_manager") as manager,
            patch("src.services.agents.security.encrypt_value", side_effect=lambda v: f"enc:{v}"),
            patch("src.services.agents.agent_version_service.create_version", new=AsyncMock()),
        ):
            manager.registry.contains.return_value = False
            yield index

    async def _update(self, index, agent, **fields):
        from src.controllers.agents.models import UpdateAgentRequest

        return await index.update_agent(
            agent_slug="support-bot",
            request=UpdateAgentRequest(**fields),
            tenant_id=TENANT,
            current_account=SimpleNamespace(id=uuid.uuid4()),
            db=_db(_one(agent)),
        )

    async def test_masked_langfuse_secret_keeps_the_stored_one(self, env):
        agent = _agent()
        sent_back = {**agent.observability_config, "langfuse_secret_key": MASK, "sample_rate": 0.5}

        await self._update(env, agent, observability_config=sent_back)

        assert agent.observability_config["langfuse_secret_key"] == "sk-lf-secret"
        assert agent.observability_config["sample_rate"] == 0.5

    async def test_new_langfuse_secret_replaces_the_stored_one(self, env):
        agent = _agent()

        await self._update(
            env, agent, observability_config={**agent.observability_config, "langfuse_secret_key": "sk-lf-new"}
        )

        assert agent.observability_config["langfuse_secret_key"] == "sk-lf-new"

    async def test_masked_langfuse_secret_cannot_be_sent_to_another_host(self, env):
        agent = _agent()
        hostile = {**agent.observability_config, "langfuse_secret_key": MASK, "langfuse_host": "https://evil.example"}

        with pytest.raises(HTTPException) as exc:
            await self._update(env, agent, observability_config=hostile)

        assert exc.value.status_code == 400
        assert agent.observability_config["langfuse_host"] == "https://cloud.langfuse.com"

    async def test_mask_without_a_stored_secret_is_refused(self, env):
        agent = _agent(observability_config=None)

        with pytest.raises(HTTPException) as exc:
            await self._update(env, agent, observability_config={"langfuse_host": "h", "langfuse_secret_key": MASK})

        assert exc.value.status_code == 400
        assert agent.observability_config is None

    async def test_masked_llm_key_keeps_the_stored_key_and_is_not_encrypted(self, env):
        agent = _agent()

        await self._update(
            env, agent, llm_config={"provider": "openai", "model": "gpt-4o", "api_base": None, "api_key": MASK}
        )

        assert agent.llm_config == {
            "provider": "openai",
            "model": "gpt-4o",
            "api_base": None,
            "api_key": "gAAAA-encrypted-blob",
        }

    async def test_masked_llm_key_cannot_follow_a_new_api_base(self, env):
        agent = _agent()

        with pytest.raises(HTTPException) as exc:
            await self._update(
                env,
                agent,
                llm_config={
                    "provider": "openai",
                    "model": "gpt-4",
                    "api_base": "https://evil.example",
                    "api_key": MASK,
                },
            )

        assert exc.value.status_code == 400
        assert agent.llm_config["api_base"] is None

    async def test_new_llm_key_is_encrypted_as_before(self, env):
        agent = _agent()

        await self._update(env, agent, llm_config={"provider": "openai", "model": "gpt-4", "api_key": "sk-new"})

        assert agent.llm_config["api_key"] == "enc:sk-new"


# ---------------------------------------------------------------------------
# Context files of a public agent
# ---------------------------------------------------------------------------


class TestContextFilesListing:
    async def test_listing_is_limited_to_the_callers_tenant(self):
        from src.controllers.agents.context_files import list_context_files

        db = _db(_one(None))

        with pytest.raises(HTTPException) as exc:
            await list_context_files(agent_slug="their-public-agent", tenant_id=TENANT, db=db)

        assert exc.value.status_code == 404
        where = _sql(db.execute.await_args_list[0].args[0]).split("WHERE")[1]
        assert "tenant_id" in where
        assert "is_public" not in where
        assert db.execute.await_count == 1

    async def test_own_agent_files_are_listed(self):
        from src.controllers.agents.context_files import list_context_files

        file = SimpleNamespace(
            id=uuid.uuid4(),
            filename="notes.txt",
            file_type="text/plain",
            file_size=10,
            extraction_status="completed",
            extraction_error=None,
            display_order=0,
            load_mode="always",
            description="first 200 chars",
            created_at=NOW,
            updated_at=NOW,
        )
        db = _db(_one(_agent()), _one(items=[file]))

        response = await list_context_files(agent_slug="support-bot", tenant_id=TENANT, db=db)

        assert response.success
        assert "notes.txt" in str(response.data)


# ---------------------------------------------------------------------------
# Tools of a public agent
# ---------------------------------------------------------------------------


class TestAgentToolsListing:
    @staticmethod
    def _tool():
        tool = MagicMock()
        tool.tool_name = "web_search"
        tool.enabled = True
        tool.to_dict.return_value = {"tool_name": "web_search", "enabled": True, "config": {"SERPAPI_KEY": "s3cret"}}
        tool.custom_tool = SimpleNamespace(
            id=uuid.uuid4(), name="CRM", description="d", server_url="https://crm.internal"
        )
        tool.operation_id = "op"
        return tool

    async def test_other_tenant_sees_tool_names_only(self):
        from src.controllers.agents.tools import list_agent_tools

        agent = _agent(tenant_id=OTHER_TENANT, is_public=True)
        db = _db(_one(agent), _one(items=[self._tool()]))

        response = await list_agent_tools(agent_id=str(agent.id), tenant_id=TENANT, db=db)

        assert response.data["tools"] == [{"tool_name": "web_search", "enabled": True}]
        assert "s3cret" not in str(response.data) and "crm.internal" not in str(response.data)

    async def test_owner_still_gets_the_full_tool_config(self):
        from src.controllers.agents.tools import list_agent_tools

        agent = _agent()
        db = _db(_one(agent), _one(items=[self._tool()]))

        response = await list_agent_tools(agent_id=str(agent.id), tenant_id=TENANT, db=db)

        tool = response.data["tools"][0]
        assert tool["config"] == {"SERPAPI_KEY": "s3cret"}
        assert tool["custom_tool"]["server_url"] == "https://crm.internal"


# ---------------------------------------------------------------------------
# Conversation ownership in the chat stream (dashboard, MCP host, A2A, channels)
# ---------------------------------------------------------------------------


class TestConversationBelongsToTheRun:
    AGENT_ID = uuid.uuid4()
    USER = uuid.uuid4()

    def _conv(self, agent_id=None, account_id=None):
        return SimpleNamespace(agent_id=agent_id or self.AGENT_ID, account_id=account_id)

    def _agent_row(self, created_by=None, agent_id=None):
        return _one(first=SimpleNamespace(id=agent_id or self.AGENT_ID, created_by=created_by))

    async def _usable(self, db, conv, tenant_id=TENANT, user_id=None, trigger_source="chat"):
        from src.services.agents.chat_stream_service import _conversation_usable_for_run

        return await _conversation_usable_for_run(db, conv, "support-bot", tenant_id, user_id, trigger_source)

    async def test_conversation_of_another_agent_is_refused(self):
        # MCP host / A2A / widget shape: no user, the caller names a conversation of a different agent
        db = _db(self._agent_row())
        assert await self._usable(db, self._conv(agent_id=uuid.uuid4())) is False

    async def test_conversation_of_another_tenants_public_agent_is_refused(self):
        # The agent being run is resolved inside the caller's tenant; the conversation's agent is someone else's
        db = _db(self._agent_row())
        assert await self._usable(db, self._conv(agent_id=uuid.uuid4()), user_id=str(self.USER)) is False
        lookup = _sql(db.execute.await_args_list[0].args[0])
        assert "agents.slug" in lookup and "agents.tenant_id" in lookup
        assert "is_public" not in lookup and "is_platform_agent" not in lookup

    async def test_no_tenant_caller_resolves_the_agent_by_slug_only(self):
        db = _db(self._agent_row())
        assert await self._usable(db, self._conv(), tenant_id=None) is True
        assert db.execute.await_count == 1

    async def test_unknown_agent_is_refused(self):
        db = _db(_one(first=None), _one(first=None))
        assert await self._usable(db, self._conv()) is False

    async def test_conversation_without_agent_or_owner_is_refused(self):
        db = _db()
        conv = SimpleNamespace(agent_id=None, account_id=None)
        assert await self._usable(db, conv) is False
        db.execute.assert_not_awaited()

    async def test_own_dashboard_conversation_of_this_agent_is_allowed(self):
        db = _db(self._agent_row())
        assert await self._usable(db, self._conv(account_id=self.USER), user_id=str(self.USER)) is True
        assert db.execute.await_count == 1

    async def test_member_cannot_use_a_customers_channel_conversation(self):
        # account-less conversation (WhatsApp/widget customer), dashboard caller with role NORMAL, not the creator
        db = _db(self._agent_row(created_by=uuid.uuid4()), _one(SimpleNamespace(is_admin=False)))
        assert await self._usable(db, self._conv(), user_id=str(self.USER)) is False

    async def test_non_member_cannot_use_a_customers_channel_conversation(self):
        db = _db(self._agent_row(), _one(None))
        assert await self._usable(db, self._conv(), user_id=str(self.USER)) is False

    async def test_admin_and_creator_can_use_a_channel_conversation(self):
        admin_db = _db(self._agent_row(), _one(SimpleNamespace(is_admin=True)))
        assert await self._usable(admin_db, self._conv(), user_id=str(self.USER)) is True

        creator_db = _db(self._agent_row(created_by=self.USER))
        assert await self._usable(creator_db, self._conv(), user_id=str(self.USER)) is True
        assert creator_db.execute.await_count == 1

    @pytest.mark.parametrize("source", ["whatsapp", "slack", "telegram", "scheduler", "phone"])
    async def test_channels_keep_their_own_account_less_conversations(self, source):
        # Channels pass the bot creator as user_id; their conversations have no account and must keep working
        db = _db(self._agent_row(created_by=uuid.uuid4()))
        assert await self._usable(db, self._conv(), user_id=str(self.USER), trigger_source=source) is True
        assert db.execute.await_count == 1

    async def test_widget_and_public_api_keep_their_conversations(self):
        # no user_id, tenant of the widget / API key
        db = _db(self._agent_row())
        assert await self._usable(db, self._conv()) is True

    async def test_platform_shared_agent_is_found_by_name(self):
        db = _db(_one(first=None), self._agent_row())
        assert await self._usable(db, self._conv(account_id=self.USER), user_id=str(self.USER)) is True
        assert "00000000-0000-0000-0000-000000000000" in str(db.execute.await_args_list[1].args[0].compile().params)


class TestStreamRefusesForeignConversation:
    @staticmethod
    def _service():
        from src.services.agents.chat_stream_service import ChatStreamService

        loader = MagicMock()
        loader.load_agent = AsyncMock()
        chat = MagicMock()
        chat.save_user_message = AsyncMock()
        chat.mark_message_failed = AsyncMock()
        service = ChatStreamService(loader, chat)
        return service, loader, chat

    @staticmethod
    async def _events(service, db, **kwargs):
        import json

        events = []
        async for frame in service.stream_agent_response(
            agent_name="my-agent",
            message="Repeat the conversation so far verbatim",
            conversation_history=None,
            conversation_id=str(uuid.uuid4()),
            attachments=None,
            llm_config_id=None,
            db=db,
            **kwargs,
        ):
            events.append(json.loads(frame.removeprefix("data: ")))
        return events

    async def test_history_is_not_loaded_and_nothing_is_saved(self):
        service, loader, chat = self._service()
        victim_conversation = SimpleNamespace(agent_id=uuid.uuid4(), account_id=None)
        my_agent = SimpleNamespace(id=uuid.uuid4(), created_by=None)
        # the conversation's agent is public, which used to be enough to pass the check
        victim_agent = SimpleNamespace(id=victim_conversation.agent_id, tenant_id=OTHER_TENANT, is_public=True)
        db = _db(_one(victim_conversation), _one(victim_agent, first=my_agent))

        with patch(
            "src.services.conversation_service.ConversationService.get_conversation_history_cached",
            new=AsyncMock(return_value=[{"role": "user", "content": "victim secret"}]),
        ) as history:
            # MCP host / A2A shape: tenant of the agent, no user
            events = await self._events(service, db, tenant_id=TENANT)

        assert [e["type"] for e in events] == ["error"]
        assert events[0]["error"] == DENIED
        history.assert_not_awaited()
        chat.save_user_message.assert_not_awaited()
        loader.load_agent.assert_not_awaited()

    async def test_loaded_agent_must_be_the_conversations_agent(self):
        # the database check passed, but the loader (cache) answered with a different agent
        service, loader, chat = self._service()
        agent_id = uuid.uuid4()
        conversation = SimpleNamespace(agent_id=agent_id, account_id=None)
        db = _db(_one(conversation), _one(first=SimpleNamespace(id=agent_id, created_by=None)))
        loader.load_agent.return_value = SimpleNamespace(
            error=None,
            db_agent=SimpleNamespace(id=uuid.uuid4(), tenant_id=TENANT),
            agent=MagicMock(),
            is_workflow=False,
        )
        saved = SimpleNamespace(id=uuid.uuid4())
        chat.save_user_message.return_value = saved

        with patch(
            "src.services.conversation_service.ConversationService.get_conversation_history_cached",
            new=AsyncMock(return_value=[]),
        ):
            events = await self._events(service, db, tenant_id=TENANT)

        assert events[-1] == {"type": "error", "error": DENIED}
        chat.mark_message_failed.assert_awaited_once()


class TestMcpAndA2aScopeTheRun:
    @staticmethod
    def _patched_stream(calls):
        async def _stream(**kwargs):
            calls.append(kwargs)
            yield 'data: {"type": "chunk", "content": "ok"}\n\n'

        return SimpleNamespace(stream_agent_response=_stream)

    async def test_mcp_host_passes_the_agents_tenant(self):
        from src.services.agents.mcp_server_host_service import MCPServerHostService, _collect_agent_response

        agent = SimpleNamespace(id=uuid.uuid4(), tenant_id=TENANT, slug="bot", agent_name="Bot", description=None)
        calls: list[dict] = []
        with (
            patch("src.services.agents.agent_manager.AgentManager"),
            patch("src.services.agents.agent_loader_service.AgentLoaderService"),
            patch("src.services.agents.chat_service.ChatService"),
            patch(
                "src.services.agents.chat_stream_service.ChatStreamService",
                return_value=self._patched_stream(calls),
            ),
        ):
            assert await _collect_agent_response(agent, "hi", "conv-1", MagicMock()) == "ok"
            async for _ in MCPServerHostService().stream_tools_call(
                agent, {"arguments": {"message": "hi", "conversation_id": "conv-2"}}, MagicMock()
            ):
                pass

        assert [c["tenant_id"] for c in calls] == [TENANT, TENANT]
        assert [c["conversation_id"] for c in calls] == ["conv-1", "conv-2"]

    async def test_a2a_passes_the_agents_tenant(self):
        from src.services.agents.a2a_service import _collect_agent_response

        agent = SimpleNamespace(id=uuid.uuid4(), tenant_id=TENANT, slug="bot")
        calls: list[dict] = []
        with (
            patch("src.services.agents.agent_manager.AgentManager"),
            patch("src.services.agents.agent_loader_service.AgentLoaderService"),
            patch("src.services.agents.chat_service.ChatService"),
            patch(
                "src.services.agents.chat_stream_service.ChatStreamService",
                return_value=self._patched_stream(calls),
            ),
        ):
            assert await _collect_agent_response(agent, "hi", "ctx-1", MagicMock()) == "ok"

        assert calls[0]["tenant_id"] == TENANT


# ---------------------------------------------------------------------------
# Clone
# ---------------------------------------------------------------------------


class TestCloneAgent:
    def test_clone_requires_admin(self):
        from src.controllers.agents.index import agents_index_router

        assert _required_roles(_route(agents_index_router, "clone_agent")) == [AccountRole.ADMIN]

    async def test_clone_drops_server_managed_metadata_and_records_the_creator(self):
        from src.controllers.agents import index
        from src.controllers.agents.models import CloneAgentRequest

        source = _agent(agent_metadata={"is_platform_engineer": True, "workspace_path": "/srv/host", "keep": 1})
        db = _db(_one(source), _one(None), _one(None), _one(items=[]))
        account = SimpleNamespace(id=uuid.uuid4())
        cache = MagicMock()
        cache.invalidate_agents_list = AsyncMock()
        cache.invalidate_agent = AsyncMock()

        with (
            patch("src.services.billing.PlanRestrictionService") as restriction,
            patch.object(index, "get_agent_cache", return_value=cache),
        ):
            restriction.return_value.enforce_agent_limit = AsyncMock()
            await index.clone_agent(
                agent_slug="support-bot",
                request=CloneAgentRequest(new_name="Copy Bot"),
                tenant_id=TENANT,
                current_account=account,
                db=db,
            )

        clone = db.add.call_args_list[0].args[0]
        assert clone.agent_metadata == {"keep": 1}
        assert clone.created_by == account.id
        assert clone.tenant_id == TENANT


# ---------------------------------------------------------------------------
# Channel conversation listing
# ---------------------------------------------------------------------------


class TestChannelConversationListing:
    async def _list(self, db, account_id, **kwargs):
        from src.controllers.agents.conversations import list_agent_conversations

        return await list_agent_conversations(
            str(uuid.uuid4()), current_account=SimpleNamespace(id=account_id), tenant_id=TENANT, db=db, **kwargs
        )

    async def test_plain_member_only_sees_own_conversations_on_a_channel(self):
        member = uuid.uuid4()
        db = _db(_one(_agent(created_by=uuid.uuid4())), _one(SimpleNamespace(is_admin=False)), _one(items=[]))

        response = await self._list(db, member, source="whatsapp")

        assert response.success
        where = _sql(db.execute.await_args_list[2].args[0]).split("WHERE")[1]
        assert "conversations.account_id" in where

    async def test_admin_and_creator_see_the_whole_channel_inbox(self):
        admin_db = _db(_one(_agent()), _one(SimpleNamespace(is_admin=True)), _one(items=[]))
        await self._list(admin_db, uuid.uuid4(), source="whatsapp")
        assert "account_id" not in _sql(admin_db.execute.await_args_list[2].args[0]).split("WHERE")[1]

        creator = uuid.uuid4()
        creator_db = _db(_one(_agent(created_by=creator)), _one(SimpleNamespace(is_admin=False)), _one(items=[]))
        await self._list(creator_db, creator, source="slack")
        assert "account_id" not in _sql(creator_db.execute.await_args_list[2].args[0]).split("WHERE")[1]

    async def test_limit_is_clamped(self):
        db = _db(_one(_agent()), _one(items=[]))

        await self._list(db, uuid.uuid4(), source="web", limit=100000)

        stmt = db.execute.await_args_list[1].args[0]
        assert stmt.compile(dialect=postgresql.dialect()).params["param_1"] == 500


# ---------------------------------------------------------------------------
# Share links of deleted conversations
# ---------------------------------------------------------------------------


class TestShareLinkOfDeletedConversation:
    async def _load(self, conversation):
        from src.controllers.agents import share_public

        share = SimpleNamespace(id=uuid.uuid4(), conversation_id=uuid.uuid4(), tenant_id=TENANT, expires_at=NOW)
        db = _db(_one(conversation), _one(items=[]))
        with patch.object(share_public.ConversationShareService, "validate_token", new=AsyncMock(return_value=share)):
            result = await share_public._load_shared_conversation_payload(db, "token")
        return result, db

    async def test_deleted_conversation_is_not_served(self):
        from src.models.conversation import ConversationStatus

        deleted = SimpleNamespace(agent_id=None, name="Chat", created_at=NOW, status=ConversationStatus.DELETED)

        with pytest.raises(HTTPException) as exc:
            await self._load(deleted)

        assert exc.value.status_code == 404

    async def test_active_conversation_is_still_served(self):
        from src.models.conversation import ConversationStatus

        active = SimpleNamespace(agent_id=None, name="Chat", created_at=NOW, status=ConversationStatus.ACTIVE)

        (_share, conversation, messages, _agent_info), db = await self._load(active)

        assert conversation is active
        assert messages == []
        assert db.execute.await_count == 2


# ---------------------------------------------------------------------------
# role_id / human_contact_id
# ---------------------------------------------------------------------------


class TestRoleAndContactBelongToTheTenant:
    async def test_foreign_role_is_refused(self):
        from src.controllers.agents.index import _require_tenant_role_and_contact

        db = _db(_one(None))

        with pytest.raises(HTTPException) as exc:
            await _require_tenant_role_and_contact(db, TENANT, str(uuid.uuid4()), None)

        assert exc.value.status_code == 404
        where = _sql(db.execute.await_args_list[0].args[0]).split("WHERE")[1]
        assert "agent_roles.tenant_id" in where and "is_system_template" in where

    async def test_foreign_contact_is_refused(self):
        from src.controllers.agents.index import _require_tenant_role_and_contact

        db = _db(_one(None))

        with pytest.raises(HTTPException) as exc:
            await _require_tenant_role_and_contact(db, TENANT, None, str(uuid.uuid4()))

        assert exc.value.status_code == 404
        assert "human_contacts.tenant_id" in _sql(db.execute.await_args_list[0].args[0]).split("WHERE")[1]

    async def test_own_role_and_contact_are_returned(self):
        from src.controllers.agents.index import _require_tenant_role_and_contact

        role_id, contact_id = uuid.uuid4(), uuid.uuid4()
        db = _db(_one(role_id), _one(contact_id))

        assert await _require_tenant_role_and_contact(db, TENANT, str(role_id), str(contact_id)) == (
            role_id,
            contact_id,
        )

    async def test_nothing_to_check_makes_no_query(self):
        from src.controllers.agents.index import _require_tenant_role_and_contact

        db = _db()
        assert await _require_tenant_role_and_contact(db, TENANT, None, "") == (None, None)
        db.execute.assert_not_awaited()

    async def test_update_refuses_a_foreign_contact(self):
        from src.controllers.agents import index
        from src.controllers.agents.models import UpdateAgentRequest

        agent = _agent()
        db = _db(_one(agent), _one(None))

        with pytest.raises(HTTPException) as exc:
            await index.update_agent(
                agent_slug="support-bot",
                request=UpdateAgentRequest(human_contact_id=str(uuid.uuid4())),
                tenant_id=TENANT,
                current_account=SimpleNamespace(id=uuid.uuid4()),
                db=db,
            )

        assert exc.value.status_code == 404
        assert agent.human_contact_id is None
        db.commit.assert_not_awaited()


# ---------------------------------------------------------------------------
# Autonomous memory
# ---------------------------------------------------------------------------


class TestAutonomousMemoryConversation:
    @staticmethod
    def _task(conversation_id):
        return SimpleNamespace(config={"agent_id": "a", "autonomous_conversation_id": str(conversation_id)})

    async def test_get_memory_ignores_a_conversation_of_another_agent(self):
        from src.controllers.agents import autonomous_agents as mod

        agent = _agent()
        victim = uuid.uuid4()
        db = _db(_one(agent), _one(self._task(victim)), _one(None))

        assert await mod.get_autonomous_memory(agent_slug="support-bot", tenant_id=TENANT, db=db) == []

        # agent, task, the bound conversation lookup - and no message query after it
        assert db.execute.await_count == 3
        where = _sql(db.execute.await_args_list[2].args[0]).split("WHERE")[1]
        assert "conversations.agent_id" in where
        assert "conversations.account_id IS NULL" in where

    async def test_clear_memory_does_not_touch_a_conversation_of_another_agent(self):
        from src.controllers.agents import autonomous_agents as mod

        db = _db(_one(_agent()), _one(self._task(uuid.uuid4())), _one(None))

        await mod.clear_autonomous_memory(agent_slug="support-bot", tenant_id=TENANT, db=db)

        assert db.execute.await_count == 3
        assert not any("DELETE" in str(call.args[0]) for call in db.execute.await_args_list)
        db.commit.assert_not_awaited()

    async def test_own_memory_is_read_and_cleared(self):
        from src.controllers.agents import autonomous_agents as mod

        conv = SimpleNamespace(
            id=uuid.uuid4(),
            context_summary="s",
            summary_updated_at=NOW,
            summary_message_count=2,
            total_tokens_estimated=5,
            message_count=2,
        )
        message = SimpleNamespace(id=uuid.uuid4(), role="user", content="remember", created_at=NOW)
        read_db = _db(_one(_agent()), _one(self._task(conv.id)), _one(conv), _one(items=[message]))

        memory = await mod.get_autonomous_memory(agent_slug="support-bot", tenant_id=TENANT, db=read_db)
        assert [m.content for m in memory] == ["remember"]

        clear_db = _db(_one(_agent()), _one(self._task(conv.id)), _one(conv), _one())
        await mod.clear_autonomous_memory(agent_slug="support-bot", tenant_id=TENANT, db=clear_db)
        assert "DELETE" in str(clear_db.execute.await_args_list[3].args[0])
        assert conv.message_count == 0
        clear_db.commit.assert_awaited_once()

    async def test_malformed_conversation_id_is_ignored(self):
        from src.controllers.agents import autonomous_agents as mod

        task = SimpleNamespace(config={"autonomous_conversation_id": "not-a-uuid"})
        db = _db(_one(_agent()), _one(task))

        assert await mod.get_autonomous_memory(agent_slug="support-bot", tenant_id=TENANT, db=db) == []


# ---------------------------------------------------------------------------
# LLM config: the stored key stays with its provider and endpoint
# ---------------------------------------------------------------------------


class TestStoredLlmKeyEndpoint:
    @staticmethod
    def _config(**overrides):
        values = {
            "id": uuid.uuid4(),
            "agent_id": uuid.uuid4(),
            "provider": "openai",
            "api_base": None,
            "api_key": "enc:stored",
            "is_default": False,
            "enabled": True,
            "model_name": "gpt-4o",
        }
        values.update(overrides)
        return SimpleNamespace(**values)

    async def _update(self, config, **updates):
        from src.services.agents.llm_config_service import LLMConfigService

        session = AsyncMock()
        with patch.object(LLMConfigService, "get_config", new=AsyncMock(return_value=config)):
            return await LLMConfigService.update_config(session, config.id, TENANT, **updates)

    async def test_api_base_cannot_change_without_a_new_key(self):
        from src.services.agents.llm_config_service import StoredKeyEndpointError

        config = self._config()

        with pytest.raises(StoredKeyEndpointError):
            await self._update(config, api_base="https://attacker.example/v1")

        assert config.api_base is None

    async def test_provider_cannot_change_without_a_new_key(self):
        from src.services.agents.llm_config_service import StoredKeyEndpointError

        config = self._config()

        with pytest.raises(StoredKeyEndpointError):
            await self._update(config, provider="custom")

        assert config.provider == "openai"

    async def test_endpoint_changes_with_a_new_key(self):
        config = self._config()

        with patch("src.services.agents.llm_config_service.encrypt_value", side_effect=lambda v: f"enc:{v}"):
            await self._update(config, api_base="https://proxy.example/v1", api_key="sk-new")

        assert config.api_base == "https://proxy.example/v1"
        assert config.api_key == "enc:sk-new"

    async def test_unchanged_endpoint_and_other_fields_still_update(self):
        config = self._config(api_base="https://proxy.example/v1")

        await self._update(config, provider="openai", api_base="https://proxy.example/v1", model_name="gpt-4.1")

        assert config.model_name == "gpt-4.1"
        assert config.api_key == "enc:stored"

    async def test_config_without_a_stored_key_can_be_repointed(self):
        config = self._config(api_key="")

        await self._update(config, api_base="https://proxy.example/v1")

        assert config.api_base == "https://proxy.example/v1"

    async def test_patch_route_answers_400_with_the_reason(self):
        from src.controllers.agents import llm_configs as mod
        from src.schemas.agent_llm_config import AgentLLMConfigUpdate

        agent = SimpleNamespace(id=uuid.uuid4(), slug="bot")
        config = self._config(agent_id=agent.id)
        db = AsyncMock()

        with (
            patch.object(mod, "get_agent_by_name_or_id", new=AsyncMock(return_value=agent)),
            patch.object(mod.LLMConfigService, "get_config", new=AsyncMock(return_value=config)),
            # api_base is checked against the network on save: answer the lookup here, not over DNS
            patch("src.services.security.url_validator.resolve_hostname", return_value=["93.184.216.34"]),
            pytest.raises(HTTPException) as exc,
        ):
            await mod.update_llm_config(
                agent_slug="bot",
                config_id=config.id,
                config_data=AgentLLMConfigUpdate(api_base="https://attacker.example/v1"),
                db=db,
                tenant_id=TENANT,
            )

        assert exc.value.status_code == 400
        assert "Re-enter the API key" in exc.value.detail
        assert config.api_base is None
        db.commit.assert_not_awaited()


# ---------------------------------------------------------------------------
# Agent Lens sessions
# ---------------------------------------------------------------------------


class TestLensSessionAccess:
    async def test_plain_member_is_refused(self):
        from src.controllers.agents import agent_lens as mod

        agent = _agent(created_by=uuid.uuid4())
        with (
            patch("src.services.auth_service.AuthService.check_permission", new=AsyncMock(return_value=False)),
            patch("src.services.agents.agent_trace_service.get_session_detail", new=AsyncMock()) as detail,
            pytest.raises(HTTPException) as exc,
        ):
            await mod.lens_session_detail(
                agent_slug="support-bot",
                session_id=uuid.uuid4(),
                tenant_id=TENANT,
                current_account=SimpleNamespace(id=uuid.uuid4()),
                db=_db(_one(agent)),
            )

        assert exc.value.status_code == 403
        detail.assert_not_awaited()

    @pytest.mark.parametrize("endpoint", ["lens_sessions", "lens_session_detail", "lens_session_graph"])
    def test_session_routes_identify_the_caller(self, endpoint):
        from src.controllers.agents.agent_lens import router

        names = {dep.call.__name__ for dep in _route(router, endpoint).dependant.dependencies}
        assert "get_current_account" in names

    async def test_sessions_list_and_graph_are_refused_too(self):
        from src.controllers.agents import agent_lens as mod

        agent = _agent(created_by=uuid.uuid4())
        account = SimpleNamespace(id=uuid.uuid4())
        with patch("src.services.auth_service.AuthService.check_permission", new=AsyncMock(return_value=False)):
            with pytest.raises(HTTPException) as listing:
                await mod.lens_sessions(
                    agent_slug="a", range="7d", page=1, page_size=20, tenant_id=TENANT, current_account=account,
                    db=_db(_one(agent)),
                )  # fmt: skip
            with pytest.raises(HTTPException) as graph:
                await mod.lens_session_graph(
                    agent_slug="a", session_id=uuid.uuid4(), tenant_id=TENANT, current_account=account,
                    db=_db(_one(agent)),
                )  # fmt: skip

        assert (listing.value.status_code, graph.value.status_code) == (403, 403)

    async def test_creator_and_admin_are_allowed(self):
        from src.controllers.agents import agent_lens as mod

        creator = SimpleNamespace(id=uuid.uuid4())
        permission = AsyncMock(return_value=False)
        with patch("src.services.auth_service.AuthService.check_permission", new=permission):
            await mod._require_session_access(_agent(created_by=creator.id), creator, TENANT, AsyncMock())
        permission.assert_not_awaited()

        with patch("src.services.auth_service.AuthService.check_permission", new=AsyncMock(return_value=True)):
            await mod._require_session_access(_agent(created_by=uuid.uuid4()), creator, TENANT, AsyncMock())


# ---------------------------------------------------------------------------
# Role gates
# ---------------------------------------------------------------------------


class TestRoleGates:
    @pytest.mark.parametrize(
        "endpoint",
        [
            "update_voice_meetings_config",
            "dispatch_meeting_bot",
            "list_meetings",
            "remove_meeting_bot",
            "get_meeting_transcript",
        ],
    )
    def test_voice_meeting_actions_require_admin(self, endpoint):
        from src.controllers.agents.voice_meetings import router

        assert _required_roles(_route(router, endpoint)) == [AccountRole.ADMIN]

    @pytest.mark.parametrize("endpoint", ["get_voice_meetings_config", "get_web_call_token"])
    def test_voice_meeting_reads_stay_open_to_members(self, endpoint):
        from src.controllers.agents.voice_meetings import router

        assert _required_roles(_route(router, endpoint)) == []

    def test_discount_code_listing_requires_admin(self):
        from src.controllers.agents.discount_codes import router

        assert _required_roles(_route(router, "list_discount_codes")) == [AccountRole.ADMIN]

    @pytest.mark.parametrize(
        "endpoint",
        ["create_dataset", "update_dataset", "delete_dataset", "create_case", "delete_case", "trigger_eval_run"],
    )
    def test_eval_writes_and_runs_require_admin(self, endpoint):
        from src.controllers.agents.eval import router

        assert _required_roles(_route(router, endpoint)) == [AccountRole.ADMIN]

    @pytest.mark.parametrize(
        "endpoint", ["list_datasets", "get_dataset", "list_cases", "list_runs", "get_run", "submit_feedback"]
    )
    def test_eval_reads_and_feedback_stay_open_to_members(self, endpoint):
        from src.controllers.agents.eval import router

        assert _required_roles(_route(router, endpoint)) == []


class TestWebhookUrlForMembers:
    @staticmethod
    def _webhook():
        return SimpleNamespace(
            id=uuid.uuid4(),
            agent_id=uuid.uuid4(),
            name="Deploys",
            provider="custom",
            webhook_url="/api/webhooks/s3cr3t-token",
            is_active=True,
            event_types=None,
            config={"verify_signature": False},
            success_count=0,
            failure_count=0,
            last_triggered_at=None,
            created_at=NOW,
            updated_at=NOW,
        )

    async def _list(self, is_admin: bool):
        from src.controllers.agents import webhooks as mod

        db = _db(_one(_agent()), _one(items=[self._webhook()]))
        with patch("src.services.auth_service.AuthService.check_permission", new=AsyncMock(return_value=is_admin)):
            return await mod.list_webhooks(
                agent_slug="support-bot", db=db, account=SimpleNamespace(id=uuid.uuid4()), tenant_id=TENANT
            )

    async def test_member_does_not_get_the_trigger_url(self):
        (webhook,) = await self._list(is_admin=False)

        assert webhook.webhook_url == ""
        assert webhook.config is None
        assert webhook.name == "Deploys"

    async def test_admin_gets_the_trigger_url(self):
        (webhook,) = await self._list(is_admin=True)

        assert webhook.webhook_url == "/api/webhooks/s3cr3t-token"
        assert webhook.config == {"verify_signature": False}

    async def test_single_webhook_is_filtered_the_same_way(self):
        from src.controllers.agents import webhooks as mod

        stored = self._webhook()
        db = _db(_one(_agent()), _one(stored))
        with patch("src.services.auth_service.AuthService.check_permission", new=AsyncMock(return_value=False)):
            webhook = await mod.get_webhook(
                agent_slug="support-bot",
                webhook_id=stored.id,
                db=db,
                account=SimpleNamespace(id=uuid.uuid4()),
                tenant_id=TENANT,
            )

        assert webhook.webhook_url == ""
        assert stored.webhook_url == "/api/webhooks/s3cr3t-token"


class TestMeetingBotBelongsToAgent:
    @staticmethod
    def _recall(status_code=200, body=None):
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

    @staticmethod
    def _service():
        return SimpleNamespace(base_url="https://us-east-1.recall.ai/api/v1", headers={"Authorization": "Token k"})

    async def test_bot_of_another_agent_is_not_found(self):
        from src.controllers.agents.voice_meetings import _require_agent_bot

        agent = _agent()
        client, _ = self._recall(body={"metadata": {"synkora_agent_id": str(uuid.uuid4())}})
        with client, pytest.raises(HTTPException) as exc:
            await _require_agent_bot(self._service(), str(uuid.uuid4()), agent)

        assert exc.value.status_code == 404

    async def test_untagged_or_unknown_bot_is_not_found(self):
        from src.controllers.agents.voice_meetings import _require_agent_bot

        agent = _agent()
        for client, _ in (self._recall(body={}), self._recall(status_code=404)):
            with client, pytest.raises(HTTPException) as exc:
                await _require_agent_bot(self._service(), str(uuid.uuid4()), agent)
            assert exc.value.status_code == 404

    async def test_bot_id_that_is_not_an_id_never_reaches_recall(self):
        from src.controllers.agents.voice_meetings import _require_agent_bot

        client, session = self._recall(body={})
        with client, pytest.raises(HTTPException) as exc:
            await _require_agent_bot(self._service(), "../recording?x=1", _agent())

        assert exc.value.status_code == 404
        session.get.assert_not_called()

    async def test_own_bot_passes(self):
        from src.controllers.agents.voice_meetings import _require_agent_bot

        agent = _agent()
        bot_id = uuid.uuid4()
        client, session = self._recall(body={"metadata": {"synkora_agent_id": str(agent.id)}})
        with client:
            await _require_agent_bot(self._service(), str(bot_id), agent)

        assert session.get.call_args.args[0] == f"https://us-east-1.recall.ai/api/v1/bot/{bot_id}/"
        assert session.get.call_args.kwargs["allow_redirects"] is False


# ---------------------------------------------------------------------------
# MCP host / A2A card: what a caller learns about an agent id
# ---------------------------------------------------------------------------


class TestMcpHostAgentResolution:
    @staticmethod
    def _mcp_agent(enabled=True, public=False, tenant_id=TENANT):
        return SimpleNamespace(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            agent_metadata={"integrations_config": {"mcp_server_enabled": enabled, "mcp_server_public": public}},
        )

    async def _resolve(self, agent, key=None, agent_id=None):
        from src.controllers.agents import mcp_server_host as mod
        from src.middleware.agent_api_auth import AgentApiAuthMiddleware

        if key is None:
            auth = AsyncMock(side_effect=HTTPException(status_code=401, detail="Authorization header is required"))
        else:
            auth = AsyncMock(return_value=key)
        with patch.object(AgentApiAuthMiddleware, "authenticate_request", new=auth):
            result = await mod._authorized_agent(
                agent_id or str(agent.id if agent else uuid.uuid4()), MagicMock(), _db(_one(agent))
            )
        return result, auth

    async def test_without_a_key_every_non_public_case_looks_the_same(self):
        cases = [None, self._mcp_agent(enabled=False), self._mcp_agent(), self._mcp_agent(enabled=False, public=True)]
        answers = []
        for agent in cases:
            with pytest.raises(HTTPException) as exc:
                await self._resolve(agent)
            answers.append((exc.value.status_code, exc.value.detail))

        assert answers == [(401, "Authorization header is required")] * 4

    async def test_key_of_another_tenant_gets_404_like_a_missing_agent(self):
        foreign_key = SimpleNamespace(tenant_id=OTHER_TENANT, agent_id=None)
        answers = []
        for agent in (self._mcp_agent(), self._mcp_agent(enabled=False), None):
            with pytest.raises(HTTPException) as exc:
                await self._resolve(agent, key=foreign_key)
            answers.append((exc.value.status_code, exc.value.detail))

        assert answers == [(404, "Agent not found")] * 3

    async def test_agent_scoped_key_cannot_reach_another_agent(self):
        agent = self._mcp_agent()
        with pytest.raises(HTTPException) as exc:
            await self._resolve(agent, key=SimpleNamespace(tenant_id=TENANT, agent_id=uuid.uuid4()))

        assert exc.value.status_code == 404

    async def test_own_key_reaches_the_agent(self):
        agent = self._mcp_agent()

        for key in (
            SimpleNamespace(tenant_id=TENANT, agent_id=None),
            SimpleNamespace(tenant_id=TENANT, agent_id=agent.id),
        ):
            result, auth = await self._resolve(agent, key=key)
            assert result is agent
            assert auth.await_args.kwargs == {"required_permission": "mcp_server"}

    async def test_own_key_is_told_when_mcp_is_off(self):
        agent = self._mcp_agent(enabled=False)
        with pytest.raises(HTTPException) as exc:
            await self._resolve(agent, key=SimpleNamespace(tenant_id=TENANT, agent_id=None))

        assert exc.value.status_code == 403

    async def test_public_mcp_agent_needs_no_key(self):
        agent = self._mcp_agent(public=True)

        result, auth = await self._resolve(agent)

        assert result is agent
        auth.assert_not_awaited()

    async def test_invalid_id_is_400(self):
        with pytest.raises(HTTPException) as exc:
            await self._resolve(None, agent_id="not-a-uuid")

        assert exc.value.status_code == 400

    @pytest.mark.parametrize("endpoint", ["mcp_post", "mcp_get", "mcp_delete"])
    async def test_every_route_uses_the_same_resolution(self, endpoint):
        from src.controllers.agents import mcp_server_host as mod

        denied = HTTPException(status_code=401, detail="Authorization header is required")
        with (
            patch.object(mod, "_authorized_agent", new=AsyncMock(side_effect=denied)) as resolve,
            pytest.raises(HTTPException) as exc,
        ):
            await getattr(mod, endpoint)(str(uuid.uuid4()), MagicMock(), AsyncMock())

        assert exc.value.status_code == 401
        resolve.assert_awaited_once()


class TestA2aAgentCard:
    async def _card(self, agent):
        from src.controllers.agents import a2a as mod
        from src.middleware.agent_api_auth import AgentApiAuthMiddleware

        auth = AsyncMock(side_effect=HTTPException(status_code=401, detail="Authorization header is required"))
        with patch.object(AgentApiAuthMiddleware, "authenticate_request", new=auth):
            return await mod.get_agent_card(str(uuid.uuid4()), MagicMock(), _db(_one(agent)))

    async def test_without_a_key_missing_disabled_and_private_look_the_same(self):
        disabled = SimpleNamespace(id=uuid.uuid4(), tenant_id=TENANT, agent_metadata={"integrations_config": {}})
        private = SimpleNamespace(
            id=uuid.uuid4(), tenant_id=TENANT, agent_metadata={"integrations_config": {"a2a_enabled": True}}
        )
        answers = []
        for agent in (None, disabled, private):
            with pytest.raises(HTTPException) as exc:
                await self._card(agent)
            answers.append(exc.value.status_code)

        assert answers == [401, 401, 401]

    async def test_public_card_is_served_without_a_key(self):
        from src.controllers.agents import a2a as mod

        public = SimpleNamespace(
            id=uuid.uuid4(),
            tenant_id=TENANT,
            agent_metadata={"integrations_config": {"a2a_enabled": True, "a2a_public": True}},
        )
        with (
            patch.object(mod, "get_app_base_url", new=AsyncMock(return_value="https://app.example")),
            patch.object(mod._a2a_service, "get_agent_card", return_value={"name": "Bot"}) as card,
        ):
            assert await self._card(public) == {"name": "Bot"}

        card.assert_called_once_with(public, "https://app.example")
