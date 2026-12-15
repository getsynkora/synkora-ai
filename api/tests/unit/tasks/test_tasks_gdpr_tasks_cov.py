"""Coverage tests for src/tasks/gdpr_tasks.py."""

import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from src.tasks import gdpr_tasks
from src.tasks.gdpr_tasks import (
    ERASED_MARKER,
    _do_erase,
    _purge_redis_sessions,
    erase_account_data,
    export_account_data,
)

ACCOUNT = str(uuid.uuid4())
TENANT = str(uuid.uuid4())
NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


class _Retry(Exception):
    pass


def _chain_query(rows=None, first=None, delete=0, count=0):
    """A query mock whose builder methods all return itself."""
    q = MagicMock()
    for name in ("filter", "limit", "order_by"):
        getattr(q, name).return_value = q
    q.all.return_value = rows or []
    q.first.return_value = first
    q.delete.return_value = delete
    q.count.return_value = count
    return q


def _get_db(db):
    return patch.object(gdpr_tasks, "get_db", return_value=iter([db]))


class TestExportAccountData:
    def test_collects_all_sections_and_stores_reference_only(self):
        row = SimpleNamespace(
            id=uuid.uuid4(),
            created_at=NOW,
            role="user",
            content="hi",
            action="login",
            resource_type="agent",
            resource_id=uuid.uuid4(),
            ip_address="10.0.0.1",
            name="Agent A",
            provider="github",
            scopes="repo",
        )
        account = SimpleNamespace(id=uuid.UUID(ACCOUNT), email="a@b.test", name="Ann", created_at=NOW)
        db = MagicMock()
        db.query.return_value = _chain_query(rows=[row], first=account)
        storage = MagicMock()
        with _get_db(db), patch("src.services.storage.s3_storage.get_s3_storage", return_value=storage):
            out = export_account_data.run(ACCOUNT, TENANT, "req-1")

        key = f"gdpr-exports/{TENANT}/{ACCOUNT}/req-1.json"
        assert out["storage_key"] == key
        assert out["counts"] == {"conversations": 1, "activity_logs": 1, "agents_owned": 1, "oauth_connections": 1}
        assert "profile" not in out and "conversations" not in out

        payload, used_key = storage.upload_file.call_args.args
        assert used_key == key
        exported = json.loads(payload)
        assert exported["profile"]["email"] == "a@b.test"
        assert exported["profile"]["phone"] is None
        assert exported["profile"]["created_at"] == NOW.isoformat()
        assert exported["conversations"][0]["messages"] == [
            {"id": str(row.id), "role": "user", "content": "hi", "created_at": NOW.isoformat()}
        ]
        assert exported["activity_logs"][0]["action"] == "login"
        assert exported["activity_logs"][0]["resource_id"] == str(row.resource_id)
        assert exported["agents_owned"] == [{"id": str(row.id), "name": "Agent A", "created_at": NOW.isoformat()}]
        assert exported["oauth_connections"] == [
            {"provider": "github", "scopes": "repo", "created_at": NOW.isoformat()}
        ]
        assert exported["billing_history"] == []
        assert storage.upload_file.call_args.kwargs["metadata"] == {"request_id": "req-1", "kind": "gdpr-export"}
        db.close.assert_called_once()

    def test_null_timestamps_and_missing_account(self):
        row = SimpleNamespace(
            id=uuid.uuid4(),
            created_at=None,
            action="x",
            resource_type=None,
            resource_id=None,
            ip_address=None,
            name="n",
        )
        db = MagicMock()
        db.query.return_value = _chain_query(rows=[row], first=None)
        storage = MagicMock()
        with _get_db(db), patch("src.services.storage.s3_storage.get_s3_storage", return_value=storage):
            export_account_data.run(ACCOUNT, TENANT, "req-2")
        exported = json.loads(storage.upload_file.call_args.args[0])
        assert exported["profile"] is None
        assert exported["conversations"][0]["created_at"] is None
        assert exported["conversations"][0]["messages"][0] == {
            "id": str(row.id),
            "role": None,
            "content": None,
            "created_at": None,
        }
        assert exported["activity_logs"][0]["resource_id"] is None
        assert exported["oauth_connections"] == [{"provider": None, "scopes": None, "created_at": None}]

    def test_section_failures_are_tolerated(self):
        db = MagicMock()
        db.query.side_effect = RuntimeError("table missing")
        storage = MagicMock()
        with _get_db(db), patch("src.services.storage.s3_storage.get_s3_storage", return_value=storage):
            out = export_account_data.run(ACCOUNT, TENANT, "req-3")
        assert out["counts"] == {"conversations": 0, "activity_logs": 0, "agents_owned": 0, "oauth_connections": 0}
        assert json.loads(storage.upload_file.call_args.args[0])["profile"] is None
        db.close.assert_called_once()

    def test_storage_failure_retries(self):
        db = MagicMock()
        db.query.return_value = _chain_query()
        storage = MagicMock()
        storage.upload_file.side_effect = RuntimeError("s3 down")
        with (
            _get_db(db),
            patch("src.services.storage.s3_storage.get_s3_storage", return_value=storage),
            patch.object(export_account_data, "retry", side_effect=_Retry()) as retry,
            pytest.raises(_Retry),
        ):
            export_account_data.run(ACCOUNT, TENANT, "req-4")
        assert str(retry.call_args.kwargs["exc"]) == "s3 down"
        db.close.assert_called_once()

    def test_invalid_account_uuid_retries(self):
        db = MagicMock()
        with (
            _get_db(db),
            patch.object(export_account_data, "retry", side_effect=_Retry()) as retry,
            pytest.raises(_Retry),
        ):
            export_account_data.run("not-a-uuid", TENANT, "req-5")
        assert isinstance(retry.call_args.kwargs["exc"], ValueError)
        db.query.assert_not_called()


def _erase_db(*firsts):
    db = MagicMock()
    db.query.side_effect = [_chain_query(first=f) for f in firsts]
    return db


class TestEraseAccountData:
    def test_processing_record_is_completed(self):
        record = SimpleNamespace(id=uuid.uuid4(), status="processing", completed_at=None, error_message=None)
        db = _erase_db(record)
        with _get_db(db), patch.object(gdpr_tasks, "_do_erase") as do_erase:
            out = erase_account_data.run(ACCOUNT, TENANT, "admin")
        assert out == {"erased": True, "account_id": ACCOUNT}
        do_erase.assert_called_once_with(db, ACCOUNT, TENANT, record)
        assert record.status == "completed"
        assert record.completed_at is not None
        db.commit.assert_called_once()
        db.close.assert_called_once()

    def test_already_completed_is_skipped(self):
        latest = SimpleNamespace(id=uuid.uuid4(), status="completed")
        db = _erase_db(None, latest)
        with _get_db(db), patch.object(gdpr_tasks, "_do_erase") as do_erase:
            out = erase_account_data.run(ACCOUNT, TENANT, "admin")
        assert out == {"erased": False, "account_id": ACCOUNT, "reason": "already_completed"}
        do_erase.assert_not_called()
        db.close.assert_called_once()

    def test_no_record_at_all_still_erases(self):
        db = _erase_db(None, None)
        with _get_db(db), patch.object(gdpr_tasks, "_do_erase") as do_erase:
            out = erase_account_data.run(ACCOUNT, TENANT, "admin")
        assert out == {"erased": True, "account_id": ACCOUNT}
        do_erase.assert_called_once_with(db, ACCOUNT, TENANT, None)
        db.commit.assert_not_called()

    def test_failure_marks_record_failed_and_retries(self):
        record = SimpleNamespace(id=uuid.uuid4(), status="processing", completed_at=None, error_message=None)
        db = _erase_db(record)
        with (
            _get_db(db),
            patch.object(gdpr_tasks, "_do_erase", side_effect=RuntimeError("x" * 600)),
            patch.object(erase_account_data, "retry", side_effect=_Retry()) as retry,
            pytest.raises(_Retry),
        ):
            erase_account_data.run(ACCOUNT, TENANT, "admin")
        assert record.status == "failed"
        assert record.error_message == "x" * 500
        retry.assert_called_once()
        db.commit.assert_called_once()
        db.close.assert_called_once()

    def test_failure_status_commit_error_rolls_back(self):
        record = SimpleNamespace(id=uuid.uuid4(), status="processing", completed_at=None, error_message=None)
        db = _erase_db(record)
        db.commit.side_effect = RuntimeError("commit failed")
        with (
            _get_db(db),
            patch.object(gdpr_tasks, "_do_erase", side_effect=RuntimeError("boom")),
            patch.object(erase_account_data, "retry", side_effect=_Retry()),
            pytest.raises(_Retry),
        ):
            erase_account_data.run(ACCOUNT, TENANT, "admin")
        db.rollback.assert_called_once()

    def test_failure_without_record_retries(self):
        db = _erase_db(None, None)
        with (
            _get_db(db),
            patch.object(gdpr_tasks, "_do_erase", side_effect=RuntimeError("boom")),
            patch.object(erase_account_data, "retry", side_effect=_Retry()),
            pytest.raises(_Retry),
        ):
            erase_account_data.run(ACCOUNT, TENANT, "admin")
        db.commit.assert_not_called()


class TestDoErase:
    def test_deletes_children_and_anonymises_account(self):
        account = SimpleNamespace(
            email="a@b.test",
            name="Ann",
            password_hash="h",
            phone="1",
            bio="b",
            company="c",
            job_title="j",
            location="l",
            website="w",
            avatar_url="u",
            two_factor_secret="s",
            status="ACTIVE",
        )
        db = MagicMock()
        db.query.return_value = _chain_query(rows=[SimpleNamespace(id=uuid.uuid4())], first=account, delete=3, count=7)
        db.execute.return_value.rowcount = 2
        record = SimpleNamespace(erased_summary=None)
        db.query.return_value.update.return_value = 1
        with (
            patch.object(gdpr_tasks, "_purge_redis_sessions") as purge,
            patch.object(gdpr_tasks, "_forget_cached_membership") as forget,
        ):
            _do_erase(db, ACCOUNT, TENANT, record)

        purge.assert_called_once_with(ACCOUNT)
        forget.assert_called_once_with(ACCOUNT, TENANT)
        assert account.email == f"erased_{ACCOUNT}@deleted.invalid"
        assert account.name == "[Deleted User]"
        assert account.status == "DELETED"
        for field in ("password_hash", "phone", "bio", "company", "job_title", "location", "website"):
            assert getattr(account, field) is None
        assert account.avatar_url is None and account.two_factor_secret is None
        assert record.erased_summary == (
            "messages:3, conversations:3, activity_logs_retained:7, activity_logs_legacy_pseudonymised:2, "
            "oauth_tokens:3, tenant_memberships:3, api_keys_revoked:1, account:anonymised"
        )
        # The API keys this person created in the tenant are switched off
        db.query.return_value.update.assert_called_once()
        assert list(db.query.return_value.update.call_args.args[0].values()) == [False]
        # Legacy audit rows are pseudonymised, never deleted
        update_stmt = db.execute.call_args.args[0]
        params = update_stmt.compile().params
        assert ERASED_MARKER in params.values()
        db.commit.assert_called_once()

    def test_no_conversations_and_account_missing(self):
        db = MagicMock()
        db.query.return_value = _chain_query(rows=[], first=None)
        db.execute.return_value.rowcount = 0
        record = SimpleNamespace(erased_summary=None)
        with patch.object(gdpr_tasks, "_purge_redis_sessions"):
            _do_erase(db, ACCOUNT, TENANT, record)
        assert record.erased_summary.startswith("messages:0, conversations:0")
        assert record.erased_summary.endswith("account:not_found")

    def test_without_erasure_record_still_commits(self):
        db = MagicMock()
        db.query.return_value = _chain_query()
        db.execute.return_value.rowcount = 0
        with patch.object(gdpr_tasks, "_purge_redis_sessions"):
            _do_erase(db, ACCOUNT, TENANT, None)
        db.commit.assert_called_once()


class TestPurgeRedisSessions:
    def test_bumps_token_version_and_deletes_session_keys(self):
        redis = MagicMock()
        redis.scan.side_effect = [(5, ["k1", "k2"]), (9, []), (0, ["k3"])]
        with patch("src.config.redis.get_redis", return_value=redis):
            _purge_redis_sessions(ACCOUNT)
        redis.set.assert_called_once_with(f"account_tokens:{ACCOUNT}:version", 99999, ex=60 * 60 * 24 * 30)
        assert [c.args[0] for c in redis.scan.call_args_list] == [0, 5, 9]
        assert redis.scan.call_args.kwargs == {"match": f"sessions:{ACCOUNT}:*", "count": 200}
        assert [c.args for c in redis.delete.call_args_list] == [("k1", "k2"), ("k3",)]

    def test_redis_unavailable_is_noop(self):
        with patch("src.config.redis.get_redis", return_value=None):
            assert _purge_redis_sessions(ACCOUNT) is None

    def test_redis_errors_are_non_fatal(self):
        redis = MagicMock()
        redis.set.side_effect = ConnectionError("down")
        with patch("src.config.redis.get_redis", return_value=redis):
            assert _purge_redis_sessions(ACCOUNT) is None
        redis.scan.assert_not_called()
