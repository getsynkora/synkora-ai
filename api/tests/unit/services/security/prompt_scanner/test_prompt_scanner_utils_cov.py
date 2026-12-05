"""Unit tests for prompt scanner text normalisation and span mapping helpers."""

from unittest.mock import patch

from src.services.security.prompt_scanner.utils import (
    decode_obfuscations,
    extract_context,
    hash_text,
    locate_text_span,
    normalize_text,
)


def test_normalize_text_strips_controls_and_decodes():
    assert normalize_text("  IGNORE‮   &lt;system&gt;%20now​ ") == "ignore <system> now"
    assert normalize_text("ABCDEF", max_chars=3) == "abc"


def test_decode_obfuscations_survives_decoder_failures():
    with (
        patch("html.unescape", side_effect=RuntimeError("html")),
        patch("urllib.parse.unquote", side_effect=RuntimeError("url")),
    ):
        assert decode_obfuscations("a&amp;b%20c‍") == "a&amp;b%20c"
    assert decode_obfuscations("a&amp;b%20c﻿") == "a&b c"


def test_extract_context_adds_ellipses_only_when_truncated():
    text = "0123456789"
    assert extract_context(text, 4, 6, context_size=2) == "...234567..."
    assert extract_context(text, 0, 10, context_size=2) == text


def test_locate_text_span_empty_match_uses_fallback():
    assert locate_text_span("some text", "   ") == (0, 0)
    assert locate_text_span("some text", "", fallback=(2, 4)) == (2, 4)


def test_locate_text_span_finds_case_insensitive_match():
    assert locate_text_span("Please IGNORE previous", "ignore previous") == (7, 22)


def test_locate_text_span_without_match_and_without_fallback():
    assert locate_text_span("short", "something much longer") == (0, 5)
    assert locate_text_span("a long original text", "zzz") == (0, 3)


def test_locate_text_span_clamps_fallback_to_text():
    assert locate_text_span("0123456789", "zzz", fallback=(3, 6)) == (3, 6)
    assert locate_text_span("0123456789", "zzz", fallback=(-5, 50)) == (0, 10)
    assert locate_text_span("0123456789", "zzz", fallback=(8, 2)) == (8, 8)


def test_hash_text_is_short_and_stable():
    assert hash_text("abc") == hash_text("abc")
    assert len(hash_text("abc")) == 16
    assert hash_text("abc") != hash_text("abd")
