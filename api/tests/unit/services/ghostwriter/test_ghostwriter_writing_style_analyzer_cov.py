"""Unit tests for WritingStyleAnalyzer."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from src.models.writing_style_profile import WritingStyleProfile
from src.services.ghostwriter.writing_style_analyzer import WritingStyleAnalyzer


@pytest.fixture
def db():
    session = AsyncMock()
    session.add = MagicMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    session.execute.return_value = result
    return session


@pytest.fixture
def analyzer(db):
    return WritingStyleAnalyzer(db)


SAMPLES = [
    "Hi team,\nI hope you are well. The quarterly report is ready. The quarterly report is ready!\nThanks,\nAlex",
    "Hello all,\nWanted to share the quarterly report is ready for review?\nBest regards,\nAlex",
]


class TestAnalyzeSamples:
    async def test_requires_samples(self, analyzer):
        with pytest.raises(ValueError, match="At least one sample"):
            await analyzer.analyze_samples(uuid4(), "a@b.c", [], knowledge_base=None)

    async def test_creates_new_profile(self, analyzer, db):
        tenant_id = uuid4()

        profile = await analyzer.analyze_samples(
            tenant_id, "alex@example.com", SAMPLES, knowledge_base=None, person_name="Alex", person_role="CTO"
        )

        assert isinstance(profile, WritingStyleProfile)
        assert profile.tenant_id == tenant_id
        assert profile.person_identifier == "alex@example.com"
        assert profile.person_name == "Alex"
        assert profile.person_role == "CTO"
        assert profile.sample_count == 2
        assert profile.confidence_score == 0.3
        assert profile.last_analyzed_at is not None
        assert set(profile.tone_characteristics) == {
            "formal_score",
            "professional_score",
            "friendly_score",
            "enthusiasm_level",
        }
        assert "the quarterly" in profile.vocabulary_patterns["common_phrases"]
        assert profile.sentence_metrics["paragraph_style"] == "short"
        assert profile.communication_patterns["opening_style"] in {"hopeful", "greeting"}
        db.add.assert_called_once_with(profile)
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(profile)

    async def test_updates_existing_profile_and_stores_in_knowledge_base(self, db):
        existing = SimpleNamespace(id=uuid4(), confidence_score=0.0)
        db.execute.return_value.scalar_one_or_none.return_value = existing
        rag = MagicMock()
        rag.add_documents_to_knowledge_base = AsyncMock()
        kb = SimpleNamespace(id=uuid4())
        analyzer = WritingStyleAnalyzer(db, rag_service=rag)

        profile = await analyzer.analyze_samples(uuid4(), "alex@example.com", SAMPLES * 3, knowledge_base=kb)

        assert profile is existing
        assert profile.sample_count == 6
        assert profile.confidence_score == 0.5
        db.add.assert_not_called()
        kwargs = rag.add_documents_to_knowledge_base.call_args.kwargs
        assert kwargs["knowledge_base"] is kb
        (document,) = kwargs["documents"]
        assert document["id"] == str(existing.id)
        assert document["text"].startswith("Tone: formal=")
        assert document["metadata"]["person_identifier"] == "alex@example.com"
        assert document["metadata"]["person_name"] == ""
        assert document["metadata"]["sample_count"] == 6
        assert document["metadata"]["source"] == f"writing_style_profile_{existing.id}"

    async def test_knowledge_base_failure_does_not_fail_analysis(self, db):
        existing = SimpleNamespace(id=uuid4(), confidence_score=0.0)
        db.execute.return_value.scalar_one_or_none.return_value = existing
        rag = MagicMock()
        rag.add_documents_to_knowledge_base = AsyncMock(side_effect=RuntimeError("vector db down"))
        analyzer = WritingStyleAnalyzer(db, rag_service=rag)

        profile = await analyzer.analyze_samples(
            uuid4(), "alex@example.com", SAMPLES, knowledge_base=SimpleNamespace(id=uuid4())
        )

        assert profile is existing
        rag.add_documents_to_knowledge_base.assert_awaited_once()

    async def test_rag_service_without_knowledge_base_is_skipped(self, db):
        rag = MagicMock()
        rag.add_documents_to_knowledge_base = AsyncMock()
        analyzer = WritingStyleAnalyzer(db, rag_service=rag)

        await analyzer.analyze_samples(uuid4(), "alex@example.com", SAMPLES, knowledge_base=None)

        rag.add_documents_to_knowledge_base.assert_not_awaited()


class TestAnalyzeTone:
    def test_formal_text(self, analyzer):
        tone = analyzer._analyze_tone(["regarding the contract therefore we proceed furthermore accordingly"])
        assert tone["formal_score"] == 1.0
        assert tone["professional_score"] == 1.0
        assert tone["friendly_score"] == 0.0
        assert tone["enthusiasm_level"] == 0.0

    def test_casual_enthusiastic_text(self, analyzer):
        tone = analyzer._analyze_tone(["hey yeah gonna be awesome!", "btw great stuff!!"])
        assert tone["formal_score"] == 0.0
        assert tone["professional_score"] == 0.5
        assert tone["enthusiasm_level"] == 1.0
        assert tone["friendly_score"] == 1.0


class TestAnalyzeVocabulary:
    def test_extracts_phrases_terms_greetings_and_closings(self, analyzer):
        samples = [
            "Hello team\nplease review the deployment pipeline\nplease review the infrastructure\nThanks\nAlex",
            "Second sample body\nMore body\nJust a body",
            "Single line sample",
        ]
        vocab = analyzer._analyze_vocabulary(samples)

        assert "please review" in vocab["common_phrases"]
        assert "please review the" in vocab["common_phrases"]
        assert "deployment" in vocab["technical_terms"]
        assert "infrastructure" in vocab["technical_terms"]
        assert vocab["jargon"] == []
        assert vocab["greeting_patterns"] == ["hello team"]
        assert vocab["closing_patterns"] == ["thanks alex"]

    def test_single_word_has_no_phrases(self, analyzer):
        vocab = analyzer._analyze_vocabulary(["word"])
        assert vocab["common_phrases"] == []
        assert vocab["technical_terms"] == []


class TestAnalyzeSentenceStructure:
    def test_no_sentences(self, analyzer):
        assert analyzer._analyze_sentence_structure(["", "..."]) == {
            "avg_sentence_length": 0,
            "complexity_score": 0.5,
            "paragraph_style": "unknown",
            "bullet_point_usage": 0.0,
            "question_frequency": 0.0,
        }

    def test_short_paragraph_metrics(self, analyzer):
        metrics = analyzer._analyze_sentence_structure(["One two three. Four five? Six"])
        assert metrics["avg_sentence_length"] == 2.0
        assert metrics["complexity_score"] == 0.1
        assert metrics["paragraph_style"] == "short"
        assert metrics["bullet_point_usage"] == 0.0
        assert metrics["question_frequency"] == 0.333

    def test_bullets_and_newlines_shorten_paragraphs(self, analyzer):
        sample = ("word " * 60).strip() + ".\n- item one\n* item two"
        metrics = analyzer._analyze_sentence_structure([sample])
        assert metrics["paragraph_style"] == "short"
        assert metrics["bullet_point_usage"] == 1.0

    def test_medium_and_long_paragraph_styles(self, analyzer):
        medium = analyzer._analyze_sentence_structure([("word " * 60).strip() + "."])
        long = analyzer._analyze_sentence_structure([("word " * 200).strip() + "."])
        assert medium["paragraph_style"] == "medium"
        assert long["paragraph_style"] == "long"
        assert long["complexity_score"] == 1.0


class TestAnalyzeCommunicationPatterns:
    @pytest.mark.parametrize(
        ("sample", "opening", "closing"),
        [
            ("I hope all is well. More text\nThanks\nAlex", "hopeful", "grateful"),
            ("Hello everyone. More text\nBest regards\nAlex", "greeting", "formal"),
            ("I wanted to follow up. More text\nCheers\nAlex", "purpose-driven", "casual"),
            ("Please find attached. More text\nBye\nAlex", "direct", "simple"),
        ],
    )
    def test_opening_and_closing_styles(self, analyzer, sample, opening, closing):
        patterns = analyzer._analyze_communication_patterns([sample])
        assert patterns["opening_style"] == opening
        assert patterns["closing_style"] == closing
        assert patterns["email_subject_style"] == "direct"
        assert patterns["emoji_usage"] == 0.0
        assert patterns["signature_style"].endswith("Alex")

    def test_emoji_usage_and_missing_signature(self, analyzer):
        patterns = analyzer._analyze_communication_patterns(["Done \U0001f600 and \U0001f680 shipped"])
        assert patterns["emoji_usage"] == 1.0
        assert patterns["signature_style"] == ""

    def test_overlong_signature_is_ignored(self, analyzer):
        sample = "Intro\n" + ("x" * 120) + "\nAlex"
        assert analyzer._analyze_communication_patterns([sample])["signature_style"] == ""


class TestConfidenceAndProfileText:
    @pytest.mark.parametrize(
        ("count", "expected"), [(1, 0.3), (5, 0.5), (10, 0.7), (20, 0.85), (49, 0.85), (50, 0.95), (500, 0.95)]
    )
    def test_confidence_thresholds(self, analyzer, count, expected):
        assert analyzer._calculate_confidence(count) == expected

    def test_profile_text(self, analyzer):
        text = analyzer._create_profile_text(
            {"formal_score": 0.1, "professional_score": 0.9, "friendly_score": 0.2, "enthusiasm_level": 0.3},
            {"common_phrases": ["a b", "c d", "e f", "g h", "i j", "k l"]},
            {"avg_sentence_length": 12.5, "paragraph_style": "short"},
            {"opening_style": "greeting", "closing_style": "formal"},
        )
        assert text == (
            "Tone: formal=0.1, professional=0.9, friendly=0.2, enthusiasm=0.3"
            " | Common phrases: a b, c d, e f, g h, i j"
            " | Sentence length: 12.5 words, style: short"
            " | Communication: opening=greeting, closing=formal"
        )
