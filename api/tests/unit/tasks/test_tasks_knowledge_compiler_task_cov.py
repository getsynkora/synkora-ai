"""Coverage tests for src/tasks/knowledge_compiler_task.py (all I/O mocked)."""

import asyncio
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.document import DocumentStatus
from src.tasks import knowledge_compiler_task as kct

TENANT = uuid.uuid4()


def _scalar(value):
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    return res


def _all(rows):
    res = MagicMock()
    res.all.return_value = rows
    return res


def _scalars(items):
    res = MagicMock()
    res.scalars.return_value.all.return_value = items
    return res


@pytest.fixture
def db():
    session = MagicMock()
    session.execute = AsyncMock()
    session.commit = AsyncMock()
    session.flush = AsyncMock()
    session.rollback = AsyncMock()
    session.delete = AsyncMock()
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=session)
    ctx.__aexit__ = AsyncMock(return_value=False)
    with patch("src.core.database.create_celery_async_session", return_value=MagicMock(return_value=ctx)):
        yield session


@pytest.fixture
def compiler():
    with patch("src.services.knowledge_autopilot.compiler.KnowledgeCompiler") as cls:
        cls.return_value.compile = AsyncMock(return_value={"status": "completed"})
        yield cls.return_value


class TestRunAsync:
    def test_returns_coroutine_result(self):
        async def coro():
            return 42

        assert kct._run_async(coro()) == 42

    def test_propagates_exception(self):
        async def coro():
            raise ValueError("nope")

        with pytest.raises(ValueError, match="nope"):
            kct._run_async(coro())

    def test_drains_pending_tasks_and_filters_loop_errors(self):
        state = {"background_done": False, "default_handler_calls": []}

        async def background():
            await asyncio.sleep(0)
            state["background_done"] = True

        async def coro():
            loop = asyncio.get_running_loop()
            loop.default_exception_handler = lambda ctx: state["default_handler_calls"].append(ctx["message"])
            loop.call_exception_handler({"message": "Event loop is closed"})
            loop.call_exception_handler({"message": "Task exception was never retrieved"})
            loop.call_exception_handler({"message": "something else"})
            state["task"] = asyncio.ensure_future(background())
            return "done"

        assert kct._run_async(coro()) == "done"
        assert state["background_done"] is True
        assert state["default_handler_calls"] == ["something else"]


class TestTaskWrappers:
    def test_compile_knowledge_wikis_runs_all(self):
        with patch.object(kct, "_compile_all_wikis", AsyncMock()) as fn:
            kct.compile_knowledge_wikis()
        fn.assert_awaited_once_with()

    def test_compile_single_knowledge_wiki(self):
        with patch.object(kct, "_compile_single_wiki", AsyncMock()) as fn:
            kct.compile_single_knowledge_wiki(7, "t1", "cfg")
        fn.assert_awaited_once_with(7, "t1", "cfg")

    def test_embed_wiki_documents_success(self):
        with patch.object(kct, "_embed_wiki_documents", AsyncMock()) as fn:
            kct.embed_wiki_documents(7, "t1")
        fn.assert_awaited_once_with(7, "t1")

    def test_embed_wiki_documents_failure_retries(self):
        with (
            patch.object(kct, "_embed_wiki_documents", AsyncMock(side_effect=RuntimeError("vec down"))),
            pytest.raises(RuntimeError, match="vec down"),
        ):
            kct.embed_wiki_documents(7, "t1")


class TestCompileAllWikis:
    async def test_no_kbs_skips(self, db, compiler):
        db.execute.return_value = _all([])
        await kct._compile_all_wikis()
        compiler.compile.assert_not_awaited()

    async def test_mixed_outcomes(self, db, compiler):
        job = MagicMock(compilation_metadata={"llm_config_id": "cfg"})
        db.execute.side_effect = [
            _all([(1, TENANT), (2, TENANT), (3, TENANT), (4, TENANT), (5, TENANT)]),
            _scalar(None),  # kb 1: no previous job
            _scalar(MagicMock(compilation_metadata=None)),  # kb 2: job without metadata
            _scalar(job),  # kb 3: completes
            _scalar(job),  # kb 4: non-completed status
            _scalar(job),  # kb 5: raises
        ]
        compiler.compile.side_effect = [{"status": "completed"}, {"status": "failed"}, RuntimeError("llm")]

        await kct._compile_all_wikis()

        assert compiler.compile.await_count == 3
        assert [c.kwargs["knowledge_base_id"] for c in compiler.compile.await_args_list] == [3, 4, 5]
        assert compiler.compile.await_args_list[0].kwargs == {
            "knowledge_base_id": 3,
            "tenant_id": str(TENANT),
            "llm_config_id": "cfg",
        }


class TestCompileSingleWiki:
    async def test_explicit_config_compiles_without_lookup(self, db, compiler):
        await kct._compile_single_wiki(9, "t1", "cfg")
        db.execute.assert_not_awaited()
        compiler.compile.assert_awaited_once_with(knowledge_base_id=9, tenant_id="t1", llm_config_id="cfg")

    async def test_falls_back_to_last_job_config(self, db, compiler):
        db.execute.return_value = _scalar(MagicMock(compilation_metadata={"llm_config_id": "old-cfg"}))
        await kct._compile_single_wiki(9, "t1")
        compiler.compile.assert_awaited_once_with(knowledge_base_id=9, tenant_id="t1", llm_config_id="old-cfg")

    async def test_no_config_available_skips(self, db, compiler):
        db.execute.return_value = _scalar(None)
        await kct._compile_single_wiki(9, "t1")
        compiler.compile.assert_not_awaited()


def _article(slug="intro", title="Intro"):
    art = MagicMock()
    art.id = uuid.uuid4()
    art.slug = slug
    art.title = title
    art.content = "Body text here"
    art.category = "general"
    art.tenant_id = TENANT
    return art


def _kb():
    kb = MagicMock()
    kb.id = 11
    kb.embedding_provider.value = "openai"
    kb.embedding_model = "text-embedding-3-small"
    kb.get_embedding_config_decrypted.return_value = {"api_key": "k"}
    kb.get_vector_db_config_decrypted.return_value = {"url": "u"}
    kb.vector_db_provider = "qdrant"
    return kb


class TestEmbedWikiDocuments:
    @pytest.fixture
    def services(self):
        with (
            patch("src.services.knowledge_base.embedding_service.EmbeddingService") as emb_cls,
            patch("src.services.knowledge_base.providers.vector_db_factory.VectorDBProviderFactory") as factory,
            patch("src.services.knowledge_base.text_processor.TextProcessor") as tp_cls,
            patch.object(kct, "kb_collection_name", return_value="kb_11"),
        ):
            vector_db = factory.create.return_value
            yield MagicMock(
                emb_cls=emb_cls,
                emb=emb_cls.return_value,
                factory=factory,
                vector_db=vector_db,
                tp=tp_cls.return_value,
            )

    async def test_kb_not_found(self, db, services):
        db.execute.return_value = _scalar(None)
        await kct._embed_wiki_documents(11, "t1")
        assert db.execute.await_count == 1
        services.factory.create.assert_not_called()

    async def test_no_published_articles(self, db, services):
        db.execute.side_effect = [_scalar(_kb()), _scalars([])]
        await kct._embed_wiki_documents(11, "t1")
        services.factory.create.assert_not_called()

    async def test_new_document_is_chunked_embedded_and_stored(self, db, services):
        kb = _kb()
        article = _article()
        db.execute.side_effect = [_scalar(kb), _scalars([article]), _scalar(None)]
        services.tp.chunk_text.return_value = [{"text": "chunk one"}, {"text": "chunk two"}]
        services.emb.embed_texts.return_value = [[0.1], [0.2]]

        await kct._embed_wiki_documents(11, "t1")

        services.emb_cls.assert_called_once_with(
            provider="openai", model_name="text-embedding-3-small", config={"api_key": "k"}
        )
        services.factory.create.assert_called_once_with(provider_type="qdrant", config={"url": "u"})
        services.vector_db.connect.assert_called_once()
        services.emb.embed_texts.assert_called_once_with(["chunk one", "chunk two"])

        added = [c.args[0] for c in db.add.call_args_list]
        doc, segments = added[0], added[1:]
        assert doc.external_id == "wiki:intro"
        assert doc.source_type == "wiki"
        assert doc.content == "# Intro\n\nBody text here"
        assert doc.status == DocumentStatus.COMPLETED
        assert [s.position for s in segments] == [0, 1]
        assert segments[0].index_node_id == f"wiki-11-{article.id}-seg-0"

        call = services.vector_db.add_vectors.call_args.kwargs
        assert call["collection_name"] == "kb_11"
        assert call["namespace"] == "11"
        assert [v["vector"] for v in call["vectors"]] == [[0.1], [0.2]]
        payload = call["vectors"][1]["payload"]
        assert payload["chunk_index"] == 1
        assert payload["text"] == "chunk two"
        assert payload["document_id"] == str(doc.id)
        assert payload["title"] == "Intro"
        db.commit.assert_awaited_once()
        services.vector_db.disconnect.assert_called_once()

    async def test_existing_document_updated_and_stale_segments_removed(self, db, services):
        article = _article()
        existing = MagicMock(id=uuid.uuid4())
        stale = [MagicMock(), MagicMock()]
        db.execute.side_effect = [_scalar(_kb()), _scalars([article]), _scalar(existing), _scalars(stale)]
        services.tp.chunk_text.return_value = []

        await kct._embed_wiki_documents(11, "t1")

        assert existing.name == "Intro"
        assert existing.content == "# Intro\n\nBody text here"
        assert existing.word_count == 5
        assert existing.char_count == len("# Intro\n\nBody text here")
        assert [c.args[0] for c in db.delete.await_args_list] == stale
        # No chunks -> nothing embedded or committed for this article
        services.emb.embed_texts.assert_not_called()
        services.vector_db.add_vectors.assert_not_called()
        db.commit.assert_not_awaited()
        services.vector_db.disconnect.assert_called_once()

    async def test_article_failure_rolls_back_and_continues(self, db, services):
        bad, good = _article("bad", "Bad"), _article("good", "Good")
        db.execute.side_effect = [_scalar(_kb()), _scalars([bad, good]), RuntimeError("db"), _scalar(None)]
        db.rollback.side_effect = RuntimeError("rollback failed too")
        services.tp.chunk_text.return_value = [{"text": "only"}]
        services.emb.embed_texts.return_value = []

        await kct._embed_wiki_documents(11, "t1")

        db.rollback.assert_awaited_once()
        # Second article still processed; no embeddings -> no vectors pushed, but doc is committed
        services.vector_db.add_vectors.assert_not_called()
        db.commit.assert_awaited_once()
        services.vector_db.disconnect.assert_called_once()
