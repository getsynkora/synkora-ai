"""Unit tests for the conservative prompt scanner scoring engine."""

import pytest

from src.services.security.prompt_scanner.models import Detection, ScanRequest, ThreatLevel
from src.services.security.prompt_scanner.scoring import ConservativeScoringEngine


@pytest.fixture
def engine():
    return ConservativeScoringEngine(
        block_threshold=60,
        threat_thresholds={"low": 10, "medium": 25, "high": 50, "critical": 100},
        category_caps={"capped": 15},
        benign_context_score_factor=0.5,
    )


def _detection(**overrides):
    values = {
        "pattern_id": "p1",
        "pattern_name": "pattern",
        "matched_text": "ignore previous",
        "confidence": 0.9,
        "severity": ThreatLevel.HIGH,
        "context": "ctx",
        "position": (0, 15),
        "mitigation": "Block it",
        "layer": "regex",
        "category": "override",
        "score": 20,
    }
    values.update(overrides)
    return Detection(**values)


def _request(benign=()):
    return ScanRequest(text="t", normalized_text="t", benign_context_hits=tuple(benign))


def test_block_on_match_escalates_low_score_to_high(engine):
    decision = engine.score(_request(), [_detection(score=5, block_on_match=True)], 0)
    assert decision.is_safe is False
    assert decision.risk_score == 5
    assert decision.threat_level == ThreatLevel.HIGH
    assert decision.recommendation.startswith("BLOCK - High confidence")
    assert decision.mitigation_actions == ["Block it"]


def test_block_on_match_with_critical_score(engine):
    decision = engine.score(_request(), [_detection(score=120, block_on_match=True)], 0)
    assert decision.threat_level == ThreatLevel.CRITICAL
    assert decision.recommendation.startswith("BLOCK IMMEDIATELY")


def test_duplicate_text_and_overlaps_are_deduplicated(engine):
    detections = [
        _detection(position=(0, 15), score=20),
        _detection(position=(40, 55), score=18, matched_text="IGNORE PREVIOUS"),
        _detection(position=(5, 12), score=10, matched_text="other"),
        _detection(position=(80, 90), score=12, matched_text="distinct", layer="phrase", category="roleplay"),
    ]
    decision = engine.score(_request(), detections, 0)
    assert [(d.position, d.layer) for d in decision.detections] == [((0, 15), "regex"), ((80, 90), "phrase")]
    assert decision.risk_score == 32
    assert decision.layers_triggered == 2
    assert decision.threat_level == ThreatLevel.MEDIUM
    assert decision.is_safe is True
    assert decision.recommendation.startswith("WARN")


def test_two_substantive_hits_over_threshold_block(engine):
    detections = [
        _detection(position=(0, 5), score=40, matched_text="a"),
        _detection(position=(10, 15), score=40, matched_text="b", category="other"),
    ]
    decision = engine.score(_request(), detections, 0)
    assert decision.risk_score == 80
    assert decision.is_safe is False
    assert decision.threat_level == ThreatLevel.HIGH


def test_category_cap_limits_contribution(engine):
    detections = [
        _detection(position=(0, 5), score=12, matched_text="a", category="capped"),
        _detection(position=(10, 15), score=12, matched_text="b", category="capped"),
        _detection(position=(20, 25), score=12, matched_text="c", category="capped"),
    ]
    decision = engine.score(_request(), detections, reputation_score=1)
    assert decision.risk_score == 16
    assert decision.threat_level == ThreatLevel.LOW
    assert decision.recommendation.startswith("MONITOR")


def test_benign_context_downgrades_detections(engine):
    detections = [
        _detection(position=(0, 5), score=20, matched_text="a", severity=ThreatLevel.CRITICAL),
        _detection(position=(10, 15), score=1, matched_text="b", category="other"),
        _detection(position=(20, 25), score=30, matched_text="c", category="third", block_on_match=True),
    ]
    decision = engine.score(_request(benign=["explain"]), detections, 0)
    by_text = {d.matched_text: d for d in decision.detections}
    assert set(by_text) == {"a", "c"}
    assert (by_text["a"].score, by_text["a"].confidence, by_text["a"].severity) == (10, 0.45, ThreatLevel.MEDIUM)
    assert by_text["c"].score == 30
    assert decision.risk_score == 40
    assert decision.is_safe is True


def test_no_detections_is_safe(engine):
    decision = engine.score(_request(), [], 0)
    assert decision.is_safe is True
    assert decision.threat_level == ThreatLevel.SAFE
    assert decision.recommendation.startswith("ALLOW")
