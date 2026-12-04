"""Extra SmartChunker tests: header-less emails and the paragraph/sentence splitting helpers."""

from src.models.knowledge_base import ChunkingStrategy
from src.services.knowledge_base.smart_chunker import SmartChunker


def test_long_email_without_header_is_chunked_by_paragraph():
    chunker = SmartChunker(strategy=ChunkingStrategy.EMAIL, config={"email_threshold": 10}, chunk_size=30)
    chunks = chunker.chunk_text("first paragraph of body\n\nsecond paragraph of body", metadata={"src": "x"})
    assert [c["text"] for c in chunks] == ["first paragraph of body", "second paragraph of body"]
    assert [c["metadata"]["chunk_type"] for c in chunks] == ["email_body", "email_end"]
    assert [c["metadata"]["chunk_index"] for c in chunks] == [0, 1]
    assert all(c["metadata"]["total_chunks"] == 2 for c in chunks)
    assert all("has_header" not in c["metadata"] for c in chunks)
    assert chunks[0]["metadata"]["src"] == "x"


def test_chunk_by_paragraphs_merges_small_paragraphs():
    chunker = SmartChunker()
    assert chunker._chunk_by_paragraphs("aaa\n\nbbb\n\nccc", 9) == ["aaa\n\nbbb", "ccc"]


def test_chunk_by_paragraphs_splits_oversized_paragraph():
    chunker = SmartChunker()
    big = "One sentence here. Two sentence here. Three sentence."
    chunks = chunker._chunk_by_paragraphs("intro\n\n" + big, 20)
    assert chunks[0] == "intro"
    assert chunks[1:] == ["One sentence here.", "Two sentence here.", "Three sentence."]


def test_split_large_text_prefers_sentence_boundaries():
    chunker = SmartChunker()
    assert chunker._split_large_text("Hello there. General Kenobi!", 16) == ["Hello there.", "General Kenobi!"]


def test_split_large_text_hard_splits_without_boundaries():
    chunker = SmartChunker()
    assert chunker._split_large_text("abcdefghij", 4) == ["abcd", "efgh", "ij"]


def test_split_large_text_whitespace_only_returns_original():
    chunker = SmartChunker()
    assert chunker._split_large_text("   ", 2) == ["   "]


def test_find_email_header_end_without_blank_line():
    chunker = SmartChunker()
    text = "From: a@b.c\nSubject: Hi\nbody continues"
    assert chunker._find_email_header_end(text) == len("From: a@b.c\nSubject: Hi\n")


def test_find_email_header_end_with_blank_line_and_none():
    chunker = SmartChunker()
    text = "From: a\nX-Mailer: test\n\nbody"
    assert chunker._find_email_header_end(text) == len("From: a\nX-Mailer: test\n\n")
    assert chunker._find_email_header_end("no headers at all") == 0


def test_get_first_paragraphs_accumulates_until_limit():
    chunker = SmartChunker()
    assert chunker._get_first_paragraphs("aa\n\nbb\n\ncccccccccc", 10) == "aa\n\nbb"


def test_get_first_paragraphs_truncates_when_first_is_too_long():
    chunker = SmartChunker()
    assert chunker._get_first_paragraphs("abcdefghij", 4) == "abcd"
