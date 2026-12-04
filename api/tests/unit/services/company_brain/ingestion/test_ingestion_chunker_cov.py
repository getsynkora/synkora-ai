"""Unit tests for Company Brain chunker fallbacks and edge cases."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.services.company_brain.ingestion import chunker

SETTINGS = "src.config.settings.get_settings"


def _strategies(raw):
    return patch(SETTINGS, return_value=SimpleNamespace(company_brain_chunking_strategies=raw))


@pytest.fixture
def no_tiktoken():
    with patch("tiktoken.get_encoding", side_effect=RuntimeError("no encodings available")):
        yield


class TestGetStrategy:
    def test_mapping_is_case_insensitive(self):
        with _strategies('{"slack": "thread", "default": "fixed"}'):
            assert chunker.get_strategy("Slack") == "thread"

    def test_unmapped_source_uses_default(self):
        with _strategies('{"default": "document"}'):
            assert chunker.get_strategy("jira") == "document"

    def test_invalid_json_falls_back_to_fixed(self):
        with _strategies("{not json"):
            assert chunker.get_strategy("slack") == "fixed"


class TestChunkDocument:
    def test_empty_content_yields_no_chunks(self):
        with _strategies('{"default": "fixed"}'):
            assert chunker.chunk_document({"id": "d1", "content": ""}, "jira") == []

    def test_whitespace_only_chunks_are_dropped(self):
        with _strategies('{"default": "fixed"}'), patch.object(chunker, "_chunk_fixed", return_value=["a", "  ", "b"]):
            chunks = chunker.chunk_document({"id": "d1", "content": "x", "title": "T"}, "jira")
        assert [(c["chunk_index"], c["chunk_content"]) for c in chunks] == [(0, "a"), (2, "b")]
        assert all(c["chunk_count"] == 3 and c["title"] == "T" and "content" not in c for c in chunks)

    def test_failing_strategy_falls_back_to_fixed(self):
        doc = {"id": "d1", "content": "hello world"}
        with (
            _strategies('{"default": "thread"}'),
            patch.object(chunker, "_chunk_slack_thread", side_effect=RuntimeError("boom")),
        ):
            chunks = chunker.chunk_document(doc, "slack")
        assert [c["chunk_content"] for c in chunks] == ["hello world"]


class TestTiktokenFallbacks:
    def test_count_tokens_uses_char_estimate(self, no_tiktoken):
        assert chunker._count_tokens("a" * 40) == 10
        assert chunker._count_tokens("ab") == 1

    def test_fixed_chunking_word_fallback_with_overlap(self, no_tiktoken):
        words = [f"w{i}" for i in range(10)]
        # chunk_size 8 tokens -> 4 words per chunk; overlap 2 tokens -> 1 word
        chunks = chunker._chunk_fixed({"content": " ".join(words)}, 8, 2)
        assert chunks == ["w0 w1 w2 w3", "w3 w4 w5 w6", "w6 w7 w8 w9"]

    def test_fixed_chunking_word_fallback_single_chunk(self, no_tiktoken):
        assert chunker._chunk_fixed({"content": "one two"}, 100, 10) == ["one two"]


class TestSlackThread:
    def test_small_thread_is_one_chunk_and_skips_empty_messages(self):
        doc = {
            "metadata": {"thread_messages": [{"user": "a", "text": "hi"}, {"user": "b", "text": ""}, {"text": "yo"}]}
        }
        assert chunker._chunk_slack_thread(doc, 100, 0) == ["[a]: hi\n[unknown]: yo"]

    def test_no_thread_messages_falls_back_to_fixed(self):
        assert chunker._chunk_slack_thread({"content": "plain text"}, 100, 0) == ["plain text"]

    def test_large_thread_splits_at_message_boundaries(self, no_tiktoken):
        # each line "[u]: " + 35 chars = 40 chars = 10 tokens; budget of 25 tokens fits two lines
        messages = [{"user": "u", "text": str(i) * 35} for i in range(5)]
        chunks = chunker._chunk_slack_thread({"metadata": {"thread_messages": messages}}, 25, 0)

        assert len(chunks) > 1
        lines = [chunk.split("\n") for chunk in chunks]
        assert lines[0] == [f"[u]: {'0' * 35}", f"[u]: {'1' * 35}"]
        # every message survives intact, and later chunks carry trailing context from the previous one
        assert {ln for chunk in lines for ln in chunk} == {f"[u]: {str(i) * 35}" for i in range(5)}
        assert lines[1][0] == lines[0][-2]


class TestPrDiff:
    def test_small_files_one_chunk_each_and_empty_patches_skipped(self):
        doc = {"metadata": {"files": [{"filename": "a.py", "patch": "+x"}, {"filename": "b.py", "patch": ""}]}}
        assert chunker._chunk_pr_diff(doc, 100, 0) == ["File: a.py\n+x"]

    def test_large_patch_splits_at_hunks(self, no_tiktoken):
        patch_text = "@@ -1 +1 @@\n" + "+a" * 40 + "\n@@ -9 +9 @@\n" + "+b" * 40 + "\n"
        doc = {"metadata": {"files": [{"filename": "a.py", "patch": patch_text}]}}
        chunks = chunker._chunk_pr_diff(doc, 10, 0)
        assert len(chunks) == 2
        assert chunks[0].startswith("File: a.py\n@@ -1 +1 @@")
        assert chunks[1].startswith("File: a.py\n@@ -9 +9 @@")

    def test_no_usable_files_falls_back_to_fixed(self):
        doc = {"content": "diff text", "metadata": {"files": [{"filename": "a.py"}]}}
        assert chunker._chunk_pr_diff(doc, 100, 0) == ["diff text"]


class TestHeadings:
    def test_empty_content(self):
        assert chunker._chunk_by_headings({"content": ""}, 100, 0) == []

    def test_child_sections_are_prefixed_with_ancestor_headings(self):
        text = "# Top\nintro\n## Child\nbody\n# Other\nend\n"
        chunks = chunker._chunk_by_headings({"content": text}, 100, 0)
        assert chunks == ["# Top\nintro\n", "# Top\n## Child\nbody\n", "# Other\nend\n"]

    def test_oversized_section_is_fixed_chunked(self, no_tiktoken):
        body = " ".join(f"w{i}" for i in range(12))
        chunks = chunker._chunk_by_headings({"content": f"# H\n{body}"}, 8, 0)
        assert len(chunks) > 1
        assert chunks[0].startswith("# H")
        assert " ".join(chunks).split() == ["#", "H", *body.split()]

    def test_whitespace_only_content_falls_back_to_fixed(self):
        assert chunker._chunk_by_headings({"content": "   \n  "}, 100, 0) == ["   \n  "]
