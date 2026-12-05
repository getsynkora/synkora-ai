"""Unit tests for the Company Brain context assembler."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.services.company_brain.query import assembler
from src.services.company_brain.search.base import SearchResult


def _result(doc_id="d", content="some content", score=0.5, **overrides):
    values = {
        "doc_id": doc_id,
        "external_id": f"ext-{doc_id}",
        "source_type": "slack",
        "content": content,
        "title": None,
        "score": score,
        "vector_score": None,
        "keyword_score": None,
        "metadata": {},
        "source_url": None,
        "occurred_at": None,
    }
    values.update(overrides)
    return SearchResult(**values)


@pytest.fixture
def char_tokens():
    """Make token counting deterministic: 1 token per 4 characters."""
    with patch("tiktoken.get_encoding", side_effect=RuntimeError("unavailable")):
        yield


class TestHelpers:
    def test_deduplicate_keeps_first_of_identical_prefix(self):
        a = _result("a", "x" * 500 + "tail-1")
        b = _result("b", "x" * 500 + "tail-2")
        c = _result("c", "different")
        assert assembler._deduplicate([a, b, c]) == [a, c]

    def test_rrf_rank_orders_by_blended_score_and_rewrites_scores(self):
        low = _result("low", score=0.0)
        high = _result("high", score=1.0)
        ranked = assembler._rrf_rank([low, high])
        assert [r.doc_id for r in ranked] == ["high", "low"]
        assert high.score == pytest.approx(0.6 * 60 / 62 + 0.4)
        assert low.score == pytest.approx(0.6 * 60 / 61)

    def test_approx_tokens_fallback(self, char_tokens):
        assert assembler._approx_tokens("a" * 40) == 10
        assert assembler._approx_tokens("") == 1

    def test_approx_tokens_with_tiktoken(self):
        assert assembler._approx_tokens("hello world") >= 1

    def test_trim_to_budget_stops_at_first_overflow(self, char_tokens):
        results = [_result("a", "a" * 40), _result("b", "b" * 40), _result("c", "c" * 4)]
        kept, total = assembler._trim_to_budget(results, 15)
        assert [r.doc_id for r in kept] == ["a"]
        assert total == 10

    @pytest.mark.parametrize(
        ("overrides", "expected"),
        [
            ({"title": "Launch plan", "occurred_at": "2024-05-06T10:00:00Z"}, "SLACK | Launch plan | (2024-05-06)"),
            ({"metadata": {"channel": "general", "repo": "x/y"}}, "SLACK | #general"),
            ({"source_type": "github", "metadata": {"repo": "org/api"}}, "GITHUB | org/api"),
            ({"metadata": None}, "SLACK"),
        ],
    )
    def test_source_label(self, overrides, expected):
        assert assembler._source_label(_result(**overrides)) == expected


class TestAssemble:
    def test_formats_context_and_citations(self, char_tokens):
        results = [
            _result(
                "a",
                "alpha text",
                score=0.9,
                title="Doc A",
                source_url="https://x/a",
                occurred_at="2024-01-02T00:00:00Z",
                metadata={"tenant_id": "secret", "channel": "dev"},
            ),
            _result("dup", "alpha text", score=0.8),
            _result("b", "beta text", score=0.1, metadata=None),
        ]

        out = assembler.assemble(results, "q", max_tokens=1000)

        assert out["result_count"] == 2
        assert out["token_count"] == 4
        assert out["context"] == "[1] SLACK | Doc A | (2024-01-02)\nalpha text\n\n[2] SLACK\nbeta text\n"
        first, second = out["citations"]
        assert first["index"] == 1
        assert (first["source"], first["title"], first["url"]) == ("slack", "Doc A", "https://x/a")
        assert first["metadata"] == {"channel": "dev"}
        assert first["score"] == round(0.6 * 60 / 61 + 0.4 * 0.9, 4)
        assert second["metadata"] == {}

    def test_budget_from_settings(self, char_tokens):
        settings = SimpleNamespace(company_brain_context_tokens=3)
        results = [_result("a", "a" * 8, score=0.9), _result("b", "b" * 8, score=0.1)]
        with patch("src.config.settings.get_settings", return_value=settings):
            out = assembler.assemble(results, "q")
        assert out["result_count"] == 1
        assert out["token_count"] == 2
        assert [c["index"] for c in out["citations"]] == [1]

    def test_no_results(self):
        assert assembler.assemble([], "q", max_tokens=10) == {
            "context": "",
            "citations": [],
            "token_count": 0,
            "result_count": 0,
        }
