"""Coverage tests for src/tasks/retention_tasks.py."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from sqlalchemy import select

from src.models.conversation import Conversation
from src.tasks import retention_tasks
from src.tasks.retention_tasks import cleanup_old_conversations, cleanup_old_files, cleanup_old_messages


def _db(rows=None, deletes=()):
    q = MagicMock()
    q.filter.return_value = q
    q.limit.return_value = q
    q.all.return_value = rows or []
    q.delete.side_effect = list(deletes)
    q.scalar_subquery.return_value = select(Conversation.id).scalar_subquery()
    db = MagicMock()
    db.query.return_value = q
    return db, q


def _get_db(db):
    return patch.object(retention_tasks, "get_db", return_value=iter([db]))


def _cutoff_days(q, call_index=0):
    """Age (in days) of the cutoff bound in the nth filter() expression."""
    cutoff = q.filter.call_args_list[call_index].args[0].right.value
    return round((datetime.now(UTC) - cutoff) / timedelta(days=1))


class TestCleanupOldConversations:
    def test_deletes_messages_then_conversations(self, monkeypatch):
        monkeypatch.setenv("CONVERSATION_RETENTION_DAYS", "30")
        db, q = _db(rows=[SimpleNamespace(id=1), SimpleNamespace(id=2)], deletes=[5, 2])
        with _get_db(db):
            out = cleanup_old_conversations.run()
        assert out == {"status": "success", "deleted_conversations": 2, "retention_days": 30}
        assert _cutoff_days(q) == 30
        assert q.delete.call_count == 2
        db.commit.assert_called_once()
        db.close.assert_called_once()

    def test_nothing_to_delete_uses_default_retention(self, monkeypatch):
        monkeypatch.delenv("CONVERSATION_RETENTION_DAYS", raising=False)
        db, q = _db()
        with _get_db(db):
            out = cleanup_old_conversations.run()
        assert out == {"status": "success", "deleted_conversations": 0, "retention_days": 365}
        q.delete.assert_not_called()
        db.commit.assert_called_once()

    def test_error_rolls_back_even_if_rollback_fails(self):
        db, _ = _db()
        db.query.side_effect = RuntimeError("db down")
        db.rollback.side_effect = RuntimeError("rollback failed")
        with _get_db(db):
            out = cleanup_old_conversations.run()
        assert out == {"status": "error", "error": "db down"}
        db.rollback.assert_called_once()
        db.close.assert_called_once()


class TestCleanupOldMessages:
    def test_deletes_aged_and_orphaned(self, monkeypatch):
        monkeypatch.setenv("MESSAGE_RETENTION_DAYS", "10")
        db, q = _db(deletes=[7, 3])
        with _get_db(db):
            out = cleanup_old_messages.run()
        assert out == {
            "status": "success",
            "deleted_messages": 10,
            "deleted_aged": 7,
            "deleted_orphaned": 3,
            "retention_days": 10,
        }
        assert _cutoff_days(q) == 10
        db.commit.assert_called_once()
        db.close.assert_called_once()

    def test_error_rolls_back_even_if_rollback_fails(self):
        db, q = _db()
        q.delete.side_effect = RuntimeError("locked")
        db.rollback.side_effect = RuntimeError("rollback failed")
        with _get_db(db):
            out = cleanup_old_messages.run()
        assert out == {"status": "error", "error": "locked"}
        db.commit.assert_not_called()
        db.close.assert_called_once()


class TestCleanupOldFiles:
    def test_deletes_old_upload_records(self, monkeypatch):
        monkeypatch.delenv("FILE_RETENTION_DAYS", raising=False)
        db, q = _db(deletes=[4])
        with _get_db(db):
            out = cleanup_old_files.run()
        assert out == {"status": "success", "deleted_files": 4, "retention_days": 90}
        assert _cutoff_days(q) == 90
        q.delete.assert_called_once_with(synchronize_session=False)
        db.commit.assert_called_once()

    def test_error_rolls_back_even_if_rollback_fails(self):
        db, q = _db()
        q.delete.side_effect = RuntimeError("locked")
        db.rollback.side_effect = RuntimeError("rollback failed")
        with _get_db(db):
            out = cleanup_old_files.run()
        assert out == {"status": "error", "error": "locked"}
        db.close.assert_called_once()
