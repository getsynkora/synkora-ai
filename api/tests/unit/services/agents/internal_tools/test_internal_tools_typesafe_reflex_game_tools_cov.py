"""Unit tests for the TypeSafe reflex game publishing tool."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.services.agents.internal_tools import typesafe_reflex_game_tools as mod

SCENARIOS = [f"Scenario number {i}" for i in range(5)]
GUESS = {"type": "noul", "question": "Is this an ick?"}


@pytest.fixture
def s3(monkeypatch):
    storage = MagicMock()
    storage.generate_presigned_url.return_value = "https://signed.example/game"
    storage.public_endpoint_url = None
    storage.bucket_name = "bucket"
    monkeypatch.setattr(mod, "get_s3_storage", lambda: storage)
    return storage


async def _create(**overrides):
    kwargs = {
        "title": "Ick or No Ick?",
        "description": "Guess the verdict",
        "scenarios": SCENARIOS,
        "guess_question": GUESS,
        "config": {"_runtime_context": SimpleNamespace(tenant_id="tenant-1")},
    }
    kwargs.update(overrides)
    return await mod.internal_create_typesafe_reflex_game(**kwargs)


def _spec(s3):
    return json.loads(s3.upload_file.call_args_list[0].kwargs["file_content"])


def test_keys():
    assert mod.spec_key("abc") == "typesafe_reflex_games/pages/abc.json"
    assert mod.html_key("abc") == "typesafe_reflex_games/pages/abc.html"


@pytest.mark.parametrize(
    ("guess", "expected"),
    [
        ({}, "guess_question is required"),
        ({"type": "score", "question": "x"}, "guess_question.type must be 'noul' or 'choice', got 'score'"),
        ({"type": "noul", "question": " "}, "guess_question.question is required"),
        ({"type": "choice", "question": "x"}, "guess_question.options must have at least 2 entries"),
        ({"type": "choice", "question": "x", "options": ["a"]}, "at least 2 entries"),
        ({"type": "choice", "question": "x", "options": list("abcde")}, "at most 4 entries"),
    ],
)
def test_validate_guess_question_errors(guess, expected):
    assert expected in mod._validate_guess_question(guess)


def test_validate_guess_question_valid():
    assert mod._validate_guess_question({"question": "Is it?"}) is None
    assert mod._validate_guess_question({"type": "choice", "question": "x", "options": ["a", "b"]}) is None


@pytest.mark.parametrize(
    ("reveal", "expected"),
    [
        ({"_guess": {"question": "x"}}, "reserved key '_guess'"),
        ({f"q{i}": {"question": "x"} for i in range(4)}, "Too many reveal_questions (4)"),
        ({"k": {"type": "bogus", "question": "x"}}, "Invalid type 'bogus' for reveal question 'k'"),
        ({"k": {"question": ""}}, "Reveal question 'k' is missing 'question' text"),
        ({"k": {"type": "choice", "question": "x"}}, "Reveal question 'k' (choice) must include 'options'"),
        ({"k": {"type": "score", "question": "x"}}, "Reveal question 'k' (score) must include 'levels'"),
    ],
)
def test_validate_reveal_questions_errors(reveal, expected):
    assert expected in mod._validate_reveal_questions(reveal)


def test_validate_reveal_questions_valid():
    assert mod._validate_reveal_questions(None) is None
    assert mod._validate_reveal_questions({}) is None
    reveal = {
        "sev": {"type": "score", "question": "How bad?", "levels": ["lo", "hi"]},
        "cat": {"type": "choice", "question": "Which?", "options": ["a", "b"]},
    }
    assert mod._validate_reveal_questions(reveal) is None


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"title": ""}, "title is required"),
        ({"title": "x" * 101}, "title exceeds 100 characters"),
        ({"description": " "}, "description is required"),
        ({"description": "x" * 301}, "description exceeds 300 characters"),
        ({"scenarios": []}, "Need at least 5 scenarios"),
        ({"scenarios": ["a", "b"]}, "Need at least 5 scenarios"),
        ({"scenarios": ["s"] * 21}, "Too many scenarios (21) — max 20"),
        ({"scenarios": ["a", "b", "  ", "d", "e"]}, "scenarios[2] is empty"),
        ({"scenarios": ["a", "x" * 241, "c", "d", "e"]}, "scenarios[1] exceeds 240 characters"),
        ({"guess_question": {}}, "guess_question is required"),
        ({"reveal_questions": {"_guess": {"question": "x"}}}, "reveal_questions may not use the reserved key '_guess'"),
        ({"visibility": "secret"}, "visibility must be 'presigned' or 'public'"),
        ({"config": {}}, "No tenant context available"),
    ],
)
async def test_create_validation_errors(s3, overrides, expected):
    result = await _create(**overrides)
    assert result == {"success": False, "error": expected}
    s3.upload_file.assert_not_called()


async def test_create_public_fallback_presigned_and_spec_contents(s3):
    result = await _create(
        scenarios=[f"  padded {i}  " for i in range(5)],
        yes_label="  Ick  ",
        no_label="",
        theme_emoji=None,
        round_seconds=99,
    )

    assert result["success"] is True
    assert result["visibility"] == "public"
    assert result["url"] == "https://signed.example/game"
    assert "expires_at" in result
    spec = _spec(s3)
    assert spec["tenant_id"] == "tenant-1"
    assert spec["scenarios"] == [f"padded {i}" for i in range(5)]
    assert spec["yes_label"] == "Ick"
    assert spec["no_label"] == "No"
    assert spec["theme_emoji"] == "⚡"
    assert spec["round_seconds"] == 15
    assert spec["reveal_questions"] == {}
    spec_call, html_call = s3.upload_file.call_args_list
    page_id = spec_call.kwargs["key"].split("/")[-1].removesuffix(".json")
    assert html_call.kwargs["key"] == mod.html_key(page_id)
    assert html_call.kwargs["content_type"] == "text/html"


@pytest.mark.parametrize(("given", "expected"), [(1, 3), (0, 6), (None, 6), (8, 8)])
async def test_round_seconds_clamped(s3, given, expected):
    result = await _create(round_seconds=given)
    assert result["success"] is True
    assert _spec(s3)["round_seconds"] == expected


async def test_create_presigned(s3):
    result = await _create(visibility="presigned")

    assert result["success"] is True
    assert result["visibility"] == "presigned"
    assert result["url"] == "https://signed.example/game"
    assert "expires_at" in result


async def test_create_public_endpoint(s3):
    s3.public_endpoint_url = "https://cdn.example.com/"
    result = await _create()

    assert result["visibility"] == "public"
    assert result["url"].startswith("https://cdn.example.com/bucket/typesafe_reflex_games/pages/")
    assert "expires_at" not in result
    s3.generate_presigned_url.assert_not_called()


async def test_create_render_failure(s3, monkeypatch):
    from src.services.agents.internal_tools import typesafe_reflex_game_renderer as renderer

    monkeypatch.setattr(renderer, "render_reflex_game_html", MagicMock(side_effect=RuntimeError("boom")))
    result = await _create()

    assert result == {"success": False, "error": "Render failed: boom"}
    s3.upload_file.assert_not_called()


async def test_create_upload_failure(s3):
    s3.upload_file.side_effect = RuntimeError("s3 down")
    assert await _create() == {"success": False, "error": "Upload failed: s3 down"}


async def test_create_url_generation_failure(s3):
    s3.generate_presigned_url.side_effect = RuntimeError("no sign")
    assert await _create() == {"success": False, "error": "URL generation failed: no sign"}
