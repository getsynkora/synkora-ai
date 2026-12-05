"""Unit tests for the unified Company Brain query pipeline."""

import dataclasses
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.company_brain.query.brain_query import query_brain
from src.services.company_brain.query.router import QueryIntent

Q = "src.services.company_brain.query"


@pytest.fixture
def pipeline():
    intent = QueryIntent(intent="recent", domains=["eng"])
    assembled = {"context": "ctx", "citations": [], "token_count": 3, "result_count": 1}
    with (
        patch(f"{Q}.router.classify_query", AsyncMock(return_value=intent)) as classify,
        patch(f"{Q}.rerank_cache.get_cached", AsyncMock(return_value=None)) as get_cached,
        patch(f"{Q}.rerank_cache.set_cached", AsyncMock()) as set_cached,
        patch(f"{Q}.retriever.retrieve", AsyncMock(return_value=["r1"])) as retrieve,
        patch(f"{Q}.assembler.assemble", MagicMock(return_value=assembled)) as assemble,
    ):
        yield {
            "intent": intent,
            "assembled": assembled,
            "classify": classify,
            "get_cached": get_cached,
            "set_cached": set_cached,
            "retrieve": retrieve,
            "assemble": assemble,
        }


async def test_cache_miss_runs_full_pipeline(pipeline):
    db = object()
    out = await query_brain("t1", "what happened?", limit=5, db=db, max_tokens=99)

    assert out == {"context": "ctx", "citations": [], "token_count": 3, "result_count": 1, "cache_hit": False}
    intent_dict = dataclasses.asdict(pipeline["intent"])
    pipeline["classify"].assert_awaited_once_with(query="what happened?", tenant_id="t1", db=db)
    pipeline["get_cached"].assert_awaited_once_with("t1", "what happened?", intent_dict)
    pipeline["retrieve"].assert_awaited_once_with(
        tenant_id="t1", query="what happened?", intent=pipeline["intent"], limit=5, db=db
    )
    pipeline["assemble"].assert_called_once_with(results=["r1"], query="what happened?", max_tokens=99)
    pipeline["set_cached"].assert_awaited_once()
    assert pipeline["set_cached"].await_args.args[:3] == ("t1", "what happened?", intent_dict)


async def test_cache_hit_short_circuits(pipeline):
    pipeline["get_cached"].return_value = {"context": "cached"}
    out = await query_brain("t1", "q")
    assert out == {"context": "cached", "cache_hit": True}
    pipeline["retrieve"].assert_not_awaited()
    pipeline["assemble"].assert_not_called()
    pipeline["set_cached"].assert_not_awaited()


async def test_caller_overrides_replace_router_output(pipeline):
    await query_brain("t1", "q", domains=["ops"], tiers=["hot", "warm"])

    assert pipeline["intent"].domains == ["ops"]
    assert pipeline["intent"].tiers == ["hot", "warm"]
    cached_intent = pipeline["get_cached"].await_args.args[2]
    assert cached_intent["domains"] == ["ops"]
    assert cached_intent["tiers"] == ["hot", "warm"]
