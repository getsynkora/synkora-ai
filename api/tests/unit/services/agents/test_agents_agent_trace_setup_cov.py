"""Unit tests for src/services/agents/agent_trace_setup.py."""

from unittest.mock import AsyncMock, MagicMock, patch

from src.config.settings import settings
from src.services.agents import agent_trace_setup as mod


def _es(index_exists=False):
    es = MagicMock()
    es.ilm.put_lifecycle = AsyncMock()
    es.indices.put_index_template = AsyncMock()
    es.indices.exists = AsyncMock(return_value=index_exists)
    es.indices.create = AsyncMock()
    return es


async def test_setup_skipped_when_tracing_disabled():
    get_client = AsyncMock()
    with (
        patch.object(settings, "agent_trace_enabled", False),
        patch("src.services.agents.agent_trace_service._get_es_client", get_client),
    ):
        await mod.setup_agent_trace()
    get_client.assert_not_awaited()


async def test_setup_creates_policy_template_and_index():
    es = _es(index_exists=False)
    with (
        patch.object(settings, "agent_trace_enabled", True),
        patch.object(settings, "agent_trace_index", "agent-events"),
        patch.object(settings, "agent_trace_retention_days", 14),
        patch("src.services.agents.agent_trace_service._get_es_client", AsyncMock(return_value=es)),
    ):
        await mod.setup_agent_trace()

    policy = es.ilm.put_lifecycle.await_args.kwargs
    assert policy["name"] == mod._ILM_POLICY_NAME
    assert policy["body"]["policy"]["phases"]["delete"]["min_age"] == "14d"

    template = es.indices.put_index_template.await_args.kwargs
    assert template["name"] == mod._INDEX_TEMPLATE_NAME
    assert template["body"]["index_patterns"] == ["agent-events*"]
    assert template["body"]["template"]["settings"]["index.lifecycle.name"] == mod._ILM_POLICY_NAME
    assert template["body"]["template"]["mappings"]["properties"]["tenant_id"] == {"type": "keyword"}

    es.indices.exists.assert_awaited_once_with(index="agent-events")
    es.indices.create.assert_awaited_once_with(index="agent-events")


async def test_existing_index_is_not_recreated():
    es = _es(index_exists=True)
    await mod._ensure_index(es, "agent-events")
    es.indices.create.assert_not_awaited()


async def test_elasticsearch_failure_never_blocks_startup(caplog):
    es = _es()
    es.ilm.put_lifecycle.side_effect = ConnectionError("es down")
    with (
        patch.object(settings, "agent_trace_enabled", True),
        patch("src.services.agents.agent_trace_service._get_es_client", AsyncMock(return_value=es)),
        caplog.at_level("WARNING", logger=mod.__name__),
    ):
        assert await mod.setup_agent_trace() is None
    es.indices.put_index_template.assert_not_awaited()
    assert any("non-critical" in r.getMessage() for r in caplog.records)
