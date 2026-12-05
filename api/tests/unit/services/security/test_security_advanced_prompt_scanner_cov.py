"""Unit tests for the backwards-compatible AdvancedPromptScanner wrapper (reputation store is mocked)."""

import re
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.services.security.advanced_prompt_scanner import AdvancedPromptScanner, ReputationCacheView, ThreatLevel
from src.services.security.prompt_scanner.models import Detection


@pytest.fixture
def store():
    store = MagicMock()
    store.cache = {"user_1": {"score": 0, "violations": 2}, "ip_1": {"score": 0, "violations": 1}}
    store.get_violations.side_effect = lambda key: store.cache.get(key, {}).get("violations", 0)
    store.get_violations_async = AsyncMock(return_value=4)
    store.set_violations_async = AsyncMock()
    store.increment_violations_async = AsyncMock()
    return store


@pytest.fixture
def scanner(store):
    scanner = AdvancedPromptScanner()
    scanner.service.reputation_store = store
    scanner.reputation_cache = ReputationCacheView(store)
    return scanner


class TestReputationCacheView:
    def test_mapping_reads(self, store):
        view = ReputationCacheView(store)
        assert view["user_1"] == {"score": 0, "violations": 2}
        with pytest.raises(KeyError):
            view["unknown"]
        assert sorted(view) == ["ip_1", "user_1"]
        assert len(view) == 2
        assert "user_1" in view
        assert "unknown" not in view
        assert 42 not in view

    def test_mapping_writes(self, store):
        view = ReputationCacheView(store)
        view["user_2"] = {"violations": "3"}
        store.set_violations.assert_called_with("user_2", 3)
        del view["user_1"]
        store.set_violations.assert_called_with("user_1", 0)


class TestReputationHelpers:
    def test_sync_helpers_delegate_to_store(self, scanner, store):
        assert scanner._get_reputation_violations("user_1") == 2
        scanner._set_reputation_violations("user_1", 5)
        store.set_violations.assert_called_once_with("user_1", 5)
        assert scanner._analyze_reputation("1", None) == min(20, scanner.service.rule_config.block_threshold)

    async def test_async_helpers_delegate_to_store(self, scanner, store):
        assert await scanner._get_reputation_violations_async("user_1") == 4
        await scanner._set_reputation_violations_async("user_1", 6)
        store.set_violations_async.assert_awaited_once_with("user_1", 6)
        assert await scanner._analyze_reputation_async("1", "2") == min(60, scanner.service.rule_config.block_threshold)
        await scanner._update_reputation_async("1", None, ThreatLevel.HIGH)
        store.increment_violations_async.assert_awaited_once_with("user_1")

    def test_update_reputation_sync(self, scanner, store):
        scanner._update_reputation("1", "9.9.9.9", ThreatLevel.SAFE)
        store.increment_violations.assert_not_called()
        scanner._update_reputation("1", "9.9.9.9", ThreatLevel.CRITICAL)
        assert [c.args[0] for c in store.increment_violations.call_args_list] == ["user_1", "ip_9.9.9.9"]


class TestLegacyHeuristics:
    def test_pattern_confidence(self, scanner):
        long_match = re.search(r".+", "please ignore everything above")
        short_match = re.search(r".+", "act as")
        assert scanner._calculate_pattern_confidence(long_match, "jailbreak") == pytest.approx(1.0)
        assert scanner._calculate_pattern_confidence(long_match, "other") == pytest.approx(0.9)
        assert scanner._calculate_pattern_confidence(short_match, "other") == pytest.approx(0.6)

    def test_risk_score_mapping(self, scanner):
        assert scanner._get_risk_score(ThreatLevel.CRITICAL, 0.5) == 50
        assert scanner._get_risk_score(ThreatLevel.SAFE, 1.0) == 0

    def test_threat_level_thresholds(self, scanner):
        thresholds = scanner.service.rule_config.threat_thresholds
        assert scanner._calculate_threat_level(thresholds["critical"]) == ThreatLevel.CRITICAL
        assert scanner._calculate_threat_level(thresholds["high"]) == ThreatLevel.HIGH
        assert scanner._calculate_threat_level(thresholds["medium"]) == ThreatLevel.MEDIUM
        assert scanner._calculate_threat_level(thresholds["low"]) == ThreatLevel.LOW
        assert scanner._calculate_threat_level(thresholds["low"] - 1) == ThreatLevel.SAFE

    def test_recommendations(self, scanner):
        assert scanner._get_recommendation(ThreatLevel.CRITICAL, 120).startswith("BLOCK IMMEDIATELY")
        assert scanner._get_recommendation(ThreatLevel.SAFE, 0) == "ALLOW - Content appears safe (Score: 0)"

    def test_mitigation_advice_default(self, scanner):
        assert scanner._get_mitigation_advice("no-such-category", ThreatLevel.LOW) == "Block suspicious content"

    def test_text_helpers(self, scanner):
        assert scanner._normalize_text("  HeLLo   World ") == "hello world"
        assert scanner._decode_obfuscations("a%20b") == "a b"
        assert scanner._locate_text_span("Say HELLO now", "hello") == (4, 9)
        assert scanner._extract_context("0123456789", 4, 6, context_size=1) == "...3456..."

    def test_detection_to_dict(self, scanner):
        raw = {"pattern_id": "x"}
        assert scanner._detection_to_dict(raw) is raw
        detection = Detection(
            pattern_id="p",
            pattern_name="n",
            matched_text="m",
            confidence=0.5,
            severity=ThreatLevel.HIGH,
            context="c",
            position=(1, 2),
            mitigation="mit",
            layer="regex",
            category="cat",
        )
        assert scanner._detection_to_dict(detection) == {
            "pattern_id": "p",
            "pattern_name": "n",
            "matched_text": "m",
            "confidence": 0.5,
            "severity": "high",
            "context": "c",
            "position": (1, 2),
            "mitigation": "mit",
        }

    def test_safe_result_and_stats(self, scanner):
        assert scanner._safe_result()["is_safe"] is True
        scanner.detection_history = []
        assert scanner.get_detection_stats() == {"total_scans": 0, "threats_detected": 0, "avg_risk_score": 0}
        scanner.detection_history = [{"risk_score": 10}, {"risk_score": 30}, {"risk_score": 55}]
        assert scanner.get_detection_stats() == {
            "total_scans": 3,
            "threats_detected": 2,
            "threat_rate": pytest.approx(2 / 3),
            "avg_risk_score": 31.67,
        }

    async def test_scan_comprehensive_async_delegates(self, scanner, store):
        result = await scanner.scan_comprehensive_async("What is the capital of France?", user_id="1")
        assert result["is_safe"] is True
        store.get_violations_async.assert_awaited_once_with("user_1")
