"""Additional unit tests for src/services/agents/chat_stream_service.py helper methods (all I/O mocked)."""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents import chat_stream_service as mod
from src.services.agents.chat_stream_service import ChatStreamService, StreamState, _QuotaRun

TENANT_ID = uuid.uuid4()
AGENT_ID = uuid.uuid4()
KB_ID = uuid.uuid4()


def _payload(event: str) -> dict:
    assert event.startswith("data: ")
    return json.loads(event[len("data: ") :])


def _session_factory(session):
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=session)
    cm.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=cm)


def _scalars(items):
    res = MagicMock()
    res.scalars.return_value.all.return_value = items
    return res


def _sanitizer():
    sanitizer = MagicMock()
    sanitizer.sanitize.side_effect = lambda text, context=None: SimpleNamespace(
        sanitized_content=text, detections=[], action_taken="none"
    )
    return sanitizer


@pytest.fixture
def registry():
    registry = MagicMock()
    registry.load_agent_mcp_tools = AsyncMock(return_value=[])
    registry.load_agent_custom_tools = AsyncMock(return_value=None)
    registry.list_tools.return_value = [{"name": "tool1"}, {"name": "tool2"}, {"name": "other"}]
    return registry


@pytest.fixture
def service(registry):
    return ChatStreamService(MagicMock(), MagicMock(), tool_registry=registry, output_sanitizer=_sanitizer())


def _db_agent(**kw):
    defaults = {
        "id": AGENT_ID,
        "tenant_id": TENANT_ID,
        "agent_name": "Helper",
        "slug": "helper",
        "agent_metadata": {},
        "email_template_id": None,
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


class TestModuleHelpers:
    def test_non_events_do_not_deliver_a_reply(self):
        assert mod._delivers_reply(None) is False
        assert mod._delivers_reply({"type": "chunk"}) is False
        assert mod._delivers_reply("not an sse event") is False

    def test_credit_deduction_is_queued_with_run_reference(self):
        run = _QuotaRun(
            tenant_id=TENANT_ID, agent_id=AGENT_ID, agent_name="Helper", model_name="gpt-4o", run_ref="run-1"
        )
        with patch.object(mod, "deduct_credits_async") as task:
            mod._queue_run_credit_deduction(run)
        kwargs = task.delay.call_args.kwargs
        assert kwargs["tenant_id"] == str(TENANT_ID)
        assert kwargs["agent_id"] == str(AGENT_ID)
        assert kwargs["user_id"] is None
        assert kwargs["metadata"]["run_id"] == "run-1"
        assert kwargs["metadata"]["model"] == "gpt-4o"

    def test_credit_deduction_queue_failure_is_swallowed(self):
        run = _QuotaRun(tenant_id=TENANT_ID, agent_id=AGENT_ID, model_name="gpt-4o", run_ref="run-1")
        with patch.object(mod, "deduct_credits_async") as task:
            task.delay.side_effect = RuntimeError("broker down")
            assert mod._queue_run_credit_deduction(run) is None
        task.delay.assert_called_once()

    async def test_billing_refusal_skipped_without_tenant(self):
        assert await mod._billing_refusal(None, "gpt-4o", None) is None

    async def test_billing_refusal_returns_validation_error(self):
        session = MagicMock()
        billing = MagicMock()
        billing.validate_chat_request = AsyncMock(
            return_value=SimpleNamespace(is_valid=False, error="No credits", credit_hold_id=None)
        )
        with (
            patch.object(mod.settings, "chat_billing_precheck_all_channels", True, create=True),
            patch.object(mod, "get_async_read_session_factory", return_value=_session_factory(session)),
            patch("src.services.billing.chat_billing_service.ChatBillingService", return_value=billing) as cls,
        ):
            assert await mod._billing_refusal(TENANT_ID, "gpt-4o", "widget") == "No credits"
            billing.validate_chat_request.return_value = SimpleNamespace(is_valid=True, error=None, credit_hold_id=None)
            assert await mod._billing_refusal(TENANT_ID, "gpt-4o", "widget") is None
        cls.assert_called_with(session)
        kwargs = billing.validate_chat_request.await_args.kwargs
        assert {k: kwargs[k] for k in ("tenant_id", "model_name", "conversation_id", "quota_pool")} == {
            "tenant_id": TENANT_ID,
            "model_name": "gpt-4o",
            "conversation_id": None,
            "quota_pool": "widget",
        }
        # A run that will be charged reserves its credits under a hold id
        assert kwargs["hold_id"] and kwargs["count_holds"] is True

    async def test_billing_precheck_failure_refuses_chat(self):
        with (
            patch.object(mod.settings, "chat_billing_precheck_all_channels", True, create=True),
            patch.object(mod, "get_async_read_session_factory", side_effect=RuntimeError("db down")),
        ):
            refusal = await mod._billing_refusal(TENANT_ID, "gpt-4o", None)
        assert refusal.error_code.value == "BILLING_UNAVAILABLE"

    async def test_chat_paused_lookup(self):
        session = MagicMock()
        session.scalar = AsyncMock(return_value=True)
        assert await mod._chat_paused(None) is False
        with patch.object(mod, "get_async_read_session_factory", return_value=_session_factory(session)):
            assert await mod._chat_paused(TENANT_ID) is True
            session.scalar.return_value = None
            assert await mod._chat_paused(TENANT_ID) is False


class TestQueueUrlCrawlTasks:
    def _akb(self, kb_id=KB_ID, with_kb=True):
        kb = SimpleNamespace(tenant_id=TENANT_ID) if with_kb else None
        return SimpleNamespace(knowledge_base_id=kb_id, knowledge_base=kb)

    async def test_no_urls(self, service):
        assert await service._queue_url_crawl_tasks("no links here", _db_agent(), [self._akb()]) == ""

    async def test_without_knowledge_base_lists_urls(self, service):
        notice = await service._queue_url_crawl_tasks(
            "see https://a.example/x and https://b.example and https://a.example/x", _db_agent(), []
        )
        assert notice.startswith("[System: The user's message contains these URLs.")
        assert notice.count("https://a.example/x") == 1
        assert "- https://b.example" in notice

    async def test_knowledge_base_without_id(self, service):
        assert await service._queue_url_crawl_tasks("https://a.example", _db_agent(), [self._akb(kb_id=None)]) == ""

    async def test_queues_crawl_into_existing_data_source(self, service):
        ds_id = uuid.uuid4()
        session = MagicMock()
        session.execute = AsyncMock(
            return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=SimpleNamespace(id=ds_id)))
        )
        with (
            patch("src.core.database.get_async_session_factory", return_value=_session_factory(session)),
            patch("src.tasks.kb_tasks.crawl_and_process_kb") as task,
        ):
            notice = await service._queue_url_crawl_tasks(
                "read https://a.example/docs and https://b.example", _db_agent(), [self._akb()]
            )
        assert task.delay.call_count == 2
        first = task.delay.call_args_list[0].kwargs
        assert first == {
            "data_source_id": ds_id,
            "tenant_id": str(TENANT_ID),
            "url": "https://a.example/docs",
            "max_pages": 50,
            "include_subpages": True,
        }
        assert f"knowledge base (id={KB_ID})" in notice
        assert "- https://a.example/docs\n- https://b.example" in notice
        session.add.assert_not_called()

    async def test_creates_web_data_source_when_missing(self, service):
        session = MagicMock()
        session.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=None)))
        session.commit = AsyncMock()
        session.refresh = AsyncMock()
        with (
            patch("src.core.database.get_async_session_factory", return_value=_session_factory(session)),
            patch("src.tasks.kb_tasks.crawl_and_process_kb") as task,
        ):
            notice = await service._queue_url_crawl_tasks("https://a.example", _db_agent(), [self._akb(with_kb=False)])
        created = session.add.call_args.args[0]
        assert created.knowledge_base_id == KB_ID
        assert created.name == "Web Crawl"
        assert created.tenant_id is None
        session.commit.assert_awaited_once()
        assert task.delay.call_args.kwargs["tenant_id"] == ""
        assert "https://a.example" in notice

    async def test_all_queue_failures_yield_no_notice(self, service):
        session = MagicMock()
        session.execute = AsyncMock(
            return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=SimpleNamespace(id=uuid.uuid4())))
        )
        with (
            patch("src.core.database.get_async_session_factory", return_value=_session_factory(session)),
            patch("src.tasks.kb_tasks.crawl_and_process_kb") as task,
        ):
            task.delay.side_effect = RuntimeError("broker down")
            assert await service._queue_url_crawl_tasks("https://a.example", _db_agent(), [self._akb()]) == ""
        task.delay.assert_called_once()

    async def test_database_failure_yields_no_notice(self, service):
        with patch("src.core.database.get_async_session_factory", side_effect=RuntimeError("db down")):
            assert await service._queue_url_crawl_tasks("https://a.example", _db_agent(), [self._akb()]) == ""


class TestLoadAgentResources:
    async def test_sub_agents_become_delegate_tools(self, service, registry):
        kb = SimpleNamespace(knowledge_base_id=KB_ID)
        tool = SimpleNamespace(tool_name="tool1")
        rels = [
            SimpleNamespace(
                sub_agent=SimpleNamespace(slug="Security Reviewer", agent_name="Sec", description="Audits")
            ),
            SimpleNamespace(sub_agent=None),
            SimpleNamespace(sub_agent=SimpleNamespace(slug=None, agent_name="writer", description=None)),
        ]
        db = MagicMock()
        db.execute = AsyncMock(side_effect=[_scalars([kb]), _scalars([tool]), _scalars(rels)])
        registry.load_agent_mcp_tools.return_value = ["mcp_search"]
        shared_state = {"k": "v"}
        spawn = AsyncMock(return_value={"success": True})
        # The four reads run together, each on a read-only session of its own (here they all resolve to ``db``).
        # The caller's connection is given back first, so no chat holds one connection while waiting for another.
        release = AsyncMock()
        with (
            patch.object(mod, "get_async_read_session_factory", return_value=_session_factory(db)),
            patch.object(mod, "_release_connection", release),
            patch("src.services.agents.internal_tools.spawn_agent_tool.internal_spawn_agent", spawn),
        ):
            kbs, tools, names = await service._load_agent_resources(_db_agent(), db, shared_state=shared_state)
            registered = {c.kwargs["name"]: c.kwargs for c in registry.register_tool.call_args_list}
            runtime = SimpleNamespace(db_session="session", tenant_id=TENANT_ID)
            wrapper = registered["delegate_to_security_reviewer"]["function"]
            result = await wrapper(config={"_runtime_context": runtime}, task_description="audit the repo")
            await wrapper(config=None)

        release.assert_awaited_once_with(db)
        assert kbs == [kb]
        assert tools == [tool]
        assert sorted(names) == ["delegate_to_security_reviewer", "delegate_to_writer", "mcp_search"]
        registry.load_agent_mcp_tools.assert_awaited_once_with(agent_id=str(AGENT_ID), db=db, shared_state=shared_state)
        # the tool rows read above are handed on, so the loader does not read them again
        registry.load_agent_custom_tools.assert_awaited_once_with(agent_id=str(AGENT_ID), db=db, agent_tools=[tool])
        reviewer = registered["delegate_to_security_reviewer"]
        assert reviewer["description"] == "Delegate a task to the Sec specialist agent. Audits"
        assert reviewer["parameters"]["required"] == ["task_description"]
        assert registered["delegate_to_writer"]["description"] == "Delegate a task to the writer specialist agent."
        assert result == {"success": True}
        assert spawn.await_args_list[0].kwargs == {
            "task_description": "audit the repo",
            "agent_name": "Security Reviewer",
            "run_in_background": False,
            "db": "session",
            "tenant_id": str(TENANT_ID),
            "parent_agent_id": str(AGENT_ID),
            "parent_agent_name": "helper",
        }
        assert spawn.await_args_list[1].kwargs["db"] is None
        assert spawn.await_args_list[1].kwargs["tenant_id"] is None

    async def test_sub_agent_lookup_failure_is_tolerated(self, service, registry):
        db = MagicMock()
        db.execute = AsyncMock(side_effect=[_scalars([]), _scalars([])])
        sub_session = MagicMock()
        sub_session.execute = AsyncMock(side_effect=RuntimeError("db down"))
        registry.load_agent_mcp_tools.return_value = ["mcp_search"]
        with patch("src.core.database.get_async_session_factory", return_value=_session_factory(sub_session)):
            kbs, tools, names = await service._load_agent_resources(_db_agent(), db)
        assert (kbs, tools, names) == ([], [], ["mcp_search"])
        registry.register_tool.assert_not_called()


def _rag_result(**kw):
    defaults = {
        "text": "Refunds are processed within 5 days. " * 20,
        "score": 0.91,
        "vector_score": 0.8,
        "keyword_score": 0.4,
        "rerank_score": 0.95,
        "kb_name": "Policies",
        "kb_id": 7,
        "source": "refunds.pdf",
        "metadata": {"title": "Refund policy", "document_id": "d1", "segment_id": "s1"},
        "rank": 1,
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


def _rag_response(results, context_text="CONTEXT"):
    return SimpleNamespace(
        results=results, context_text=context_text, cache_hit=False, retrieval_time_ms=12.5, strategy_used="hybrid"
    )


class TestRetrieveRagContext:
    def _patches(self, rag):
        return (
            patch("src.services.knowledge_base.enhanced_rag_service.get_enhanced_rag_service", return_value=rag),
            patch("src.services.performance.connection_pool.get_vector_db_pool", return_value="pool"),
        )

    async def test_results_become_sources(self, service):
        rag = MagicMock()
        rag.retrieve = AsyncMock(return_value=_rag_response([_rag_result()]))
        get_rag, get_pool = self._patches(rag)
        kbs = [SimpleNamespace(knowledge_base_id=KB_ID)]
        llm = object()
        with get_rag as rag_factory, get_pool:
            context, sources = await service._retrieve_rag_context(
                "[Slack Context: channel #x]\n  refund policy?",
                _db_agent(),
                kbs,
                {"strategy": "vector_only", "max_results": 3, "enable_query_expansion": True},
                True,
                llm_client=llm,
            )
        assert context == "CONTEXT"
        config = rag_factory.call_args.args[0]
        assert config.strategy.value == "vector_only"
        assert config.rerank_top_k == 3
        kwargs = rag.retrieve.await_args.kwargs
        assert kwargs["query"] == "refund policy?"
        assert kwargs["knowledge_bases"] is kbs
        assert kwargs["vector_db_pool"] == "pool"
        assert kwargs["llm_client"] is llm
        (source,) = sources
        assert len(source["text"]) == 300
        assert source["full_text"].startswith("Refunds are processed")
        assert source["title"] == "Refund policy"
        assert source["kb_name"] == "Policies"
        assert source["document_id"] == "d1"
        assert source["segment_id"] == "s1"
        assert "presigned_url" not in source

    async def test_llm_client_withheld_without_query_expansion(self, service):
        rag = MagicMock()
        rag.retrieve = AsyncMock(return_value=_rag_response([]))
        get_rag, get_pool = self._patches(rag)
        with get_rag as rag_factory, get_pool:
            context, sources = await service._retrieve_rag_context(
                "q", _db_agent(), [], {"strategy": "unknown"}, True, llm_client=object()
            )
        assert (context, sources) == ("CONTEXT", [])
        assert rag.retrieve.await_args.kwargs["llm_client"] is None
        assert rag_factory.call_args.args[0].strategy.value == "hybrid_rerank"

    async def test_s3_sources_get_presigned_urls(self, service):
        owned = _rag_result(metadata={"url": "s3://bucket/kb/7/refunds.pdf"})
        foreign = _rag_result(metadata={"url": "s3://bucket/other/file.pdf"}, source="other.pdf")
        rag = MagicMock()
        rag.retrieve = AsyncMock(return_value=_rag_response([owned, foreign]))
        get_rag, get_pool = self._patches(rag)
        s3 = MagicMock()
        s3.generate_presigned_url.return_value = "https://signed"
        with (
            get_rag,
            get_pool,
            patch(
                "src.services.knowledge_base.rag_service.kb_owned_s3_key", side_effect=["kb/7/refunds.pdf", None]
            ) as owned_key,
            patch("src.services.storage.s3_storage.S3StorageService", return_value=s3),
        ):
            _, sources = await service._retrieve_rag_context("q", _db_agent(), [], {}, True)
        assert sources[0]["presigned_url"] == "https://signed"
        assert sources[0]["title"] == "refunds.pdf"
        assert "presigned_url" not in sources[1]
        owned_key.assert_any_call("s3://bucket/kb/7/refunds.pdf", [7])
        s3.generate_presigned_url.assert_called_once_with(key="kb/7/refunds.pdf", expiration=3600)

    async def test_presign_failure_keeps_source(self, service):
        rag = MagicMock()
        rag.retrieve = AsyncMock(return_value=_rag_response([_rag_result(metadata={"url": "s3://bucket/k"})]))
        get_rag, get_pool = self._patches(rag)
        with (
            get_rag,
            get_pool,
            patch("src.services.knowledge_base.rag_service.kb_owned_s3_key", side_effect=RuntimeError("s3 down")),
        ):
            _, sources = await service._retrieve_rag_context("q", _db_agent(), [], {}, True)
        assert len(sources) == 1
        assert "presigned_url" not in sources[0]

    async def test_context_is_built_from_sources_when_service_returns_none(self, service):
        rag = MagicMock()
        rag.retrieve = AsyncMock(
            return_value=_rag_response([_rag_result(text="Refunds take 5 days.")], context_text="")
        )
        get_rag, get_pool = self._patches(rag)
        with get_rag, get_pool:
            context, sources = await service._retrieve_rag_context("q", _db_agent(), [], {}, True)
        assert len(sources) == 1
        assert context.startswith("# Retrieved Context from Knowledge Bases")
        assert "## Source 1 (Relevance: 0.91, KB: Policies)" in context
        assert "Refunds take 5 days." in context

    async def test_retrieval_failure_returns_empty_context(self, service):
        rag = MagicMock()
        rag.retrieve = AsyncMock(side_effect=RuntimeError("vector db down"))
        get_rag, get_pool = self._patches(rag)
        with get_rag, get_pool:
            assert await service._retrieve_rag_context("q", _db_agent(), [], {}, True) == ("", [])


class TestBuildPrompt:
    def _builder(self):
        builder = patch("src.services.agents.prompt_builder.SystemPromptBuilder")
        return builder

    async def test_database_connections_voice_and_rag_context_are_injected(self, service):
        conn = SimpleNamespace(id="c-1", name="warehouse", database_type="postgresql", status="active")
        db = MagicMock()
        db.execute = AsyncMock(return_value=_scalars([conn]))
        db_agent = _db_agent(agent_metadata={"allowed_database_connections": ["c-1"]})
        with self._builder() as builder:
            builder.return_value.build_enhanced_prompt = AsyncMock(return_value="SYSTEM")
            system_prompt, messages = await service._build_prompt(
                db=db,
                db_agent=db_agent,
                conversation_history=None,
                attachment_context="[Attachment]",
                context_text="RAG CONTEXT",
                message="How many orders?",
                perf_config={},
                voice_mode=True,
                page_context={"url": "/orders"},
            )
        assert system_prompt.startswith("SYSTEM")
        assert mod.VOICE_MODE_PROMPT in system_prompt
        assert '- connection_id: "c-1" | name: "warehouse" (type: postgresql, status: active)' in system_prompt
        assert "RAG CONTEXT" in system_prompt
        assert "Cite sources when relevant." in system_prompt
        assert system_prompt.endswith("[Attachment]")
        assert len(messages) == 1
        assert messages[0]["role"] == "user"
        assert messages[0]["content"].endswith("How many orders?")
        assert "/orders" in messages[0]["content"]

    async def _messages(self, service, message, attachment_context, history=None):
        with (
            self._builder() as builder,
            patch.object(mod, "get_conversation_cache") as get_cache,
            patch.object(mod, "ContextManager") as context_cls,
        ):
            builder.return_value.build_enhanced_prompt = AsyncMock(return_value="SYSTEM")
            get_cache.return_value.get_conversation_summary = AsyncMock(return_value="summary")
            context_cls.return_value.build_context.return_value = {
                "strategy_used": "combined",
                "estimated_tokens": 10,
                "compression_applied": False,
                "context_parts": [{"type": "recent_messages", "content": history or []}],
            }
            _prompt, messages = await service._build_prompt(
                db=MagicMock(),
                db_agent=_db_agent(),
                conversation_history=history,
                attachment_context=attachment_context,
                context_text="",
                message=message,
                perf_config={},
                conversation_id=str(uuid.uuid4()) if history else None,
            )
        return messages

    @pytest.mark.parametrize("message", ["", "   ", "\n"])
    async def test_files_sent_without_a_message_still_make_a_user_turn(self, service, message):
        # a provider refuses a conversation that does not end with a user turn, and an empty one is dropped
        messages = await self._messages(service, message, "# Attached Files\n...")
        assert messages == [{"role": "user", "content": mod.FILES_ONLY_MESSAGE}]

    async def test_a_message_with_files_keeps_its_own_words(self, service):
        messages = await self._messages(service, "summarise this", "# Attached Files\n...")
        assert messages == [{"role": "user", "content": "summarise this"}]

    async def test_an_earlier_turn_that_came_with_files_is_replayed_and_says_so(self, service):
        history = [
            {"role": "user", "content": "", "attachment_count": 1},
            {"role": "assistant", "content": "It is a security note."},
            {"role": "user", "content": "and this one", "attachment_count": 2},
            {"role": "assistant", "content": "A trip export."},
            # a count that is not a positive number (history may come from the client) changes nothing
            {"role": "user", "content": "plain", "attachment_count": "many"},
            {"role": "assistant", "content": "ok", "attachment_count": 3},
        ]
        messages = await self._messages(service, "thanks", "", history=history)

        assert [m["role"] for m in messages] == ["user", "assistant", "user", "assistant", "user", "assistant", "user"]
        assert messages[0]["content"] == "[The user attached 1 file to this message; not included again here.]"
        assert messages[2]["content"].startswith("and this one\n\n[The user attached 2 files")
        assert messages[4]["content"] == "plain"
        assert messages[5]["content"] == "ok"

    async def test_database_connection_lookup_failure_is_tolerated(self, service):
        db = MagicMock()
        db.execute = AsyncMock(side_effect=RuntimeError("db down"))
        db_agent = _db_agent(agent_metadata={"allowed_database_connections": ["c-1"]})
        with self._builder() as builder:
            builder.return_value.build_enhanced_prompt = AsyncMock(return_value="")
            system_prompt, messages = await service._build_prompt(
                db=db,
                db_agent=db_agent,
                conversation_history=None,
                attachment_context="",
                context_text="",
                message="hi",
                perf_config="not-a-dict",
            )
        assert "Configured Database Connections" not in system_prompt
        assert messages == [{"role": "user", "content": "hi"}]

    async def test_summary_is_loaded_from_database_and_recached(self, service):
        conv_id = str(uuid.uuid4())
        conv = SimpleNamespace(context_summary="User wants a refund.", summary_message_count=12, message_count=14)
        db = MagicMock()
        db.execute = AsyncMock(return_value=MagicMock(one_or_none=MagicMock(return_value=conv)))
        history = [
            {"role": "USER", "content": "I want a refund", "page_context": {"url": "/billing"}},
            {"role": "ASSISTANT", "content": "Sure."},
            {"role": "system", "content": "ignored"},
            {"role": "user", "content": ""},
        ]
        with (
            self._builder() as builder,
            patch.object(mod, "get_async_read_session_factory", return_value=_session_factory(db)),
            patch.object(mod, "get_conversation_cache") as get_cache,
            patch.object(mod, "ContextManager") as context_cls,
        ):
            builder.return_value.build_enhanced_prompt = AsyncMock(return_value="SYSTEM")
            cache = get_cache.return_value
            cache.get_conversation_summary = AsyncMock(return_value=None)
            cache.set_conversation_summary = AsyncMock()
            context_cls.return_value.build_context.return_value = {
                "strategy_used": "combined",
                "estimated_tokens": 10,
                "compression_applied": False,
                "context_parts": [{"type": "summary", "content": "x"}, {"type": "recent_messages", "content": history}],
            }
            system_prompt, messages = await service._build_prompt(
                db=db,
                db_agent=_db_agent(),
                conversation_history=history,
                attachment_context="",
                context_text="",
                message="Any update?",
                perf_config={"context_management": {"sliding_window_size": 5}},
                conversation_id=conv_id,
            )
        cache.set_conversation_summary.assert_awaited_once_with(conv_id, "User wants a refund.")
        assert context_cls.return_value.build_context.call_args.kwargs["conversation_summary"] == "User wants a refund."
        assert "# Previous Conversation Context" in system_prompt
        assert "User wants a refund." in system_prompt
        assert [m["role"] for m in messages] == ["user", "assistant", "user"]
        assert messages[0]["content"].endswith("I want a refund")
        assert "/billing" in messages[0]["content"]
        assert messages[-1] == {"role": "user", "content": "Any update?"}

    async def test_summary_lookup_failure_is_tolerated(self, service):
        db = MagicMock()
        db.execute = AsyncMock(side_effect=RuntimeError("db down"))
        history = [{"role": "user", "content": "earlier"}]
        with (
            self._builder() as builder,
            patch.object(mod, "get_conversation_cache") as get_cache,
            patch.object(mod, "ContextManager") as context_cls,
        ):
            builder.return_value.build_enhanced_prompt = AsyncMock(return_value="SYSTEM")
            get_cache.return_value.get_conversation_summary = AsyncMock(return_value=None)
            context_cls.return_value.build_context.return_value = {
                "strategy_used": "combined",
                "estimated_tokens": 10,
                "compression_applied": False,
                "context_parts": [{"type": "recent_messages", "content": history}],
            }
            system_prompt, messages = await service._build_prompt(
                db=db,
                db_agent=_db_agent(),
                conversation_history=history,
                attachment_context="",
                context_text="",
                message="now",
                perf_config={},
                conversation_id=str(uuid.uuid4()),
            )
        assert "Previous Conversation Context" not in system_prompt
        assert [m["content"] for m in messages] == ["earlier", "now"]

    async def test_due_summary_is_refreshed_in_the_background_and_the_turn_keeps_its_history(self, service):
        conv_id = str(uuid.uuid4())
        history = [{"role": "user", "content": f"m{i}"} for i in range(6)]
        llm_client = MagicMock()
        llm_client.config.model_name = "gpt-4o"
        db = MagicMock()
        db.execute = AsyncMock(
            return_value=MagicMock(
                one_or_none=MagicMock(
                    return_value=SimpleNamespace(context_summary=None, summary_message_count=0, message_count=6)
                )
            )
        )
        with (
            self._builder() as builder,
            patch.object(mod, "get_conversation_cache") as get_cache,
            patch.object(mod, "ContextManager") as context_cls,
            patch.object(mod, "_schedule_summary_refresh") as schedule,
        ):
            builder.return_value.build_enhanced_prompt = AsyncMock(return_value="SYSTEM")
            cache = get_cache.return_value
            cache.get_conversation_summary = AsyncMock(return_value="Old summary")
            context = context_cls.return_value
            context.should_summarize.return_value = True
            context.build_context.return_value = {
                "strategy_used": "combined",
                "estimated_tokens": 10,
                "compression_applied": False,
                "has_summary": True,
                "context_parts": [{"type": "recent_messages", "content": history}],
            }
            system_prompt, _ = await service._build_prompt(
                db=db,
                db_agent=_db_agent(),
                conversation_history=history,
                attachment_context="",
                context_text="",
                message="next",
                perf_config={},
                conversation_id=conv_id,
                llm_client=llm_client,
            )

        assert context.should_summarize.call_args.kwargs["current_message_count"] == 6
        assert schedule.call_args.kwargs["messages"] == history
        assert schedule.call_args.kwargs["existing_summary"] == "Old summary"
        context.maybe_summarize_old_messages.assert_not_called()
        assert context.build_context.call_args.kwargs["messages"] == history
        assert context.build_context.call_args.kwargs["model"] == "gpt-4o"
        assert "Old summary" in system_prompt


class TestBackgroundSummaryRefresh:
    def _session_factory(self, session):
        factory = MagicMock()
        factory.return_value.__aenter__ = AsyncMock(return_value=session)
        factory.return_value.__aexit__ = AsyncMock(return_value=False)
        return MagicMock(return_value=factory)

    def _context(self, new_summary="New summary"):
        context = MagicMock()
        context.maybe_summarize_old_messages = AsyncMock(return_value=([], new_summary))
        context.count_messages_tokens.return_value = 321
        return context

    def _schedule(self, context, conv_id, **overrides):
        kwargs = {
            "context_manager": context,
            "conversation_id": conv_id,
            "messages": [{"role": "user", "content": "m"}],
            "existing_summary": "Old summary",
            "message_count": 64,
            "llm_client": MagicMock(),
            "tenant_id": "tenant-1",
        }
        kwargs.update(overrides)
        mod._schedule_summary_refresh(**kwargs)

    async def _drain(self):
        import asyncio

        while mod._summary_tasks:
            await asyncio.gather(*list(mod._summary_tasks), return_exceptions=True)

    async def test_new_summary_is_saved_with_the_conversations_message_count(self):
        conv_id = str(uuid.uuid4())
        session = MagicMock()
        memory = MagicMock(save_summary=AsyncMock())
        context = self._context()
        with (
            patch.object(mod, "get_async_session_factory", self._session_factory(session)),
            patch(
                "src.services.agents.context_relevance_pruner.resolve_typesafe_client_for_pruning",
                AsyncMock(return_value=None),
            ) as resolve,
            patch(
                "src.services.agents.conversation_memory_service.get_conversation_memory_service", return_value=memory
            ) as get_memory,
        ):
            self._schedule(context, conv_id)
            await self._drain()

        resolve.assert_awaited_once_with("tenant-1", session)
        get_memory.assert_called_once_with(session)
        memory.save_summary.assert_awaited_once_with(
            conversation_id=conv_id, summary="New summary", message_count=64, token_count=321
        )
        assert conv_id not in mod._summaries_in_progress

    async def test_one_refresh_at_a_time_per_conversation(self):
        conv_id = str(uuid.uuid4())
        context = self._context()
        with (
            patch.object(mod, "get_async_session_factory", self._session_factory(MagicMock())),
            patch(
                "src.services.agents.context_relevance_pruner.resolve_typesafe_client_for_pruning",
                AsyncMock(return_value=None),
            ),
            patch(
                "src.services.agents.conversation_memory_service.get_conversation_memory_service",
                return_value=MagicMock(save_summary=AsyncMock()),
            ),
        ):
            self._schedule(context, conv_id)
            self._schedule(context, conv_id)
            await self._drain()

        assert context.maybe_summarize_old_messages.await_count == 1

    async def test_a_failed_refresh_is_logged_and_the_next_turn_can_try_again(self):
        conv_id = str(uuid.uuid4())
        context = self._context()
        context.maybe_summarize_old_messages = AsyncMock(side_effect=RuntimeError("model down"))
        with (
            patch.object(mod, "get_async_session_factory", self._session_factory(MagicMock())),
            patch(
                "src.services.agents.context_relevance_pruner.resolve_typesafe_client_for_pruning",
                AsyncMock(return_value=None),
            ),
        ):
            self._schedule(context, conv_id)
            await self._drain()

        assert conv_id not in mod._summaries_in_progress

    async def test_an_unchanged_summary_is_not_saved(self):
        conv_id = str(uuid.uuid4())
        memory = MagicMock(save_summary=AsyncMock())
        with (
            patch.object(mod, "get_async_session_factory", self._session_factory(MagicMock())),
            patch(
                "src.services.agents.context_relevance_pruner.resolve_typesafe_client_for_pruning",
                AsyncMock(return_value=None),
            ),
            patch(
                "src.services.agents.conversation_memory_service.get_conversation_memory_service", return_value=memory
            ),
        ):
            self._schedule(self._context(new_summary="Old summary"), conv_id)
            await self._drain()

        memory.save_summary.assert_not_awaited()


class _Handler:
    """Stands in for FunctionCallingHandler and replays scripted events."""

    def __init__(self, events, error=None):
        self.events = events
        self.error = error
        self.stream_kwargs = None

    def generate_with_functions_stream(self, **kwargs):
        self.stream_kwargs = kwargs

        async def _gen():
            for event in self.events:
                yield event
            if self.error:
                raise self.error

        return _gen()


def _agent(config=True):
    llm_client = MagicMock()
    if config:
        llm_client.config = SimpleNamespace(max_tokens=2048, temperature=0.2)
    else:
        del llm_client.config
    return SimpleNamespace(llm_client=llm_client, observability_config={}, langfuse_service=None)


class TestStreamWithTools:
    async def _run(self, service, events, db_agent=None, compute_session=None, error=None, agent=None, **kw):
        handler = _Handler(events, error=error)
        state = kw.pop("state", None) or StreamState(assistant_chunks=[], chart_data=[])
        out = []
        with (
            patch(
                "src.services.compute.resolver.build_compute_session_for_agent",
                AsyncMock(return_value=compute_session),
            ) as build_compute,
            patch("src.services.agents.function_calling.FunctionCallingHandler", return_value=handler) as handler_cls,
        ):
            gen = service._stream_with_tools(
                agent=agent or _agent(),
                db_agent=db_agent or _db_agent(),
                prompt="SYSTEM",
                messages=[{"role": "user", "content": "hi"}],
                tool_names=["tool1"],
                start_time=0.0,
                state=state,
                **kw,
            )
            try:
                async for event in gen:
                    out.append(_payload(event))
            finally:
                self.handler_cls = handler_cls
                self.build_compute = build_compute
        return out, state, handler

    async def test_successful_tool_results_leave_their_facts_for_later_turns(self, service):
        events = [
            {"type": "function_result", "name": "create_topup_link", "result": {"checkout_id": "co-1"}, "ok": True},
            {"type": "function_result", "name": "get_topup_status", "result": {"error": "not found"}, "ok": False},
            {"type": "function_result", "name": "search", "result": "plain text"},
            {"type": "text", "content": "Pay here."},
        ]
        _, state, _ = await self._run(service, events, db=MagicMock())

        assert state.tool_facts == ['create_topup_link → checkout_id="co-1"']

    async def test_facts_are_redacted_like_the_results_the_model_saw(self, service):
        events = [
            {"type": "function_result", "name": "lookup", "result": {"email": "rider@example.com"}, "ok": True},
            {"type": "text", "content": "Found."},
        ]
        db_agent = _db_agent(agent_metadata={"pii_redaction": {"redact_for_llm": True}})
        _, state, _ = await self._run(service, events, db_agent=db_agent, db=MagicMock())

        assert len(state.tool_facts) == 1 and "rider@example.com" not in state.tool_facts[0]

    async def test_rich_events_are_forwarded_and_recorded(self, service):
        events = [
            {"type": "llm_call", "status": "started", "model": "gpt-4o", "call_index": 0},
            {"type": "function_call", "name": "tool1", "arguments": {"q": "x"}},
            {"type": "function_result", "name": "tool1"},
            {"type": "function_result", "name": "never_started"},
            {"type": "compaction", "pruned_count": 3, "tokens_saved": 900},
            {"type": "chart", "chart": {"chart_type": "line", "title": "Sales", "data": {"a": 1}}},
            {"type": "chart", "chart_type": "pie", "chart_title": "Legacy", "chart_data": {"b": 2}},
            {"type": "diagram", "diagram": {"id": "d1"}},
            {"type": "infographic", "infographic": {"id": "i1"}},
            {"type": "generated_image", "generated_image": {"url": "https://img"}},
            {"type": "generated_video", "generated_video": {"url": "https://vid"}},
            {"type": "form", "form": {"id": "f1"}},
            {"type": "card_set", "cards": [1]},
            {"type": "video", "url": "https://v"},
            {"type": "vehicle_map", "vehicles": []},
            {"type": "text", "content": "Done."},
        ]
        out, state, _ = await self._run(service, events, db=MagicMock())
        types = [e["type"] for e in out]
        assert types == [
            "llm_call",
            "tool_status",
            "tool_status",
            "tool_status",
            "compaction",
            "chart",
            "chart",
            "diagram",
            "infographic",
            "generated_image",
            "generated_video",
            "form",
            "card_set",
            "video",
            "vehicle_map",
            "first_token",
            "chunk",
        ]
        assert out[1]["status"] == "started"
        assert out[2]["status"] == "completed"
        assert out[2]["duration_ms"] >= 0
        assert state.tool_start_times == {}
        assert [c["chart_type"] for c in state.chart_data] == ["line", "pie"]
        assert state.chart_data[0]["library"] == "chartjs"
        assert state.chart_data[1]["title"] == "Legacy"
        assert state.chart_data[1]["data"] == {"b": 2}
        assert state.diagram_data == [{"id": "d1"}]
        assert state.infographic_data == [{"id": "i1"}]
        assert state.generated_images_data == [{"url": "https://img"}]
        assert state.generated_videos_data == [{"url": "https://vid"}]
        assert state.forms_data == [{"id": "f1"}]
        assert out[12]["cards"] == [1]
        assert out[14]["vehicles"] == []
        assert state.assistant_chunks == ["Done."]
        assert state.first_token_time is not None

    async def test_a_callers_session_is_not_used_for_the_compute_lookup(self, service, registry):
        """The bot channels pass their own session. Reading on it here reopened its transaction right before the
        model call, so its connection stayed checked out for the whole answer."""
        caller_db = MagicMock()
        read_session = MagicMock()
        with patch.object(mod, "get_async_read_session_factory", return_value=_session_factory(read_session)):
            await self._run(
                service, [], db_agent=_db_agent(), compute_session=MagicMock(close=AsyncMock()), db=caller_db
            )
        assert self.build_compute.await_args.args == (AGENT_ID, read_session)
        runtime = self.handler_cls.call_args.kwargs["runtime_context"]
        assert runtime.db_session is caller_db
        assert runtime.db_session_factory is None

    async def test_runtime_context_and_agentic_config(self, service, registry):
        compute = MagicMock()
        compute.close = AsyncMock(side_effect=RuntimeError("already closed"))
        session = MagicMock()
        caller_tenant = uuid.uuid4()
        user_id = uuid.uuid4()
        db_agent = _db_agent(agent_metadata={"agentic_config": {"max_iterations": 3, "parallel_tools": False}})
        with (
            patch.object(mod, "get_async_session_factory", return_value=_session_factory(MagicMock())) as get_factory,
            # the compute lookup is a single read, on a session that opens no transaction
            patch.object(mod, "get_async_read_session_factory", return_value=_session_factory(session)),
        ):
            out, _, handler = await self._run(
                service,
                [],
                db_agent=db_agent,
                compute_session=compute,
                db=None,
                user_id=str(user_id),
                caller_tenant_id=caller_tenant,
                all_configured_tool_names=["tool1", "tool2"],
                override_agentic_config={"max_iterations": 7},
                shared_state={"s": 1},
            )
        assert out == []
        assert self.build_compute.await_args.args == (AGENT_ID, session)
        assert self.build_compute.await_args.kwargs["tenant_id"] == caller_tenant
        kwargs = self.handler_cls.call_args.kwargs
        runtime = kwargs["runtime_context"]
        assert runtime.tenant_id == caller_tenant
        assert runtime.user_id == user_id
        assert runtime.db_session is None
        assert runtime.db_session_factory is get_factory.return_value
        assert runtime.compute_session is compute
        assert [t["name"] for t in runtime.all_available_tools] == ["tool1", "tool2"]
        assert kwargs["tools"] == ["tool1"]
        assert kwargs["agentic_config"].max_iterations == 7
        assert kwargs["agentic_config"].parallel_tools is False
        assert kwargs["pii_redactor"] is None
        assert handler.stream_kwargs["max_iterations"] == 7
        assert handler.stream_kwargs["max_tokens"] == 2048
        assert handler.stream_kwargs["temperature"] == 0.2
        compute.close.assert_awaited_once()

    async def test_invalid_user_id_and_missing_llm_config(self, service):
        out, _, handler = await self._run(
            service, [{"type": "text", "content": "ok"}], db=MagicMock(), user_id="not-a-uuid", agent=_agent(False)
        )
        assert self.handler_cls.call_args.kwargs["runtime_context"].user_id is None
        assert handler.stream_kwargs["max_tokens"] is None
        assert handler.stream_kwargs["temperature"] == 0.7
        assert [e["type"] for e in out] == ["first_token", "chunk"]

    async def test_database_agents_restore_redacted_pii_in_the_reply(self, service):
        redactor = MagicMock()
        redactor.config = SimpleNamespace(redact_for_llm=True, redact_for_response=False)
        redactor.restore_streaming.side_effect = lambda text: text.replace("<EMAIL_1>", "a@b.c")
        redactor.flush_stream_buffer.return_value = " tail"
        db_agent = _db_agent(agent_metadata={"allowed_database_connections": ["c-1"]})
        events = [{"type": "text", "content": "Contact <EMAIL_1>"}]
        with patch("src.services.security.pii_redactor.PIIRedactor", return_value=redactor) as redactor_cls:
            out, state, _ = await self._run(service, events, db_agent=db_agent, db=MagicMock())
        config = redactor_cls.call_args.args[0]
        assert config.redact_for_llm is True
        assert config.redact_for_response is False
        assert self.handler_cls.call_args.kwargs["pii_redactor"] is redactor
        assert self.handler_cls.call_args.kwargs["runtime_context"].allowed_database_connections == ["c-1"]
        assert [e["type"] for e in out] == ["first_token", "chunk", "chunk"]
        assert out[1]["content"] == "Contact a@b.c"
        assert out[2]["content"] == " tail"
        assert state.assistant_chunks == ["Contact a@b.c", " tail"]

    async def test_sanitizer_detections_are_applied(self, service):
        service.output_sanitizer.sanitize.side_effect = lambda text, context=None: SimpleNamespace(
            sanitized_content="[REDACTED]", detections=["api_key"], action_taken="redacted"
        )
        out, state, _ = await self._run(service, [{"type": "text", "content": "sk-secret"}], db=MagicMock())
        assert out[1]["content"] == "[REDACTED]"
        assert state.assistant_chunks == ["[REDACTED]"]
        assert service.output_sanitizer.sanitize.call_args.kwargs["context"] == "agent_chat_Helper"

    async def test_compute_session_is_closed_when_the_stream_fails(self, service):
        compute = MagicMock()
        compute.close = AsyncMock()
        with pytest.raises(RuntimeError, match="llm exploded"):
            await self._run(
                service,
                [{"type": "text", "content": "partial"}],
                compute_session=compute,
                error=RuntimeError("llm exploded"),
                db=MagicMock(),
            )
        compute.close.assert_awaited_once()


class TestStreamWithoutTools:
    async def test_structured_messages_include_system_prompt(self, service):
        async def stream(messages):
            yield "Hel"
            yield "lo"

        agent = SimpleNamespace(llm_client=MagicMock())
        agent.llm_client.generate_content_stream_with_messages = MagicMock(side_effect=stream)
        state = StreamState(assistant_chunks=[], chart_data=[])
        service.output_sanitizer.sanitize.side_effect = lambda text, context=None: SimpleNamespace(
            sanitized_content=text.upper(), detections=["x"], action_taken="masked"
        )
        out = [
            _payload(e)
            async for e in service._stream_without_tools(
                agent,
                0.0,
                state,
                agent_name="Helper",
                system_prompt="SYSTEM",
                messages=[{"role": "user", "content": "hi"}],
            )
        ]
        agent.llm_client.generate_content_stream_with_messages.assert_called_once_with(
            [{"role": "system", "content": "SYSTEM"}, {"role": "user", "content": "hi"}]
        )
        assert [e["type"] for e in out] == ["first_token", "chunk", "chunk"]
        assert state.assistant_chunks == ["HEL", "LO"]
        assert state.total_output_tokens > 0

    async def test_messages_without_system_prompt(self, service):
        async def stream(messages):
            yield "ok"

        agent = SimpleNamespace(llm_client=MagicMock())
        agent.llm_client.generate_content_stream_with_messages = MagicMock(side_effect=stream)
        state = StreamState(assistant_chunks=[], chart_data=[])
        messages = [{"role": "user", "content": "hi"}]
        out = [_payload(e) async for e in service._stream_without_tools(agent, 0.0, state, messages=messages)]
        agent.llm_client.generate_content_stream_with_messages.assert_called_once_with(messages)
        assert out[-1] == {"type": "chunk", "content": "ok"}
