"""Unit tests for the TypeSafe playground publishing tool."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.services.agents.internal_tools import typesafe_playground_tools as mod

QUESTIONS = {"is_red_flag": {"type": "noul", "question": "Is this a red flag?"}}


def _config(tenant_id="tenant-1"):
    return {"_runtime_context": SimpleNamespace(tenant_id=tenant_id)}


@pytest.fixture
def s3(monkeypatch):
    storage = MagicMock()
    storage.generate_presigned_url.return_value = "https://signed.example/page"
    storage.public_endpoint_url = None
    storage.bucket_name = "bucket"
    monkeypatch.setattr(mod, "get_s3_storage", lambda: storage)
    return storage


async def _create(**overrides):
    kwargs = {
        "title": "Red Flag Checker",
        "description": "Checks bios",
        "input_label": "Paste a bio",
        "questions": QUESTIONS,
        "config": _config(),
    }
    kwargs.update(overrides)
    return await mod.internal_create_typesafe_playground(**kwargs)


def test_keys():
    assert mod.spec_key("abc") == "typesafe_playgrounds/pages/abc.json"
    assert mod._html_key("abc") == "typesafe_playgrounds/pages/abc.html"


@pytest.mark.parametrize(
    ("questions", "expected"),
    [
        ({}, "questions cannot be empty"),
        ({f"q{i}": {"question": "x"} for i in range(7)}, "Too many questions (7)"),
        ({"k": {"type": "bogus", "question": "x"}}, "Invalid question type 'bogus' for key 'k'"),
        ({"k": {"type": "noul", "question": "  "}}, "Question 'k' is missing 'question' text"),
        ({"k": {"type": "choice", "question": "x"}}, "Choice question 'k' must include 'options'"),
        ({"k": {"type": "score", "question": "x"}}, "Score question 'k' must include 'levels'"),
    ],
)
def test_validate_questions_errors(questions, expected):
    assert expected in mod._validate_questions(questions)


def test_validate_questions_valid():
    questions = {
        "a": {"question": "default noul?"},
        "b": {"type": "choice", "question": "which?", "options": ["x", "y"]},
        "c": {"type": "score", "question": "how?", "levels": ["lo", "hi"]},
    }
    assert mod._validate_questions(questions) is None


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"title": "  "}, "title is required"),
        ({"title": "x" * 101}, "title exceeds 100 characters"),
        ({"description": None}, "description is required"),
        ({"description": "x" * 301}, "description exceeds 300 characters"),
        ({"input_label": ""}, "input_label is required"),
        ({"input_label": "x" * 101}, "input_label exceeds 100 characters"),
        ({"visibility": "private"}, "visibility must be 'presigned' or 'public'"),
        ({"questions": {}}, "questions cannot be empty"),
        ({"config": None}, "No tenant context available"),
        ({"config": {"_runtime_context": SimpleNamespace(tenant_id=None)}}, "No tenant context available"),
    ],
)
async def test_create_validation_errors(s3, overrides, expected):
    result = await _create(**overrides)
    assert result == {"success": False, "error": expected}
    s3.upload_file.assert_not_called()


async def test_create_presigned_success(s3):
    result = await _create(theme_emoji="  🚩  ")

    assert result["success"] is True
    assert result["url"] == "https://signed.example/page"
    assert result["visibility"] == "presigned"
    assert "expires_at" in result
    assert s3.upload_file.call_count == 2
    spec_call, html_call = s3.upload_file.call_args_list
    spec = json.loads(spec_call.kwargs["file_content"])
    assert spec["tenant_id"] == "tenant-1"
    assert spec["title"] == "Red Flag Checker"
    assert spec["theme_emoji"] == "🚩"
    assert spec["questions"] == QUESTIONS
    assert spec_call.kwargs["content_type"] == "application/json"
    page_id = spec_call.kwargs["key"].split("/")[-1].removesuffix(".json")
    assert html_call.kwargs["key"] == mod._html_key(page_id)
    assert html_call.kwargs["content_type"] == "text/html"
    assert b"Red Flag Checker" in html_call.kwargs["file_content"]
    s3.generate_presigned_url.assert_called_once_with(key=mod._html_key(page_id), expiration=604800)


async def test_create_public_with_public_endpoint(s3):
    s3.public_endpoint_url = "https://cdn.example.com/"
    result = await _create(visibility="public", theme_emoji="")

    assert result["success"] is True
    assert result["visibility"] == "public"
    assert result["url"].startswith("https://cdn.example.com/bucket/typesafe_playgrounds/pages/")
    assert result["url"].endswith(".html")
    assert "expires_at" not in result
    s3.generate_presigned_url.assert_not_called()
    spec = json.loads(s3.upload_file.call_args_list[0].kwargs["file_content"])
    assert spec["theme_emoji"] == "🔮"


async def test_create_public_without_public_endpoint_falls_back_to_presigned(s3):
    result = await _create(visibility="public")

    assert result["success"] is True
    assert result["visibility"] == "public"
    assert result["url"] == "https://signed.example/page"
    assert "expires_at" in result


async def test_create_render_failure(s3, monkeypatch):
    from src.services.agents.internal_tools import typesafe_playground_renderer as renderer

    monkeypatch.setattr(renderer, "render_playground_html", MagicMock(side_effect=RuntimeError("boom")))
    result = await _create()

    assert result == {"success": False, "error": "Render failed: boom"}
    s3.upload_file.assert_not_called()


async def test_create_upload_failure(s3):
    s3.upload_file.side_effect = RuntimeError("s3 down")
    result = await _create()

    assert result == {"success": False, "error": "Upload failed: s3 down"}


async def test_create_url_generation_failure(s3):
    s3.generate_presigned_url.side_effect = RuntimeError("no sign")
    result = await _create()

    assert result == {"success": False, "error": "URL generation failed: no sign"}
