"""Unit tests for the bounded Jinja subset used for tenant templates."""

import pytest
from jinja2.sandbox import SecurityError

from src.services.security import custom_templates
from src.services.security.custom_templates import _Environment, render_custom_template


def test_environment_denies_all_attributes_and_callables():
    env = _Environment()
    assert env.is_safe_attribute("text", "upper", str.upper) is False
    assert env.is_safe_callable(len) is False


def test_renders_plain_data_with_autoescape():
    out = render_custom_template(
        "Hi {{ name }}{% for i in items %} [{{ i|upper }}]{% endfor %}", {"name": "<b>", "items": ["a", "b"]}
    )
    assert out == "Hi &lt;b&gt; [A] [B]"
    assert render_custom_template("{{ name }}", {"name": "<b>"}, autoescape=False) == "<b>"


def test_source_size_limit(monkeypatch):
    monkeypatch.setattr(custom_templates, "MAX_SIZE", 10)
    with pytest.raises(SecurityError, match="Template is too large"):
        render_custom_template("x" * 11, {})


def test_context_depth_limit():
    value = "leaf"
    for _ in range(9):
        value = [value]
    with pytest.raises(SecurityError, match="Template data is too deep"):
        render_custom_template("ok", {"v": value})


def test_context_rules():
    with pytest.raises(SecurityError, match="Invalid template key"):
        render_custom_template("ok", {"v": {1: "x"}})
    with pytest.raises(SecurityError, match="Template collection is too large"):
        render_custom_template("ok", {"v": list(range(101))})
    with pytest.raises(SecurityError, match="plain data"):
        render_custom_template("ok", {"v": object()})


def test_context_size_limit(monkeypatch):
    monkeypatch.setattr(custom_templates, "MAX_SIZE", 50)
    with pytest.raises(SecurityError, match="Template data is too large"):
        render_custom_template("ok", {"v": "x" * 60})


def test_too_many_loops():
    source = "{% for a in x %}{% endfor %}" * 3
    with pytest.raises(SecurityError, match="Template is too complex"):
        render_custom_template(source, {"x": []})


@pytest.mark.parametrize(
    "source", ["{{ 1 + 1 }}", "{{ name.upper() }}", "{% set x = 1 %}", "{% macro m() %}{% endmacro %}"]
)
def test_unsupported_operations(source):
    with pytest.raises(SecurityError, match="Unsupported template operation"):
        render_custom_template(source, {"name": "n"})


@pytest.mark.parametrize("source", ["{{ _secret }}", "{{ name.__class__ }}"])
def test_private_names(source):
    with pytest.raises(SecurityError, match="Private template names are forbidden"):
        render_custom_template(source, {"name": "n"})


def test_loops_require_bounded_collections():
    with pytest.raises(SecurityError, match="Loops require a bounded collection"):
        render_custom_template("{% for c in name %}{{ c }}{% endfor %}", {"name": "text"})


def test_output_size_limit(monkeypatch):
    monkeypatch.setattr(custom_templates, "MAX_OUTPUT", 5)
    with pytest.raises(SecurityError, match="Rendered template is too large"):
        render_custom_template("{{ v }}", {"v": "123456"})
