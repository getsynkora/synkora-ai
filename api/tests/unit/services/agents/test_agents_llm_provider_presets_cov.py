"""Unit tests for helper functions in src/services/agents/llm_provider_presets.py."""

from unittest.mock import patch

import pytest

from src.services.agents import llm_provider_presets as mod
from src.services.agents.llm_provider_presets import (
    ALL_PROVIDER_PRESETS,
    ModelPreset,
    ProviderPreset,
    create_config_from_preset,
    enrich_model_with_comparison,
    get_all_models_for_comparison,
    get_all_providers,
    get_model_preset,
    get_provider_models,
    get_provider_preset,
)


@pytest.fixture
def custom_presets():
    """Swap in a tiny, fully controlled preset registry (and clear the caches around it)."""
    presets = {
        "acme": ProviderPreset(
            provider_id="acme",
            provider_name="Acme",
            description="d",
            default_api_base="http://acme.local",
            models=[
                ModelPreset(
                    name="Full",
                    model_name="acme-full",
                    description="full",
                    default_temperature=0.2,
                    default_max_tokens=1000,
                    default_top_p=0.9,
                    additional_params={"a": 1, "b": 2},
                ),
                ModelPreset(name="Bare", model_name="acme-bare", description="bare"),
            ],
        ),
        "empty": ProviderPreset(provider_id="empty", provider_name="Empty", description="d", models=None),
    }
    caches = (mod._get_provider_models_cached, mod._get_all_models_for_comparison_cached, mod._get_all_providers_cached)
    for cached in caches:
        cached.cache_clear()
    with patch.dict(mod.ALL_PROVIDER_PRESETS, presets, clear=True):
        yield presets
    for cached in caches:
        cached.cache_clear()


class TestEnrichment:
    def test_model_without_comparison_data_is_returned_as_is(self):
        model = ModelPreset(name="X", model_name="no-such-model-xyz", description="d")
        assert enrich_model_with_comparison(model) is model

    def test_model_is_enriched_from_comparison_data(self):
        model = ModelPreset(
            name="X", model_name="m1", description="d", default_max_tokens=10, max_input_tokens=5, max_output_tokens=6
        )
        data = {"m1": {"cost_input_per_1m": 1.5, "cost_output_per_1m": 3.0, "quality_score": 8.1, "tags": ["fast"]}}
        with patch.object(mod, "_get_model_comparison_data", return_value=data):
            enriched = enrich_model_with_comparison(model)
        assert enriched is not model
        assert enriched.model_name == "m1"
        assert enriched.default_max_tokens == 10
        assert (enriched.max_input_tokens, enriched.max_output_tokens) == (5, 6)
        assert enriched.cost_input_per_1m == 1.5
        assert enriched.cost_output_per_1m == 3.0
        assert enriched.quality_score == 8.1
        assert enriched.tags == ["fast"]
        assert enriched.is_open_source is False
        assert enriched.speed_tier is None
        # the original preset is untouched
        assert model.cost_input_per_1m is None

    def test_comparison_data_loader_returns_mapping(self):
        from src.services.agents.llm_provider_comparison_data import MODEL_COMPARISON_DATA

        assert mod._get_model_comparison_data() is MODEL_COMPARISON_DATA


class TestLookups:
    def test_all_models_for_comparison_flattens_providers(self, custom_presets):
        data = {"acme-full": {"cost_input_per_1m": 2.0, "is_open_source": True, "speed_tier": "fast"}}
        with patch.object(mod, "_get_model_comparison_data", return_value=data):
            rows = get_all_models_for_comparison()
        assert [r["model_name"] for r in rows] == ["acme-full", "acme-bare"]
        full, bare = rows
        assert full["provider_id"] == "acme"
        assert full["provider_name"] == "Acme"
        assert full["cost_input_per_1m"] == 2.0
        assert full["is_open_source"] is True
        assert full["speed_tier"] == "fast"
        assert full["default_max_tokens"] == 1000
        assert full["requires_api_key"] is True
        assert bare["cost_input_per_1m"] is None
        assert bare["tags"] == []

    def test_all_models_for_comparison_returns_fresh_list(self, custom_presets):
        first = get_all_models_for_comparison()
        first.clear()
        assert len(get_all_models_for_comparison()) == 2

    def test_real_registry_is_covered_by_comparison(self):
        rows = get_all_models_for_comparison()
        expected = sum(len(p.models or []) for p in ALL_PROVIDER_PRESETS.values())
        assert len(rows) == expected
        assert {r["provider_id"] for r in rows} <= set(ALL_PROVIDER_PRESETS)

    def test_get_all_providers(self, custom_presets):
        assert get_all_providers() == list(custom_presets.values())

    def test_get_provider_preset(self, custom_presets):
        assert get_provider_preset("acme") is custom_presets["acme"]
        assert get_provider_preset("missing") is None

    def test_get_provider_models(self, custom_presets):
        assert [m.model_name for m in get_provider_models("acme")] == ["acme-full", "acme-bare"]
        assert get_provider_models("empty") == []
        assert get_provider_models("missing") == []

    def test_get_model_preset(self, custom_presets):
        assert get_model_preset("acme", "acme-bare").name == "Bare"
        assert get_model_preset("acme", "nope") is None
        assert get_model_preset("missing", "acme-bare") is None


class TestCreateConfigFromPreset:
    def test_unknown_provider_raises(self, custom_presets):
        with pytest.raises(ValueError, match="Unknown provider: missing"):
            create_config_from_preset("missing", "m")

    def test_defaults_from_model_preset(self, custom_presets):
        config = create_config_from_preset("acme", "acme-full")
        assert config == {
            "name": "Acme - acme-full",
            "provider": "acme",
            "model_name": "acme-full",
            "api_key": "not-required",
            "temperature": 0.2,
            "api_base": "http://acme.local",
            "max_tokens": 1000,
            "top_p": 0.9,
            "additional_params": {"a": 1, "b": 2},
        }

    def test_overrides_and_extra_kwargs(self, custom_presets):
        config = create_config_from_preset(
            "acme",
            "acme-full",
            name="Mine",
            api_key="sk",
            api_base="http://override",
            temperature=0.9,
            max_tokens=5,
            top_p=0.1,
            additional_params={"b": 3, "c": 4},
            is_default=True,
            provider="ignored-because-already-set",
        )
        assert config["name"] == "Mine"
        assert config["api_key"] == "sk"
        assert config["api_base"] == "http://override"
        assert config["temperature"] == 0.9
        assert config["max_tokens"] == 5
        assert config["top_p"] == 0.1
        assert config["additional_params"] == {"a": 1, "b": 3, "c": 4}
        assert config["is_default"] is True
        assert config["provider"] == "acme"

    def test_model_without_optional_defaults(self, custom_presets):
        config = create_config_from_preset("acme", "acme-bare")
        assert config["temperature"] == 0.7
        assert "max_tokens" not in config
        assert "top_p" not in config
        assert "additional_params" not in config

    def test_unknown_model_falls_back_to_generic_defaults(self, custom_presets):
        config = create_config_from_preset("empty", "custom-model", max_tokens=9)
        assert config == {
            "name": "Empty - custom-model",
            "provider": "empty",
            "model_name": "custom-model",
            "api_key": "not-required",
            "temperature": 0.7,
        }
