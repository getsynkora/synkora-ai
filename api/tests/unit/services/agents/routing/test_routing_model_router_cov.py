"""Unit tests for the ModelRouter (routing mode selection + fallback chains)."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.services.agents.routing.intent_classifier import ClassificationResult
from src.services.agents.routing.model_router import ModelRouter, RoutingDecision, get_router

MODULE = "src.services.agents.routing.model_router"


def _cfg(id_, model_name="gpt-4o", *, enabled=True, is_default=False, rules=None, weight=None, provider="openai"):
    return SimpleNamespace(
        id=id_,
        model_name=model_name,
        enabled=enabled,
        is_default=is_default,
        routing_rules=rules,
        routing_weight=weight,
        provider=provider,
    )


def _cls(intent="general", complexity=0.5, tokens=0):
    return ClassificationResult(intent=intent, complexity=complexity, estimated_input_tokens=tokens, intent_scores={})


@pytest.fixture
def router():
    return ModelRouter()


@pytest.mark.unit
class TestSelectDispatch:
    def test_no_enabled_configs_raises(self, router):
        with pytest.raises(ValueError, match="no enabled LLM configurations"):
            router.select("fixed", None, [_cfg("a", enabled=False)], None)

    def test_explicit_config_wins(self, router):
        configs = [_cfg("a", is_default=True), _cfg("b", "gpt-4o-mini")]
        decision = router.select("cost_opt", {}, configs, None, explicit_config_id="b")
        assert decision.routing_mode == "explicit"
        assert decision.primary_config_id == "b"
        assert decision.selected_model == "gpt-4o-mini"
        assert decision.fallback_config_ids == []

    def test_explicit_config_not_found_falls_through_to_mode(self, router):
        configs = [_cfg("a", is_default=True), _cfg("b")]
        decision = router.select("fixed", None, configs, None, explicit_config_id="missing")
        assert decision.routing_mode == "fixed"
        assert decision.primary_config_id == "a"

    def test_explicit_disabled_config_is_ignored(self, router):
        configs = [_cfg("a", is_default=True), _cfg("b", enabled=False)]
        decision = router.select("fixed", None, configs, None, explicit_config_id="b")
        assert decision.primary_config_id == "a"
        assert decision.fallback_config_ids == []

    def test_none_mode_defaults_to_fixed(self, router):
        decision = router.select(None, None, [_cfg("a"), _cfg("b", is_default=True)], None)
        assert decision.routing_mode == "fixed"
        assert decision.primary_config_id == "b"

    def test_unknown_mode_falls_back_to_fixed(self, router):
        decision = router.select("Mystery", None, [_cfg("a"), _cfg("b")], None)
        assert decision.routing_mode == "fixed"
        assert decision.primary_config_id == "a"
        assert decision.fallback_config_ids == ["b"]

    def test_mode_is_case_insensitive(self, router):
        decision = router.select("LATENCY_OPT", None, [_cfg("a", "gpt-4o"), _cfg("b", "gpt-4o-mini")], None)
        assert decision.routing_mode == "latency_opt"

    def test_context_window_filter_drops_small_models(self, router):
        small = _cfg("small", "llama3-70b-8192", is_default=True)
        big = _cfg("big", "gpt-4o")
        decision = router.select("fixed", None, [small, big], _cls(tokens=50_000))
        assert decision.primary_config_id == "big"
        assert decision.fallback_config_ids == []

    def test_context_window_filter_skipped_when_nothing_fits(self, router):
        small = _cfg("small", "llama3-70b-8192", is_default=True)
        other = _cfg("other", "llama3-8b-8192")
        decision = router.select("fixed", None, [small, other], _cls(tokens=50_000))
        assert decision.primary_config_id == "small"
        assert decision.fallback_config_ids == ["other"]

    def test_context_filter_not_applied_without_token_estimate(self, router):
        small = _cfg("small", "llama3-70b-8192", is_default=True)
        decision = router.select("fixed", None, [small, _cfg("big")], _cls(tokens=0))
        assert decision.primary_config_id == "small"


@pytest.mark.unit
class TestFixedMode:
    def test_fallbacks_exclude_fallback_only_configs(self, router):
        configs = [
            _cfg("a"),
            _cfg("b", is_default=True),
            _cfg("fb", rules={"is_fallback": True}),
        ]
        decision = router.select("fixed", None, configs, None)
        assert decision.primary_config_id == "b"
        assert decision.fallback_config_ids == ["a"]
        assert decision.classification is None


@pytest.mark.unit
class TestRoundRobinMode:
    def test_weighted_choice_excludes_fallback_only(self, router):
        a = _cfg("a", weight=3)
        b = _cfg("b", weight=None)
        c = _cfg("c", weight=-5)
        fb = _cfg("fb", rules={"is_fallback": True})
        with patch(f"{MODULE}.random.choices", return_value=[b]) as choices:
            decision = router.select("round_robin", None, [a, b, c, fb], None)

        args, kwargs = choices.call_args
        assert args[0] == [a, b, c]
        assert kwargs["weights"] == [3.0, 1.0, 0.001]
        assert kwargs["k"] == 1
        assert decision.routing_mode == "round_robin"
        assert decision.primary_config_id == "b"
        assert decision.fallback_config_ids == ["a", "c", "fb"]

    def test_only_fallback_configs_are_still_candidates(self, router):
        fb1 = _cfg("fb1", rules={"is_fallback": True})
        fb2 = _cfg("fb2", rules={"is_fallback": True})
        with patch(f"{MODULE}.random.choices", return_value=[fb1]) as choices:
            decision = router.select("round_robin", None, [fb1, fb2], None)
        assert choices.call_args.args[0] == [fb1, fb2]
        assert decision.primary_config_id == "fb1"


@pytest.mark.unit
class TestCostOptMode:
    @pytest.fixture
    def configs(self):
        return [
            _cfg("4o", "gpt-4o"),
            _cfg("mini", "gpt-4o-mini"),
            _cfg("opus", "claude-opus-4-6"),
            _cfg("fb", "gpt-4o-mini", rules={"is_fallback": True}),
        ]

    def test_cheapest_first_without_classification(self, router, configs):
        decision = router.select("cost_opt", None, configs, None)
        assert decision.routing_mode == "cost_opt"
        assert decision.primary_config_id == "mini"
        assert decision.selected_model == "gpt-4o-mini"
        assert decision.fallback_config_ids == ["4o", "opus", "fb"]
        assert decision.classification is None

    def test_budget_cap_excludes_expensive_configs(self, router, configs):
        decision = router.select("cost_opt", {"max_cost_per_1k": 0.006}, configs, _cls())
        assert decision.primary_config_id == "mini"
        assert decision.fallback_config_ids == ["4o", "fb"]

    def test_budget_cap_ignored_when_nothing_affordable(self, router, configs):
        decision = router.select("cost_opt", {"max_cost_per_1k": 0.00000001}, configs, _cls())
        assert decision.primary_config_id == "mini"
        assert decision.fallback_config_ids == ["4o", "opus", "fb"]

    def test_quality_floor_excludes_cheap_low_quality(self, router, configs):
        decision = router.select("cost_opt", {"quality_floor": 0.6}, configs, _cls())
        assert decision.primary_config_id == "4o"
        assert decision.fallback_config_ids == ["opus", "fb"]

    def test_quality_floor_ignored_when_nothing_qualifies(self, router, configs):
        decision = router.select("cost_opt", {"quality_floor": 0.99}, configs, _cls())
        assert decision.primary_config_id == "mini"

    def test_complexity_gate_skips_low_ceiling_model(self, router):
        cheap = _cfg("cheap", "gpt-4o-mini", rules={"max_complexity": 0.3})
        strong = _cfg("strong", "gpt-4o", rules={"min_complexity": 0.3})
        classification = _cls(intent="code", complexity=0.8)
        decision = router.select("cost_opt", {}, [cheap, strong], classification)
        assert decision.primary_config_id == "strong"
        assert decision.fallback_config_ids == []
        assert decision.classification is classification

    def test_complexity_gate_loosened_when_nothing_fits(self, router):
        cheap = _cfg("cheap", "gpt-4o-mini", rules={"max_complexity": 0.3})
        mid = _cfg("mid", "gpt-4o", rules={"max_complexity": 0.4})
        decision = router.select("cost_opt", {}, [mid, cheap], _cls(complexity=0.9))
        assert decision.primary_config_id == "cheap"
        assert decision.fallback_config_ids == ["mid"]

    def test_operator_cost_override_wins_over_builtin(self, router):
        pricey_mini = _cfg("mini", "gpt-4o-mini", rules={"cost_per_1k_input": 5})
        opus = _cfg("opus", "claude-opus-4-6")
        decision = router.select("cost_opt", {}, [pricey_mini, opus], _cls())
        assert decision.primary_config_id == "opus"


@pytest.mark.unit
class TestIntentMode:
    @pytest.fixture
    def configs(self):
        return [
            _cfg("code-lo", rules={"intents": ["code"], "priority": 2}),
            _cfg("code-hi", rules={"intents": ["code"], "priority": 1}),
            _cfg("gen", rules={"intents": ["general"]}),
            _cfg("plain", is_default=True),
            _cfg("fb", rules={"is_fallback": True, "intents": ["code"]}),
        ]

    def test_matching_intent_sorted_by_priority(self, router, configs):
        classification = _cls(intent="code")
        decision = router.select("intent", None, configs, classification)
        assert decision.routing_mode == "intent"
        assert decision.primary_config_id == "code-hi"
        assert decision.fallback_config_ids == ["code-lo", "gen", "plain", "fb"]
        assert decision.classification is classification

    def test_complexity_gate_narrows_intent_matches(self, router, configs):
        configs[1].routing_rules["max_complexity"] = 0.2
        decision = router.select("intent", None, configs, _cls(intent="code", complexity=0.7))
        assert decision.primary_config_id == "code-lo"
        assert decision.fallback_config_ids == ["code-hi", "gen", "plain", "fb"]

    def test_complexity_gate_ignored_when_it_removes_every_match(self, router, configs):
        configs[0].routing_rules["max_complexity"] = 0.2
        configs[1].routing_rules["max_complexity"] = 0.2
        decision = router.select("intent", None, configs, _cls(intent="code", complexity=0.7))
        assert decision.primary_config_id == "code-hi"

    def test_unmatched_intent_uses_general_wildcard(self, router, configs):
        decision = router.select("intent", None, configs, _cls(intent="math"))
        assert decision.primary_config_id == "gen"
        assert decision.fallback_config_ids == ["code-lo", "code-hi", "plain", "fb"]

    def test_no_classification_treated_as_general(self, router, configs):
        decision = router.select("intent", None, configs, None)
        assert decision.primary_config_id == "gen"
        assert decision.classification is None

    def test_no_match_and_no_wildcard_uses_default(self, router):
        configs = [
            _cfg("code", rules={"intents": ["code"]}),
            _cfg("plain", is_default=True),
            _cfg("fb", rules={"is_fallback": True}),
        ]
        decision = router.select("intent", None, configs, _cls(intent="math"))
        assert decision.primary_config_id == "plain"
        assert decision.fallback_config_ids == ["code", "fb"]

    def test_only_fallback_configs_uses_default_of_all(self, router):
        configs = [
            _cfg("fb1", rules={"is_fallback": True}),
            _cfg("fb2", rules={"is_fallback": True}, is_default=True),
        ]
        decision = router.select("intent", None, configs, _cls(intent="math"))
        assert decision.primary_config_id == "fb2"
        assert decision.fallback_config_ids == ["fb1", "fb2"]


@pytest.mark.unit
class TestLatencyOptMode:
    def test_fast_models_first_then_slow_then_fallback_only(self, router):
        configs = [
            _cfg("slow", "gpt-4o"),
            _cfg("fb", "gpt-4o-mini", rules={"is_fallback": True}),
            _cfg("fast", "claude-haiku-4-5"),
        ]
        decision = router.select("latency_opt", None, configs, None)
        assert decision.routing_mode == "latency_opt"
        assert decision.primary_config_id == "fast"
        assert decision.selected_model == "claude-haiku-4-5"
        assert decision.fallback_config_ids == ["slow", "fb"]

    def test_no_fast_models_keeps_original_order(self, router):
        decision = router.select("latency_opt", None, [_cfg("a", "gpt-4o"), _cfg("b", "o1")], None)
        assert decision.primary_config_id == "a"
        assert decision.fallback_config_ids == ["b"]


@pytest.mark.unit
class TestHelpers:
    def test_default_config_falls_back_to_first(self, router):
        a, b = _cfg("a"), _cfg("b")
        assert router._default_config([a, b]) is a
        b.is_default = True
        assert router._default_config([a, b]) is b

    def test_routing_rules_non_dict_is_empty(self, router):
        assert router._routing_rules(_cfg("a", rules="nope")) == {}
        assert router._routing_rules(_cfg("a", rules=None)) == {}
        assert router._routing_rules(object()) == {}
        assert router._routing_rules(_cfg("a", rules={"x": 1})) == {"x": 1}

    def test_is_fallback_only(self, router):
        assert router._is_fallback_only(_cfg("a", rules={"is_fallback": 1})) is True
        assert router._is_fallback_only(_cfg("a", rules={})) is False

    def test_complexity_fits_bounds(self, router):
        cfg = _cfg("a", rules={"min_complexity": 0.2, "max_complexity": 0.6})
        assert router._complexity_fits(cfg, 0.2) is True
        assert router._complexity_fits(cfg, 0.6) is True
        assert router._complexity_fits(cfg, 0.1) is False
        assert router._complexity_fits(cfg, 0.7) is False
        assert router._complexity_fits(_cfg("b"), 1.0) is True

    def test_input_cost_sources(self, router):
        assert router._input_cost(_cfg("a", "gpt-4o", rules={"cost_per_1k_input": "0.5"})) == 0.5
        assert router._input_cost(_cfg("a", "gpt-4o")) == 0.005
        assert router._input_cost(_cfg("a", "totally-unknown")) == 999.0

    def test_quality_tier_sources(self, router):
        assert router._quality_tier(_cfg("a", rules={"quality_tier": "0.42"})) == 0.42
        assert router._quality_tier(_cfg("a", "totally-unknown")) == 0.5
        cheap = router._quality_tier(_cfg("a", "llama-3.1-8b-instant"))
        mid = router._quality_tier(_cfg("a", "claude-sonnet-4-6"))
        top = router._quality_tier(_cfg("a", "claude-opus-4-6"))
        assert 0.0 <= cheap < mid < top <= 1.0
        # Derived tier is clamped to the 0..1 range for extreme operator costs
        assert router._quality_tier(_cfg("a", rules={"cost_per_1k_input": 100})) == 1.0
        assert router._quality_tier(_cfg("a", rules={"cost_per_1k_input": 0})) == 0.0

    def test_context_fits_operator_override_with_headroom(self, router):
        cfg = _cfg("a", "gpt-4o", rules={"max_input_tokens": "1000"})
        assert router._context_fits(cfg, 900) is True
        assert router._context_fits(cfg, 901) is False

    def test_context_fits_builtin_window(self, router):
        cfg = _cfg("a", "gpt-4o")
        assert router._context_fits(cfg, 115_200) is True
        assert router._context_fits(cfg, 115_201) is False

    def test_context_fits_preset_lookup(self, router):
        cfg = _cfg("a", "custom-model", provider="acme")
        preset = SimpleNamespace(max_input_tokens=2000)
        with patch("src.services.agents.llm_provider_presets.get_model_preset", return_value=preset) as lookup:
            assert router._context_fits(cfg, 1800) is True
            assert router._context_fits(cfg, 1801) is False
        lookup.assert_called_with("acme", "custom-model")

    def test_context_fits_unknown_window_is_not_filtered(self, router):
        cfg = _cfg("a", "custom-model")
        with patch("src.services.agents.llm_provider_presets.get_model_preset", return_value=None):
            assert router._context_fits(cfg, 10**9) is True
        no_limit = SimpleNamespace(max_input_tokens=None)
        with patch("src.services.agents.llm_provider_presets.get_model_preset", return_value=no_limit):
            assert router._context_fits(cfg, 10**9) is True

    def test_context_fits_preset_lookup_error_is_not_filtered(self, router):
        cfg = _cfg("a", "custom-model")
        with patch("src.services.agents.llm_provider_presets.get_model_preset", side_effect=RuntimeError("boom")):
            assert router._context_fits(cfg, 10**9) is True


@pytest.mark.unit
class TestRoutingDecisionAndSingleton:
    def test_repr_without_fallbacks(self):
        text = repr(RoutingDecision(primary_config_id="p", selected_model="m"))
        assert text == "RoutingDecision(mode=fixed, model=m, primary=p)"

    def test_repr_with_fallbacks(self):
        text = repr(RoutingDecision(primary_config_id="p", fallback_config_ids=["x"], routing_mode="intent"))
        assert "fallbacks=['x']" in text
        assert "mode=intent" in text

    def test_get_router_returns_shared_instance(self):
        assert get_router() is get_router()
        assert isinstance(get_router(), ModelRouter)
