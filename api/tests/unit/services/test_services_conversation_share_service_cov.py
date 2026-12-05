"""Unit tests for ConversationShareService (share-link tokens; DB session mocked)."""

import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from src.services.conversation_share_service import ConversationShareService

CONV_ID = uuid.uuid4()
TENANT_ID = uuid.uuid4()
USER_ID = uuid.uuid4()


def _db(scalar=None, rows=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = scalar
    result.scalars.return_value.all.return_value = rows or []
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    db.flush = AsyncMock()
    return db


def _compiled(db):
    stmt = db.execute.await_args.args[0]
    return str(stmt), stmt.compile().params


async def test_create_share_stores_only_token_hash():
    db = _db()
    before = datetime.now(UTC)

    share, token = await ConversationShareService.create_share(db, CONV_ID, TENANT_ID, USER_ID, 3600)

    assert share.share_token_hash == hashlib.sha256(token.encode()).hexdigest()
    assert token not in vars(share).values()
    assert (share.conversation_id, share.tenant_id, share.created_by) == (CONV_ID, TENANT_ID, USER_ID)
    assert before + timedelta(seconds=3600) <= share.expires_at <= datetime.now(UTC) + timedelta(seconds=3600)
    db.add.assert_called_once_with(share)
    db.flush.assert_awaited_once()


async def test_create_share_tokens_are_unique():
    db = _db()
    _, first = await ConversationShareService.create_share(db, CONV_ID, TENANT_ID, USER_ID, 60)
    _, second = await ConversationShareService.create_share(db, CONV_ID, TENANT_ID, USER_ID, 60)
    assert first != second


async def test_list_active_shares_scopes_by_tenant_and_conversation():
    rows = [SimpleNamespace(id=1), SimpleNamespace(id=2)]
    db = _db(rows=rows)

    assert await ConversationShareService.list_active_shares(db, CONV_ID, TENANT_ID) == rows

    sql, params = _compiled(db)
    assert "revoked_at IS NULL" in sql
    assert "expires_at >" in sql
    assert CONV_ID in params.values()
    assert TENANT_ID in params.values()


async def test_revoke_share_sets_revoked_at():
    share = SimpleNamespace(revoked_at=None)
    db = _db(scalar=share)
    share_id = uuid.uuid4()

    assert await ConversationShareService.revoke_share(db, share_id, CONV_ID, TENANT_ID) is True

    assert isinstance(share.revoked_at, datetime)
    assert share.revoked_at.tzinfo is UTC
    db.flush.assert_awaited_once()
    _, params = _compiled(db)
    assert {share_id, CONV_ID, TENANT_ID} <= set(params.values())


async def test_revoke_share_not_found():
    db = _db(scalar=None)
    assert await ConversationShareService.revoke_share(db, uuid.uuid4(), CONV_ID, TENANT_ID) is False
    db.flush.assert_not_awaited()


async def test_validate_token_looks_up_by_hash():
    share = SimpleNamespace(id="s1")
    db = _db(scalar=share)

    assert await ConversationShareService.validate_token(db, "plain-token") is share

    sql, params = _compiled(db)
    assert hashlib.sha256(b"plain-token").hexdigest() in params.values()
    assert "plain-token" not in params.values()
    assert "revoked_at IS NULL" in sql
    assert "expires_at >" in sql


async def test_validate_token_invalid():
    assert await ConversationShareService.validate_token(_db(scalar=None), "bad") is None
