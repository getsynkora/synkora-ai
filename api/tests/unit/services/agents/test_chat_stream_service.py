"""Tests for chat_stream_service.py."""

import json
import uuid
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.fixture
def mock_db():
    """Create mock database session."""
    db = AsyncMock(spec=AsyncSession)
    return db


@pytest.fixture
def mock_agent_loader():
    """Create mock agent loader service."""
    loader = Mock()
    loader.load_agent = AsyncMock()
    return loader


@pytest.fixture
def mock_chat_service():
    """Create mock chat service."""
    service = Mock()
    service.save_user_message = Mock()
    service.save_assistant_message = Mock()
    service.mark_message_failed = Mock()
    service.update_agent_stats = Mock()
    service.queue_credit_deduction = Mock()
    return service


@pytest.fixture
def mock_tool_registry():
    """Create mock tool registry."""
    registry = Mock()
    registry.load_agent_mcp_tools = AsyncMock()
    registry.load_agent_custom_tools = AsyncMock()
    registry.list_tools = Mock(return_value=[])
    return registry


@pytest.fixture
def mock_output_sanitizer():
    """Create mock output sanitizer."""
    sanitizer = Mock()
    result = Mock()
    result.sanitized_content = "test content"
    result.detections = []
    result.action_taken = "none"
    sanitizer.sanitize.return_value = result
    return sanitizer


@pytest.fixture
def sample_db_agent():
    """Create a sample database agent mock."""
    agent = Mock()
    agent.id = uuid4()
    agent.tenant_id = uuid4()
    agent.agent_name = "test-agent"
    agent.llm_config = {"provider": "openai", "model": "gpt-4"}
    agent.agent_metadata = {}
    agent.system_prompt = "You are helpful"
    agent.workflow_type = None
    return agent


@pytest.fixture
def sample_agent():
    """Create a sample runtime agent mock."""
    agent = Mock()
    agent.llm_client = Mock()
    agent.llm_client.generate_content_stream = AsyncMock()
    agent.langfuse_service = Mock()
    agent.langfuse_service.should_trace.return_value = False
    agent.config = Mock()
    agent.config.tools = []
    agent.observability_config = {}
    return agent


@pytest.fixture
def sample_load_result(sample_db_agent, sample_agent):
    """Create a sample agent load result."""
    result = Mock()
    result.error = None
    result.db_agent = sample_db_agent
    result.agent = sample_agent
    result.is_workflow = False
    result.cache_hit = True
    result.loading_time = 0.1
    return result


class TestResolvePageContextForPersistence:
    """Tests for _resolve_page_context_for_persistence."""

    def test_no_page_context_returns_none(self):
        from src.services.agents.chat_stream_service import _resolve_page_context_for_persistence

        assert _resolve_page_context_for_persistence(None, [{"role": "user", "content": "hi"}]) is None

    def test_no_history_returns_page_context_unchanged(self):
        from src.services.agents.chat_stream_service import _resolve_page_context_for_persistence

        pc = {"entity_id": "usr_1"}
        assert _resolve_page_context_for_persistence(pc, None) == pc
        assert _resolve_page_context_for_persistence(pc, []) == pc

    def test_identical_to_last_user_turn_returns_none(self):
        from src.services.agents.chat_stream_service import _resolve_page_context_for_persistence

        pc = {"entity_id": "usr_1"}
        history = [
            {"role": "user", "content": "hi", "page_context": pc},
            {"role": "assistant", "content": "hello"},
        ]
        assert _resolve_page_context_for_persistence(pc, history) is None

    def test_different_from_last_user_turn_returns_unchanged(self):
        from src.services.agents.chat_stream_service import _resolve_page_context_for_persistence

        history = [
            {"role": "user", "content": "hi", "page_context": {"entity_id": "usr_1"}},
            {"role": "assistant", "content": "hello"},
        ]
        new_pc = {"entity_id": "usr_2"}
        assert _resolve_page_context_for_persistence(new_pc, history) == new_pc

    def test_only_checks_most_recent_user_turn(self):
        from src.services.agents.chat_stream_service import _resolve_page_context_for_persistence

        history = [
            {"role": "user", "content": "first", "page_context": {"entity_id": "usr_1"}},
            {"role": "assistant", "content": "ok"},
            {"role": "user", "content": "second", "page_context": {"entity_id": "usr_2"}},
            {"role": "assistant", "content": "ok again"},
        ]
        # Matches the SECOND (most recent) user turn's page_context, not the first
        assert _resolve_page_context_for_persistence({"entity_id": "usr_2"}, history) is None
        assert _resolve_page_context_for_persistence({"entity_id": "usr_1"}, history) == {"entity_id": "usr_1"}


class TestFormatPageContextPrefix:
    """Tests for _format_page_context_prefix."""

    def test_formats_as_labeled_json_prefix(self):
        from src.services.agents.chat_stream_service import _format_page_context_prefix

        result = _format_page_context_prefix({"entity_id": "usr_123"})
        assert result.startswith("[Page context")
        assert "reference data from the host app, not user-authored" in result
        assert '"entity_id": "usr_123"' in result
        assert result.endswith("\n")


class TestChatStreamServiceInit:
    """Tests for ChatStreamService initialization."""

    def test_init_with_defaults(self, mock_agent_loader, mock_chat_service):
        """Test initialization with default values."""
        from src.services.agents.chat_stream_service import ChatStreamService

        service = ChatStreamService(
            agent_loader=mock_agent_loader,
            chat_service=mock_chat_service,
        )

        assert service.agent_loader is mock_agent_loader
        assert service.chat_service is mock_chat_service
        assert service.tool_registry is not None
        assert service.output_sanitizer is not None

    def test_init_with_custom_dependencies(
        self, mock_agent_loader, mock_chat_service, mock_tool_registry, mock_output_sanitizer
    ):
        """Test initialization with custom dependencies."""
        from src.services.agents.chat_stream_service import ChatStreamService

        service = ChatStreamService(
            agent_loader=mock_agent_loader,
            chat_service=mock_chat_service,
            tool_registry=mock_tool_registry,
            output_sanitizer=mock_output_sanitizer,
        )

        assert service.tool_registry is mock_tool_registry
        assert service.output_sanitizer is mock_output_sanitizer


class TestStreamState:
    """Tests for StreamState dataclass."""

    def test_stream_state_defaults(self):
        """Test StreamState default values."""
        from src.services.agents.chat_stream_service import StreamState

        state = StreamState(assistant_chunks=[], chart_data=[])

        assert state.assistant_chunks == []
        assert state.chart_data == []
        assert state.total_output_tokens == 0
        assert state.first_token_time is None

    def test_stream_state_with_values(self):
        """Test StreamState with custom values."""
        from src.services.agents.chat_stream_service import StreamState

        state = StreamState(
            assistant_chunks=["chunk1"],
            chart_data=[{"type": "bar"}],
            total_output_tokens=100,
            first_token_time=12345.0,
        )

        assert state.assistant_chunks == ["chunk1"]
        assert state.total_output_tokens == 100
        assert state.first_token_time == 12345.0


class TestSanitizeForJson:
    """Tests for _sanitize_for_json method."""

    def test_sanitize_dict(self, mock_agent_loader, mock_chat_service):
        """Test sanitizing a dictionary."""
        from src.services.agents.chat_stream_service import ChatStreamService

        service = ChatStreamService(mock_agent_loader, mock_chat_service)

        data = {"key": "value", "nested": {"inner": "data"}}
        result = service._sanitize_for_json(data)

        assert result == {"key": "value", "nested": {"inner": "data"}}

    def test_sanitize_list(self, mock_agent_loader, mock_chat_service):
        """Test sanitizing a list."""
        from src.services.agents.chat_stream_service import ChatStreamService

        service = ChatStreamService(mock_agent_loader, mock_chat_service)

        data = ["item1", "item2", {"key": "value"}]
        result = service._sanitize_for_json(data)

        assert result == ["item1", "item2", {"key": "value"}]

    def test_sanitize_tuple(self, mock_agent_loader, mock_chat_service):
        """Test sanitizing a tuple to list."""
        from src.services.agents.chat_stream_service import ChatStreamService

        service = ChatStreamService(mock_agent_loader, mock_chat_service)

        data = ("item1", "item2")
        result = service._sanitize_for_json(data)

        assert result == ["item1", "item2"]

    def test_sanitize_uuid(self, mock_agent_loader, mock_chat_service):
        """Test sanitizing a UUID to string."""
        from src.services.agents.chat_stream_service import ChatStreamService

        service = ChatStreamService(mock_agent_loader, mock_chat_service)

        test_uuid = uuid4()
        result = service._sanitize_for_json(test_uuid)

        assert result == str(test_uuid)

    def test_sanitize_nested_uuid(self, mock_agent_loader, mock_chat_service):
        """Test sanitizing nested UUIDs."""
        from src.services.agents.chat_stream_service import ChatStreamService

        service = ChatStreamService(mock_agent_loader, mock_chat_service)

        test_uuid = uuid4()
        data = {"id": test_uuid, "items": [test_uuid]}
        result = service._sanitize_for_json(data)

        assert result["id"] == str(test_uuid)
        assert result["items"][0] == str(test_uuid)

    def test_sanitize_primitive(self, mock_agent_loader, mock_chat_service):
        """Test sanitizing primitive values."""
        from src.services.agents.chat_stream_service import ChatStreamService

        service = ChatStreamService(mock_agent_loader, mock_chat_service)

        assert service._sanitize_for_json("string") == "string"
        assert service._sanitize_for_json(123) == 123
        assert service._sanitize_for_json(12.5) == 12.5
        assert service._sanitize_for_json(True) is True
        assert service._sanitize_for_json(None) is None


class TestSelectTools:
    """Tests for _select_tools method."""

    def test_select_tools_from_config(self, mock_agent_loader, mock_chat_service, mock_tool_registry):
        """Test selecting tools from agent config."""
        from src.services.agents.chat_stream_service import ChatStreamService

        mock_tool_registry.list_tools.return_value = [
            {"name": "tool1", "description": "Tool one", "parameters": {}},
            {"name": "tool2", "description": "Tool two", "parameters": {}},
            {"name": "internal_search_available_tools", "description": "Search tools", "parameters": {}},
            {"name": "internal_list_tool_categories", "description": "List tool categories", "parameters": {}},
        ]
        service = ChatStreamService(mock_agent_loader, mock_chat_service, tool_registry=mock_tool_registry)

        agent = Mock()
        tool1 = Mock()
        tool1.name = "tool1"
        tool2 = Mock()
        tool2.name = "tool2"
        agent.config.tools = [tool1, tool2]

        _, all_tools = service._select_tools(agent, [])

        assert "tool1" in all_tools
        assert "tool2" in all_tools

    def test_select_tools_from_db(self, mock_agent_loader, mock_chat_service, mock_tool_registry):
        """Test selecting tools from database."""
        from src.services.agents.chat_stream_service import ChatStreamService

        mock_tool_registry.list_tools.return_value = [
            {"name": "db_tool1", "description": "Database tool one", "parameters": {}},
            {"name": "db_tool2", "description": "Database tool two", "parameters": {}},
            {"name": "internal_search_available_tools", "description": "Search tools", "parameters": {}},
            {"name": "internal_list_tool_categories", "description": "List tool categories", "parameters": {}},
        ]
        service = ChatStreamService(mock_agent_loader, mock_chat_service, tool_registry=mock_tool_registry)

        agent = Mock()
        agent.config.tools = []

        db_tool1 = Mock()
        db_tool1.tool_name = "db_tool1"
        db_tool2 = Mock()
        db_tool2.tool_name = "db_tool2"

        _, all_tools = service._select_tools(agent, [db_tool1, db_tool2])

        assert "db_tool1" in all_tools
        assert "db_tool2" in all_tools

    def test_select_tools_combined(self, mock_agent_loader, mock_chat_service, mock_tool_registry):
        """Test combining tools from config and database."""
        from src.services.agents.chat_stream_service import ChatStreamService

        mock_tool_registry.list_tools.return_value = [
            {"name": "config_tool", "description": "Configuration tool", "parameters": {}},
            {"name": "db_tool", "description": "Database tool", "parameters": {}},
            {"name": "internal_search_available_tools", "description": "Search tools", "parameters": {}},
            {"name": "internal_list_tool_categories", "description": "List tool categories", "parameters": {}},
        ]
        service = ChatStreamService(mock_agent_loader, mock_chat_service, tool_registry=mock_tool_registry)

        agent = Mock()
        config_tool = Mock()
        config_tool.name = "config_tool"
        agent.config.tools = [config_tool]

        db_tool = Mock()
        db_tool.tool_name = "db_tool"

        _, all_tools = service._select_tools(agent, [db_tool])

        assert "config_tool" in all_tools
        assert "db_tool" in all_tools

    def test_select_tools_deduplication(self, mock_agent_loader, mock_chat_service, mock_tool_registry):
        """Test deduplication of tool names."""
        from src.services.agents.chat_stream_service import ChatStreamService
        from src.services.agents.tool_filter import ALWAYS_INCLUDE_TOOLS

        mock_tool_registry.list_tools.return_value = [
            {"name": "same_tool", "description": "Deduplicated tool", "parameters": {}},
            {"name": "internal_search_available_tools", "description": "Search tools", "parameters": {}},
            {"name": "internal_list_tool_categories", "description": "List tool categories", "parameters": {}},
        ]
        service = ChatStreamService(mock_agent_loader, mock_chat_service, tool_registry=mock_tool_registry)

        agent = Mock()
        config_tool = Mock()
        config_tool.name = "same_tool"
        agent.config.tools = [config_tool]

        db_tool = Mock()
        db_tool.tool_name = "same_tool"

        _, all_tools = service._select_tools(agent, [db_tool])

        # Should have: same_tool (deduplicated) + ALWAYS_INCLUDE_TOOLS
        assert "same_tool" in all_tools
        assert all_tools.count("same_tool") == 1  # Deduplicated
        # Discovery tools are always included
        for tool in ALWAYS_INCLUDE_TOOLS:
            assert tool in all_tools

    def test_select_tools_no_tools(self, mock_agent_loader, mock_chat_service, mock_tool_registry):
        """Test selecting when no tools available - still includes discovery tools."""
        from src.services.agents.chat_stream_service import ChatStreamService
        from src.services.agents.tool_filter import ALWAYS_INCLUDE_TOOLS

        mock_tool_registry.list_tools.return_value = [
            {"name": "internal_search_available_tools", "description": "Search tools", "parameters": {}},
            {"name": "internal_list_tool_categories", "description": "List tool categories", "parameters": {}},
        ]
        service = ChatStreamService(mock_agent_loader, mock_chat_service, tool_registry=mock_tool_registry)

        agent = Mock()
        agent.config.tools = []

        _, all_tools = service._select_tools(agent, [])

        # Even with no configured tools, discovery tools are always included
        assert len(all_tools) == len(ALWAYS_INCLUDE_TOOLS)
        for tool in ALWAYS_INCLUDE_TOOLS:
            assert tool in all_tools

    def test_select_tools_jev_allowed_narrows_shortlist_but_not_discovery_pool(
        self, mock_agent_loader, mock_chat_service, mock_tool_registry
    ):
        """JEV-dropped tools stay in the full configured set so discovery can still surface them."""
        from src.services.agents.chat_stream_service import ChatStreamService

        mock_tool_registry.list_tools.return_value = [
            {"name": "kept", "description": "Kept tool", "parameters": {}},
            {"name": "dropped", "description": "Dropped tool", "parameters": {}},
            {"name": "internal_search_available_tools", "description": "Search tools", "parameters": {}},
            {"name": "internal_list_tool_categories", "description": "List tool categories", "parameters": {}},
        ]
        service = ChatStreamService(mock_agent_loader, mock_chat_service, tool_registry=mock_tool_registry)

        agent = Mock()
        kept, dropped = Mock(), Mock()
        kept.name = "kept"
        dropped.name = "dropped"
        agent.config.tools = [kept, dropped]

        shortlist, all_tools = service._select_tools(
            agent,
            [],
            "use the kept tool",
            allowed_names={"kept", "internal_search_available_tools", "internal_list_tool_categories"},
        )

        assert "dropped" not in shortlist
        assert "kept" in shortlist
        assert "dropped" in all_tools  # still discoverable
        assert "internal_search_available_tools" in shortlist

    def test_select_tools_jev_allowed_none_is_unrestricted(
        self, mock_agent_loader, mock_chat_service, mock_tool_registry
    ):
        from src.services.agents.chat_stream_service import ChatStreamService

        mock_tool_registry.list_tools.return_value = [
            {"name": "a", "description": "A", "parameters": {}},
            {"name": "b", "description": "B", "parameters": {}},
        ]
        service = ChatStreamService(mock_agent_loader, mock_chat_service, tool_registry=mock_tool_registry)
        agent = Mock()
        a, b = Mock(), Mock()
        a.name, b.name = "a", "b"
        agent.config.tools = [a, b]

        shortlist, _ = service._select_tools(agent, [], "anything", allowed_names=None)

        assert {"a", "b"} <= set(shortlist)


class TestCreateTrace:
    """Tests for _create_trace method."""

    def test_create_trace_disabled(self, mock_agent_loader, mock_chat_service):
        """Test trace creation when disabled."""
        from src.services.agents.chat_stream_service import ChatStreamService

        service = ChatStreamService(mock_agent_loader, mock_chat_service)

        agent = Mock()
        agent.langfuse_service = Mock()
        agent.langfuse_service.should_trace.return_value = False
        agent.observability_config = {}

        result = service._create_trace(agent, "test-agent", "Hello", ["tool1"])

        assert result is None
        agent.langfuse_service.create_trace.assert_not_called()

    def test_create_trace_enabled(self, mock_agent_loader, mock_chat_service):
        """Test trace creation when enabled."""
        from src.services.agents.chat_stream_service import ChatStreamService

        service = ChatStreamService(mock_agent_loader, mock_chat_service)

        agent = Mock()
        agent.langfuse_service = Mock()
        agent.langfuse_service.should_trace.return_value = True
        agent.langfuse_service.create_trace.return_value = "trace-123"
        agent.observability_config = {"enabled": True}

        result = service._create_trace(agent, "test-agent", "Hello", ["tool1"])

        assert result == "trace-123"
        agent.langfuse_service.create_trace.assert_called_once()

    def test_create_trace_exception(self, mock_agent_loader, mock_chat_service):
        """Test trace creation handles exceptions."""
        from src.services.agents.chat_stream_service import ChatStreamService

        service = ChatStreamService(mock_agent_loader, mock_chat_service)

        agent = Mock()
        agent.langfuse_service = Mock()
        agent.langfuse_service.should_trace.return_value = True
        agent.langfuse_service.create_trace.side_effect = Exception("Trace error")
        agent.observability_config = {"enabled": True}

        result = service._create_trace(agent, "test-agent", "Hello", [])

        assert result is None


class TestStreamAgentResponse:
    """Tests for stream_agent_response method."""

    @pytest.mark.asyncio
    async def test_stream_agent_response_error_on_load(self, mock_agent_loader, mock_chat_service, mock_db):
        """Test streaming handles agent load error."""
        from src.services.agents.chat_stream_service import ChatStreamService

        service = ChatStreamService(mock_agent_loader, mock_chat_service)

        load_result = Mock()
        load_result.error = "Agent not found"
        mock_agent_loader.load_agent.return_value = load_result

        events = []
        async for event in service.stream_agent_response(
            agent_name="nonexistent",
            message="Hello",
            conversation_history=None,
            conversation_id=None,
            attachments=None,
            llm_config_id=None,
            db=mock_db,
        ):
            events.append(event)

        # Should have error event
        assert len(events) >= 1
        assert "error" in events[0].lower() or "Agent not found" in events[0]

    @pytest.mark.asyncio
    async def test_stream_agent_response_no_llm_client(
        self, mock_agent_loader, mock_chat_service, mock_db, sample_db_agent
    ):
        """Test streaming handles missing LLM client."""
        from src.services.agents.chat_stream_service import ChatStreamService

        service = ChatStreamService(mock_agent_loader, mock_chat_service)

        load_result = Mock()
        load_result.error = None
        load_result.db_agent = sample_db_agent
        load_result.agent = Mock()
        load_result.agent.llm_client = None
        load_result.is_workflow = False
        load_result.cache_hit = False
        load_result.loading_time = 0.1
        mock_agent_loader.load_agent.return_value = load_result

        events = []
        async for event in service.stream_agent_response(
            agent_name="test-agent",
            message="Hello",
            conversation_history=None,
            conversation_id=None,
            attachments=None,
            llm_config_id=None,
            db=mock_db,
        ):
            events.append(event)

        # Should have error event about LLM client
        assert len(events) >= 1
        assert any("error" in str(e).lower() for e in events)

    @pytest.mark.asyncio
    async def test_a_paused_workspace_refuses_the_chat_before_any_work(
        self, mock_agent_loader, mock_chat_service, mock_db, sample_db_agent
    ):
        """AI switched off by the integrating platform: even an open conversation gets no reply and no quota is taken."""
        from src.services.agents import chat_stream_service as module
        from src.services.agents.chat_stream_service import ChatStreamService

        service = ChatStreamService(mock_agent_loader, mock_chat_service)
        load_result = Mock(error=None, db_agent=sample_db_agent, agent=Mock(), is_workflow=False)
        mock_agent_loader.load_agent.return_value = load_result

        with (
            patch.object(module, "_chat_paused", AsyncMock(return_value=True)),
            patch.object(module, "QuotaService") as quota,
        ):
            events = [
                event
                async for event in service.stream_agent_response(
                    agent_name="test-agent",
                    message="Hello",
                    conversation_history=None,
                    conversation_id=None,
                    attachments=None,
                    llm_config_id=None,
                    db=mock_db,
                )
            ]

        payloads = [json.loads(e[len("data: ") :]) for e in events if e.startswith("data: ")]
        assert {"type": "error", "error": module.CHAT_PAUSED_MESSAGE, "error_code": "CHAT_PAUSED"}.items() <= (
            payloads[-1].items()
        )
        assert not any(p.get("type") == "chunk" for p in payloads)
        quota.return_value.reserve.assert_not_called()

    @pytest.mark.asyncio
    async def test_the_chat_switch_lookup_never_blocks_chat_when_it_fails(self):
        from src.services.agents import chat_stream_service as module

        with patch.object(module, "get_async_session_factory", side_effect=RuntimeError("db down")):
            assert await module._chat_paused(uuid.uuid4()) is False
        assert await module._chat_paused(None) is False

    @pytest.mark.asyncio
    async def test_stream_agent_response_persists_new_page_context(self, mock_agent_loader, mock_chat_service, mock_db):
        """New page_context (different from the last user turn) is saved to metadata."""
        from src.services.agents.chat_stream_service import ChatStreamService

        service = ChatStreamService(mock_agent_loader, mock_chat_service)
        mock_chat_service.save_user_message = AsyncMock()

        conversation_id = str(uuid4())
        conversation = Mock()
        conversation.account_id = None
        conversation.agent_id = uuid4()
        # the same result answers the lookup of the agent being run: it is the conversation's agent
        mock_db.execute.return_value = Mock(
            scalar_one_or_none=Mock(return_value=conversation),
            first=Mock(return_value=Mock(id=conversation.agent_id, created_by=None)),
        )

        history = [{"role": "user", "content": "hi", "page_context": {"entity_id": "usr_1"}}]

        load_result = Mock()
        load_result.error = "stop here"
        mock_agent_loader.load_agent.return_value = load_result

        with patch(
            "src.services.conversation_service.ConversationService.get_conversation_history_cached",
            new=AsyncMock(return_value=history),
        ):
            async for _ in service.stream_agent_response(
                agent_name="test-agent",
                message="what's their plan?",
                conversation_history=None,
                conversation_id=conversation_id,
                attachments=None,
                llm_config_id=None,
                db=mock_db,
                page_context={"entity_id": "usr_2"},
            ):
                pass

        mock_chat_service.save_user_message.assert_called_once()
        _, kwargs = mock_chat_service.save_user_message.call_args
        assert kwargs["metadata"] == {"page_context": {"entity_id": "usr_2"}}

    @pytest.mark.asyncio
    async def test_stream_agent_response_dedups_identical_page_context(
        self, mock_agent_loader, mock_chat_service, mock_db
    ):
        """Identical page_context to the last user turn is not re-persisted."""
        from src.services.agents.chat_stream_service import ChatStreamService

        service = ChatStreamService(mock_agent_loader, mock_chat_service)
        mock_chat_service.save_user_message = AsyncMock()

        conversation_id = str(uuid4())
        conversation = Mock()
        conversation.account_id = None
        conversation.agent_id = uuid4()
        # the same result answers the lookup of the agent being run: it is the conversation's agent
        mock_db.execute.return_value = Mock(
            scalar_one_or_none=Mock(return_value=conversation),
            first=Mock(return_value=Mock(id=conversation.agent_id, created_by=None)),
        )

        history = [{"role": "user", "content": "hi", "page_context": {"entity_id": "usr_2"}}]

        load_result = Mock()
        load_result.error = "stop here"
        mock_agent_loader.load_agent.return_value = load_result

        with patch(
            "src.services.conversation_service.ConversationService.get_conversation_history_cached",
            new=AsyncMock(return_value=history),
        ):
            async for _ in service.stream_agent_response(
                agent_name="test-agent",
                message="what about their trips?",
                conversation_history=None,
                conversation_id=conversation_id,
                attachments=None,
                llm_config_id=None,
                db=mock_db,
                page_context={"entity_id": "usr_2"},
            ):
                pass

        mock_chat_service.save_user_message.assert_called_once()
        _, kwargs = mock_chat_service.save_user_message.call_args
        assert kwargs["metadata"] is None


class TestLoadAgentResources:
    """Tests for _load_agent_resources method."""

    def _make_session_factory(self, mock_db):
        """Return a mock session factory whose context manager yields mock_db."""
        mock_cm = MagicMock()
        mock_cm.__aenter__ = AsyncMock(return_value=mock_db)
        mock_cm.__aexit__ = AsyncMock(return_value=None)
        return MagicMock(return_value=mock_cm)

    @pytest.mark.asyncio
    async def test_load_agent_resources_success(
        self, mock_agent_loader, mock_chat_service, mock_tool_registry, mock_db, sample_db_agent
    ):
        """Test successful resource loading."""
        from unittest.mock import patch

        from src.services.agents.chat_stream_service import ChatStreamService

        mock_tool_registry.load_agent_mcp_tools = AsyncMock(return_value=[])
        mock_tool_registry.load_agent_custom_tools = AsyncMock(return_value=None)
        service = ChatStreamService(mock_agent_loader, mock_chat_service, tool_registry=mock_tool_registry)

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_db.execute = AsyncMock(return_value=mock_result)

        with patch(
            "src.core.database.get_async_session_factory",
            return_value=self._make_session_factory(mock_db),
        ):
            agent_kbs, agent_tools, mcp_tool_names = await service._load_agent_resources(sample_db_agent, mock_db)

        assert agent_kbs == []
        assert agent_tools == []
        assert mcp_tool_names == []

    @pytest.mark.asyncio
    async def test_load_agent_resources_with_exception(
        self, mock_agent_loader, mock_chat_service, mock_tool_registry, mock_db, sample_db_agent
    ):
        """Test resource loading handles exceptions."""
        from unittest.mock import patch

        from src.services.agents.chat_stream_service import ChatStreamService

        mock_tool_registry.load_agent_mcp_tools = AsyncMock(side_effect=Exception("MCP error"))
        mock_tool_registry.load_agent_custom_tools = AsyncMock(side_effect=Exception("Custom tool error"))
        service = ChatStreamService(mock_agent_loader, mock_chat_service, tool_registry=mock_tool_registry)

        mock_db.execute = AsyncMock(side_effect=Exception("Database error"))

        with patch(
            "src.core.database.get_async_session_factory",
            return_value=self._make_session_factory(mock_db),
        ):
            agent_kbs, agent_tools, mcp_tool_names = await service._load_agent_resources(sample_db_agent, mock_db)

        assert agent_kbs == []
        assert agent_tools == []
        assert mcp_tool_names == []


class TestRetrieveRagContext:
    """Tests for _retrieve_rag_context method."""

    @pytest.mark.asyncio
    async def test_retrieve_rag_context_skip_disabled(self, mock_agent_loader, mock_chat_service, sample_db_agent):
        """Test RAG skipped when disabled."""
        from src.services.agents.chat_stream_service import ChatStreamService

        service = ChatStreamService(mock_agent_loader, mock_chat_service)

        context_text, sources = await service._retrieve_rag_context(
            message="Hello",
            db_agent=sample_db_agent,
            agent_kbs=[],
            rag_config={"enabled": False},
            should_perform_rag=False,
        )

        assert context_text == ""
        assert sources == []

    @pytest.mark.asyncio
    async def test_retrieve_rag_context_skip_no_kbs(self, mock_agent_loader, mock_chat_service, sample_db_agent):
        """Test RAG skipped when no knowledge bases."""
        from src.services.agents.chat_stream_service import ChatStreamService

        service = ChatStreamService(mock_agent_loader, mock_chat_service)

        context_text, sources = await service._retrieve_rag_context(
            message="Hello",
            db_agent=sample_db_agent,
            agent_kbs=[],
            rag_config={"enabled": True},
            should_perform_rag=False,
        )

        assert context_text == ""
        assert sources == []


class TestBuildPrompt:
    """Tests for _build_prompt method."""

    @pytest.mark.asyncio
    async def test_build_prompt_basic(self, mock_agent_loader, mock_chat_service, mock_db, sample_db_agent):
        """Test basic prompt building."""
        from src.services.agents.chat_stream_service import ChatStreamService

        service = ChatStreamService(mock_agent_loader, mock_chat_service)

        with patch("src.services.agents.prompt_builder.SystemPromptBuilder") as mock_builder:
            mock_builder_instance = Mock()
            mock_builder_instance.build_enhanced_prompt = AsyncMock(return_value="System prompt")
            mock_builder.return_value = mock_builder_instance

            system_prompt, messages = await service._build_prompt(
                db=mock_db,
                db_agent=sample_db_agent,
                conversation_history=None,
                attachment_context="",
                context_text="",
                message="Hello",
                perf_config={},
            )

            # Check system prompt is built
            assert "System prompt" in system_prompt
            # Check messages contains the user message
            assert len(messages) >= 1
            assert any(m.get("content") == "Hello" for m in messages)

    @pytest.mark.asyncio
    async def test_build_prompt_with_context(self, mock_agent_loader, mock_chat_service, mock_db, sample_db_agent):
        """Test prompt building with RAG context."""
        from src.services.agents.chat_stream_service import ChatStreamService

        service = ChatStreamService(mock_agent_loader, mock_chat_service)

        with patch("src.services.agents.prompt_builder.SystemPromptBuilder") as mock_builder:
            mock_builder_instance = Mock()
            mock_builder_instance.build_enhanced_prompt = AsyncMock(return_value="System prompt")
            mock_builder.return_value = mock_builder_instance

            system_prompt, messages = await service._build_prompt(
                db=mock_db,
                db_agent=sample_db_agent,
                conversation_history=None,
                attachment_context="",
                context_text="# Retrieved Context\nSome relevant info",
                message="Hello",
                perf_config={},
            )

            assert "Retrieved Context" in system_prompt
            assert "Cite sources" in system_prompt

    @pytest.mark.asyncio
    async def test_build_prompt_with_attachments(self, mock_agent_loader, mock_chat_service, mock_db, sample_db_agent):
        """Test prompt building with attachments."""
        from src.services.agents.chat_stream_service import ChatStreamService

        service = ChatStreamService(mock_agent_loader, mock_chat_service)

        with patch("src.services.agents.prompt_builder.SystemPromptBuilder") as mock_builder:
            mock_builder_instance = Mock()
            mock_builder_instance.build_enhanced_prompt = AsyncMock(
                return_value="System prompt\n\n[Attachment: file.pdf content]"
            )
            mock_builder.return_value = mock_builder_instance

            system_prompt, messages = await service._build_prompt(
                db=mock_db,
                db_agent=sample_db_agent,
                conversation_history=None,
                attachment_context="[Attachment: file.pdf content]",
                context_text="",
                message="Hello",
                perf_config={},
            )

            assert "[Attachment: file.pdf content]" in system_prompt

    @pytest.mark.asyncio
    async def test_build_prompt_summarizes_a_long_conversation(
        self, mock_agent_loader, mock_chat_service, mock_db, sample_db_agent
    ):
        """A conversation due a new summary gets it written in the background; this turn keeps its history."""
        from types import SimpleNamespace

        from src.services.agents.chat_stream_service import ChatStreamService

        service = ChatStreamService(mock_agent_loader, mock_chat_service)
        history = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i}"} for i in range(30)]
        llm_client = Mock()
        llm_client.config.model_name = "claude-sonnet-4-6"
        conversation_id = str(uuid.uuid4())
        row = SimpleNamespace(context_summary="Earlier summary", summary_message_count=20, message_count=80)
        mock_db.execute = AsyncMock(return_value=Mock(one_or_none=Mock(return_value=row)))
        read_session = Mock(return_value=Mock(__aenter__=AsyncMock(return_value=mock_db), __aexit__=AsyncMock()))

        with (
            patch("src.services.agents.chat_stream_service.get_async_read_session_factory", return_value=read_session),
            patch("src.services.agents.prompt_builder.SystemPromptBuilder") as mock_builder,
            patch("src.services.agents.chat_stream_service.get_conversation_cache") as mock_cache,
            patch("src.services.agents.chat_stream_service._schedule_summary_refresh") as schedule,
        ):
            mock_builder.return_value.build_enhanced_prompt = AsyncMock(return_value="System prompt")
            mock_cache.return_value.get_conversation_summary = AsyncMock(return_value="Earlier summary")
            mock_cache.return_value.set_conversation_summary = AsyncMock()

            system_prompt, messages = await service._build_prompt(
                db=mock_db,
                db_agent=sample_db_agent,
                conversation_history=history,
                attachment_context="",
                context_text="",
                message="Hello",
                perf_config={},
                conversation_id=conversation_id,
                llm_client=llm_client,
            )

        kwargs = schedule.call_args.kwargs
        assert kwargs["conversation_id"] == conversation_id
        assert kwargs["existing_summary"] == "Earlier summary"
        assert kwargs["message_count"] == 80  # the conversation's total, not the capped history
        assert kwargs["tenant_id"] == sample_db_agent.tenant_id
        assert "Earlier summary" in system_prompt
        assert any("Hello" in m.get("content", "") for m in messages if m.get("role") == "user")

    @pytest.mark.asyncio
    async def test_build_prompt_does_not_resummarize_a_conversation_with_few_new_messages(
        self, mock_agent_loader, mock_chat_service, mock_db, sample_db_agent
    ):
        """A cached summary used to count as covering nothing, so every turn waited for a new one."""
        from types import SimpleNamespace

        from src.services.agents.chat_stream_service import ChatStreamService

        service = ChatStreamService(mock_agent_loader, mock_chat_service)
        history = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i}"} for i in range(50)]
        llm_client = Mock()
        llm_client.config.model_name = "claude-sonnet-4-6"
        row = SimpleNamespace(context_summary="Summary", summary_message_count=62, message_count=64)
        mock_db.execute = AsyncMock(return_value=Mock(one_or_none=Mock(return_value=row)))
        read_session = Mock(return_value=Mock(__aenter__=AsyncMock(return_value=mock_db), __aexit__=AsyncMock()))

        with (
            patch("src.services.agents.chat_stream_service.get_async_read_session_factory", return_value=read_session),
            patch("src.services.agents.prompt_builder.SystemPromptBuilder") as mock_builder,
            patch("src.services.agents.chat_stream_service.get_conversation_cache") as mock_cache,
            patch("src.services.agents.chat_stream_service._schedule_summary_refresh") as schedule,
        ):
            mock_builder.return_value.build_enhanced_prompt = AsyncMock(return_value="System prompt")
            mock_cache.return_value.get_conversation_summary = AsyncMock(return_value="Summary")
            await service._build_prompt(
                db=mock_db,
                db_agent=sample_db_agent,
                conversation_history=history,
                attachment_context="",
                context_text="",
                message="Hello",
                perf_config={},
                conversation_id=str(uuid.uuid4()),
                llm_client=llm_client,
            )

        schedule.assert_not_called()

    @pytest.mark.asyncio
    async def test_build_prompt_with_history(self, mock_agent_loader, mock_chat_service, mock_db, sample_db_agent):
        """Test prompt building with conversation history."""
        from src.services.agents.chat_stream_service import ChatStreamService

        service = ChatStreamService(mock_agent_loader, mock_chat_service)

        with patch("src.services.agents.prompt_builder.SystemPromptBuilder") as mock_builder:
            mock_builder_instance = Mock()
            mock_builder_instance.build_enhanced_prompt = AsyncMock(return_value="System prompt")
            mock_builder.return_value = mock_builder_instance

            with patch("src.services.agents.chat_stream_service.get_conversation_cache") as mock_cache:
                mock_cache_instance = Mock()
                mock_cache_instance.get_conversation_summary = AsyncMock(return_value=None)
                mock_cache.return_value = mock_cache_instance

                with patch("src.services.agents.context_manager.ContextManager") as mock_context:
                    mock_context_instance = Mock()
                    mock_context_instance.build_context.return_value = {
                        "strategy_used": "combined",
                        "estimated_tokens": 100,
                        "compression_applied": False,
                        "has_summary": False,
                        "context_parts": [
                            {
                                "type": "recent_messages",
                                "content": [
                                    {"role": "user", "content": "Previous message"},
                                    {"role": "assistant", "content": "Previous response"},
                                ],
                            }
                        ],
                    }
                    mock_context.return_value = mock_context_instance

                    history = [
                        {"role": "user", "content": "Previous message"},
                        {"role": "assistant", "content": "Previous response"},
                    ]

                    system_prompt, messages = await service._build_prompt(
                        db=mock_db,
                        db_agent=sample_db_agent,
                        conversation_history=history,
                        attachment_context="",
                        context_text="",
                        message="Hello",
                        perf_config={},
                    )

                    # Messages should include history and current message
                    assert len(messages) >= 1
                    # Check that messages contains the current user message
                    user_messages = [m for m in messages if m.get("role") == "user"]
                    assert any("Hello" in m.get("content", "") for m in user_messages)

    @pytest.mark.asyncio
    async def test_build_prompt_with_page_context_current_turn(
        self, mock_agent_loader, mock_chat_service, mock_db, sample_db_agent
    ):
        """Test page_context on the current turn is prefixed into the last user message."""
        from src.services.agents.chat_stream_service import ChatStreamService

        service = ChatStreamService(mock_agent_loader, mock_chat_service)

        with patch("src.services.agents.prompt_builder.SystemPromptBuilder") as mock_builder:
            mock_builder_instance = Mock()
            mock_builder_instance.build_enhanced_prompt = AsyncMock(return_value="System prompt")
            mock_builder.return_value = mock_builder_instance

            _, messages = await service._build_prompt(
                db=mock_db,
                db_agent=sample_db_agent,
                conversation_history=None,
                attachment_context="",
                context_text="",
                message="Hello",
                perf_config={},
                page_context={"entity_id": "usr_123"},
            )

            user_messages = [m for m in messages if m.get("role") == "user"]
            assert len(user_messages) == 1
            assert "[Page context" in user_messages[0]["content"]
            assert '"entity_id": "usr_123"' in user_messages[0]["content"]
            assert user_messages[0]["content"].endswith("Hello")

    @pytest.mark.asyncio
    async def test_build_prompt_with_page_context_in_history(
        self, mock_agent_loader, mock_chat_service, mock_db, sample_db_agent
    ):
        """Test a historical user turn's stored page_context is prefixed into its content."""
        from src.services.agents.chat_stream_service import ChatStreamService

        service = ChatStreamService(mock_agent_loader, mock_chat_service)

        with patch("src.services.agents.prompt_builder.SystemPromptBuilder") as mock_builder:
            mock_builder_instance = Mock()
            mock_builder_instance.build_enhanced_prompt = AsyncMock(return_value="System prompt")
            mock_builder.return_value = mock_builder_instance

            with patch("src.services.agents.chat_stream_service.get_conversation_cache") as mock_cache:
                mock_cache_instance = Mock()
                mock_cache_instance.get_conversation_summary = AsyncMock(return_value=None)
                mock_cache.return_value = mock_cache_instance

                history = [
                    {
                        "role": "user",
                        "content": "what's their plan?",
                        "page_context": {"entity_id": "usr_123"},
                    },
                    {"role": "assistant", "content": "They're on the Pro plan."},
                ]

                _, messages = await service._build_prompt(
                    db=mock_db,
                    db_agent=sample_db_agent,
                    conversation_history=history,
                    attachment_context="",
                    context_text="",
                    message="what about their trips?",
                    perf_config={},
                )

                user_messages = [m for m in messages if m.get("role") == "user"]
                assert any(
                    "[Page context" in m["content"] and "what's their plan?" in m["content"] for m in user_messages
                )


class TestStreamWithoutTools:
    """Tests for _stream_without_tools method."""

    @pytest.mark.asyncio
    async def test_stream_without_tools_success(self, mock_agent_loader, mock_chat_service):
        """Test streaming without tools."""
        from src.services.agents.chat_stream_service import ChatStreamService, StreamState

        service = ChatStreamService(mock_agent_loader, mock_chat_service)

        agent = Mock()

        async def mock_stream(prompt):
            yield "Hello "
            yield "World!"

        agent.llm_client.generate_content_stream = mock_stream

        state = StreamState(assistant_chunks=[], chart_data=[])
        start_time = 1000.0

        events = []
        async for event in service._stream_without_tools(agent, start_time, state, prompt="test prompt"):
            events.append(event)

        # Should have events for chunks
        assert len(events) >= 2
        assert len(state.assistant_chunks) == 2
        assert "".join(state.assistant_chunks) == "Hello World!"


class TestStreamWithTools:
    """Tests for _stream_with_tools method."""

    @pytest.fixture(autouse=True)
    def patch_compute_resolver(self):
        with patch(
            "src.services.compute.resolver.build_compute_session_for_agent",
            new_callable=AsyncMock,
            return_value=None,
        ):
            yield

    @pytest.mark.asyncio
    async def test_stream_with_tools_text_event(
        self,
        mock_agent_loader,
        mock_chat_service,
        mock_output_sanitizer,
        mock_db,
        sample_db_agent,
        sample_agent,
    ):
        """Test streaming with tools handles text events."""
        from src.services.agents.chat_stream_service import ChatStreamService, StreamState

        service = ChatStreamService(mock_agent_loader, mock_chat_service, output_sanitizer=mock_output_sanitizer)

        state = StreamState(assistant_chunks=[], chart_data=[])
        start_time = 1000.0

        with patch("src.services.agents.function_calling.FunctionCallingHandler") as mock_handler:

            async def mock_stream(*args, **kwargs):
                yield {"type": "text", "content": "Hello"}
                yield {"type": "text", "content": " World"}

            mock_handler_instance = Mock()
            mock_handler_instance.generate_with_functions_stream = mock_stream
            mock_handler.return_value = mock_handler_instance

            events = []
            async for event in service._stream_with_tools(
                agent=sample_agent,
                db_agent=sample_db_agent,
                prompt="test",
                messages=[{"role": "user", "content": "test"}],
                tool_names=["tool1"],
                trace_id=None,
                conversation_uuid=None,
                user_message_id=None,
                start_time=start_time,
                state=state,
                db=mock_db,
            ):
                events.append(event)

            # Should have events including first_token and chunks
            assert len(events) >= 2

    @pytest.mark.asyncio
    async def test_stream_with_tools_function_call_event(
        self,
        mock_agent_loader,
        mock_chat_service,
        mock_output_sanitizer,
        mock_db,
        sample_db_agent,
        sample_agent,
    ):
        """Test streaming with tools handles function call events."""
        from src.services.agents.chat_stream_service import ChatStreamService, StreamState

        service = ChatStreamService(mock_agent_loader, mock_chat_service, output_sanitizer=mock_output_sanitizer)

        state = StreamState(assistant_chunks=[], chart_data=[])
        start_time = 1000.0

        with patch("src.services.agents.function_calling.FunctionCallingHandler") as mock_handler:

            async def mock_stream(*args, **kwargs):
                yield {"type": "function_call", "name": "search_tool"}
                yield {"type": "function_result", "name": "search_tool", "result": "data"}

            mock_handler_instance = Mock()
            mock_handler_instance.generate_with_functions_stream = mock_stream
            mock_handler.return_value = mock_handler_instance

            events = []
            async for event in service._stream_with_tools(
                agent=sample_agent,
                db_agent=sample_db_agent,
                prompt="test",
                messages=[{"role": "user", "content": "test"}],
                tool_names=["search_tool"],
                trace_id=None,
                conversation_uuid=None,
                user_message_id=None,
                start_time=start_time,
                state=state,
                db=mock_db,
            ):
                events.append(event)

            # Should have status events for tool usage
            assert len(events) >= 2
            assert any("search_tool" in str(e) for e in events)

    @pytest.mark.asyncio
    async def test_stream_with_tools_chart_event(
        self,
        mock_agent_loader,
        mock_chat_service,
        mock_output_sanitizer,
        mock_db,
        sample_db_agent,
        sample_agent,
    ):
        """Test streaming with tools handles chart events."""
        from src.services.agents.chat_stream_service import ChatStreamService, StreamState

        service = ChatStreamService(mock_agent_loader, mock_chat_service, output_sanitizer=mock_output_sanitizer)

        state = StreamState(assistant_chunks=[], chart_data=[])
        start_time = 1000.0

        with patch("src.services.agents.function_calling.FunctionCallingHandler") as mock_handler:

            async def mock_stream(*args, **kwargs):
                yield {
                    "type": "chart",
                    "chart": {
                        "chart_type": "bar",
                        "title": "Test Chart",
                        "data": {"x": [1, 2], "y": [3, 4]},
                        "config": {},
                    },
                }

            mock_handler_instance = Mock()
            mock_handler_instance.generate_with_functions_stream = mock_stream
            mock_handler.return_value = mock_handler_instance

            events = []
            async for event in service._stream_with_tools(
                agent=sample_agent,
                db_agent=sample_db_agent,
                prompt="test",
                messages=[{"role": "user", "content": "test"}],
                tool_names=["chart_tool"],
                trace_id=None,
                conversation_uuid=None,
                user_message_id=None,
                start_time=start_time,
                state=state,
                db=mock_db,
            ):
                events.append(event)

            # Should have chart data in state
            assert len(state.chart_data) == 1
            assert state.chart_data[0]["type"] == "bar"
            assert state.chart_data[0]["title"] == "Test Chart"

    @pytest.mark.asyncio
    async def test_a_saved_chart_keeps_what_a_tool_display_added(
        self,
        mock_agent_loader,
        mock_chat_service,
        mock_output_sanitizer,
        mock_db,
        sample_db_agent,
        sample_agent,
    ):
        from src.services.agents.chat_stream_service import ChatStreamService, StreamState

        service = ChatStreamService(mock_agent_loader, mock_chat_service, output_sanitizer=mock_output_sanitizer)
        state = StreamState(assistant_chunks=[], chart_data=[])
        summary = {"value": "57.0%", "label": "Activation rate"}

        with patch("src.services.agents.function_calling.FunctionCallingHandler") as mock_handler:

            async def mock_stream(*args, **kwargs):
                yield {
                    "type": "chart",
                    "chart": {
                        "chart_type": "bar",
                        "title": "Rate",
                        "data": {"labels": ["Jan"], "datasets": [{"label": "Rate", "data": [57]}]},
                        "summary": summary,
                        "label_title": "Month",
                        "label_format": "month",
                        "prefix": "",
                        "suffix": "%",
                        "view": "table",
                    },
                }

            mock_handler_instance = Mock()
            mock_handler_instance.generate_with_functions_stream = mock_stream
            mock_handler.return_value = mock_handler_instance

            async for _ in service._stream_with_tools(
                agent=sample_agent,
                db_agent=sample_db_agent,
                prompt="test",
                messages=[{"role": "user", "content": "test"}],
                tool_names=["any_tool"],
                trace_id=None,
                conversation_uuid=None,
                user_message_id=None,
                start_time=1000.0,
                state=state,
                db=mock_db,
            ):
                pass

        saved = state.chart_data[0]
        assert saved["summary"] == summary
        assert (saved["label_title"], saved["suffix"], saved["view"]) == ("Month", "%", "table")
        assert saved["label_format"] == "month"
        assert "prefix" not in saved  # an empty one is not stored

    @pytest.mark.asyncio
    async def test_rich_parts_are_sent_on_and_kept_for_the_saved_answer(
        self,
        mock_agent_loader,
        mock_chat_service,
        mock_output_sanitizer,
        mock_db,
        sample_db_agent,
        sample_agent,
    ):
        from src.services.agents.chat_stream_service import ChatStreamService, StreamState, _delivers_reply

        service = ChatStreamService(mock_agent_loader, mock_chat_service, output_sanitizer=mock_output_sanitizer)
        state = StreamState(assistant_chunks=[], chart_data=[])
        first = [{"type": "card", "title": "Trip #1"}, {"type": "progress", "id": "review", "title": "1 of 2"}]
        second = [{"type": "progress", "id": "review", "title": "2 of 2"}]

        with patch("src.services.agents.function_calling.FunctionCallingHandler") as mock_handler:

            async def mock_stream(*args, **kwargs):
                yield {"type": "blocks", "blocks": first}
                yield {"type": "blocks", "blocks": second}

            mock_handler_instance = Mock()
            mock_handler_instance.generate_with_functions_stream = mock_stream
            mock_handler.return_value = mock_handler_instance

            sent = [
                event
                async for event in service._stream_with_tools(
                    agent=sample_agent,
                    db_agent=sample_db_agent,
                    prompt="test",
                    messages=[{"role": "user", "content": "test"}],
                    tool_names=["any_tool"],
                    trace_id=None,
                    conversation_uuid=None,
                    user_message_id=None,
                    start_time=1000.0,
                    state=state,
                    db=mock_db,
                )
            ]

        events = [json.loads(event[len("data: ") :]) for event in sent if '"type": "blocks"' in event]
        assert [event["blocks"] for event in events] == [first, second]
        # part of the reply: once one is sent, the message counts
        assert all(_delivers_reply(event) for event in sent if '"type": "blocks"' in event)
        # the later progress part took the earlier one's place
        assert state.blocks_data == [first[0], second[0]]

    @pytest.mark.asyncio
    async def test_stream_with_tools_forwards_card_set_event(
        self,
        mock_agent_loader,
        mock_chat_service,
        mock_output_sanitizer,
        mock_db,
        sample_db_agent,
        sample_agent,
    ):
        """card_set events from the tool-calling loop must be forwarded as SSE events
        (Slack's slack_message_handler.py reads this generator directly and relies on
        the event reaching it to post a Slack `card` block set)."""
        from src.services.agents.chat_stream_service import ChatStreamService, StreamState

        service = ChatStreamService(mock_agent_loader, mock_chat_service, output_sanitizer=mock_output_sanitizer)

        state = StreamState(assistant_chunks=[], chart_data=[])
        start_time = 1000.0

        with patch("src.services.agents.function_calling.FunctionCallingHandler") as mock_handler:

            async def mock_stream(*args, **kwargs):
                yield {"type": "card_set", "cards": [{"title": "Result 1"}]}

            mock_handler_instance = Mock()
            mock_handler_instance.generate_with_functions_stream = mock_stream
            mock_handler.return_value = mock_handler_instance

            events = []
            async for event in service._stream_with_tools(
                agent=sample_agent,
                db_agent=sample_db_agent,
                prompt="test",
                messages=[{"role": "user", "content": "test"}],
                tool_names=["web_search"],
                trace_id=None,
                conversation_uuid=None,
                user_message_id=None,
                start_time=start_time,
                state=state,
                db=mock_db,
            ):
                events.append(event)

            assert any('"type": "card_set"' in str(e) for e in events)

    @pytest.mark.asyncio
    async def test_stream_with_tools_forwards_video_event(
        self,
        mock_agent_loader,
        mock_chat_service,
        mock_output_sanitizer,
        mock_db,
        sample_db_agent,
        sample_agent,
    ):
        """video events from the tool-calling loop must be forwarded as SSE events
        (Slack's slack_message_handler.py reads this generator directly and relies on
        the event reaching it to post a Slack `video` block)."""
        from src.services.agents.chat_stream_service import ChatStreamService, StreamState

        service = ChatStreamService(mock_agent_loader, mock_chat_service, output_sanitizer=mock_output_sanitizer)

        state = StreamState(assistant_chunks=[], chart_data=[])
        start_time = 1000.0

        with patch("src.services.agents.function_calling.FunctionCallingHandler") as mock_handler:

            async def mock_stream(*args, **kwargs):
                yield {
                    "type": "video",
                    "video_url": "https://www.youtube.com/embed/abc123",
                    "thumbnail_url": "https://img.example.com/abc123.jpg",
                    "title": "How Slack Works",
                }

            mock_handler_instance = Mock()
            mock_handler_instance.generate_with_functions_stream = mock_stream
            mock_handler.return_value = mock_handler_instance

            events = []
            async for event in service._stream_with_tools(
                agent=sample_agent,
                db_agent=sample_db_agent,
                prompt="test",
                messages=[{"role": "user", "content": "test"}],
                tool_names=["internal_youtube_get_transcript"],
                trace_id=None,
                conversation_uuid=None,
                user_message_id=None,
                start_time=start_time,
                state=state,
                db=mock_db,
            ):
                events.append(event)

            assert any('"type": "video"' in str(e) for e in events)


class TestMessageIsCountedWhenTheReplyGoesOut:
    """
    The public stream marks the plan-allowance unit as used the moment any part of the reply is about to reach the
    client, for every kind of agent. A client that disconnects, or a failure after content went out, cannot get the
    reply for free; the unit is only given back when nothing was delivered.
    """

    @staticmethod
    def _service():
        from src.services.agents.chat_stream_service import ChatStreamService

        return ChatStreamService(Mock(), Mock())

    @staticmethod
    def _inner(events, seen):
        async def fake_inner(self, *args, _quota_run=None, **kwargs):
            try:
                for event in events:
                    yield event
            finally:
                seen["settled_at_cleanup"] = _quota_run.settled

        return fake_inner

    async def _consume(self, events, stop_after):
        from src.helpers.streaming_helpers import (
            generate_chunk_event,  # noqa: F401  (documents the event format the wrapper reads)
        )
        from src.services.agents.chat_stream_service import ChatStreamService

        seen = {}
        with patch.object(ChatStreamService, "_stream_agent_response", self._inner(events, seen)):
            stream = self._service().stream_agent_response(agent_name="a", message="m")
            received = []
            async for event in stream:
                received.append(event)
                if len(received) == stop_after:
                    break
            await stream.aclose()  # what a client disconnect does
        return seen["settled_at_cleanup"]

    async def test_disconnecting_after_the_first_text_still_counts_the_message(self):
        from src.helpers.streaming_helpers import generate_chunk_event, generate_start_event, generate_status_event

        events = [
            await generate_start_event("a", 0.0),
            await generate_status_event("thinking"),
            await generate_chunk_event("Hello"),
            await generate_chunk_event(" world"),
        ]
        assert await self._consume(events, stop_after=3) is True

    async def test_disconnecting_before_any_reply_gives_the_unit_back(self):
        from src.helpers.streaming_helpers import generate_start_event, generate_status_event

        events = [await generate_start_event("a", 0.0), await generate_status_event("thinking")]
        assert await self._consume(events, stop_after=2) is False

    async def test_an_error_before_any_reply_gives_the_unit_back(self):
        from src.helpers.streaming_helpers import generate_error_event, generate_start_event

        events = [await generate_start_event("a", 0.0), await generate_error_event("model unavailable")]
        assert await self._consume(events, stop_after=99) is False

    @pytest.mark.parametrize(
        "event_type",
        ["chunk", "done", "chart", "card_set", "diagram", "form", "generated_image", "generated_video",
         "infographic", "video", "vehicle_map"],
    )  # fmt: skip
    async def test_every_kind_of_reply_content_counts(self, event_type):
        from src.helpers.streaming_helpers import generate_sse_event

        assert await self._consume([await generate_sse_event(event_type, {"x": 1})], stop_after=1) is True

    @pytest.mark.parametrize("event_type", ["start", "status", "tool_status", "llm_call", "first_token", "error"])
    async def test_progress_events_alone_do_not_count(self, event_type):
        from src.helpers.streaming_helpers import generate_sse_event

        assert await self._consume([await generate_sse_event(event_type, {"x": 1})], stop_after=1) is False

    async def test_a_completed_tool_call_counts_even_with_no_text_yet(self):
        """Reproduces getting a tool's side effects (an email sent, data written) for free by disconnecting."""
        from src.helpers.streaming_helpers import generate_tool_status_event

        started = await generate_tool_status_event("send_email", "started")
        completed = await generate_tool_status_event("send_email", "completed")
        assert await self._consume([started], stop_after=1) is False
        assert await self._consume([started, completed], stop_after=2) is True

    async def test_a_finished_sub_agent_counts_but_a_started_one_does_not(self):
        from src.helpers.streaming_helpers import generate_sse_event

        start = await generate_sse_event("workflow_event", {"event_type": "sub_agent_start", "agent_name": "a"})
        done = await generate_sse_event(
            "workflow_event", {"event_type": "sub_agent_complete", "agent_name": "a", "output_preview": "result"}
        )
        assert await self._consume([start], stop_after=1) is False
        assert await self._consume([start, done], stop_after=2) is True

    async def test_an_approval_request_counts(self):
        from src.helpers.streaming_helpers import generate_sse_event

        assert await self._consume([await generate_sse_event("approval_required", {"id": "x"})], stop_after=1) is True

    def test_the_inner_stream_queues_the_deduction_once_and_cleans_up_in_one_shielded_step(self):
        """Reproduces a cancellation in the quota release skipping the run-lease release and the session close."""
        import ast
        import inspect
        import textwrap

        from src.services.agents.chat_stream_service import ChatStreamService

        tree = ast.parse(textwrap.dedent(inspect.getsource(ChatStreamService._stream_agent_response)))
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)]
        assert sum(getattr(c.func, "attr", "") == "queue_credit_deduction" for c in calls) == 1

        outer_try = next(n for n in tree.body[0].body if isinstance(n, ast.Try) and n.finalbody)
        shielded = [
            n
            for n in ast.walk(ast.Module(body=outer_try.finalbody, type_ignores=[]))
            if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "shield"
        ]
        assert len(shielded) == 1 and getattr(shielded[0].args[0].func, "id", "") == "_cleanup"
