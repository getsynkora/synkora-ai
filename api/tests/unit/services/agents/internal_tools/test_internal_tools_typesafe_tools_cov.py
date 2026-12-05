"""Unit tests for TypeSafe evaluation tools."""

from unittest.mock import AsyncMock, MagicMock, patch

from src.services.agents.internal_tools import typesafe_tools as mod

RESOLVER = "src.services.agents.credential_resolver.CredentialResolver"
MAKE_CLIENT = "src.core.typesafe_client.make_typesafe_client"


class TestGetClient:
    async def test_no_runtime_context(self):
        assert await mod._get_client(None) is None

    async def test_no_credentials(self):
        with patch(RESOLVER) as resolver_cls:
            resolver_cls.return_value.get_typesafe_credentials = AsyncMock(return_value=None)
            assert await mod._get_client(MagicMock()) is None

    async def test_builds_client_from_credentials(self):
        ctx = MagicMock()
        creds = {"api_key": "k"}
        with patch(RESOLVER) as resolver_cls, patch(MAKE_CLIENT, return_value="client") as make:
            resolver_cls.return_value.get_typesafe_credentials = AsyncMock(return_value=creds)
            assert await mod._get_client(ctx) == "client"
        resolver_cls.assert_called_once_with(ctx)
        make.assert_called_once_with(creds)

    async def test_resolver_error_returns_none(self):
        with patch(RESOLVER, side_effect=RuntimeError("db gone")):
            assert await mod._get_client(MagicMock()) is None


class TestFormatting:
    def test_bar(self):
        assert mod._bar(0.5) == "█" * 5 + "░" * 5
        assert mod._bar(1.0, width=4) == "████"
        assert mod._bar(0.0, width=3) == "░░░"

    def test_noul_yes_and_no(self):
        assert mod._format_answer("ok", {"type": "noul", "noul": 0.8}) == "**ok**: ✓ Yes `(80%)`"
        assert mod._format_answer("ok", {"type": "noul", "noul": 0.2}) == "**ok**: ✗ No `(20%)`"

    def test_choice_with_probabilities_sorted_and_capped(self):
        probs = {f"o{i}": i / 10 for i in range(1, 7)}
        out = mod._format_answer("route", {"type": "choice", "choice": "o6", "confidence": 0.6, "probabilities": probs})
        lines = out.split("\n")
        assert lines[0] == "**route**: `o6` (60% confident)"
        assert len(lines) == 6
        assert lines[1].endswith("o6: 60%")
        assert lines[-1].endswith("o2: 20%")

    def test_choice_without_probabilities(self):
        assert mod._format_answer("r", {"type": "choice"}) == "**r**: `—` (0% confident)"

    def test_score_with_legend_picks_highest_reached_level(self):
        answer = {"type": "score", "score": 0.55, "confidence": 0.9, "legend": {"low": 0.0, "mid": 0.5, "high": 1.0}}
        assert mod._format_answer("sev", answer) == "**sev**: 0.55 — *mid* (90% confident)"

    def test_score_without_legend(self):
        assert mod._format_answer("sev", {"type": "score", "score": 0.25}) == "**sev**: 0.25 (0% confident)"

    def test_unknown_type_falls_back_to_raw(self):
        assert mod._format_answer("x", {"foo": 1}) == "**x**: {'foo': 1}"


class TestEvaluate:
    async def test_empty_state(self):
        result = await mod.internal_typesafe_evaluate("   ", {"q": {}})
        assert result == {"success": False, "error": "state cannot be empty", "answers": {}}

    async def test_empty_questions(self):
        result = await mod.internal_typesafe_evaluate("text", {})
        assert result == {"success": False, "error": "questions cannot be empty", "answers": {}}

    async def test_not_configured(self):
        result = await mod.internal_typesafe_evaluate("text", {"q": {"question": "x"}})
        assert result["success"] is False
        assert "not configured" in result["error"]
        assert result["answers"] == {}

    async def test_success_with_model_override(self):
        client = MagicMock()
        client.evaluate = AsyncMock(
            return_value={
                "model": "jev-2",
                "answers": {"q": {"type": "noul", "noul": 0.9}},
                "usage": {"input_tokens": 3},
            }
        )
        questions = {"q": {"type": "noul", "question": "x"}}
        with patch.object(mod, "_get_client", AsyncMock(return_value=client)) as get_client:
            result = await mod.internal_typesafe_evaluate("text", questions, model="jev-2", runtime_context="ctx")

        get_client.assert_awaited_once_with("ctx")
        client.evaluate.assert_awaited_once_with(state="text", questions=questions)
        assert client._default_model == "jev-2"
        assert result == {
            "success": True,
            "model": "jev-2",
            "answers": {"q": {"type": "noul", "noul": 0.9}},
            "usage": {"input_tokens": 3},
        }

    async def test_success_defaults_when_fields_missing(self):
        client = MagicMock()
        client._default_model = "orig"
        client.evaluate = AsyncMock(return_value={})
        with patch.object(mod, "_get_client", AsyncMock(return_value=client)):
            result = await mod.internal_typesafe_evaluate("text", {"q": {"question": "x"}})

        assert client._default_model == "orig"
        assert result == {"success": True, "model": "", "answers": {}, "usage": {}}

    async def test_client_error_passthrough(self):
        client = MagicMock()
        client.evaluate = AsyncMock(return_value={"error": "rate limited", "answers": {}})
        with patch.object(mod, "_get_client", AsyncMock(return_value=client)):
            result = await mod.internal_typesafe_evaluate("text", {"q": {"question": "x"}})

        assert result == {"success": False, "error": "rate limited", "answers": {}}


class TestEvaluateProfile:
    async def test_empty_state(self):
        result = await mod.internal_typesafe_evaluate_profile("", "recruiting")
        assert result == {"success": False, "error": "state cannot be empty", "answers": {}}

    async def test_unknown_profile(self):
        result = await mod.internal_typesafe_evaluate_profile("text", "nope")
        assert result["success"] is False
        assert "Unknown profile 'nope'" in result["error"]
        for name in mod.VALID_PROFILES:
            assert name in result["error"]

    async def test_injects_extra_context(self):
        inner = AsyncMock(return_value={"success": True, "answers": {}})
        with patch.object(mod, "internal_typesafe_evaluate", inner):
            result = await mod.internal_typesafe_evaluate_profile(
                "resume text", "recruiting", extra_context="Senior Python role", model="m", runtime_context="ctx"
            )

        kwargs = inner.await_args.kwargs
        assert kwargs["state"] == "resume text"
        assert kwargs["model"] == "m"
        assert kwargs["runtime_context"] == "ctx"
        questions = kwargs["questions"]
        assert set(questions) == set(mod.EVALUATION_PROFILES["recruiting"])
        for key, raw in mod.EVALUATION_PROFILES["recruiting"].items():
            assert mod._CTX not in questions[key]["question"]
            if mod._CTX in raw["question"]:
                assert "\nContext: Senior Python role" in questions[key]["question"]
        assert any(mod._CTX in raw["question"] for raw in mod.EVALUATION_PROFILES["recruiting"].values())
        assert result["profile"] == "recruiting"
        assert result["extra_context"] == "Senior Python role"
        assert result["success"] is True

    async def test_strips_placeholder_without_context_and_keeps_profiles_intact(self):
        inner = AsyncMock(return_value={"success": False, "error": "x", "answers": {}})
        for profile in mod.VALID_PROFILES:
            with patch.object(mod, "internal_typesafe_evaluate", inner):
                result = await mod.internal_typesafe_evaluate_profile("text", profile)
            for q in inner.await_args.kwargs["questions"].values():
                assert mod._CTX not in q["question"]
                assert q["question"] == q["question"].strip()
            assert result["profile"] == profile
            assert result["extra_context"] == ""


class TestFormatReport:
    async def test_empty_data(self):
        result = await mod.internal_format_evaluation_report({})
        assert result == {"success": False, "error": "evaluation_data is empty", "report": ""}

    async def test_failed_evaluation(self):
        result = await mod.internal_format_evaluation_report({"success": False, "error": "bad key"})
        assert result == {"success": False, "error": "bad key", "report": "**Error:** bad key"}

    async def test_failed_evaluation_default_error(self):
        result = await mod.internal_format_evaluation_report({"success": False, "answers": {}})
        assert result["error"] == "Evaluation failed"

    async def test_no_answers(self):
        result = await mod.internal_format_evaluation_report({"success": True, "answers": {}}, title="My Report")
        assert result["success"] is True
        assert result["report"].startswith("# My Report\n")
        assert "*No answers returned.*" in result["report"]
        assert "## Results" not in result["report"]
        assert "Model:" not in result["report"]

    async def test_full_report_with_action_summary_and_footer(self):
        data = {
            "success": True,
            "profile": "support_triage",
            "model": "jev-latest",
            "usage": {"input_tokens": 10, "output_tokens": 2},
            "answers": {
                "routing": {"type": "choice", "choice": "billing_team", "confidence": 0.7},
                "needs_immediate_human": {"type": "noul", "noul": 0.9},
                "needs_review": {"type": "noul", "noul": 0.1},
                "urgent_level": {"type": "score", "score": 0.8, "confidence": 0.5},
                "escalation_score": {"type": "score", "score": 0.1, "legend": {"calm": 0.0, "angry": 1.0}},
                "human_note": {"type": "choice", "choice": "n/a"},
            },
        }
        result = await mod.internal_format_evaluation_report(data)
        report = result["report"]

        assert result["success"] is True
        assert "**Profile:** `support_triage`" in report
        assert "## Results" in report
        assert "**routing**: `billing_team` (70% confident)" in report
        assert "## Action Summary" in report
        assert "- **Route to:** `billing_team`" in report
        assert report.count("Human review recommended") == 1
        assert "- **⚠ Human review recommended** (90% confidence)" in report
        assert report.count("High urgency detected") == 1
        assert "- **⚠ High urgency detected** (score: 0.80)" in report
        assert "*Model: jev-latest · 10 input / 2 output tokens*" in report

    async def test_score_legend_high_level_triggers_urgency(self):
        data = {
            "success": True,
            "answers": {"urgent_score": {"type": "score", "score": 0.1, "legend": {"low": 0, "critical": 1}}},
        }
        result = await mod.internal_format_evaluation_report(data)
        assert "- **⚠ High urgency detected** (score: 0.10)" in result["report"]
