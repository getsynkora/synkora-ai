"""Security: knowledge bases only accept data, credentials and storage objects of their own tenant."""

import hashlib
import hmac
import time
import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.core.database import get_async_db
from src.middleware.agent_api_auth import knowledge_read, knowledge_write
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id


def _sql(stmt) -> str:
    return str(stmt.compile(compile_kwargs={"literal_binds": False}))


def _result(value=None, many=None):
    r = MagicMock()
    r.scalar_one_or_none.return_value = value
    r.scalar_one.return_value = value
    r.scalars.return_value.all.return_value = many or []
    return r


def _app(*routers, tenant_id, db):
    app = FastAPI()
    for router in routers:
        app.include_router(router)

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    for dep in (get_current_tenant_id, knowledge_read, knowledge_write):
        app.dependency_overrides[dep] = lambda: tenant_id
    app.dependency_overrides[get_current_account] = lambda: MagicMock(id=uuid.uuid4())
    # The caller is a workspace admin (these write routes are admin-only).
    from src.controllers import brain_domains, data_sources

    for module in (brain_domains, data_sources):
        app.dependency_overrides[module._require_admin] = lambda: None
    return TestClient(app)


# ---------------------------------------------------------------------------
# Finding 1: foreign knowledge_base_id on create
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestForeignKnowledgeBaseRejected:
    def test_data_source_create_filters_kb_by_tenant(self):
        from src.controllers.data_sources import router

        tenant_id, db = uuid.uuid4(), AsyncMock()
        db.execute.return_value = _result(None)
        resp = _app(router, tenant_id=tenant_id, db=db).post(
            "/data-sources", json={"name": "x", "type": "SLACK", "knowledge_base_id": 1, "config": {}}
        )
        assert resp.status_code == 404
        assert "knowledge_bases.tenant_id" in _sql(db.execute.call_args_list[0].args[0])
        db.add.assert_not_called()

    def test_app_store_source_create_rejects_foreign_kb(self):
        from src.controllers.app_store_sources import router

        tenant_id, db = uuid.uuid4(), AsyncMock()
        db.add = MagicMock()
        db.execute.return_value = _result(None)
        resp = _app(router, tenant_id=tenant_id, db=db).post(
            "/app-store-sources",
            json={"knowledge_base_id": 1, "store_type": "google_play", "app_id": "a.b", "app_name": "A"},
        )
        assert resp.status_code == 404
        assert "knowledge_bases.tenant_id" in _sql(db.execute.call_args.args[0])
        db.add.assert_not_called()

    def test_app_store_insights_kb_lookup_is_tenant_scoped(self):
        from src.controllers.app_store_sources import router

        tenant_id, db = uuid.uuid4(), AsyncMock()
        source = MagicMock(knowledge_base_id=9)
        db.execute.side_effect = [_result(source), _result(None)]
        with patch("src.controllers.app_store_sources.ReviewAnalysisService") as svc:
            svc.return_value.generate_insights = AsyncMock(return_value={})
            resp = _app(router, tenant_id=tenant_id, db=db).get(f"/app-store-sources/{uuid.uuid4()}/insights")
        assert resp.status_code == 200
        assert "knowledge_bases.tenant_id" in _sql(db.execute.call_args_list[1].args[0])
        svc.return_value.initialize_llm_client.assert_not_called()

    @pytest.mark.parametrize("method,path", [("post", "/brain/domains"), ("patch", "/brain/domains/{id}")])
    def test_brain_domain_rejects_foreign_kb(self, method, path):
        from src.controllers.brain_domains import router

        tenant_id, db = uuid.uuid4(), AsyncMock()
        db.execute.return_value = _result(None)
        with (
            patch("src.services.company_brain.domain_service.get_domain_by_slug", AsyncMock(return_value=None)),
            patch("src.controllers.brain_domains.get_domain", AsyncMock(return_value=MagicMock())),
            patch("src.controllers.brain_domains.create_domain", AsyncMock()) as create,
            patch("src.controllers.brain_domains.update_domain", AsyncMock()) as update,
        ):
            client = _app(router, tenant_id=tenant_id, db=db)
            resp = getattr(client, method)(
                path.format(id=uuid.uuid4()), json={"name": "d", "slug": "d", "knowledge_base_id": 3}
            )
        assert resp.status_code == 404
        create.assert_not_called()
        update.assert_not_called()


@pytest.mark.unit
@pytest.mark.asyncio
class TestDocumentProcessorTenantGuard:
    async def test_skips_kb_of_other_tenant(self):
        from src.services.data_sources.document_processor import DocumentProcessor

        db = AsyncMock()
        kb = MagicMock(id=5, tenant_id=uuid.uuid4())
        db.execute.return_value = _result(kb)
        with patch("src.services.data_sources.document_processor.S3StorageService"):
            proc = DocumentProcessor(db)
        proc._process_and_embed = AsyncMock()
        ds = MagicMock(id=1, tenant_id=uuid.uuid4(), knowledge_base_id=5)

        result = await proc.process_documents(ds, [{"id": "d", "text": "t", "metadata": {}}])

        assert result["success"] is False
        proc._process_and_embed.assert_not_called()

    async def test_same_tenant_is_processed(self):
        from src.services.data_sources.document_processor import DocumentProcessor

        tenant = uuid.uuid4()
        db = AsyncMock()
        db.execute.return_value = _result(MagicMock(id=5, tenant_id=tenant))
        with patch("src.services.data_sources.document_processor.S3StorageService"):
            proc = DocumentProcessor(db)
        proc._process_and_embed = AsyncMock(return_value={"success": True})
        result = await proc.process_documents(MagicMock(id=1, tenant_id=str(tenant), knowledge_base_id=5), [])
        assert result == {"success": True}

    async def test_image_extraction_refuses_foreign_object(self):
        from src.services.data_sources.document_processor import DocumentProcessor

        with patch("src.services.data_sources.document_processor.S3StorageService") as s3:
            s3.return_value.bucket_name = "bucket"
            s3.return_value.download_file_content = AsyncMock()
            proc = DocumentProcessor(AsyncMock())
        ds_doc = MagicMock(content_type="pdf", external_url="s3://bucket/knowledge-bases/kb-6/uploads/x.pdf")
        await proc._extract_and_store_images(ds_doc, MagicMock(id=5, tenant_id=uuid.uuid4()))
        proc.s3_storage.download_file_content.assert_not_called()


# ---------------------------------------------------------------------------
# Finding 2: Slack KB webhook + stream consumers
# ---------------------------------------------------------------------------


def _sign(body: bytes, ts: str, secret: str) -> str:
    return "v0=" + hmac.new(secret.encode(), f"v0:{ts}:{body.decode()}".encode(), hashlib.sha256).hexdigest()


@pytest.mark.unit
@pytest.mark.asyncio
class TestSlackWebhookRouting:
    async def _call(self, candidates, secret):
        from src.controllers import kb_webhooks

        session = AsyncMock()
        session.execute.return_value = _result(many=candidates)
        factory = MagicMock()
        factory.return_value.__aenter__ = AsyncMock(return_value=session)
        factory.return_value.__aexit__ = AsyncMock(return_value=False)
        body, ts = b'{"type":"event_callback"}', str(int(time.time()))
        with patch.object(kb_webhooks, "get_async_session_factory", return_value=factory):
            ds = await kb_webhooks._get_slack_data_source(7, body, ts, _sign(body, ts, secret))
        return ds, _sql(session.execute.call_args.args[0])

    async def test_query_requires_kb_tenant_and_picks_verifying_source(self):
        from src.services.agents.security import encrypt_value

        a = MagicMock(config={"signing_secret": encrypt_value("secret-a")})
        b = MagicMock(config={"signing_secret": "secret-b"})  # legacy plaintext
        ds, sql = await self._call([a, b], "secret-b")
        assert ds is b
        assert "data_sources.tenant_id = knowledge_bases.tenant_id" in sql

    async def test_no_verifying_source_falls_back_to_first_for_rejection(self):
        a = MagicMock(config={"signing_secret": "secret-a"})
        ds, _ = await self._call([a], "attacker")
        assert ds is a  # the route's own signature check then returns 401


@pytest.mark.unit
@pytest.mark.asyncio
async def test_stream_consumer_kb_lookup_is_tenant_scoped():
    from src.services.company_brain.ingestion.stream_consumer import StreamConsumer

    session = AsyncMock()
    session.execute.return_value = _result(None)
    factory = MagicMock()
    factory.return_value.__aenter__ = AsyncMock(return_value=session)
    factory.return_value.__aexit__ = AsyncMock(return_value=False)
    with (
        patch("src.services.company_brain.ingestion.stream_consumer.create_celery_async_session", return_value=factory),
        patch("src.services.company_brain.search.factory.get_search_backend") as search,
        patch("src.services.company_brain.ingestion.dedup.get_dedup_backend"),
    ):
        stats = await StreamConsumer()._process_batch(7, str(uuid.uuid4()), "slack", [{"id": "x", "content": "y"}], 1)
    assert stats["indexed"] == 0 and stats["failed"] == 1
    assert "knowledge_bases.tenant_id" in _sql(session.execute.call_args.args[0])
    search.return_value.index_documents.assert_not_called()


@pytest.mark.unit
def test_stream_dispatcher_only_same_tenant_sources():
    from src.tasks.company_brain_tasks import company_brain_consume_active_streams_task

    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = []
    with patch("src.tasks.company_brain_tasks.SessionLocal", return_value=db):
        company_brain_consume_active_streams_task.run()
    clauses = " ".join(str(c) for c in db.query.return_value.filter.call_args.args)
    assert "data_sources.tenant_id = (SELECT knowledge_bases.tenant_id" in clauses


# ---------------------------------------------------------------------------
# Finding 3: reserved metadata + download/presign sinks
# ---------------------------------------------------------------------------


def _doc(s3_url):
    doc = MagicMock()
    doc.id = uuid.uuid4()
    doc.name = "file.pdf"
    doc.s3_url = s3_url
    doc.external_url = None
    doc.mime_type = "application/pdf"
    doc.doc_metadata = {}
    doc.images = []
    doc.data_source_id = None
    doc.created_at = doc.updated_at = datetime.now(UTC)
    doc.content = "c"
    doc.source_type = "MANUAL"
    doc.file_size = 1
    doc.has_images = False
    doc.image_count = 0
    return doc


@pytest.mark.unit
class TestKnowledgeBaseDocumentSinks:
    def test_text_content_strips_reserved_metadata(self):
        from src.controllers.knowledge_bases import router

        tenant_id, db = uuid.uuid4(), AsyncMock()
        db.execute.side_effect = [_result(MagicMock(id=5, tenant_id=tenant_id)), _result(MagicMock(id=9))]
        with patch("src.controllers.knowledge_bases.process_kb_documents") as task:
            resp = _app(router, tenant_id=tenant_id, db=db).post(
                "/knowledge-bases/5/documents/text",
                json={
                    "title": "T",
                    "content": "body",
                    "metadata": {
                        "s3_url": "s3://bucket/tenants/victim/x.pdf",
                        "url": "s3://bucket/tenants/victim/x.pdf",
                        "images": [{"s3_url": "s3://bucket/x"}],
                        "tenant_id": "other",
                        "upload_source": "ui",
                        "author": "me",
                    },
                },
            )
        assert resp.status_code == 200
        meta = task.delay.call_args.args[2][0]["metadata"]
        assert meta == {"author": "me", "title": "T", "source_type": "text", "upload_source": "paste"}

    def _client_with_doc(self, doc):
        from src.controllers.knowledge_bases import router

        tenant_id, db = uuid.uuid4(), AsyncMock()
        db.execute.side_effect = [_result(MagicMock(id=5, tenant_id=tenant_id)), _result(doc), _result(), _result()]
        return _app(router, tenant_id=tenant_id, db=db), tenant_id

    def test_download_refuses_foreign_object(self):
        client, _ = self._client_with_doc(_doc("s3://bucket/knowledge-bases/kb-6/uploads/x.pdf"))
        with patch("src.controllers.knowledge_bases.S3StorageService") as s3:
            s3.return_value.bucket_name = "bucket"
            s3.return_value.download_file_content = AsyncMock()
            resp = client.get(f"/knowledge-bases/5/documents/{uuid.uuid4()}/download")
        assert resp.status_code == 404
        s3.return_value.download_file_content.assert_not_called()

    def test_download_own_upload_still_works(self):
        client, _ = self._client_with_doc(_doc("s3://bucket/knowledge-bases/kb-5/uploads/ab_x.pdf"))
        with patch("src.controllers.knowledge_bases.S3StorageService") as s3:
            s3.return_value.bucket_name = "bucket"
            s3.return_value.download_file_content = AsyncMock(return_value=b"pdf")
            resp = client.get(f"/knowledge-bases/5/documents/{uuid.uuid4()}/download")
        assert resp.status_code == 200 and resp.content == b"pdf"
        s3.return_value.download_file_content.assert_awaited_once_with("knowledge-bases/kb-5/uploads/ab_x.pdf")

    def test_detail_does_not_presign_foreign_object(self):
        client, tenant_id = self._client_with_doc(_doc(f"s3://bucket/tenants/{uuid.uuid4()}/x.pdf"))
        with patch("src.controllers.knowledge_bases.S3StorageService") as s3:
            s3.return_value.bucket_name = "bucket"
            resp = client.get(f"/knowledge-bases/5/documents/{uuid.uuid4()}")
        assert resp.status_code == 200
        assert resp.json()["s3_url"] is None
        s3.return_value.generate_presigned_url.assert_not_called()


# ---------------------------------------------------------------------------
# Finding 5: Company Brain search honours knowledge_base_id
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_postgres_fts_filters_knowledge_base():
    from src.services.company_brain.search.postgres_fts_backend import PostgresFTSBackend

    where, params = PostgresFTSBackend()._build_where("t", None, "12")
    assert "ds.knowledge_base_id = $2" in where and params == ["t", 12]
    where, params = PostgresFTSBackend()._build_where("t", None)
    assert "knowledge_base_id" not in where and params == ["t"]


@pytest.mark.unit
def test_elasticsearch_filters_knowledge_base():
    from src.services.company_brain.search.elasticsearch_backend import ElasticsearchBackend

    backend = ElasticsearchBackend.__new__(ElasticsearchBackend)
    assert {"term": {"metadata.knowledge_base_id": 12}} in backend._build_filter("t", None, "12")
    assert backend._build_filter("t", None) == [{"term": {"tenant_id": "t"}}]


# ---------------------------------------------------------------------------
# Finding 7: document stream headers / key ownership, public agent KB list
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestDocumentStream:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "key",
        [
            "victim/knowledge-bases/kb-1/x.pdf",  # substring match no longer grants access
            "victim/data-sources/1/x.pdf",
            "knowledge-bases/kb-1/../../tenants/victim/x.pdf",
            "tenants/someone-else/x.pdf",
        ],
    )
    async def test_rejects_foreign_or_ambiguous_keys(self, key):
        from src.controllers.documents import _validate_s3_key_ownership

        db = AsyncMock()
        db.execute.return_value = _result(MagicMock())
        assert await _validate_s3_key_ownership(key, uuid.uuid4(), db) is False

    @pytest.mark.asyncio
    async def test_accepts_own_kb_key(self):
        from src.controllers.documents import _validate_s3_key_ownership

        db = AsyncMock()
        db.execute.return_value = _result(MagicMock())
        assert await _validate_s3_key_ownership("knowledge-bases/kb-5/uploads/x.pdf", uuid.uuid4(), db) is True
        assert "knowledge_bases.tenant_id" in _sql(db.execute.call_args.args[0])

    def test_private_no_store_without_wildcard_cors(self):
        from src.controllers.documents import router

        tenant_id = uuid.uuid4()
        with patch("src.controllers.documents.S3StorageService") as s3:
            s3.return_value.download_file.return_value = b"x"
            resp = _app(router, tenant_id=tenant_id, db=AsyncMock()).get(
                f"/api/documents/stream/tenants/{tenant_id}/a.pdf"
            )
        assert resp.status_code == 200
        assert resp.headers["Cache-Control"] == "private, no-store"
        assert "access-control-allow-origin" not in resp.headers


@pytest.mark.unit
def test_public_agent_kb_list_is_minimal_for_other_tenants():
    from src.controllers.agents.knowledge_bases import agents_knowledge_bases_router

    viewer, owner, db = uuid.uuid4(), uuid.uuid4(), AsyncMock()
    agent = MagicMock(tenant_id=owner)
    akb = MagicMock(is_active=True, retrieval_config={"max_results": 5})
    akb.knowledge_base = MagicMock(id=3, description="d", vector_db_provider="QDRANT", total_documents=1)
    akb.knowledge_base.name = "KB"
    db.execute.side_effect = [_result(agent), _result(many=[akb])]
    resp = _app(agents_knowledge_bases_router, tenant_id=viewer, db=db).get(f"/{uuid.uuid4()}/knowledge-bases")
    assert resp.status_code == 200
    assert resp.json()["data"]["knowledge_bases"] == [{"id": 3, "name": "KB", "description": "d", "is_active": True}]
