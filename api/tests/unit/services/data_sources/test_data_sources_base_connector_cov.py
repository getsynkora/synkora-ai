"""Unit tests for BaseConnector.sync and the non-abstract helper methods."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.data_source import DataSourceStatus
from src.models.knowledge_base import IngestionMode
from src.services.data_sources.base_connector import BaseConnector, SyncStatus


class _Connector(BaseConnector):
    def __init__(self, data_source, db, documents=None, connected=True, fetch_error=None):
        super().__init__(data_source, db)
        self.documents = documents or []
        self.connected = connected
        self.fetch_error = fetch_error
        self.fetch_since = "unset"
        self.disconnected = False

    async def connect(self) -> bool:
        return self.connected

    async def disconnect(self) -> None:
        self.disconnected = True

    async def test_connection(self) -> dict:
        return {"success": True, "message": "ok", "details": {}}

    async def fetch_documents(self, since=None, limit=None) -> list[dict]:
        self.fetch_since = since
        if self.fetch_error:
            raise self.fetch_error
        return self.documents

    async def get_document_count(self) -> int:
        return len(self.documents)

    def get_required_config_fields(self) -> list[str]:
        return ["token", "workspace"]


def _data_source(**overrides):
    ds = MagicMock()
    ds.name = "src"
    ds.tenant_id = "tenant-1"
    ds.knowledge_base_id = None
    ds.last_sync_at = None
    ds.last_error = "old error"
    ds.status = DataSourceStatus.ACTIVE
    ds.total_documents = 0
    ds.config = {}
    for key, value in overrides.items():
        setattr(ds, key, value)
    return ds


def _docs(n):
    return [{"id": str(i), "text": f"doc {i}", "metadata": {}} for i in range(n)]


class TestSync:
    async def test_success_processes_batches_and_updates_data_source(self):
        ds, db = _data_source(), AsyncMock()
        connector = _Connector(ds, db, documents=_docs(5))
        connector._process_batch = AsyncMock()

        result = await connector.sync(batch_size=2)

        assert result["status"] == SyncStatus.SUCCESS
        assert result["documents_fetched"] == 5
        assert result["documents_processed"] == 5
        assert result["errors"] == []
        assert result["started_at"] <= result["completed_at"]
        assert [len(c.args[0]) for c in connector._process_batch.await_args_list] == [2, 2, 1]
        assert connector.disconnected is True
        assert ds.last_sync_at == result["completed_at"]
        assert ds.last_error is None
        assert ds.total_documents == 5
        assert ds.status == DataSourceStatus.ACTIVE
        db.commit.assert_awaited_once()

    async def test_incremental_uses_last_sync_timestamp(self):
        last = datetime(2024, 1, 1, tzinfo=UTC)
        connector = _Connector(_data_source(last_sync_at=last), AsyncMock())
        await connector.sync(incremental=True)
        assert connector.fetch_since == last

    async def test_full_sync_ignores_last_sync_timestamp(self):
        connector = _Connector(_data_source(last_sync_at=datetime(2024, 1, 1, tzinfo=UTC)), AsyncMock())
        await connector.sync(incremental=False)
        assert connector.fetch_since is None

    async def test_batch_failure_yields_partial_status(self):
        ds = _data_source()
        connector = _Connector(ds, AsyncMock(), documents=_docs(4))
        connector._process_batch = AsyncMock(side_effect=[None, RuntimeError("embed failed")])

        result = await connector.sync(batch_size=2)

        assert result["status"] == SyncStatus.PARTIAL
        assert result["documents_processed"] == 2
        assert result["errors"] == ["Error processing batch 2: embed failed"]
        assert ds.last_error == "Error processing batch 2: embed failed"
        assert ds.total_documents == 2

    async def test_connect_failure_marks_data_source_error(self):
        ds, db = _data_source(), AsyncMock()
        connector = _Connector(ds, db, connected=False)

        result = await connector.sync()

        assert result["status"] == SyncStatus.FAILED
        assert result["documents_fetched"] == 0
        assert result["errors"] == ["Sync failed: Failed to connect to data source"]
        assert ds.last_error == "Sync failed: Failed to connect to data source"
        assert ds.status == DataSourceStatus.ERROR
        db.commit.assert_awaited_once()

    async def test_transient_fetch_failure_keeps_status_active(self):
        ds = _data_source()
        connector = _Connector(ds, AsyncMock(), fetch_error=RuntimeError("rate limited"))

        result = await connector.sync()

        assert result["status"] == SyncStatus.FAILED
        assert ds.last_error == "Sync failed: rate limited"
        assert ds.status == DataSourceStatus.ACTIVE
        assert connector.disconnected is False


class TestProcessBatch:
    async def test_processor_failure_does_not_raise(self):
        ds, db = _data_source(), AsyncMock()
        connector = _Connector(ds, db)
        docs = _docs(1)

        with patch("src.services.data_sources.base_connector.DocumentProcessor") as processor_cls:
            processor_cls.return_value.process_documents = AsyncMock(return_value={"success": False, "error": "x"})
            assert await connector._process_batch(docs) is None

        processor_cls.assert_called_once_with(db)
        processor_cls.return_value.process_documents.assert_awaited_once_with(ds, docs)

    async def test_missing_kb_falls_back_to_document_processor(self):
        db = AsyncMock()
        kb_result = MagicMock()
        kb_result.scalar_one_or_none.return_value = None
        db.execute = AsyncMock(return_value=kb_result)
        connector = _Connector(_data_source(knowledge_base_id=3), db)

        with patch("src.services.data_sources.base_connector.DocumentProcessor") as processor_cls:
            processor_cls.return_value.process_documents = AsyncMock(return_value={"success": True})
            await connector._process_batch(_docs(1))

        processor_cls.return_value.process_documents.assert_awaited_once()

    async def test_advanced_kb_routes_to_stream_with_content_normalised(self):
        db = AsyncMock()
        kb_result = MagicMock()
        kb_result.scalar_one_or_none.return_value = MagicMock(ingestion_mode=IngestionMode.ADVANCED)
        db.execute = AsyncMock(return_value=kb_result)
        ds = _data_source(knowledge_base_id=3, type="DataSourceType.GITHUB")
        connector = _Connector(ds, db)

        with (
            patch("src.services.company_brain.ingestion.stream_producer.StreamProducer") as producer_cls,
            patch("src.services.data_sources.base_connector.DocumentProcessor") as processor_cls,
        ):
            producer_cls.return_value.push = AsyncMock(return_value={"queued": 2})
            await connector._process_batch(
                [{"id": "1", "text": "from text"}, {"id": "2", "content": "kept", "text": "ignored"}]
            )

        kwargs = producer_cls.return_value.push.await_args.kwargs
        assert kwargs["kb_id"] == 3
        assert kwargs["tenant_id"] == "tenant-1"
        assert kwargs["source_type"] == "datasourcetype.github"
        assert [d["content"] for d in kwargs["documents"]] == ["from text", "kept"]
        processor_cls.assert_not_called()


class TestHelpers:
    def test_get_sync_status(self):
        last = datetime(2024, 1, 1, tzinfo=UTC)
        ds = _data_source(last_sync_at=last, last_error=None, total_documents=9)
        assert _Connector(ds, AsyncMock()).get_sync_status() == {
            "status": DataSourceStatus.ACTIVE.value,
            "last_sync_at": last,
            "last_error": None,
            "total_documents": 9,
        }

    def test_validate_config_reports_missing_fields(self):
        connector = _Connector(_data_source(config={"token": "t"}), AsyncMock())
        assert connector.validate_config() == {"valid": False, "errors": ["Missing required config field: workspace"]}

    def test_validate_config_ok(self):
        connector = _Connector(_data_source(config={"token": "t", "workspace": "w"}), AsyncMock())
        assert connector.validate_config() == {"valid": True, "errors": []}

    async def test_oauth_defaults(self):
        connector = _Connector(_data_source(), AsyncMock())
        assert connector.get_oauth_url() is None
        with pytest.raises(NotImplementedError, match="OAuth not supported"):
            await connector.handle_oauth_callback("code")
