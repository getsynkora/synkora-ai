"""Unit tests for less common branches of the safe condition evaluator."""

import ast

import pytest

from src.services.security import safe_eval
from src.services.security.safe_eval import SafeConditionEvaluator, SafeEvalError, safe_eval_condition


def _eval(condition, state=None):
    return SafeConditionEvaluator(state or {}).evaluate(condition)


def test_json_style_literals():
    assert _eval("state.flag == true", {"flag": True}) is True
    assert _eval("state.flag == false", {"flag": False}) is True
    assert _eval("state.value == null", {}) is True
    assert _eval("state.value is None", {"value": 1}) is False


def test_unknown_name_is_rejected():
    with pytest.raises(SafeEvalError, match="Name 'os' is not allowed"):
        _eval("os == 1")


def test_syntax_error_is_reported():
    with pytest.raises(SafeEvalError, match="Invalid condition syntax"):
        _eval("state.a ==")


def test_unexpected_runtime_error_is_wrapped():
    with pytest.raises(SafeEvalError, match="Condition evaluation failed"):
        _eval("-state.name", {"name": "text"})


def test_attribute_and_subscript_only_on_containers():
    with pytest.raises(SafeEvalError, match="Attribute access only allowed on state dictionary"):
        _eval("state.count.real > 0", {"count": 3})
    with pytest.raises(SafeEvalError, match="Subscript access only allowed on dict/list"):
        _eval("state.count[0] == 1", {"count": 3})


def test_missing_subscript_yields_none():
    assert _eval("state.items[5] == None", {"items": [1]}) is True
    assert _eval('state["missing"] == None', {}) is True


def test_incomparable_values_are_false():
    assert _eval("state.missing > 1", {}) is False
    assert _eval("1 < state.count < 5", {"count": 3}) is True
    assert _eval("1 < state.count < 2", {"count": 3}) is False


def test_collection_literals():
    assert _eval("state.role in ['admin', 'owner']", {"role": "owner"}) is True
    assert _eval("state.role in ('admin', 'owner')", {"role": "guest"}) is False
    assert _eval("state.config == {'a': 1}", {"config": {"a": 1}}) is True


def test_unary_operators():
    assert _eval("not state.done", {"done": False}) is True
    assert _eval("-state.count == -3", {"count": 3}) is True
    assert _eval("+state.count == 3", {"count": 3}) is True
    with pytest.raises(SafeEvalError, match="Unary operator Invert is not allowed"):
        _eval("~state.count == 1", {"count": 3})


def test_operators_removed_from_allowlists_are_rejected(monkeypatch):
    monkeypatch.delitem(safe_eval.COMPARISON_OPS, ast.In)
    monkeypatch.delitem(safe_eval.BOOL_OPS, ast.Or)
    with pytest.raises(SafeEvalError, match="Comparison operator In is not allowed"):
        _eval("state.a in [1]", {"a": 1})
    with pytest.raises(SafeEvalError, match="Boolean operator Or is not allowed"):
        _eval("state.a or state.b", {"a": 1})


def test_function_calls_are_rejected():
    with pytest.raises(SafeEvalError, match="Operation type 'Call' is not allowed"):
        _eval("__import__('os').system('true')")


def test_safe_eval_condition_wrapper(monkeypatch):
    assert safe_eval_condition("", {}) is True
    assert safe_eval_condition("state.n >= 2", {"n": 2}) is True
    assert safe_eval_condition("open('/etc/passwd')", {}) is False

    def boom(self, condition):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(SafeConditionEvaluator, "evaluate", boom)
    assert safe_eval_condition("state.n >= 2", {"n": 2}) is False
