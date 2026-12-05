"""Unit tests for the rule-based IntentClassifier."""

import pytest

from src.services.agents.routing.intent_classifier import (
    INTENT_PATTERNS,
    ClassificationResult,
    IntentClassifier,
    classify_query,
)


@pytest.fixture
def classifier():
    return IntentClassifier()


@pytest.mark.unit
class TestDetectIntent:
    def test_code_query(self, classifier):
        result = classifier.classify("Write a python function to debug this stack trace")
        assert result.intent == "code"
        assert result.intent_scores["code"] >= 3

    def test_math_query(self, classifier):
        result = classifier.classify("Solve the quadratic equation and compute the derivative")
        assert result.intent == "math"

    def test_creative_query(self, classifier):
        result = classifier.classify("Compose a poem with a fictional character and lyrics")
        assert result.intent == "creative"

    def test_simple_qa_query(self, classifier):
        result = classifier.classify("Who is the president?")
        assert result.intent == "simple_qa"

    def test_no_pattern_match_is_general(self, classifier):
        result = classifier.classify("hello there")
        assert result.intent == "general"
        assert set(result.intent_scores) == set(INTENT_PATTERNS)
        assert all(score == 0 for score in result.intent_scores.values())


@pytest.mark.unit
class TestEstimateComplexity:
    def test_trivial_query_has_zero_complexity(self, classifier):
        assert classifier._estimate_complexity("hi", None) == 0.0

    def test_signals_accumulate(self, classifier):
        query = "First design the service, then compare Redis versus Postgres"
        # multi_step (0.20) + architecture (0.20) + comparative (0.10)
        assert classifier._estimate_complexity(query, None) == pytest.approx(0.50)

    def test_long_query_adds_length_weights(self, classifier):
        assert classifier._estimate_complexity("x" * 300, None) == pytest.approx(0.12)
        assert classifier._estimate_complexity("x" * 800, None) == pytest.approx(0.37)

    @pytest.mark.parametrize(
        ("turns", "expected"),
        [(0, 0.0), (5, 0.0), (6, 0.04), (11, 0.08), (21, 0.15)],
    )
    def test_history_depth_bonus(self, classifier, turns, expected):
        history = [{"role": "user", "content": "x"}] * turns
        assert classifier._estimate_complexity("hi", history) == pytest.approx(expected)

    def test_complexity_capped_at_one(self, classifier):
        query = (
            "First design and refactor it, then explain why the code works, compare A versus B, "
            "and it must handle the edge case and also scale. "
        ) + ("x" * 800)
        history = [{"role": "user", "content": "x"}] * 25
        assert classifier._estimate_complexity(query, history) == 1.0


@pytest.mark.unit
class TestEstimateTokens:
    def test_query_only(self):
        assert IntentClassifier._estimate_tokens("one two three four five six seven eight nine ten", None) == 13

    def test_history_is_included(self):
        history = [{"role": "user", "content": "a b c d e"}, {"role": "assistant"}, {"content": "f g h i j"}]
        # query: int(2 * 1.3) = 2, history: 10 words -> 13
        assert IntentClassifier._estimate_tokens("hello world", history) == 15

    def test_empty_inputs(self):
        assert IntentClassifier._estimate_tokens("", []) == 0


@pytest.mark.unit
class TestClassifyQuery:
    def test_returns_full_classification_result(self):
        history = [{"role": "user", "content": "earlier message here"}] * 6
        result = classify_query("What is the difference between lists and tuples in python?", history)
        assert isinstance(result, ClassificationResult)
        assert result.intent in INTENT_PATTERNS
        assert result.complexity == pytest.approx(0.14)  # comparative 0.10 + >5 turns 0.04
        assert result.estimated_input_tokens == int(10 * 1.3) + int(18 * 1.3)
        assert result.intent_scores[result.intent] == max(result.intent_scores.values())
