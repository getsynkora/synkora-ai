"""Additional coverage for tool_filter scoring, embedding integration and fallback paths."""

import logging
from unittest.mock import MagicMock

import pytest

from src.services.agents import tool_filter
from src.services.agents.tool_filter import (
    ToolFilterConfig,
    _expand_categories,
    _get_embedding_scores,
    _score_tool,
    filter_tool_names_by_message,
    filter_tools_by_message,
)


@pytest.fixture
def tables(monkeypatch):
    """Replace the keyword/category tables with a tiny deterministic fixture set."""
    monkeypatch.setattr(
        tool_filter,
        "TOOL_CATEGORIES_V2",
        {
            "billing": {
                "keywords": ["invoice"],
                "tools": ["billing_create", "billing_list", "billing_missing"],
                "always_include_with": ["pdf_export", "not_installed"],
            }
        },
    )
    monkeypatch.setattr(tool_filter, "TOOL_KEYWORDS", {"billing_create": ["invoice"], "pdf_export": ["port"]})
    monkeypatch.setattr(tool_filter, "TOOL_CATEGORIES", {"billing": ["billing_*"], "everything": ["*"]})
    monkeypatch.setattr(tool_filter, "SERVICE_INDICATORS", [])
    monkeypatch.setattr(tool_filter, "MULTI_STEP_INDICATORS", [])


def _tools(n, prefix="filler"):
    return [{"name": f"{prefix}_{i}", "description": "zzz"} for i in range(n)]


class TestExpandCategories:
    def test_adds_available_category_and_companion_tools_only(self, tables):
        available = {"billing_create", "billing_list", "pdf_export", "unrelated"}

        expanded = _expand_categories("Please send the INVOICE", {"unrelated"}, available)

        assert expanded == {"unrelated", "billing_create", "billing_list", "pdf_export"}

    def test_no_keyword_match_returns_initial_set(self, tables):
        assert _expand_categories("hello there", {"x"}, {"billing_create"}) == {"x"}


class TestScoreTool:
    def test_partial_keyword_match_inside_compound_word(self, tables):
        # the mapped keyword "port" is absent from the normalised message but contained in a message keyword
        assert _score_tool("pdf_export", "", {"exporting"}, "things") == pytest.approx(1.0)
        # ...whereas a direct hit in the message scores the full keyword weight
        assert _score_tool("pdf_export", "", set(), "port") == pytest.approx(2.5)

    def test_category_bonus_applied_when_category_word_in_message(self, tables):
        with_bonus = _score_tool("billing_list", "", {"billing"}, "billing overview")
        without_bonus = _score_tool("billing_list", "", {"overview"}, "overview")
        assert with_bonus - without_bonus == pytest.approx(3.0 + 1.5)

    def test_score_is_capped_at_ten(self, tables):
        description = "alpha bravo charlie delta echoes foxtrot golfing hotel india juliet kilos limas"
        keywords = set(description.split())
        assert _score_tool("other_tool", description, keywords, " ".join(keywords)) == 10.0


class TestEmbeddingScores:
    def _patch_service(self, monkeypatch, service):
        monkeypatch.setattr("src.services.agents.tool_embedding_service.get_tool_embedding_service", lambda: service)

    def test_disabled_weight_short_circuits(self, monkeypatch):
        service = MagicMock()
        self._patch_service(monkeypatch, service)

        assert _get_embedding_scores("q", ["a"], ToolFilterConfig(embedding_weight=0)) == {}
        service.is_initialized.assert_not_called()

    def test_uninitialised_service_gives_no_scores(self, monkeypatch):
        service = MagicMock()
        service.is_initialized.return_value = False
        self._patch_service(monkeypatch, service)

        assert _get_embedding_scores("q", ["a"], ToolFilterConfig()) == {}
        service.find_similar_tools.assert_not_called()

    def test_scores_returned_as_mapping(self, monkeypatch):
        service = MagicMock()
        service.is_initialized.return_value = True
        service.find_similar_tools.return_value = [("a", 0.9), ("b", 0.4)]
        self._patch_service(monkeypatch, service)

        scores = _get_embedding_scores("query", ["a", "b", "c"], ToolFilterConfig(embedding_score_threshold=0.3))

        assert scores == {"a": 0.9, "b": 0.4}
        service.find_similar_tools.assert_called_once_with(query="query", limit=3, score_threshold=0.3)

    def test_service_error_gives_no_scores(self, monkeypatch):
        service = MagicMock()
        service.is_initialized.side_effect = RuntimeError("qdrant unavailable")
        self._patch_service(monkeypatch, service)

        assert _get_embedding_scores("q", ["a"], ToolFilterConfig()) == {}

    def test_missing_embedding_module_gives_no_scores(self, monkeypatch):
        def _raise():
            raise ImportError("sentence_transformers not installed")

        monkeypatch.setattr("src.services.agents.tool_embedding_service.get_tool_embedding_service", _raise)

        assert _get_embedding_scores("q", ["a"], ToolFilterConfig()) == {}


class TestFilterToolsByMessage:
    def test_embedding_score_can_promote_tool_without_keyword_signal(self, tables, monkeypatch):
        tools = _tools(90) + [{"name": "semantic_tool", "description": "zzz"}]
        monkeypatch.setattr(tool_filter, "_get_embedding_scores", lambda *a, **k: {"semantic_tool": 0.9})
        config = ToolFilterConfig(min_tools=1, max_tools=5)

        result = filter_tools_by_message("qqq", tools, config)

        # hybrid = (0.6 * 0 + 0.4 * 0.9) / 1.0 * 10 = 3.6 >= threshold; no other tool scores
        assert result == [tools[-1]]

    def test_falls_back_to_all_tools_when_too_few_match_and_fallback_enabled(self, tables, monkeypatch):
        tools = _tools(90)
        monkeypatch.setattr(tool_filter, "_get_embedding_scores", lambda *a, **k: {})

        result = filter_tools_by_message("qqq", tools, ToolFilterConfig(min_tools=3, fallback_to_all=True))

        assert result is tools

    def test_takes_top_n_when_too_few_match_and_fallback_disabled(self, tables, monkeypatch, caplog):
        weak = {"name": "weak_tool", "description": "zzz"}
        tools = [*_tools(90), weak]
        # one tool with a signal below the threshold: there is a ranking, so the shortlist is the top N
        monkeypatch.setattr(tool_filter, "_get_embedding_scores", lambda *a, **k: {"weak_tool": 0.1})

        with caplog.at_level(logging.DEBUG, logger=tool_filter.logger.name):
            result = filter_tools_by_message("qqq", tools, ToolFilterConfig(min_tools=3, fallback_to_all=False))

        assert result == [weak, *tools[:2]]
        assert any("Tool filter top scores" in r.getMessage() for r in caplog.records)

    def test_a_message_that_matches_nothing_keeps_as_many_tools_as_the_cap_allows(self, tables, monkeypatch):
        tools = _tools(90)
        monkeypatch.setattr(tool_filter, "_get_embedding_scores", lambda *a, **k: {})

        # e.g. a message in a language the tool descriptions are not written in
        result = filter_tools_by_message("স্কুটারের মিনিমাম ভাড়া কত", tools, ToolFilterConfig(min_tools=3))

        assert result == tools[:20]

    @pytest.mark.parametrize("message", ["check again", "স্কুটারের মিনিমাম ভাড়া কত", "headlight is broken"])
    def test_a_tool_set_of_some_dozens_is_sent_whole(self, tables, monkeypatch, message):
        # e.g. an assistant on two MCP servers: 57 tools
        tools = _tools(57)
        monkeypatch.setattr(tool_filter, "_get_embedding_scores", lambda *a, **k: {})

        assert filter_tools_by_message(message, tools, ToolFilterConfig(min_tools=10, max_tools=20)) is tools

    def test_category_expansion_adds_tools_then_respects_cap_and_always_include(self, tables, monkeypatch):
        monkeypatch.setattr(tool_filter, "_get_embedding_scores", lambda *a, **k: {})
        monkeypatch.setattr(
            tool_filter,
            "TOOL_CATEGORIES_V2",
            {"billing": {"keywords": ["invoice"], "tools": [f"cat_{i}" for i in range(30)]}},
        )
        scored = {"name": "billing_create", "description": "zzz"}
        category_tools = _tools(30, prefix="cat")
        discovery = {"name": "internal_search_available_tools", "description": "zzz"}
        tools = [scored, *category_tools, *_tools(60), discovery]
        config = ToolFilterConfig(min_tools=1, max_tools=5)

        result = filter_tools_by_message("create an invoice", tools, config)

        # SIMPLE complexity cap is 20: the scored tool first, 19 category tools, then the discovery tool on top
        assert result[0] == scored
        assert result[1:20] == category_tools[:19]
        assert result[20] == discovery
        assert len(result) == 21


class TestFilterToolNames:
    def test_empty_inputs_returned_unchanged(self):
        registry = MagicMock()
        assert filter_tool_names_by_message("", ["a"], registry) == ["a"]
        assert filter_tool_names_by_message("hi", [], registry) == []
        registry.list_tools.assert_not_called()

    def test_only_available_names_are_considered(self, tables):
        registry = MagicMock()
        registry.list_tools.return_value = [
            {"name": "a", "description": ""},
            {"name": "b", "description": ""},
            {"name": "c", "description": ""},
        ]

        assert filter_tool_names_by_message("anything", ["a", "c"], registry) == ["a", "c"]


class TestShortlistUsesEarlierMessages:
    """A follow-up names nothing by itself: the shortlist is picked from the user's previous turns too."""

    def _selected(self, message, earlier):
        from src.services.agents.chat_stream_service import ChatStreamService

        names = [f"filler_{i}" for i in range(90)] + ["get_trip_detail"]
        registry = MagicMock()
        registry.list_tools.return_value = [
            {"name": n, "description": "trip detail" if n == "get_trip_detail" else "zzz"} for n in names
        ]
        service = ChatStreamService.__new__(ChatStreamService)
        service.tool_registry = registry
        agent = MagicMock()
        agent.config.tools = []
        selected, _ = service._select_tools(agent, [], message, names, earlier_user_messages=earlier)
        return selected

    def test_a_follow_up_keeps_the_tool_the_conversation_is_about(self, monkeypatch):
        monkeypatch.setattr(tool_filter, "_get_embedding_scores", lambda *a, **k: {})

        assert "get_trip_detail" not in self._selected("okay but why?", [])
        assert "get_trip_detail" in self._selected("okay but why?", ["show me the trip detail"])
