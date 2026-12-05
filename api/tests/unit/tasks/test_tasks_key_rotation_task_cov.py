"""Coverage tests for src/tasks/key_rotation_task.py (wrapper, error accounting, no-op rows)."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from cryptography.fernet import Fernet

from src.tasks import key_rotation_task as krt


@pytest.fixture(autouse=True)
def _clear_event_loop():
    """rotate_encryption_keys installs (then closes) its own loop as the current one."""
    yield
    asyncio.set_event_loop(None)


def _factory(db):
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=db)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=ctx)


class _ModelA:
    pass


class _ModelB:
    pass


def test_task_wrapper_runs_async_rotation():
    stats = {"rotated": 1, "skipped": 0, "errors": 0, "dry_run": True}
    with patch.object(krt, "_rotate_async", new=AsyncMock(return_value=stats)) as impl:
        assert krt.rotate_encryption_keys.run(dry_run=True) == stats
    impl.assert_awaited_once_with(dry_run=True)


async def test_field_failure_is_counted_and_rotation_commits(monkeypatch):
    monkeypatch.setenv("ENCRYPTION_KEY", Fernet.generate_key().decode())
    db = MagicMock()
    db.commit = AsyncMock()
    rotate_field = AsyncMock(side_effect=[None, RuntimeError("table missing")])
    with (
        patch.object(krt, "create_celery_async_session", return_value=_factory(db)),
        patch.object(krt, "_get_encrypted_fields", return_value=[(_ModelA, "f", "plain"), (_ModelB, "g", "enc:")]),
        patch.object(krt, "_rotate_model_field", new=rotate_field),
    ):
        stats = await krt._rotate_async(dry_run=False)
    assert stats["errors"] == 1
    assert stats["rotated"] == 0 and stats["dry_run"] is False
    assert "duration_seconds" in stats
    assert [c.args[1:4] for c in rotate_field.await_args_list] == [(_ModelA, "f", "plain"), (_ModelB, "g", "enc:")]
    db.commit.assert_awaited_once()


async def test_unchanged_ciphertext_is_skipped_not_rewritten():
    rows = [SimpleNamespace(id=1, secret="enc:TOKEN"), SimpleNamespace(id=2, secret="enc:OLD")]
    db = MagicMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = rows
    db.execute = AsyncMock(return_value=result)
    multi = MagicMock()
    multi.decrypt.return_value = b"plaintext"
    primary = MagicMock()
    primary.encrypt.return_value = b"TOKEN"
    stats = {"rotated": 0, "skipped": 0, "errors": 0}

    with patch.object(krt, "select"):
        await krt._rotate_model_field(db, _ModelA, "secret", "enc:", multi, primary, stats, dry_run=False)

    assert stats == {"rotated": 1, "skipped": 1, "errors": 0}
    assert rows[0].secret == "enc:TOKEN"
    assert rows[1].secret == "enc:TOKEN"
    db.add.assert_called_once_with(rows[1])
