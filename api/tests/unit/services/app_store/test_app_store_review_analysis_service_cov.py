"""Unit tests for ReviewAnalysisService (DB + LLM mocked)."""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.app_store import review_analysis_service as mod
from src.services.app_store.review_analysis_service import ReviewAnalysisService


def _result(scalar=None, items=None):
    res = MagicMock()
    res.scalar_one_or_none.return_value = scalar
    res.scalars.return_value.all.return_value = items or []
    return res


def _db(*results):
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=list(results))
    return db


def _review(**overrides):
    base = {
        "id": uuid.uuid4(),
        "rating": 4,
        "title": "Good",
        "content": "Works well but crashes sometimes",
        "app_version": "1.0",
        "language": "en",
        "sentiment": None,
        "sentiment_score": None,
        "topics": None,
        "issues": None,
        "features_mentioned": None,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _llm(response="{}"):
    llm = MagicMock()
    llm.generate_content = AsyncMock(return_value=response)
    return llm


def test_init_sets_default_config():
    db = AsyncMock()
    service = ReviewAnalysisService(db)
    assert service.db_session is db
    assert service.llm_client is None
    assert service.analysis_config["sentiment_categories"] == ["positive", "negative", "neutral", "mixed"]
    assert "crashes" in service.analysis_config["topic_categories"]


def test_initialize_llm_client_uses_pool():
    service = ReviewAnalysisService(AsyncMock())
    pool = MagicMock()
    config = SimpleNamespace(
        provider="openai",
        api_key="k",
        model_name="gpt",
        api_base=None,
        temperature=0.1,
        max_tokens=10,
        top_p=0.9,
        additional_params={"a": 1},
    )
    with patch.object(mod, "get_llm_client_pool", return_value=pool):
        service.initialize_llm_client(config)

    assert service.llm_client is pool.get_client.return_value
    pool.get_client.assert_called_once_with(
        provider="openai",
        api_key="k",
        model="gpt",
        api_base=None,
        temperature=0.1,
        max_tokens=10,
        top_p=0.9,
        additional_params={"a": 1},
    )


async def test_analyze_review_requires_llm_client():
    service = ReviewAnalysisService(AsyncMock())
    with pytest.raises(RuntimeError, match="LLM client not initialized"):
        await service.analyze_review(uuid.uuid4())


async def test_analyze_review_not_found():
    service = ReviewAnalysisService(_db(_result(None)), _llm())
    review_id = uuid.uuid4()
    with pytest.raises(ValueError, match=f"Review not found: {review_id}"):
        await service.analyze_review(review_id)


async def test_analyze_review_updates_review():
    review = _review()
    payload = {
        "sentiment": "MIXED",
        "sentiment_score": "0.25",
        "topics": ["bugs"],
        "issues": [{"description": "crash", "severity": "high", "category": "crashes"}],
        "features_mentioned": ["sync"],
    }
    llm = _llm("```json\n" + json.dumps(payload) + "\n```")
    db = _db(_result(review))
    service = ReviewAnalysisService(db, llm)

    result = await service.analyze_review(review.id)

    assert review.sentiment == "mixed"
    assert review.sentiment_score == 0.25
    assert review.topics == ["bugs"]
    assert review.issues == payload["issues"]
    assert review.features_mentioned == ["sync"]
    db.commit.assert_awaited_once()
    assert result["review_id"] == str(review.id)
    assert result["rating"] == 4
    assert result["analysis"]["sentiment"] == "mixed"
    kwargs = llm.generate_content.await_args.kwargs
    assert kwargs["temperature"] == 0.3
    assert kwargs["max_tokens"] == 1000
    assert "Works well but crashes sometimes" in kwargs["prompt"]


async def test_analyze_batch_no_reviews():
    db = _db(_result(items=[]))
    service = ReviewAnalysisService(db, _llm())
    result = await service.analyze_batch(uuid.uuid4(), limit=5)
    assert result == {"total_reviews": 0, "analyzed_count": 0, "message": "No reviews found for analysis"}
    assert "sentiment IS NULL" in str(db.execute.await_args.args[0])


async def test_analyze_batch_counts_successes_and_failures():
    reviews = [_review(), _review(), _review()]
    db = _db(_result(items=reviews))
    service = ReviewAnalysisService(db, _llm())
    service.analyze_review = AsyncMock(side_effect=[{}, RuntimeError("llm error"), {}])

    result = await service.analyze_batch(uuid.uuid4(), only_unanalyzed=False)

    assert "sentiment IS NULL" not in str(db.execute.await_args.args[0])
    assert result["total_reviews"] == 3
    assert result["analyzed_count"] == 2
    assert result["failed_count"] == 1
    assert [c.args[0] for c in service.analyze_review.await_args_list] == [r.id for r in reviews]


async def test_generate_insights_requires_llm_client():
    service = ReviewAnalysisService(AsyncMock())
    with pytest.raises(RuntimeError, match="LLM client not initialized"):
        await service.generate_insights(uuid.uuid4())


async def test_generate_insights_source_not_found():
    service = ReviewAnalysisService(_db(_result(None)), _llm())
    with pytest.raises(ValueError, match="App store source not found"):
        await service.generate_insights(uuid.uuid4())


async def test_generate_insights_no_reviews():
    source = SimpleNamespace(app_name="App", store_type="google_play")
    service = ReviewAnalysisService(_db(_result(source), _result(items=[])), _llm())
    result = await service.generate_insights(uuid.uuid4())
    assert result == {"app_name": "App", "message": "No analyzed reviews available for insights"}


async def test_generate_insights_returns_statistics_and_summary():
    source = SimpleNamespace(app_name="App", store_type="google_play")
    reviews = [
        _review(rating=5, sentiment="positive", topics=["ui_ux"], features_mentioned=["dark mode"]),
        _review(rating=1, sentiment="negative", title=None, issues=[{"description": "crash"}]),
    ]
    llm = _llm("summary text")
    service = ReviewAnalysisService(_db(_result(source), _result(items=reviews)), llm)

    result = await service.generate_insights(uuid.uuid4(), limit=10)

    assert result["app_name"] == "App"
    assert result["store_type"] == "google_play"
    assert result["total_reviews_analyzed"] == 2
    assert result["ai_summary"] == "summary text"
    assert result["statistics"]["average_rating"] == 3.0
    prompt = llm.generate_content.await_args.kwargs["prompt"]
    assert 'for the app "App"' in prompt
    assert "Average Rating: 3.00/5" in prompt
    assert "Rating: 1/5 - \n" in prompt


def test_calculate_statistics_empty():
    assert ReviewAnalysisService(AsyncMock()).calculate_statistics([]) == {}


def test_calculate_statistics_aggregates():
    reviews = [
        _review(
            rating=5,
            sentiment="positive",
            topics=["ui_ux", "features"],
            issues=[{"description": "slow"}, {"severity": "low"}],
            features_mentioned=["export"],
        ),
        _review(rating=5, sentiment="positive", topics=["ui_ux"], issues=[{"description": "slow"}]),
        _review(rating=2, sentiment="negative", features_mentioned=["export", "login"]),
        _review(rating=3),
    ]
    stats = ReviewAnalysisService(AsyncMock()).calculate_statistics(reviews)

    assert stats["total_reviews"] == 4
    assert stats["average_rating"] == 3.75
    assert stats["rating_distribution"] == {1: 0, 2: 1, 3: 1, 4: 0, 5: 2}
    assert stats["sentiment_distribution"] == {"positive": 2, "negative": 1}
    assert stats["top_topics"] == [{"topic": "ui_ux", "count": 2}, {"topic": "features", "count": 1}]
    assert stats["top_issues"] == [{"issue": "slow", "count": 2}, {"issue": "Unknown", "count": 1}]
    assert stats["top_features"] == [{"feature": "export", "count": 2}, {"feature": "login", "count": 1}]


def test_build_review_analysis_prompt_handles_missing_fields():
    service = ReviewAnalysisService(AsyncMock())
    prompt = service._build_review_analysis_prompt(_review(title=None, app_version=None, language=None))
    assert "- Rating: 4/5 stars" in prompt
    assert "- Title: N/A" in prompt
    assert "- App Version: N/A" in prompt
    assert "- Language: N/A" in prompt
    assert "critical, high, medium, low" in prompt


def test_parse_analysis_response_plain_json_defaults():
    service = ReviewAnalysisService(AsyncMock())
    assert service._parse_analysis_response("  {}  ") == {
        "sentiment": "neutral",
        "sentiment_score": 0.0,
        "topics": [],
        "issues": [],
        "features_mentioned": [],
    }


def test_parse_analysis_response_strips_generic_code_fence():
    service = ReviewAnalysisService(AsyncMock())
    parsed = service._parse_analysis_response('```\n{"sentiment": "Positive", "sentiment_score": 1}\n```')
    assert parsed["sentiment"] == "positive"
    assert parsed["sentiment_score"] == 1.0


def test_parse_analysis_response_invalid_json_returns_default():
    service = ReviewAnalysisService(AsyncMock())
    assert service._parse_analysis_response("I cannot analyze this") == {
        "sentiment": "neutral",
        "sentiment_score": 0.0,
        "topics": [],
        "issues": [],
        "features_mentioned": [],
    }
