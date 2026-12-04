"""Unit tests for src/services/agents/tool_embedding_service.py."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents import tool_embedding_service as mod
from src.services.agents.tool_embedding_service import (
    ToolEmbeddingConfig,
    ToolEmbeddingService,
    get_tool_embedding_service,
    initialize_tool_embeddings,
)

TOOLS = [{"name": "search", "description": "Search the web"}]


@pytest.fixture(autouse=True)
def _fresh_singleton(monkeypatch):
    monkeypatch.setattr(ToolEmbeddingService, "_instance", None)
    monkeypatch.setattr(ToolEmbeddingService, "_initialized", False)
    monkeypatch.setattr(mod, "_tool_embedding_service", None)


@pytest.fixture
def ml_client():
    client = MagicMock()
    client.initialize_tools = AsyncMock()
    client.search_tools = AsyncMock(return_value=[("search", 0.9), ("fetch", 0.5)])
    with patch("src.core.ml_client.get_ml_client", return_value=client):
        yield client


def test_singleton_keeps_state_across_constructions():
    first = ToolEmbeddingService()
    first._ready = True
    first._agent_id = "agent-1"
    second = ToolEmbeddingService()
    assert second is first
    assert second.is_initialized() is True


def test_config_defaults():
    config = ToolEmbeddingConfig()
    assert (config.provider, config.model_name, config.config) == ("sentence_transformers", "all-MiniLM-L6-v2", None)


def test_initialize_without_tools_is_noop(ml_client):
    service = ToolEmbeddingService()
    service.initialize([])
    assert service.is_initialized() is False
    ml_client.initialize_tools.assert_not_called()


def test_initialize_sends_tools_to_ml_service(ml_client):
    service = ToolEmbeddingService()
    service.initialize(TOOLS, agent_id="agent-1")
    ml_client.initialize_tools.assert_awaited_once_with(agent_id="agent-1", tools=TOOLS)
    assert service.is_initialized() is True
    assert service._agent_id == "agent-1"


def test_initialize_failure_marks_service_not_ready(ml_client):
    ml_client.initialize_tools.side_effect = RuntimeError("ml service down")
    service = ToolEmbeddingService()
    service._ready = True
    service.initialize(TOOLS, agent_id="agent-1")
    assert service.is_initialized() is False


def test_find_similar_tools_without_agent_returns_empty(ml_client):
    assert ToolEmbeddingService().find_similar_tools("query") == []
    ml_client.search_tools.assert_not_called()


def test_find_similar_tools_uses_initialized_agent(ml_client):
    service = ToolEmbeddingService()
    service.initialize(TOOLS, agent_id="agent-1")
    assert service.find_similar_tools("find stuff", limit=3, score_threshold=0.4) == [("search", 0.9), ("fetch", 0.5)]
    ml_client.search_tools.assert_awaited_once_with(agent_id="agent-1", query="find stuff", limit=3, threshold=0.4)


def test_find_similar_tools_explicit_agent_overrides(ml_client):
    service = ToolEmbeddingService()
    service.initialize(TOOLS, agent_id="agent-1")
    service.find_similar_tools("q", agent_id="agent-2")
    assert ml_client.search_tools.call_args.kwargs["agent_id"] == "agent-2"
    assert ml_client.search_tools.call_args.kwargs["limit"] == 15
    assert ml_client.search_tools.call_args.kwargs["threshold"] == 0.3


def test_find_similar_tools_error_returns_empty(ml_client):
    ml_client.search_tools.side_effect = RuntimeError("timeout")
    assert ToolEmbeddingService().find_similar_tools("q", agent_id="agent-1") == []


def test_find_similar_tool_names(ml_client):
    assert ToolEmbeddingService().find_similar_tool_names("q", agent_id="agent-1") == ["search", "fetch"]


def test_reset_clears_state(ml_client):
    service = ToolEmbeddingService()
    service.initialize(TOOLS, agent_id="agent-1")
    service.reset()
    assert service.is_initialized() is False
    assert service._agent_id is None


def test_get_tool_embedding_service_is_cached():
    first = get_tool_embedding_service()
    assert isinstance(first, ToolEmbeddingService)
    assert get_tool_embedding_service() is first


def test_initialize_tool_embeddings_convenience(ml_client):
    service = initialize_tool_embeddings(TOOLS, provider="openai", model_name="m", config={"k": 1}, agent_id="a9")
    assert service is get_tool_embedding_service()
    assert service.is_initialized() is True
    ml_client.initialize_tools.assert_awaited_once_with(agent_id="a9", tools=TOOLS)
