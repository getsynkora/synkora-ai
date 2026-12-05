"""Unit tests for the TypeSafe story game publishing tool."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.services.agents.internal_tools import typesafe_story_game_tools as mod

JUDGE = {
    "is_calm": {"type": "noul", "question": "Is the player calm?"},
    "tone": {"type": "choice", "question": "Which tone?", "options": ["polite", "rude"]},
}


@pytest.fixture
def s3(monkeypatch):
    storage = MagicMock()
    storage.generate_presigned_url.return_value = "https://signed.example/story"
    storage.public_endpoint_url = None
    storage.bucket_name = "bucket"
    monkeypatch.setattr(mod, "get_s3_storage", lambda: storage)
    return storage


async def _create(**overrides):
    kwargs = {
        "title": "Talk Your Way Out",
        "description": "Stay calm",
        "scenario_intro": "An officer approaches.",
        "input_label": "What do you say?",
        "meter_label": "Trust",
        "judge_questions": JUDGE,
        "meter_question_key": "is_calm",
        "meter_direction": "positive",
        "success_ending": "You drive away.",
        "failure_ending": "You are cuffed.",
        "stalemate_ending": "A ticket.",
        "config": {"_runtime_context": SimpleNamespace(tenant_id="tenant-1")},
    }
    kwargs.update(overrides)
    return await mod.internal_create_typesafe_story_game(**kwargs)


def _spec(s3):
    return json.loads(s3.upload_file.call_args_list[0].kwargs["file_content"])


def test_keys():
    assert mod.spec_key("abc") == "typesafe_story_games/pages/abc.json"
    assert mod.html_key("abc") == "typesafe_story_games/pages/abc.html"


@pytest.mark.parametrize(
    ("questions", "key", "expected"),
    [
        ({}, "k", "judge_questions cannot be empty"),
        ({f"q{i}": {"question": "x"} for i in range(5)}, "q0", "Too many judge_questions (5) — max 4"),
        ({"k": {"type": "bogus", "question": "x"}}, "k", "Invalid type 'bogus' for judge_questions['k']"),
        ({"k": {"question": None}}, "k", "judge_questions['k'] is missing 'question' text"),
        ({"k": {"type": "choice", "question": "x"}}, "k", "judge_questions['k'] (choice) must include 'options'"),
        ({"k": {"type": "score", "question": "x"}}, "k", "judge_questions['k'] (score) must include 'levels'"),
        ({"k": {"question": "x"}}, "other", "meter_question_key 'other' must be a key in judge_questions"),
        (JUDGE, "tone", "meter_question_key must point to a noul or score question, got 'choice'"),
    ],
)
def test_validate_judge_questions_errors(questions, key, expected):
    assert mod._validate_judge_questions(questions, key) == expected


def test_validate_judge_questions_valid():
    assert mod._validate_judge_questions(JUDGE, "is_calm") is None
    score = {"s": {"type": "score", "question": "How?", "levels": ["lo", "hi"]}}
    assert mod._validate_judge_questions(score, "s") is None


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"title": ""}, "title is required"),
        ({"title": "x" * 101}, "title exceeds 100 characters"),
        ({"description": None}, "description is required"),
        ({"description": "x" * 301}, "description exceeds 300 characters"),
        ({"scenario_intro": " "}, "scenario_intro is required"),
        ({"scenario_intro": "x" * 601}, "scenario_intro exceeds 600 characters"),
        ({"input_label": ""}, "input_label is required"),
        ({"input_label": "x" * 81}, "input_label exceeds 80 characters"),
        ({"meter_label": ""}, "meter_label is required"),
        ({"meter_label": "x" * 41}, "meter_label exceeds 40 characters"),
        ({"success_ending": ""}, "success_ending is required"),
        ({"failure_ending": "x" * 301}, "failure_ending exceeds 300 characters"),
        ({"stalemate_ending": None}, "stalemate_ending is required"),
        ({"meter_direction": "sideways"}, "meter_direction must be 'positive' or 'negative'"),
        ({"meter_start": 101}, "meter_start must be between 0 and 100"),
        ({"meter_start": 90}, "success_threshold must be greater than meter_start"),
        ({"meter_start": 10}, "failure_threshold must be less than meter_start"),
        ({"visibility": "hidden"}, "visibility must be 'presigned' or 'public'"),
        ({"meter_question_key": "missing"}, "meter_question_key 'missing' must be a key in judge_questions"),
        ({"config": None}, "No tenant context available"),
    ],
)
async def test_create_validation_errors(s3, overrides, expected):
    result = await _create(**overrides)
    assert result == {"success": False, "error": expected}
    s3.upload_file.assert_not_called()


async def test_create_public_fallback_and_spec_contents(s3):
    result = await _create(meter_swing=100, max_turns=1, theme_emoji="", meter_direction="negative")

    assert result["success"] is True
    assert result["visibility"] == "public"
    assert result["url"] == "https://signed.example/story"
    assert "expires_at" in result
    spec = _spec(s3)
    assert spec["tenant_id"] == "tenant-1"
    assert spec["meter_swing"] == 40
    assert spec["max_turns"] == 3
    assert spec["theme_emoji"] == "🎭"
    assert spec["meter_direction"] == "negative"
    assert spec["meter_question_key"] == "is_calm"
    assert spec["judge_questions"] == JUDGE
    assert spec["success_ending"] == "You drive away."
    spec_call, html_call = s3.upload_file.call_args_list
    page_id = spec_call.kwargs["key"].split("/")[-1].removesuffix(".json")
    assert html_call.kwargs["key"] == mod.html_key(page_id)
    assert b"An officer approaches." in html_call.kwargs["file_content"]


async def test_create_defaults_applied_for_zero_swing_and_turns(s3):
    result = await _create(meter_swing=0, max_turns=None)

    assert result["success"] is True
    spec = _spec(s3)
    assert spec["meter_swing"] == 20
    assert spec["max_turns"] == 8


async def test_create_presigned(s3):
    result = await _create(visibility="presigned")

    assert result["success"] is True
    assert result["visibility"] == "presigned"
    assert result["url"] == "https://signed.example/story"
    assert "expires_at" in result


async def test_create_public_endpoint(s3):
    s3.public_endpoint_url = "https://cdn.example.com"
    result = await _create()

    assert result["visibility"] == "public"
    assert result["url"].startswith("https://cdn.example.com/bucket/typesafe_story_games/pages/")
    assert "expires_at" not in result
    s3.generate_presigned_url.assert_not_called()


async def test_create_render_failure(s3, monkeypatch):
    from src.services.agents.internal_tools import typesafe_story_game_renderer as renderer

    monkeypatch.setattr(renderer, "render_story_game_html", MagicMock(side_effect=RuntimeError("boom")))
    result = await _create()

    assert result == {"success": False, "error": "Render failed: boom"}
    s3.upload_file.assert_not_called()


async def test_create_upload_failure(s3):
    s3.upload_file.side_effect = RuntimeError("s3 down")
    assert await _create() == {"success": False, "error": "Upload failed: s3 down"}


async def test_create_url_generation_failure(s3):
    s3.generate_presigned_url.side_effect = RuntimeError("no sign")
    assert await _create() == {"success": False, "error": "URL generation failed: no sign"}
