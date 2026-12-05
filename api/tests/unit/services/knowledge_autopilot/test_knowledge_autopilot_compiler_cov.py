"""Unit tests for the Knowledge Autopilot compiler (DB + LLM mocked)."""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.wiki_article import WikiArticle, WikiCompilationJob
from src.services.knowledge_autopilot.compiler import KnowledgeCompiler, _recover_partial_json, _slugify

LLM_CLIENT = "src.services.agents.llm_client.MultiProviderLLMClient"
TENANT = str(uuid.uuid4())


def _result(items=None, one=None):
    result = MagicMock()
    result.scalars.return_value.all.return_value = items or []
    result.scalar_one_or_none.return_value = one
    return result


def _db(*results):
    db = MagicMock()
    db.execute = AsyncMock(side_effect=list(results))
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    return db


def _doc(name="Doc", content=None):
    return SimpleNamespace(id=uuid.uuid4(), name=name, content=content)


def _article(title, content, forward_links=None):
    return SimpleNamespace(
        id=uuid.uuid4(),
        title=title,
        content=content,
        forward_links=forward_links,
        backlinks=None,
        last_compiled_at=None,
        staleness_score=0.9,
    )


class TestHelpers:
    def test_recover_partial_json_keeps_only_complete_articles(self):
        text = (
            '[{"title": "A", "content": "a", "meta": {"k": 1}}, '
            '{"title": "no content"}, {broken json}, '
            '{"title": "B", "content": "b"}, {"title": "C", "content": "trunc'
        )
        assert _recover_partial_json(text) == [
            {"title": "A", "content": "a", "meta": {"k": 1}},
            {"title": "B", "content": "b"},
        ]

    def test_recover_partial_json_no_objects(self):
        assert _recover_partial_json("no json here") == []

    def test_slugify(self):
        assert _slugify("  Hello, World! _ Foo--Bar  ") == "hello-world-foo-bar"
        assert len(_slugify("a" * 300)) == 200


class TestCompile:
    async def test_no_documents_completes_immediately(self):
        db = _db(_result([]))
        result = await KnowledgeCompiler(db).compile(1, TENANT)

        assert result == {"status": "completed", "documents_processed": 0}
        job = db.add.call_args.args[0]
        assert isinstance(job, WikiCompilationJob)
        assert job.status == "completed"
        assert job.compilation_metadata == {"documents_processed": 0}
        assert job.completed_at is not None
        assert db.commit.await_count == 2

    async def test_full_run_creates_and_updates_articles(self):
        doc_with_segments = _doc("Seg doc")
        doc_with_content = _doc("Content doc", content="fallback body")
        doc_empty = _doc("Empty", content="   ")
        segments = [
            SimpleNamespace(document_id=doc_with_segments.id, content="part one"),
            SimpleNamespace(document_id=doc_with_segments.id, content=None),
            SimpleNamespace(document_id=doc_with_segments.id, content="part two"),
        ]
        existing = _article("Old Title", "old")
        existing.status = "draft"
        published = [_article("Other", "text")]
        db = _db(
            _result([doc_with_segments, doc_with_content, doc_empty]),
            _result(segments),
            _result(one=None),  # "New Article" lookup -> create
            _result(one=existing),  # "Old Title" lookup -> update
            _result(published),  # mark-all-fresh query
        )
        compiler = KnowledgeCompiler(db)
        compiler._resolve_llm_config = AsyncMock(return_value={"api_key": "k"})
        proposals = [
            {"title": "New Article", "content": "new body", "category": "projects", "summary": "s", "sources": ["x"]},
            {"title": "Old Title", "content": "updated body"},
            {"content": "missing title -> error recorded"},
        ]
        compiler._extract_entities = AsyncMock(return_value=proposals)
        compiler._resolve_links = AsyncMock()
        config_id = uuid.uuid4()

        with patch("src.tasks.knowledge_compiler_task.embed_wiki_documents") as embed:
            result = await compiler.compile(5, TENANT, llm_config_id=str(config_id))

        job = db.add.call_args_list[0].args[0]
        assert result == {
            "status": "completed",
            "job_id": str(job.id),
            "articles_created": 1,
            "articles_updated": 1,
            "documents_processed": 3,
            "errors": ["'title'"],
        }
        compiler._resolve_llm_config.assert_awaited_once_with(5, TENANT, None, str(config_id))
        docs_arg, content_arg, llm_arg = compiler._extract_entities.await_args.args
        assert docs_arg == [doc_with_segments, doc_with_content, doc_empty]
        assert content_arg == {
            str(doc_with_segments.id): "part one\n\npart two\n",
            str(doc_with_content.id): "fallback body",
        }
        assert llm_arg == {"api_key": "k"}

        created = db.add.call_args_list[1].args[0]
        assert isinstance(created, WikiArticle)
        assert (created.title, created.slug, created.category) == ("New Article", "new-article", "projects")
        assert created.auto_generated is True
        assert created.source_documents == ["x"]

        assert existing.content == "updated body"
        assert existing.category == "general"
        assert existing.summary == ""
        assert existing.status == "published"
        assert existing.staleness_score == 0.0

        compiler._resolve_links.assert_awaited_once_with(5)
        assert published[0].staleness_score == 0.0
        assert published[0].last_compiled_at is not None

        assert job.status == "completed"
        assert (job.articles_created, job.articles_updated) == (1, 1)
        assert job.compilation_metadata == {
            "documents_processed": 3,
            "segments_processed": 3,
            "total_articles": 2,
            "llm_config_id": str(config_id),
        }
        embed.delay.assert_called_once_with(5, TENANT)

    async def test_embedding_queue_failure_does_not_fail_compilation(self):
        db = _db(_result([_doc(content="x")]), _result([]), _result([]))
        compiler = KnowledgeCompiler(db)
        compiler._resolve_llm_config = AsyncMock(return_value={})
        compiler._extract_entities = AsyncMock(return_value=[])
        compiler._resolve_links = AsyncMock()

        with patch("src.tasks.knowledge_compiler_task.embed_wiki_documents") as embed:
            embed.delay.side_effect = RuntimeError("broker down")
            result = await compiler.compile(5, TENANT)

        assert result["status"] == "completed"
        assert result["articles_created"] == 0
        job = db.add.call_args_list[0].args[0]
        assert job.compilation_metadata["llm_config_id"] is None

    async def test_failure_marks_job_failed_and_rolls_back(self):
        db = _db(_result([_doc(content="x")]), _result([]))
        compiler = KnowledgeCompiler(db)
        compiler._resolve_llm_config = AsyncMock(side_effect=ValueError("No LLM configuration selected."))

        result = await compiler.compile(5, TENANT)

        assert result == {"status": "failed", "error": "No LLM configuration selected."}
        db.rollback.assert_awaited_once()
        job = db.add.call_args_list[0].args[0]
        assert job.status == "failed"
        assert job.errors == ["No LLM configuration selected."]
        assert db.add.call_count == 2

    async def test_failure_tolerates_job_status_commit_error(self):
        db = _db(RuntimeError("db gone"))
        db.commit = AsyncMock(side_effect=[None, RuntimeError("still gone")])

        result = await KnowledgeCompiler(db).compile(5, TENANT)

        assert result == {"status": "failed", "error": "db gone"}


class TestResolveLlmConfig:
    async def test_explicit_config_with_key_is_returned_untouched(self):
        db = _db()
        config = {"api_key": "k", "model": "m"}
        assert await KnowledgeCompiler(db)._resolve_llm_config(1, TENANT, config) is config
        db.execute.assert_not_awaited()

    async def test_requires_config_id(self):
        with pytest.raises(ValueError, match="No LLM configuration selected"):
            await KnowledgeCompiler(_db())._resolve_llm_config(1, TENANT, {"model": "m"})

    async def test_invalid_config_id(self):
        with pytest.raises(ValueError, match="LLM configuration 'not-a-uuid' not found"):
            await KnowledgeCompiler(_db())._resolve_llm_config(1, TENANT, None, "not-a-uuid")

    async def test_config_not_found(self):
        config_id = str(uuid.uuid4())
        with pytest.raises(ValueError, match=f"LLM configuration '{config_id}' not found"):
            await KnowledgeCompiler(_db(_result(one=None)))._resolve_llm_config(1, TENANT, None, config_id)

    async def test_resolves_from_agent_config(self):
        agent_config = SimpleNamespace(
            provider="anthropic", model_name="claude", api_base=None, temperature=None, max_tokens=900, api_key="enc"
        )
        db = _db(_result(one=agent_config))
        with patch("src.services.agents.security.decrypt_value", return_value="plain-key") as decrypt:
            resolved = await KnowledgeCompiler(db)._resolve_llm_config(1, TENANT, None, str(uuid.uuid4()))

        decrypt.assert_called_once_with("enc")
        assert resolved == {
            "provider": "anthropic",
            "model": "claude",
            "api_key": "plain-key",
            "api_base": None,
            "temperature": 0.7,
            "max_tokens": 900,
        }

    async def test_missing_api_key_raises(self):
        agent_config = SimpleNamespace(
            provider="openai", model_name="gpt", api_base=None, temperature=0.2, max_tokens=None, api_key=None
        )
        with pytest.raises(ValueError, match="No API key found"):
            await KnowledgeCompiler(_db(_result(one=agent_config)))._resolve_llm_config(
                1, TENANT, None, str(uuid.uuid4())
            )


class TestExtractEntities:
    def _run(self, response, documents=None, doc_content=None, llm_config=None):
        documents = documents if documents is not None else [SimpleNamespace(id="d1", name=None)]
        doc_content = doc_content if doc_content is not None else {"d1": "Some body text"}
        client = MagicMock()
        client.generate_content = AsyncMock(return_value=response)
        patcher = patch(LLM_CLIENT, return_value=client)
        return patcher, client, documents, doc_content, llm_config or {"api_key": "k"}

    async def test_no_content_skips_llm(self):
        patcher, client, documents, _, llm = self._run("[]")
        with patcher as cls:
            result = await KnowledgeCompiler(_db())._extract_entities(documents, {"d1": "   "}, llm)
        assert result == []
        cls.assert_not_called()

    async def test_parses_fenced_json_and_attaches_sources(self):
        articles = [{"title": "T", "content": "C"}]
        patcher, client, documents, content, _ = self._run("```json\n" + json.dumps(articles) + "\n```")
        llm = {"provider": "openai", "model": "gpt-x", "api_key": "k", "api_base": "", "max_tokens": 100}
        with patcher as cls:
            result = await KnowledgeCompiler(_db())._extract_entities(documents, content, llm)

        assert result == [
            {"title": "T", "content": "C", "sources": [{"doc_id": "d1", "doc_title": "Untitled"}]},
        ]
        config = cls.call_args.kwargs["config"]
        assert (config.provider, config.model_name, config.api_key) == ("openai", "gpt-x", "k")
        assert config.max_tokens == 4000  # minimum enforced
        prompt = client.generate_content.await_args.args[0]
        assert "--- Document: Untitled ---" in prompt
        assert "Some body text" in prompt
        assert client.generate_content.await_args.kwargs == {"max_tokens": 4000}

    async def test_single_object_is_wrapped_in_list(self):
        patcher, _, documents, content, llm = self._run('{"title": "T", "content": "C"}')
        with patcher:
            result = await KnowledgeCompiler(_db())._extract_entities(documents, content, llm)
        assert [a["title"] for a in result] == ["T"]

    async def test_empty_response_returns_empty(self):
        patcher, _, documents, content, llm = self._run("   ")
        with patcher:
            assert await KnowledgeCompiler(_db())._extract_entities(documents, content, llm) == []

    async def test_truncated_json_is_recovered(self):
        patcher, _, documents, content, llm = self._run('[{"title": "T", "content": "C"}, {"title": "U", "cont')
        with patcher:
            result = await KnowledgeCompiler(_db())._extract_entities(documents, content, llm)
        assert [a["title"] for a in result] == ["T"]
        assert result[0]["sources"] == [{"doc_id": "d1", "doc_title": "Untitled"}]

    async def test_unrecoverable_json_raises(self):
        patcher, _, documents, content, llm = self._run("```\nnot json at all")
        with patcher, pytest.raises(ValueError, match="LLM returned invalid JSON"):
            await KnowledgeCompiler(_db())._extract_entities(documents, content, llm)


class TestResolveLinks:
    async def test_builds_forward_links_and_backlinks(self):
        alpha = _article("Alpha", "Alpha depends on beta and Gamma.")
        beta = _article("Beta", "Standalone, mentions ALPHA.")
        gamma = _article("Gamma", "Nothing linked.")
        db = _db(_result([alpha, beta, gamma]))

        await KnowledgeCompiler(db)._resolve_links(9)

        assert alpha.forward_links == [str(beta.id), str(gamma.id)]
        assert beta.forward_links == [str(alpha.id)]
        assert gamma.forward_links == []
        assert alpha.backlinks == [str(beta.id)]
        assert beta.backlinks == [str(alpha.id)]
        assert gamma.backlinks == [str(alpha.id)]
        db.commit.assert_awaited_once()
