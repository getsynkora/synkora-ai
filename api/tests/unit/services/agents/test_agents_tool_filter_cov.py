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
    # these tests are about the shortlist: no set is small enough to be sent whole by its size
    monkeypatch.setattr(tool_filter, "SEND_WHOLE_TOKEN_BUDGET", 0)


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
        tools = _tools(50) + [{"name": "semantic_tool", "description": "zzz"}]
        monkeypatch.setattr(tool_filter, "_get_embedding_scores", lambda *a, **k: {"semantic_tool": 0.9})
        config = ToolFilterConfig(min_tools=1, max_tools=5)

        result = filter_tools_by_message("qqq", tools, config)

        # hybrid = (0.6 * 0 + 0.4 * 0.9) / 1.0 * 10 = 3.6 >= threshold; no other tool scores
        assert result == [tools[-1]]

    def test_falls_back_to_all_tools_when_too_few_match_and_fallback_enabled(self, tables, monkeypatch):
        tools = _tools(50)
        monkeypatch.setattr(tool_filter, "_get_embedding_scores", lambda *a, **k: {})

        result = filter_tools_by_message("qqq", tools, ToolFilterConfig(min_tools=3, fallback_to_all=True))

        assert result is tools

    def test_takes_top_n_when_too_few_match_and_fallback_disabled(self, tables, monkeypatch, caplog):
        weak = {"name": "weak_tool", "description": "zzz"}
        tools = [*_tools(50), weak]
        # one tool with a signal below the threshold: there is a ranking, so the shortlist is the top N
        monkeypatch.setattr(tool_filter, "_get_embedding_scores", lambda *a, **k: {"weak_tool": 0.1})

        with caplog.at_level(logging.DEBUG, logger=tool_filter.logger.name):
            result = filter_tools_by_message("qqq", tools, ToolFilterConfig(min_tools=3, fallback_to_all=False))

        assert result == [weak, *tools[:2]]
        assert any("Tool filter top scores" in r.getMessage() for r in caplog.records)

    def test_a_message_that_matches_nothing_keeps_as_many_tools_as_the_cap_allows(self, tables, monkeypatch):
        tools = _tools(50)
        monkeypatch.setattr(tool_filter, "_get_embedding_scores", lambda *a, **k: {})

        # e.g. a message in a language the tool descriptions are not written in
        result = filter_tools_by_message("স্কুটারের মিনিমাম ভাড়া কত", tools, ToolFilterConfig(min_tools=3))

        assert result == tools[:20]

    @pytest.mark.parametrize("message", ["check again", "স্কুটারের মিনিমাম ভাড়া কত", "headlight is broken"])
    def test_a_tool_set_under_the_largest_cap_is_sent_whole(self, tables, monkeypatch, message):
        tools = _tools(38)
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
        tools = [scored, *category_tools, *_tools(20), discovery]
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


def _sized_tools(n, tokens_each):
    """Tools whose definitions take about ``tokens_each`` tokens each."""
    return [{"name": f"filler_{i}", "description": "z" * (tokens_each * 4)} for i in range(n)]


class TestSentWholeBySize:
    """Past the largest cap, a set is sent whole when its definitions fit the token budget."""

    @pytest.mark.parametrize("message", ["check again", "স্কুটারের মিনিমাম ভাড়া কত", "show the latest rent"])
    def test_some_dozens_of_ordinary_tools_are_sent_whole(self, monkeypatch, message):
        monkeypatch.setattr(tool_filter, "_get_embedding_scores", lambda *a, **k: {})
        # e.g. an assistant on two MCP servers: 57 tools of about 150 tokens each
        tools = _sized_tools(57, 150)

        assert filter_tools_by_message(message, tools, ToolFilterConfig(min_tools=10, max_tools=20)) is tools

    def test_the_same_number_of_large_tools_is_shortlisted(self, monkeypatch):
        monkeypatch.setattr(tool_filter, "_get_embedding_scores", lambda *a, **k: {})
        tools = _sized_tools(57, 500)  # 28,500 tokens: over the budget

        result = filter_tools_by_message("check again", tools, ToolFilterConfig(min_tools=10, max_tools=20))

        assert len(result) == 20

    def test_hundreds_of_small_tools_are_shortlisted(self, monkeypatch):
        monkeypatch.setattr(tool_filter, "_get_embedding_scores", lambda *a, **k: {})
        tools = _sized_tools(400, 60)  # 24,000 tokens

        assert len(filter_tools_by_message("check again", tools, ToolFilterConfig(min_tools=10, max_tools=20))) == 20

    def test_a_set_under_the_largest_cap_is_sent_whole_whatever_its_size(self, monkeypatch):
        monkeypatch.setattr(tool_filter, "_get_embedding_scores", lambda *a, **k: {})
        tools = _sized_tools(45, 2000)

        assert filter_tools_by_message("check again", tools, ToolFilterConfig(min_tools=10, max_tools=20)) is tools

    def test_the_size_counts_the_whole_definition(self):
        tool = {"name": "a", "description": "b", "parameters": {"properties": {"x": {"description": "y" * 400}}}}

        assert tool_filter._definition_tokens([tool]) >= 100


class TestEarlierMessages:
    """A follow-up names nothing by itself: the user's previous turns count towards the shortlist."""

    def _tools(self):
        return [
            *_tools(60),
            {"name": "get_trip_detail", "description": "trip detail"},
            {"name": "get_rider_wallet", "description": "rider wallet"},
        ]

    def _names(self, message, earlier, **config):
        result = filter_tools_by_message(
            message, self._tools(), ToolFilterConfig(**{"min_tools": 1, "max_tools": 1, **config}), None, earlier
        )
        return [t["name"] for t in result]

    def test_a_follow_up_keeps_the_tool_the_conversation_is_about(self, tables, monkeypatch):
        monkeypatch.setattr(tool_filter, "_get_embedding_scores", lambda *a, **k: {})
        monkeypatch.setattr(tool_filter, "COMPLEXITY_TOOL_LIMITS", dict.fromkeys(tool_filter.TaskComplexity, 1))

        assert self._names("okay but why?", [])[0] != "get_trip_detail"
        assert self._names("okay but why?", ["show me the trip detail"])[0] == "get_trip_detail"

    def test_the_current_message_outranks_an_earlier_one(self, tables, monkeypatch):
        monkeypatch.setattr(tool_filter, "_get_embedding_scores", lambda *a, **k: {})
        monkeypatch.setattr(tool_filter, "COMPLEXITY_TOOL_LIMITS", dict.fromkeys(tool_filter.TaskComplexity, 1))

        # the subject changed: the one place on the shortlist goes to what is asked now
        assert self._names("what is the rider wallet?", ["show me the trip detail"])[0] == "get_rider_wallet"

    def test_earlier_messages_do_not_decide_the_complexity(self, tables, monkeypatch):
        monkeypatch.setattr(tool_filter, "_get_embedding_scores", lambda *a, **k: {})
        seen = []
        real = tool_filter._detect_task_complexity
        monkeypatch.setattr(tool_filter, "_detect_task_complexity", lambda m: seen.append(m) or real(m))

        self._names("okay but why?", ["first do this and then do that and after that send it"])

        assert seen == ["okay but why?"]


class TestSelectToolsPassesEarlierMessages:
    def test_the_chat_service_hands_the_earlier_messages_to_the_filter(self, monkeypatch):
        from src.services.agents.chat_stream_service import ChatStreamService

        seen = {}

        def fake(message, available_tool_names, tool_registry, config=None, earlier_messages=None):
            seen.update(message=message, earlier=earlier_messages)
            return available_tool_names

        monkeypatch.setattr(tool_filter, "filter_tool_names_by_message", fake)
        service = ChatStreamService.__new__(ChatStreamService)
        service.tool_registry = MagicMock()
        agent = MagicMock()
        agent.config.tools = []

        service._select_tools(agent, [], "okay but why?", ["a"], earlier_user_messages=["show the trip"])

        assert seen == {"message": "okay but why?", "earlier": ["show the trip"]}
