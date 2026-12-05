"""Coverage tests for src/tasks/kb_tasks.py."""

import uuid
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.tasks import kb_tasks


def _result(value):
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    return res


def _session_factory(db):
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=db)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=ctx)


def _db(*values):
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[_result(v) for v in values])
    return db


def _http(body: str, status=200, content_type="text/html"):
    return SimpleNamespace(status_code=status, headers={"content-type": content_type}, content=body.encode())


class _Retry(Exception):
    pass


# ---------------------------------------------------------------------------
# Celery wrappers
# ---------------------------------------------------------------------------


class TestWrappers:
    def test_process_kb_documents_success(self):
        with patch.object(kb_tasks, "_process_kb_documents", new=AsyncMock()) as impl:
            out = kb_tasks.process_kb_documents.run(1, "t", [{"id": "a"}, {"id": "b"}])
        assert out == {"status": "completed", "documents": 2}
        impl.assert_awaited_once_with(1, "t", [{"id": "a"}, {"id": "b"}])

    def test_process_kb_documents_retries(self):
        with (
            patch.object(kb_tasks, "_process_kb_documents", new=AsyncMock(side_effect=ValueError("x"))),
            patch.object(kb_tasks.process_kb_documents, "retry", side_effect=_Retry()) as retry,
            pytest.raises(_Retry),
        ):
            kb_tasks.process_kb_documents.run(1, "t", [])
        assert isinstance(retry.call_args.kwargs["exc"], ValueError)

    def test_crawl_success_merges_result(self):
        with patch.object(kb_tasks, "_crawl_and_process_kb", new=AsyncMock(return_value={"pages_processed": 3})):
            out = kb_tasks.crawl_and_process_kb.run(1, "t", "https://x.test", 5, True)
        assert out == {"status": "completed", "pages_processed": 3}

    def test_crawl_none_result(self):
        with patch.object(kb_tasks, "_crawl_and_process_kb", new=AsyncMock(return_value=None)):
            assert kb_tasks.crawl_and_process_kb.run(1, "t", "https://x.test", 5, True) == {"status": "completed"}

    def test_crawl_retries(self):
        with (
            patch.object(kb_tasks, "_crawl_and_process_kb", new=AsyncMock(side_effect=RuntimeError("boom"))),
            patch.object(kb_tasks.crawl_and_process_kb, "retry", side_effect=_Retry()) as retry,
            pytest.raises(_Retry),
        ):
            kb_tasks.crawl_and_process_kb.run(1, "t", "https://x.test", 5, True)
        retry.assert_called_once()

    def test_analyze_reviews_success(self):
        with patch.object(kb_tasks, "_analyze_app_store_reviews", new=AsyncMock()) as impl:
            out = kb_tasks.analyze_app_store_reviews.run("s", "t", "openai", "gpt", "key", 10, True)
        assert out == {"status": "completed"}
        impl.assert_awaited_once_with("s", "t", "openai", "gpt", "key", 10, True)

    def test_analyze_reviews_retries(self):
        with (
            patch.object(kb_tasks, "_analyze_app_store_reviews", new=AsyncMock(side_effect=RuntimeError("boom"))),
            patch.object(kb_tasks.analyze_app_store_reviews, "retry", side_effect=_Retry()),
            pytest.raises(_Retry),
        ):
            kb_tasks.analyze_app_store_reviews.run("s", "t", "openai", "gpt", "key", 10, True)


# ---------------------------------------------------------------------------
# _process_kb_documents
# ---------------------------------------------------------------------------


class TestProcessKbDocuments:
    async def test_missing_data_source(self):
        db = _db(None)
        with (
            patch("src.core.database.create_celery_async_session", return_value=_session_factory(db)),
            patch("src.services.data_sources.document_processor.DocumentProcessor") as proc_cls,
        ):
            assert await kb_tasks._process_kb_documents(1, "t", []) is None
        proc_cls.assert_not_called()

    async def test_processes_and_triggers_wiki_recompile(self):
        ds = SimpleNamespace(knowledge_base_id=7, tenant_id="tenant-1")
        db = _db(ds, "wiki-id")
        proc = MagicMock()
        proc.process_documents = AsyncMock(return_value={"documents_processed": 2})
        docs = [{"id": "1", "text": "x"}]
        with (
            patch("src.core.database.create_celery_async_session", return_value=_session_factory(db)),
            patch("src.services.data_sources.document_processor.DocumentProcessor", return_value=proc),
            patch("src.tasks.knowledge_compiler_task.compile_single_knowledge_wiki") as compile_task,
        ):
            await kb_tasks._process_kb_documents(1, "t", docs)
        proc.process_documents.assert_awaited_once_with(data_source=ds, documents=docs)
        compile_task.delay.assert_called_once_with(7, "tenant-1")

    async def test_no_wiki_articles_no_recompile(self):
        ds = SimpleNamespace(knowledge_base_id=7, tenant_id="tenant-1")
        db = _db(ds, None)
        proc = MagicMock()
        proc.process_documents = AsyncMock(return_value={"documents_processed": 1})
        with (
            patch("src.core.database.create_celery_async_session", return_value=_session_factory(db)),
            patch("src.services.data_sources.document_processor.DocumentProcessor", return_value=proc),
            patch("src.tasks.knowledge_compiler_task.compile_single_knowledge_wiki") as compile_task,
        ):
            await kb_tasks._process_kb_documents(1, "t", [])
        compile_task.delay.assert_not_called()

    async def test_nothing_processed_skips_wiki_check(self):
        ds = SimpleNamespace(knowledge_base_id=7, tenant_id="tenant-1")
        db = _db(ds)
        proc = MagicMock()
        proc.process_documents = AsyncMock(return_value={"documents_processed": 0})
        with (
            patch("src.core.database.create_celery_async_session", return_value=_session_factory(db)),
            patch("src.services.data_sources.document_processor.DocumentProcessor", return_value=proc),
        ):
            await kb_tasks._process_kb_documents(1, "t", [])
        assert db.execute.await_count == 1


# ---------------------------------------------------------------------------
# _crawl_and_process_kb
# ---------------------------------------------------------------------------


class _Crawl:
    """Harness wiring all collaborators of _crawl_and_process_kb."""

    def __init__(self, ds_values, pages=None, jina=None, valid=None, processed=None):
        self.db = MagicMock()
        self.db.execute = AsyncMock(side_effect=[_result(v) for v in ds_values])
        self.pages = pages or {}
        self.jina = jina or {}
        self.valid = valid
        self.proc = MagicMock()
        self.proc.process_documents = AsyncMock(side_effect=self._process)
        self.processed = processed
        self.batches: list[list[dict]] = []
        self.compile_task = MagicMock()

    async def _process(self, data_source, documents):
        self.batches.append(list(documents))
        if self.processed is not None:
            return {"documents_processed": self.processed}
        return {}

    async def _fetch(self, url, timeout, headers):
        page = self.pages[url]
        if isinstance(page, Exception):
            raise page
        return page

    async def _jina(self, url):
        result = self.jina[url]
        if isinstance(result, Exception):
            raise result
        return result

    def _validate(self, url, **_kwargs):
        if self.valid is not None and url not in self.valid:
            return False, "blocked"
        return True, None

    async def run(self, url, max_pages=5, include_subpages=True):
        with ExitStack() as stack:
            stack.enter_context(
                patch("src.core.database.create_celery_async_session", return_value=_session_factory(self.db))
            )
            stack.enter_context(
                patch("src.services.data_sources.document_processor.DocumentProcessor", return_value=self.proc)
            )
            stack.enter_context(patch("src.services.security.public_http.fetch_public_url", new=self._fetch))
            stack.enter_context(patch("src.services.security.url_validator.validate_url", new=self._validate))
            stack.enter_context(patch("src.services.agents.internal_tools.web_tools._fetch_via_jina", new=self._jina))
            stack.enter_context(
                patch("src.tasks.knowledge_compiler_task.compile_single_knowledge_wiki", new=self.compile_task)
            )
            return await kb_tasks._crawl_and_process_kb(1, "t", url, max_pages, include_subpages)


BASE = "https://site.test"
DS = SimpleNamespace(knowledge_base_id=9, tenant_id="tn")


class TestCrawl:
    async def test_data_source_missing_aborts(self):
        crawl = _Crawl([None])
        assert await crawl.run(BASE) is None
        crawl.proc.process_documents.assert_not_called()

    async def test_html_crawl_follows_same_domain_links(self):
        root = (
            "<html><head><title> Home </title><script>x()</script></head><body><nav>menu</nav>"
            "<p>Hello</p><a href='/about/'>a</a><a href='#top'>t</a><a href='mailto:x@y.z'>m</a>"
            "<a href='https://other.test/x'>o</a></body></html>"
        )
        about = "<html><body><p>About us</p><a href='/'>home</a></body></html>"
        crawl = _Crawl(
            [DS, DS, "wiki"],
            pages={BASE: _http(root), f"{BASE}/about": _http(about)},
            processed=2,
        )
        out = await crawl.run(BASE)
        assert out == {"pages_processed": 2, "url": BASE}
        (batch,) = crawl.batches
        assert [d["id"] for d in batch] == [BASE, f"{BASE}/about"]
        assert batch[0]["text"] == "Home\nHello\na\nt\nm\no"  # script/nav boilerplate stripped
        assert batch[0]["metadata"] == {"title": "Home", "url": BASE, "source_type": "web", "upload_source": "crawl"}
        assert batch[1]["metadata"]["title"] == f"{BASE}/about"
        assert "new_links" not in batch[0]
        crawl.compile_task.delay.assert_called_once_with(9, "tn")

    async def test_ssrf_blocked_url_yields_nothing(self):
        crawl = _Crawl([DS], valid=set())
        out = await crawl.run(BASE)
        assert out == {"pages_processed": 0, "url": BASE}
        assert crawl.batches == []
        crawl.compile_task.delay.assert_not_called()

    async def test_http_error_falls_back_to_jina_and_parses_markdown_links(self):
        md = f"Welcome [docs]({BASE}/docs/) [logo]({BASE}/logo.png) [ext](https://other.test/a) [dup]({BASE}/docs#frag)"
        crawl = _Crawl(
            [DS, DS, None],
            pages={BASE: _http("", status=403), f"{BASE}/docs": _http("x", content_type="application/pdf")},
            jina={BASE: {"content": md}, f"{BASE}/docs": {"error": "nope"}},
        )
        out = await crawl.run(BASE)
        # process_documents returned no count -> falls back to len(batch)
        assert out == {"pages_processed": 1, "url": BASE}
        assert [d["id"] for d in crawl.batches[0]] == [BASE]
        assert crawl.batches[0][0]["text"] == md
        crawl.compile_task.delay.assert_not_called()

    async def test_fetch_exception_and_empty_jina_content(self):
        crawl = _Crawl([DS], pages={BASE: RuntimeError("conn")}, jina={BASE: {"content": "  "}})
        out = await crawl.run(BASE)
        assert out == {"pages_processed": 0, "url": BASE}
        assert crawl.batches == []

    async def test_empty_html_then_jina_raises(self):
        crawl = _Crawl([DS], pages={BASE: _http("<html><body></body></html>")}, jina={BASE: RuntimeError("down")})
        out = await crawl.run(BASE, include_subpages=False)
        assert out["pages_processed"] == 0

    async def test_max_pages_reached_uses_final_partial_batch(self):
        root = "<html><body><p>Root</p><a href='/a'>a</a><a href='/b'>b</a></body></html>"
        crawl = _Crawl([DS, DS, None], pages={BASE: _http(root)}, processed=1)
        out = await crawl.run(BASE, max_pages=1)
        assert out == {"pages_processed": 1, "url": BASE}
        assert len(crawl.batches) == 1

    async def test_batch_skipped_when_data_source_vanishes(self):
        crawl = _Crawl([DS, None], pages={BASE: _http("<p>Hi</p>")})
        out = await crawl.run(BASE, include_subpages=False)
        assert out == {"pages_processed": 0, "url": BASE}
        crawl.proc.process_documents.assert_not_called()

    async def test_final_batch_skipped_when_data_source_vanishes(self):
        root = "<html><body><p>Root</p><a href='/a'>a</a></body></html>"
        crawl = _Crawl([DS, None], pages={BASE: _http(root)})
        out = await crawl.run(BASE, max_pages=1)
        assert out == {"pages_processed": 0, "url": BASE}


# ---------------------------------------------------------------------------
# _analyze_app_store_reviews
# ---------------------------------------------------------------------------


async def test_analyze_app_store_reviews_impl():
    db = MagicMock()
    service = MagicMock()
    service.analyze_batch = AsyncMock(return_value={"analyzed": 4})
    source_id = str(uuid.uuid4())
    with (
        patch("src.core.database.create_celery_async_session", return_value=_session_factory(db)),
        patch("src.services.app_store.review_analysis_service.ReviewAnalysisService", return_value=service) as cls,
    ):
        await kb_tasks._analyze_app_store_reviews(source_id, "t", "openai", "gpt-4o", "sk-test", 25, False)
    cls.assert_called_once_with(db)
    cfg = service.initialize_llm_client.call_args.args[0]
    assert (cfg.provider, cfg.model_name, cfg.api_key) == ("openai", "gpt-4o", "sk-test")
    service.analyze_batch.assert_awaited_once_with(
        app_store_source_id=uuid.UUID(source_id), limit=25, only_unanalyzed=False
    )
