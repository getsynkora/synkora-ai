"""Unit tests for K6 script generation: auth headers, scenarios and per-provider functions."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from src.models.load_test import TargetType
from src.services.load_testing.k6_generator import K6ScriptGenerator

URL = "https://api.example.com/v1/chat"


def _load_test(target_type, auth=None):
    lt = MagicMock()
    lt.target_url = URL
    lt.target_type = target_type
    lt.get_auth_config.return_value = auth or {}
    lt.load_config = {}
    lt.request_config = {"model": "m1"}
    return lt


def _generate(load_test, scenarios=None):
    with patch("src.services.security.url_validator.validate_url", return_value=(True, None)):
        return K6ScriptGenerator(load_test, scenarios).generate()


def _headers(script):
    start = script.index("const HEADERS = ") + len("const HEADERS = ")
    end = script.index(";\nconst THINK_TIME_MIN_MS")
    return json.loads(script[start:end])


def test_anthropic_headers_and_function():
    script = _generate(_load_test(TargetType.ANTHROPIC, {"api_key": "sk-ant"}))
    assert _headers(script) == {
        "Content-Type": "application/json",
        "x-api-key": "sk-ant",
        "anthropic-version": "2023-06-01",
    }
    assert "// Main Test Function (Anthropic)" in script


def test_google_headers_and_function():
    script = _generate(_load_test(TargetType.GOOGLE, {"api_key": "g-key"}))
    assert _headers(script) == {"Content-Type": "application/json", "x-goog-api-key": "g-key"}
    assert "// Main Test Function (Google Generative AI)" in script


def test_bearer_headers_with_custom_headers():
    script = _generate(_load_test(TargetType.HTTP, {"api_key": "sk-1", "headers": {"X-Trace": "1"}}))
    assert _headers(script) == {"Content-Type": "application/json", "Authorization": "Bearer sk-1", "X-Trace": "1"}
    assert "(Anthropic)" not in script
    assert "(Google Generative AI)" not in script


def test_custom_headers_without_api_key():
    script = _generate(_load_test(TargetType.HTTP, {"headers": {"X-Only": "yes"}}))
    assert _headers(script) == {"Content-Type": "application/json", "X-Only": "yes"}


def test_default_scenario_when_none_given():
    script = _generate(_load_test(TargetType.HTTP))
    assert '"name": "default"' in script
    assert '"content": "Hello!"' in script


def test_scenarios_serialised_with_defaults_for_missing_fields():
    scenarios = [
        SimpleNamespace(
            name="s1",
            weight=3,
            prompts=[{"role": "user", "content": "hi"}],
            variables={"a": 1},
            request_overrides={"t": 0},
        ),
        SimpleNamespace(name="s2", weight=1, prompts=None, variables=None, request_overrides=None),
    ]
    script = _generate(_load_test(TargetType.HTTP), scenarios)
    start = script.index("const SCENARIOS = ") + len("const SCENARIOS = ")
    data, _ = json.JSONDecoder().raw_decode(script[start:])
    assert data == [
        {
            "name": "s1",
            "weight": 3,
            "prompts": [{"role": "user", "content": "hi"}],
            "variables": {"a": 1},
            "request_overrides": {"t": 0},
        },
        {"name": "s2", "weight": 1, "prompts": [], "variables": {}, "request_overrides": {}},
    ]
    assert '"name": "default"' not in script


def test_disallowed_target_is_rejected():
    with (
        patch("src.services.security.url_validator.validate_url", return_value=(False, "private address")),
        pytest.raises(ValueError, match="not allowed: private address"),
    ):
        K6ScriptGenerator(_load_test(TargetType.HTTP)).generate()
