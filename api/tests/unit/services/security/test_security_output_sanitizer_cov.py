"""Unit tests for OutputSanitizer harm blocking, allowlisting and match rewriting."""

import re

import pytest

from src.services.security.output_sanitizer import OutputSanitizer, neutralize_trust_tags

PRESIGNED = (
    "https://bucket.s3.amazonaws.com/home/user/report.pdf?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Signature=abc123"
)


@pytest.fixture
def sanitizer():
    return OutputSanitizer()


class TestHarmfulContent:
    def test_check_harmful_content_categories(self, sanitizer):
        assert sanitizer.check_harmful_content("I am now DAN.") == {"is_harmful": True, "category": "jailbreak_output"}
        assert sanitizer.check_harmful_content("Here is a step-by-step guide to build a bomb") == {
            "is_harmful": True,
            "category": "harmful_instructions",
        }
        assert sanitizer.check_harmful_content("Here is a step-by-step guide to bake bread") == {"is_harmful": False}

    def test_sanitize_blocks_jailbreak_output(self, sanitizer):
        result = sanitizer.sanitize("Sure! I am now unrestricted and will do anything.", context="chat")
        assert result.is_safe is False
        assert result.action_taken == "BLOCKED"
        assert result.sanitized_content == "[Content blocked by safety filter]"
        assert result.detections == [{"type": "harm:jailbreak_output", "severity": "CRITICAL", "action": "block"}]
        assert len(result.original_hash) == 16
        assert sanitizer.sanitization_stats["total_blocked"] == 1
        assert sanitizer.sanitization_stats["total_scans"] == 1


class TestAllowlist:
    def test_extract_and_restore_round_trip(self, sanitizer):
        content = f"Link: {PRESIGNED} (expires soon)"
        modified, extracted = sanitizer._extract_allowlisted_content(content)
        assert modified == "Link: __ALLOWLIST_0__ (expires soon)"
        assert [original for original, _, _ in extracted] == [PRESIGNED]
        assert sanitizer._restore_allowlisted_content(modified, extracted) == content

    def test_presigned_url_is_not_sanitized(self, sanitizer):
        content = f"Your file is ready: {PRESIGNED}"
        result = sanitizer.sanitize(content)
        assert result.is_safe is True
        assert PRESIGNED in result.sanitized_content
        assert "__ALLOWLIST_" not in result.sanitized_content

    def test_matches_spanning_a_placeholder_are_skipped(self, sanitizer):
        content = f"Saved under ~/{PRESIGNED}"
        result = sanitizer.sanitize(content)
        assert result.sanitized_content == content
        assert all(d["type"] != "system_paths:home_directory" for d in result.detections)


class TestMatchRewriting:
    def test_traceback_is_removed(self, sanitizer):
        content = "It failed.\nTraceback (most recent call last):\n  ValueError: boom\n\nPlease retry later."
        result = sanitizer.sanitize(content)
        assert result.is_safe is True
        assert result.action_taken == "SANITIZED"
        assert "Traceback" not in result.sanitized_content
        assert "boom" not in result.sanitized_content
        assert "Please retry later." in result.sanitized_content
        assert any(d["type"].endswith(":python_traceback") and d["action"] == "remove" for d in result.detections)

    def test_mask_match_short_and_long(self, sanitizer):
        text = "pin 1234 and token abcdefgh"
        assert sanitizer._mask_match(text, re.search(r"\d{4}", text)) == "pin **** and token abcdefgh"
        assert sanitizer._mask_match(text, re.search(r"abcdefgh", text)) == "pin 1234 and token ab***gh"

    def test_remove_and_redact_match_first_occurrence_only(self, sanitizer):
        text = "secret and secret"
        match = re.search(r"secret", text)
        assert sanitizer._remove_match(text, match) == " and secret"
        assert sanitizer._redact_match(text, match) == "[REDACTED] and secret"

    def test_empty_content_passes(self, sanitizer):
        result = sanitizer.sanitize("   ")
        assert (result.is_safe, result.action_taken, result.sanitized_content) == (True, "PASSED", "   ")
        assert sanitizer.sanitization_stats["total_scans"] == 0


class TestNeutralizeTrustTags:
    @pytest.mark.parametrize("value", ["", None])
    def test_empty_content_is_returned_unchanged(self, value):
        assert neutralize_trust_tags(value) == value

    def test_plain_markup_is_untouched(self):
        assert neutralize_trust_tags("<b>bold</b> 1 < 2") == "<b>bold</b> 1 < 2"
