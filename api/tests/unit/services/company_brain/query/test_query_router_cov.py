"""Unit tests for the Company Brain query router."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.company_brain.query import router
from src.services.company_brain.query.router import QueryIntent, classify_query

SETTINGS = "src.config.settings.get_settings"
DOMAINS = "src.services.company_brain.domain_service.get_domains_cached"


def _llm(payload):
    content = payload if isinstance(payload, str) or payload is None else json.dumps(payload)
    response = MagicMock()
    response.choices = [MagicMock(message=MagicMock(content=content))]
    return AsyncMock(return_value=response)


def _settings(**kw):
    return patch(SETTINGS, return_value=SimpleNamespace(company_brain_query_router_model="router-model", **kw))


class TestBuildSystemPrompt:
    def test_no_domains_uses_source_type_prompt(self):
        assert router._build_system_prompt([]) is router._SYSTEM_PROMPT_NO_DOMAINS

    def test_domains_are_listed_with_optional_description(self):
        prompt = router._build_system_prompt(
            [{"slug": "eng", "description": "Engineering docs"}, {"slug": "ops", "description": ""}]
        )
        assert "  - eng — Engineering docs\n  - ops\n" in prompt
        assert "{domain_context}" not in prompt


class TestDefaultIntent:
    @pytest.mark.parametrize(
        ("query", "intent", "tiers"),
        [
            ("What shipped TODAY?", "recent", ["hot"]),
            ("who reviewed the pull request", "code", ["hot"]),
            ("when did we originally adopt kafka", "cross_source", ["hot", "warm"]),
            ("tell me about onboarding", "cross_source", ["hot"]),
        ],
    )
    def test_heuristics(self, query, intent, tiers):
        out = router._default_intent(query)
        assert (out.intent, out.tiers) == (intent, tiers)
        assert out.domains == []


class TestClassifyQuery:
    async def test_parses_llm_json_with_domain_context(self):
        payload = {
            "intent": "deep_doc",
            "domains": ["eng"],
            "time_from": "2024-01-01",
            "time_to": None,
            "entities": ["alice"],
            "use_pageindex": True,
            "tiers": ["hot", "warm"],
        }
        db = object()
        domains = [{"slug": "eng", "description": "Engineering"}]
        with (
            _settings(company_brain_enable_pageindex=True),
            patch(DOMAINS, AsyncMock(return_value=domains)) as get_domains,
            patch("litellm.acompletion", _llm(payload)) as llm,
        ):
            out = await classify_query("how does billing work?", tenant_id="t1", db=db)

        assert out == QueryIntent(
            intent="deep_doc",
            domains=["eng"],
            time_from="2024-01-01",
            entities=["alice"],
            use_pageindex=True,
            tiers=["hot", "warm"],
        )
        get_domains.assert_awaited_once_with("t1", db)
        kwargs = llm.await_args.kwargs
        assert kwargs["model"] == "router-model"
        assert kwargs["temperature"] == 0
        assert "  - eng — Engineering" in kwargs["messages"][0]["content"]
        assert kwargs["messages"][1] == {"role": "user", "content": "how does billing work?"}

    async def test_pageindex_requires_feature_flag_and_bad_tiers_are_normalised(self):
        payload = {"use_pageindex": True, "tiers": "warm", "source_types": ["slack"]}
        with _settings(company_brain_enable_pageindex=False), patch("litellm.acompletion", _llm(payload)) as llm:
            out = await classify_query("q")

        assert out == QueryIntent(intent="cross_source", source_types=["slack"], use_pageindex=False, tiers=["hot"])
        assert llm.await_args.kwargs["messages"][0]["content"] == router._SYSTEM_PROMPT_NO_DOMAINS

    async def test_empty_llm_content_gives_defaults(self):
        with _settings(), patch("litellm.acompletion", _llm(None)):
            assert await classify_query("q") == QueryIntent()

    async def test_domain_load_failure_still_classifies(self):
        with (
            _settings(),
            patch(DOMAINS, AsyncMock(side_effect=RuntimeError("db down"))),
            patch("litellm.acompletion", _llm({"intent": "entity"})) as llm,
        ):
            out = await classify_query("who is alice", tenant_id="t1", db=object())

        assert out.intent == "entity"
        assert llm.await_args.kwargs["messages"][0]["content"] == router._SYSTEM_PROMPT_NO_DOMAINS

    async def test_llm_failure_falls_back_to_heuristics(self):
        with _settings(), patch("litellm.acompletion", AsyncMock(side_effect=RuntimeError("rate limited"))):
            out = await classify_query("what is the latest status")
        assert out == QueryIntent(intent="recent", tiers=["hot"])

    async def test_invalid_json_falls_back_to_heuristics(self):
        with _settings(), patch("litellm.acompletion", _llm("not json")):
            out = await classify_query("history of the commit")
        assert out == QueryIntent(intent="code", tiers=["hot", "warm"])
