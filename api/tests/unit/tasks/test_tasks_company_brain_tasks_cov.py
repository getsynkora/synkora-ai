"""Coverage tests for src/tasks/company_brain_tasks.py."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.tasks import company_brain_tasks as cbt

CONSUMER = "src.services.company_brain.ingestion.stream_consumer.StreamConsumer"
TENANT = str(uuid.uuid4())


class _Retry(Exception):
    pass


class TestStreamTasks:
    def test_consume_stream_returns_consumer_stats(self):
        consumer = MagicMock()
        consumer.consume = AsyncMock(return_value={"read": 3})
        with patch(CONSUMER, return_value=consumer):
            out = cbt.kb_consume_stream_task.run(5, TENANT, "slack")
        assert out == {"read": 3}
        consumer.consume.assert_awaited_once_with(kb_id=5, tenant_id=TENANT, source_type="slack")

    def test_consume_stream_retries_on_failure(self):
        consumer = MagicMock()
        consumer.consume = AsyncMock(side_effect=RuntimeError("redis down"))
        with (
            patch(CONSUMER, return_value=consumer),
            patch.object(cbt.kb_consume_stream_task, "retry", side_effect=_Retry()) as retry,
            pytest.raises(_Retry),
        ):
            cbt.kb_consume_stream_task.run(5, TENANT, "slack")
        assert str(retry.call_args.kwargs["exc"]) == "redis down"

    def test_consume_active_streams_retries_on_failure(self):
        db = MagicMock()
        db.query.return_value.filter.return_value.all.return_value = [
            SimpleNamespace(id=1, tenant_id=TENANT, knowledge_base_id=4, type="SLACK")
        ]
        consumer = MagicMock()
        consumer.consume = AsyncMock(side_effect=RuntimeError("stream error"))
        with (
            patch.object(cbt, "SessionLocal", return_value=db),
            patch(CONSUMER, return_value=consumer),
            patch.object(cbt.company_brain_consume_active_streams_task, "retry", side_effect=_Retry()) as retry,
            pytest.raises(_Retry),
        ):
            cbt.company_brain_consume_active_streams_task.run()
        assert str(retry.call_args.kwargs["exc"]) == "stream error"
        consumer.consume.assert_awaited_once_with(kb_id=4, tenant_id=TENANT, source_type="slack", block_ms=5)
        db.close.assert_called_once()

    def test_process_batch_calls_pipeline_directly(self):
        consumer = MagicMock()
        consumer._process_batch = AsyncMock(return_value={"indexed": 2})
        docs = [{"id": "a"}, {"id": "b"}]
        with patch(CONSUMER, return_value=consumer):
            out = cbt.kb_process_batch_task.run(5, TENANT, "github", docs)
        assert out == {"indexed": 2}
        consumer._process_batch.assert_awaited_once_with(
            kb_id=5, tenant_id=TENANT, source_type="github", raw_docs=docs, min_tokens=10
        )

    def test_process_batch_retries_on_failure(self):
        consumer = MagicMock()
        consumer._process_batch = AsyncMock(side_effect=ValueError("bad"))
        with (
            patch(CONSUMER, return_value=consumer),
            patch.object(cbt.kb_process_batch_task, "retry", side_effect=_Retry()),
            pytest.raises(_Retry),
        ):
            cbt.kb_process_batch_task.run(5, TENANT, "github", [])


class TestTierMigration:
    def test_counts_promoted_rows_and_commits(self):
        db = MagicMock()
        warm = MagicMock()
        warm.fetchall.return_value = [(1, "t"), (2, "t")]
        archive = MagicMock()
        archive.fetchall.return_value = [(3, "t")]
        db.execute.side_effect = [warm, archive]
        with patch.object(cbt, "SessionLocal", return_value=db):
            out = cbt.company_brain_tier_migration_task.run()
        assert out == {"promoted_to_warm": 2, "promoted_to_archive": 1}
        hot_cutoff = db.execute.call_args_list[0].args[1]["cutoff"]
        warm_cutoff = db.execute.call_args_list[1].args[1]["cutoff"]
        assert warm_cutoff < hot_cutoff
        db.commit.assert_called_once()
        db.close.assert_called_once()

    def test_error_rolls_back(self):
        db = MagicMock()
        db.execute.side_effect = RuntimeError("sql")
        with patch.object(cbt, "SessionLocal", return_value=db):
            out = cbt.company_brain_tier_migration_task.run()
        assert out == {"error": "sql"}
        db.rollback.assert_called_once()
        db.close.assert_called_once()


def _doc(doc_id, content, meta=None):
    return SimpleNamespace(id=doc_id, content=content, doc_metadata=meta)


def _db_with_docs(docs):
    db = MagicMock()
    db.query.return_value.filter.return_value.limit.return_value.all.return_value = docs
    return db


LONG = "x" * 60


class TestExtractEntities:
    def test_rule_based_and_llm_passes(self):
        docs = [_doc(1, LONG, {"m": 1}), _doc(2, "short", None), _doc(3, LONG, {}), _doc(4, None, {})]
        db = _db_with_docs(docs)
        alice = {"canonical_name": " Alice ", "entity_type": "person"}
        proj = {"canonical_name": "Apollo", "entity_type": "project"}
        ghost = {"canonical_name": "Ghost", "entity_type": "person"}
        rels = [
            {"source": "alice", "target": "APOLLO", "relation_type": "works_on"},
            {"source": "alice", "target": "nobody", "relation_type": "authored"},
            {"source": "apollo", "target": "alice", "relation_type": "references"},
        ]

        def llm(doc, model):
            if doc.id == 3:
                raise RuntimeError("llm down")
            return [alice, proj, ghost], rels

        upsert_ids = {" Alice ": 10, "Apollo": 20, "Ghost": None, "Meta": 30}

        def upsert_entity(_db, _kb, _tenant, data):
            return upsert_ids[data["canonical_name"]]

        with (
            patch.object(cbt, "SessionLocal", return_value=db),
            patch.object(
                cbt, "_extract_entities_from_meta", side_effect=lambda _s, m: [{"canonical_name": "Meta"}] if m else []
            ),
            patch.object(cbt, "_upsert_entity", side_effect=upsert_entity),
            patch.object(cbt, "_extract_entities_and_relationships_llm", side_effect=llm) as llm_mock,
            patch.object(cbt, "_upsert_relationship", side_effect=[True, False]) as upsert_rel,
        ):
            out = cbt.kb_extract_entities_task.run(7, TENANT, "slack", [1, 2, 3, 4])

        assert out == {"upserted": 3, "relationships_upserted": 1, "docs_processed": 4, "llm_docs_processed": 1}
        assert [c.args[0].id for c in llm_mock.call_args_list] == [1, 3]
        assert [c.args[3:] for c in upsert_rel.call_args_list] == [(10, 20, "works_on", 1), (20, 10, "references", 1)]
        assert db.commit.call_count == 2
        db.close.assert_called_once()

    def test_failure_rolls_back_and_retries(self):
        db = MagicMock()
        db.query.side_effect = RuntimeError("db gone")
        with (
            patch.object(cbt, "SessionLocal", return_value=db),
            patch.object(cbt.kb_extract_entities_task, "retry", side_effect=_Retry()) as retry,
            pytest.raises(_Retry),
        ):
            cbt.kb_extract_entities_task.run(7, TENANT, "slack", [1])
        db.rollback.assert_called_once()
        db.close.assert_called_once()
        assert str(retry.call_args.kwargs["exc"]) == "db gone"
