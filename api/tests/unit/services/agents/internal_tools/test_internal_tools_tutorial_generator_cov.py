"""Coverage tests for tutorial_generator.py: path validation, remote fetch, LLM output validation."""

import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.internal_tools import tutorial_generator as tg

MOD = "src.services.agents.internal_tools.tutorial_generator"
COMPUTE = "src.services.compute.resolver.get_compute_session_from_config"

FILES = [("a.py", "print('a')"), ("b.py", "print('b')")]
ABSTRACTIONS = [
    {"name": "Alpha", "description": "first", "files": [0]},
    {"name": "Beta", "description": "second", "files": [1]},
    {"name": "Gamma", "description": "third", "files": []},
]


def _yaml(body):
    return f"Here you go:\n```yaml\n{body}\n```"


@pytest.fixture
def ctx():
    context = MagicMock()
    context.llm_client.generate_content = AsyncMock()
    return context


class TestPathHelpers:
    def test_get_workspace_path_delegates(self):
        with patch("src.services.agents.workspace_manager.get_workspace_path_from_config", return_value="/ws") as get:
            assert tg._get_workspace_path({"k": "v"}) == "/ws"
        get.assert_called_once_with({"k": "v"})

    def test_validate_path(self, tmp_path):
        assert tg._validate_path_in_workspace("x", None) == (
            False,
            "No workspace path configured. File operations require a valid workspace.",
        )
        assert tg._validate_path_in_workspace(str(tmp_path / "repo"), str(tmp_path)) == (True, None)
        assert tg._validate_path_in_workspace(str(tmp_path), str(tmp_path)) == (True, None)
        ok, error = tg._validate_path_in_workspace("/etc/passwd", str(tmp_path))
        assert ok is False
        assert error == "Path '/etc/passwd' is outside the workspace directory"

    def test_validate_path_error(self):
        ok, error = tg._validate_path_in_workspace(123, "/ws")
        assert ok is False
        assert error.startswith("Error validating path:")


class TestFetchRepositoryFiles:
    async def test_path_outside_workspace(self, tmp_path):
        with (
            patch(f"{MOD}._get_workspace_path", return_value=str(tmp_path)),
            patch(COMPUTE, AsyncMock(return_value=None)),
        ):
            result = await tg.internal_fetch_repository_files("/elsewhere/repo")
        assert result == {"error": "Path '/elsewhere/repo' is outside the workspace directory"}

    async def test_local_filtering_and_fallback_decoding(self, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / "good.py").write_text("x = 1")
        (repo / "latin.py").write_bytes(b"name = 'caf\xe9'")
        (repo / "skip_test.py").write_text("excluded")
        (repo / "notes.txt").write_text("not included")
        (repo / "huge.py").write_text("y" * 500)
        (repo / "broken.py").write_text("z")
        real_getsize = os.path.getsize

        def getsize(path):
            if str(path).endswith("broken.py"):
                raise OSError("stat failed")
            return real_getsize(path)

        with (
            patch(f"{MOD}._get_workspace_path", return_value=str(tmp_path)),
            patch(COMPUTE, AsyncMock(return_value=None)),
            patch(f"{MOD}.os.path.getsize", getsize),
        ):
            result = await tg.internal_fetch_repository_files(
                str(repo), include_patterns=["*.py"], exclude_patterns=["skip_*"], max_file_size=100
            )
        assert result["success"] is True
        assert dict(result["files"]) == {"good.py": "x = 1", "latin.py": "name = 'café'"}
        assert result["skipped_count"] == 4

    async def test_local_no_matching_files(self, tmp_path):
        (tmp_path / "notes.txt").write_text("x")
        with (
            patch(f"{MOD}._get_workspace_path", return_value=str(tmp_path)),
            patch(COMPUTE, AsyncMock(return_value=None)),
        ):
            result = await tg.internal_fetch_repository_files(str(tmp_path), include_patterns=["*.py"])
        assert result == {"error": "No files found matching the specified patterns", "skipped_count": 1}

    async def test_remote_enumeration(self, tmp_path):
        repo = str(tmp_path / "repo")
        listing = "\n".join(f"{repo}/{n}" for n in ("ok.py", "skip_me.py", "doc.txt", "big.py", "unread.py", "err.py"))

        async def exec_command(cmd):
            if cmd[0] == "find":
                return {"success": True, "output": listing + "\n\n"}
            if cmd[-1].endswith("big.py"):
                return {"success": True, "output": "999999\n"}
            if cmd[-1].endswith("err.py"):
                raise RuntimeError("sandbox gone")
            return {"success": True, "output": "12\n"}

        async def read_file(path, max_lines):
            assert max_lines == 50000
            if path.endswith("unread.py"):
                return {"success": False}
            return {"success": True, "content": "remote content"}

        session = MagicMock(is_remote=True)
        session.exec_command = exec_command
        session.read_file = read_file
        with (
            patch(f"{MOD}._get_workspace_path", return_value=str(tmp_path)),
            patch(COMPUTE, AsyncMock(return_value=session)),
        ):
            result = await tg.internal_fetch_repository_files(
                repo, include_patterns=["*.py"], exclude_patterns=["skip_*"], max_file_size=1000
            )
        assert result["success"] is True
        assert result["files"] == [("ok.py", "remote content")]
        assert result["total_size"] == 12
        assert result["skipped_count"] == 5

    async def test_remote_find_failure(self, tmp_path):
        repo = str(tmp_path / "repo")
        session = MagicMock(is_remote=True)
        session.exec_command = AsyncMock(return_value={"success": False})
        with (
            patch(f"{MOD}._get_workspace_path", return_value=str(tmp_path)),
            patch(COMPUTE, AsyncMock(return_value=session)),
        ):
            result = await tg.internal_fetch_repository_files(repo)
        assert result == {"error": f"Repository path not found: {repo}"}

    async def test_unexpected_error(self):
        with (
            patch(f"{MOD}._get_workspace_path", return_value="/ws"),
            patch(COMPUTE, AsyncMock(side_effect=RuntimeError("resolver down"))),
        ):
            result = await tg.internal_fetch_repository_files("/ws/repo")
        assert result == {"error": "Failed to fetch repository files: resolver down"}


class TestIdentifyAbstractions:
    async def test_no_files(self, ctx):
        assert await tg.internal_identify_abstractions([], "proj", runtime_context=ctx) == {
            "error": "No files data provided"
        }

    async def test_missing_yaml_block(self, ctx):
        ctx.llm_client.generate_content.return_value = "no yaml here"
        result = await tg.internal_identify_abstractions(FILES, "proj", runtime_context=ctx)
        assert result == {"error": "Could not find YAML block in LLM response"}

    async def test_output_not_a_list(self, ctx):
        ctx.llm_client.generate_content.return_value = _yaml("name: x")
        result = await tg.internal_identify_abstractions(FILES, "proj", runtime_context=ctx)
        assert result == {"error": "LLM output is not a list"}

    async def test_index_parsing_and_language_instruction(self, ctx):
        ctx.llm_client.generate_content.return_value = _yaml(
            "- name: ' Core '\n"
            "  description: desc\n"
            "  file_indices:\n"
            "    - 0\n"
            "    - '1 # b.py'\n"
            "    - '1'\n"
            "    - 'oops'\n"
            "    - 99\n"
            "- just a string\n"
            "- name: Incomplete"
        )
        result = await tg.internal_identify_abstractions(FILES, "proj", language="spanish", runtime_context=ctx)
        assert result["success"] is True
        assert result["total_abstractions"] == 1
        abstraction = result["abstractions"][0]
        assert abstraction["name"] == "Core"
        assert sorted(abstraction["files"]) == [0, 1]
        prompt = ctx.llm_client.generate_content.await_args.kwargs["prompt"]
        assert "**Spanish** language" in prompt
        assert "(value in Spanish)" in prompt

    async def test_llm_failure(self, ctx):
        ctx.llm_client.generate_content.side_effect = RuntimeError("llm down")
        result = await tg.internal_identify_abstractions(FILES, "proj", runtime_context=ctx)
        assert result == {"error": "Failed to identify abstractions: llm down"}


class TestAnalyzeRelationships:
    async def test_guards(self, ctx):
        assert await tg.internal_analyze_relationships(ABSTRACTIONS, FILES, "proj") == {
            "error": "LLM client not available in runtime context"
        }
        assert await tg.internal_analyze_relationships([], FILES, "proj", runtime_context=ctx) == {
            "error": "No abstractions provided"
        }

    async def test_missing_yaml_and_missing_keys(self, ctx):
        ctx.llm_client.generate_content.return_value = "nothing"
        result = await tg.internal_analyze_relationships(ABSTRACTIONS, FILES, "proj", runtime_context=ctx)
        assert result == {"error": "Could not find YAML block in LLM response"}
        ctx.llm_client.generate_content.return_value = _yaml("summary: only a summary")
        result = await tg.internal_analyze_relationships(ABSTRACTIONS, FILES, "proj", runtime_context=ctx)
        assert result == {"error": "LLM output missing required keys"}

    async def test_invalid_relationships_skipped(self, ctx):
        ctx.llm_client.generate_content.return_value = _yaml(
            "summary: A project\n"
            "relationships:\n"
            "  - from_abstraction: '0 # Alpha'\n"
            "    to_abstraction: 1\n"
            "    label: uses\n"
            "  - from_abstraction: abc\n"
            "    to_abstraction: 1\n"
            "    label: bad index\n"
            "  - label: missing keys\n"
            "  - from_abstraction: 0\n"
            "    to_abstraction: 42\n"
            "    label: out of range"
        )
        result = await tg.internal_analyze_relationships(
            ABSTRACTIONS, FILES, "proj", language="french", runtime_context=ctx
        )
        assert result["success"] is True
        assert result["relationships"] == [{"from": 0, "to": 1, "label": "uses"}]
        assert result["total_relationships"] == 1
        assert "**French** language" in ctx.llm_client.generate_content.await_args.kwargs["prompt"]

    async def test_llm_failure(self, ctx):
        ctx.llm_client.generate_content.side_effect = RuntimeError("llm down")
        result = await tg.internal_analyze_relationships(ABSTRACTIONS, FILES, "proj", runtime_context=ctx)
        assert result == {"error": "Failed to analyze relationships: llm down"}


class TestOrderChapters:
    RELATIONSHIPS = {"summary": "S", "relationships": [{"from": 0, "to": 1, "label": "uses"}]}

    async def test_guards(self, ctx):
        assert await tg.internal_order_chapters(ABSTRACTIONS, {}, "proj") == {
            "error": "LLM client not available in runtime context"
        }
        assert await tg.internal_order_chapters([], {}, "proj", runtime_context=ctx) == {
            "error": "No abstractions provided"
        }

    async def test_missing_yaml_and_non_list(self, ctx):
        ctx.llm_client.generate_content.return_value = "nothing"
        result = await tg.internal_order_chapters(ABSTRACTIONS, self.RELATIONSHIPS, "proj", runtime_context=ctx)
        assert result == {"error": "Could not find YAML block in LLM response"}
        ctx.llm_client.generate_content.return_value = _yaml("order: 1")
        result = await tg.internal_order_chapters(ABSTRACTIONS, self.RELATIONSHIPS, "proj", runtime_context=ctx)
        assert result == {"error": "LLM output is not a list"}

    async def test_index_validation_and_missing_appended(self, ctx):
        ctx.llm_client.generate_content.return_value = _yaml("- '1 # Beta'\n- 1\n- 42\n- nope\n- '0'")
        result = await tg.internal_order_chapters(ABSTRACTIONS, self.RELATIONSHIPS, "proj", runtime_context=ctx)
        assert result == {"success": True, "chapter_order": [1, 0, 2], "total_chapters": 3}
        prompt = ctx.llm_client.generate_content.await_args.kwargs["prompt"]
        assert "- From 0 (Alpha) to 1 (Beta): uses" in prompt

    async def test_llm_failure(self, ctx):
        ctx.llm_client.generate_content.side_effect = RuntimeError("llm down")
        result = await tg.internal_order_chapters(ABSTRACTIONS, {}, "proj", runtime_context=ctx)
        assert result == {"error": "Failed to order chapters: llm down"}


class TestGenerateChapter:
    async def test_no_llm_client(self):
        result = await tg.internal_generate_tutorial_chapter(1, ABSTRACTIONS[0], FILES, "proj")
        assert result == {"error": "LLM client not available in runtime context"}

    async def test_wrong_heading_replaced(self, ctx):
        ctx.llm_client.generate_content.return_value = "# Some Other Title\nBody"
        result = await tg.internal_generate_tutorial_chapter(
            2, ABSTRACTIONS[0], FILES, "proj", language="german", runtime_context=ctx
        )
        assert result["chapter_content"] == "# Chapter 2: Alpha\nBody"
        assert "ENTIRE tutorial chapter in **German**" in ctx.llm_client.generate_content.await_args.kwargs["prompt"]

    async def test_missing_heading_prepended(self, ctx):
        ctx.llm_client.generate_content.return_value = "Just body text"
        result = await tg.internal_generate_tutorial_chapter(3, ABSTRACTIONS[1], FILES, "proj", runtime_context=ctx)
        assert result["chapter_content"] == "# Chapter 3: Beta\n\nJust body text"
        assert result["abstraction_name"] == "Beta"

    async def test_llm_failure(self, ctx):
        ctx.llm_client.generate_content.side_effect = RuntimeError("llm down")
        result = await tg.internal_generate_tutorial_chapter(1, ABSTRACTIONS[0], FILES, "proj", runtime_context=ctx)
        assert result == {"error": "Failed to generate chapter: llm down"}


class TestCombineTutorial:
    async def test_output_path_outside_workspace(self, tmp_path):
        with patch(f"{MOD}._get_workspace_path", return_value=str(tmp_path)):
            result = await tg.internal_combine_tutorial([], ABSTRACTIONS, [], {}, "proj", output_path="/etc/out")
        assert result == {"error": "Path '/etc/out' is outside the workspace directory"}

    async def test_long_labels_truncated_and_repository_linked(self):
        relationships = {"summary": "S", "relationships": [{"from": 0, "to": 1, "label": 'a "very" long label ' * 3}]}
        result = await tg.internal_combine_tutorial(
            ["# Chapter 1: Alpha"],
            ABSTRACTIONS,
            [0],
            relationships,
            "proj",
            repository_url="https://github.com/acme/proj",
        )
        assert result["success"] is True
        assert 'A0 -- "a very long label a very lo..." --> A1' in result["mermaid_diagram"]
        assert (
            "**Source Repository:** [https://github.com/acme/proj](https://github.com/acme/proj)"
            in (result["index_content"])
        )
        assert result["chapter_files"][0]["filename"] == "01_alpha.md"

    async def test_malformed_relationships_reported(self):
        result = await tg.internal_combine_tutorial([], ABSTRACTIONS, [], {"relationships": [{"from": 0}]}, "proj")
        assert result["error"].startswith("Failed to combine tutorial:")
