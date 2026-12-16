"""Additional coverage for SystemPromptBuilder context-file loading and formatting."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.services.agents.prompt_builder import SystemPromptBuilder


@pytest.fixture
def builder():
    return SystemPromptBuilder(AsyncMock())


@pytest.fixture
def agent():
    return SimpleNamespace(id=uuid.uuid4(), system_prompt="Base prompt")


def _file(name, text="", **extra):
    return {"file_id": f"id-{name}", "filename": name, "extracted_text": text, **extra}


def _rows(rows):
    """What the builder's own session returns for the context-file query."""
    result = MagicMock()
    result.scalars.return_value.all.return_value = rows
    return AsyncMock(return_value=result)


class TestBuildContextSection:
    async def test_on_demand_files_listed_as_manifest_only(self, builder, agent, monkeypatch):
        files = [
            {"file_id": "1", "filename": "always.md", "load_mode": "always"},
            {"file_id": "2", "filename": "skill.md", "load_mode": "on_demand", "description": "  How to deploy "},
            {"file_id": "3", "filename": "bare.md", "load_mode": "on_demand"},
        ]
        monkeypatch.setattr(builder, "_get_context_files_data", AsyncMock(return_value=files))
        fetch = AsyncMock(return_value=[{**files[0], "extracted_text": "ALWAYS BODY"}])
        monkeypatch.setattr(builder, "_fetch_content_for_files", fetch)

        text = await builder._build_context_section(agent)

        fetch.assert_awaited_once_with([files[0]])
        assert "ALWAYS BODY" in text
        assert "AVAILABLE CONTEXT FILES (load on demand)" in text
        assert "  - skill.md: How to deploy" in text
        assert "  - bare.md\n" in text
        assert text.index("ALWAYS BODY") < text.index("AVAILABLE CONTEXT FILES")

    async def test_only_on_demand_files_skips_content_fetch(self, builder, agent, monkeypatch):
        files = [{"file_id": "2", "filename": "skill.md", "load_mode": "on_demand"}]
        monkeypatch.setattr(builder, "_get_context_files_data", AsyncMock(return_value=files))
        fetch = AsyncMock()
        monkeypatch.setattr(builder, "_fetch_content_for_files", fetch)

        text = await builder._build_context_section(agent)

        fetch.assert_not_awaited()
        assert text.startswith("=" * 60)
        assert "skill.md" in text

    def test_empty_manifest_is_blank(self):
        assert SystemPromptBuilder._format_on_demand_manifest([]) == ""


class TestGetContextFilesData:
    async def test_cache_hit_skips_database(self, builder, agent, monkeypatch):
        cached = [{"file_id": "1", "filename": "a.md"}]
        cache = MagicMock()
        cache.get_context_files = AsyncMock(return_value=cached)
        monkeypatch.setattr("src.services.cache.get_agent_cache", lambda: cache)
        query = AsyncMock()
        monkeypatch.setattr(builder.db, "execute", query)

        assert await builder._get_context_files_data(agent) is cached
        cache.get_context_files.assert_awaited_once_with(str(agent.id))
        query.assert_not_awaited()

    async def test_a_cached_empty_list_is_a_hit_too(self, builder, agent, monkeypatch):
        cache = MagicMock()
        cache.get_context_files = AsyncMock(return_value=[])
        monkeypatch.setattr("src.services.cache.get_agent_cache", lambda: cache)
        query = AsyncMock()
        monkeypatch.setattr(builder.db, "execute", query)

        assert await builder._get_context_files_data(agent) == []
        query.assert_not_awaited()

    async def test_cache_errors_fall_back_to_database_and_are_not_fatal(self, builder, agent, monkeypatch):
        cache = MagicMock()
        cache.get_context_files = AsyncMock(side_effect=RuntimeError("redis down"))
        cache.set_context_files = AsyncMock(side_effect=RuntimeError("redis down"))
        monkeypatch.setattr("src.services.cache.get_agent_cache", lambda: cache)
        row_id = uuid.uuid4()
        row = SimpleNamespace(
            id=row_id,
            filename="guide.pdf",
            description=None,
            load_mode=None,
            s3_key="k/guide.pdf",
            s3_bucket="bucket",
            file_type="application/pdf",
        )
        # Read on the session the builder was given: opening another one would hold two connections per chat
        factory_getter = MagicMock()
        monkeypatch.setattr("src.core.database.get_async_session_factory", factory_getter)
        monkeypatch.setattr(builder.db, "execute", _rows([row]))

        data = await builder._get_context_files_data(agent)

        expected = [
            {
                "file_id": str(row_id),
                "filename": "guide.pdf",
                "description": "",
                "load_mode": "always",
                "s3_key": "k/guide.pdf",
                "s3_bucket": "bucket",
                "file_type": "application/pdf",
            }
        ]
        assert data == expected
        cache.set_context_files.assert_awaited_once_with(str(agent.id), expected, ttl=300)
        factory_getter.assert_not_called()

    async def test_no_rows_returns_empty_and_caches_it(self, builder, agent, monkeypatch):
        cache = MagicMock()
        cache.get_context_files = AsyncMock(return_value=None)
        cache.set_context_files = AsyncMock()
        monkeypatch.setattr("src.services.cache.get_agent_cache", lambda: cache)
        monkeypatch.setattr(builder.db, "execute", _rows([]))

        assert await builder._get_context_files_data(agent) == []
        # Most agents have no files: without this entry every message asked the database again
        cache.set_context_files.assert_awaited_once_with(str(agent.id), [], ttl=300)


class TestFetchContentForFiles:
    @pytest.fixture
    def deps(self, monkeypatch):
        cache = MagicMock()
        cache.get_context_file_content = AsyncMock(return_value=None)
        cache.set_context_file_content = AsyncMock()
        s3 = MagicMock()
        s3.download_file_content = AsyncMock(return_value=b"raw-bytes")
        processor = MagicMock()
        processor._extract_text = AsyncMock(return_value="extracted body")
        processor_cls = MagicMock(return_value=processor)
        monkeypatch.setattr("src.services.cache.get_agent_cache", lambda: cache)
        monkeypatch.setattr("src.services.storage.s3_storage.S3StorageService", lambda: s3)
        monkeypatch.setattr("src.services.agents.context_file_processor.AgentContextFileProcessor", processor_cls)
        return SimpleNamespace(cache=cache, s3=s3, processor=processor, processor_cls=processor_cls)

    FILE = {"file_id": "f1", "filename": "a.pdf", "s3_bucket": "bkt", "s3_key": "path/a.pdf", "file_type": "pdf"}

    async def test_cached_content_is_used_without_s3(self, builder, deps):
        deps.cache.get_context_file_content.return_value = "cached body"

        result = await builder._fetch_content_for_files([self.FILE])

        assert result == [{**self.FILE, "extracted_text": "cached body"}]
        deps.s3.download_file_content.assert_not_awaited()

    async def test_cache_miss_downloads_extracts_and_caches(self, builder, deps):
        deps.cache.get_context_file_content.side_effect = RuntimeError("cache read failed")

        result = await builder._fetch_content_for_files([self.FILE])

        assert result == [{**self.FILE, "extracted_text": "extracted body"}]
        deps.s3.download_file_content.assert_awaited_once_with("s3://bkt/path/a.pdf")
        deps.processor_cls.assert_called_once_with(builder.db)
        deps.processor._extract_text.assert_awaited_once_with(b"raw-bytes", "pdf", "a.pdf")
        deps.cache.set_context_file_content.assert_awaited_once_with("f1", "extracted body")

    async def test_s3_failure_yields_placeholder(self, builder, deps):
        deps.s3.download_file_content.side_effect = RuntimeError("no such key")

        result = await builder._fetch_content_for_files([self.FILE])

        assert result[0]["extracted_text"] == "[Content unavailable for a.pdf]"
        deps.cache.set_context_file_content.assert_not_awaited()


class TestFormatting:
    def test_empty_data_formats_to_blank(self, builder):
        assert builder._format_context_from_data([]) == ""

    def test_full_mode_stops_once_length_budget_is_spent(self, builder):
        data = [_file("a.md", "A" * 10), _file("b.md", "B" * 10), _file("c.md", "C" * 10)]

        text = builder._format_context_from_data(data, max_context_length=10)

        assert "A" * 10 in text
        assert "[Additional context files omitted due to length limit]" in text
        assert "BBBB" not in text
        assert "c.md" not in text

    def test_explicit_preview_mode_uses_compact_format(self, builder):
        text = builder._format_context_from_data([_file("a.md", "hello world")], context_mode="preview")

        assert "CONTEXT FILES (COMPACTED)" in text
        assert "a.md (11 chars)" in text

    def test_compact_limits_number_of_previews_and_reports_omitted(self, builder):
        data = [_file("a.md", "alpha"), _file("empty.md", "   "), _file("b.md", "beta"), _file("c.md", "gamma")]

        text = builder._format_compact_context_from_data(data, preview_chars=50, max_preview_files=2)

        assert "a.md" in text and "b.md" in text
        assert "c.md" not in text
        assert "empty.md" not in text
        assert "[2 additional context file(s) omitted from compact preview]" in text

    def test_compact_truncates_preview_to_remaining_budget(self, builder):
        data = [_file("a.md", "x" * 30), _file("b.md", "y" * 30)]

        text = builder._format_compact_context_from_data(data, max_context_length=10, preview_chars=30)

        assert "x" * 10 + "..." in text
        assert "x" * 11 not in text
        assert "[Additional context previews omitted due to length limit]" in text
        assert "yyy" not in text

    def test_rank_orders_by_query_term_frequency_and_keeps_ties_stable(self, builder):
        first = _file("first.md", "nothing relevant")
        second = _file("second.md", "deploy once")
        third = _file("third.md", "deploy deploy pipeline")
        fourth = _file("fourth.md", None)

        ranked = builder._rank_context_files([first, second, third, fourth], "How to deploy the pipeline?")

        assert [f["filename"] for f in ranked] == ["third.md", "second.md", "first.md", "fourth.md"]

    @pytest.mark.parametrize("query", [None, "", "a of to"])
    def test_rank_without_usable_terms_keeps_original_order(self, builder, query):
        data = [_file("a.md", "zzz"), _file("b.md", "aaa")]
        assert builder._rank_context_files(data, query) is data

    def test_preview_excerpt_blank_text(self, builder):
        assert builder._build_preview_excerpt("   ", "query", 10) == ""

    def test_preview_excerpt_without_query_takes_head(self, builder):
        assert builder._build_preview_excerpt("  abcdefghij  ", None, 4) == "abcd"

    def test_preview_excerpt_centres_on_first_matching_term(self, builder):
        text = "a" * 50 + " needle " + "b" * 50

        snippet = builder._build_preview_excerpt(text, "find the needle", 20)

        assert snippet.startswith("...")
        assert snippet.endswith("...")
        assert "needle" in snippet
        assert len(snippet) <= 20 + 6

    def test_preview_excerpt_match_at_start_has_no_leading_ellipsis(self, builder):
        snippet = builder._build_preview_excerpt("needle in a very long haystack of text", "needle", 10)

        assert snippet == "needle in..."

    def test_preview_excerpt_whole_text_fits_without_ellipsis(self, builder):
        assert builder._build_preview_excerpt("tiny needle", "needle", 100) == "tiny needle"

    def test_preview_excerpt_no_match_falls_back_to_head(self, builder):
        assert builder._build_preview_excerpt("abcdefghij", "missing term", 5) == "abcde"
