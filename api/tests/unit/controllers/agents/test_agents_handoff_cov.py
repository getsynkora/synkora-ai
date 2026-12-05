"""Coverage tests for the human handoff controller (status guards, listing and broadcast)."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.agents import handoff
from src.core.database import get_async_db
from src.middleware.agent_api_auth import HandoffAccess, require_handoff_read, require_handoff_write

TENANT_ID = uuid.uuid4()


def _conversation(handoff_status="active", messages=None):
    return SimpleNamespace(
        id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        name="Chat",
        handoff_status=handoff_status,
        handoff_at=datetime(2026, 1, 1, tzinfo=UTC),
        handoff_summary="needs a human",
        source="widget",
        external_user_id="u1",
        external_user_name="Ada",
        external_user_email="ada@example.com",
        external_user_phone=None,
        message_count=len(messages or []),
        last_activity_at=None,
        created_at=None,
        messages=messages or [],
        conversation_metadata={},
    )


def _message(content, created_at):
    return SimpleNamespace(
        id=uuid.uuid4(),
        role=SimpleNamespace(value="user"),
        content=content,
        status=SimpleNamespace(value="completed"),
        message_metadata=None,
        created_at=created_at,
    )


def _one(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


@pytest.fixture
def db():
    session = AsyncMock()
    session.add = MagicMock()
    return session


@pytest.fixture
def client(db):
    app = FastAPI()
    app.include_router(handoff.router)
    access = HandoffAccess(tenant_id=TENANT_ID)

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[require_handoff_read] = lambda: access
    app.dependency_overrides[require_handoff_write] = lambda: access
    app.dependency_overrides[handoff._read_account_limit] = lambda: None
    app.dependency_overrides[handoff._write_account_limit] = lambda: None
    return TestClient(app)


class TestBroadcast:
    async def test_broadcast_sends_event_to_tenant(self):
        with patch("src.core.websocket.connection_manager.broadcast", new=AsyncMock()) as broadcast:
            await handoff._broadcast(TENANT_ID, "handoff.reply", {"a": 1})

        broadcast.assert_awaited_once_with({"type": "handoff.reply", "data": {"a": 1}}, tenant_id=TENANT_ID)

    async def test_broadcast_failure_is_logged_not_raised(self, caplog):
        with (
            patch("src.core.websocket.connection_manager.broadcast", new=AsyncMock(side_effect=RuntimeError("down"))),
            caplog.at_level("WARNING", logger=handoff.logger.name),
        ):
            result = await handoff._broadcast(TENANT_ID, "handoff.reply", {})

        assert result is None
        assert "WebSocket broadcast failed (handoff.reply): down" in caplog.text


class TestListHandoffs:
    def test_all_status_returns_sorted_message_preview(self, client, db):
        older = _message("first", datetime(2026, 1, 1, tzinfo=UTC))
        newer = _message("second", datetime(2026, 1, 2, tzinfo=UTC))
        conv = _conversation("resolved", messages=[newer, older])
        count = MagicMock()
        count.scalar_one.return_value = 21
        rows = MagicMock()
        rows.scalars.return_value.all.return_value = [conv]
        db.execute.side_effect = [count, rows]

        response = client.get("/conversations/handoffs", params={"status": "all", "page_size": 10})

        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 21
        assert body["pages"] == 3
        assert body["page_size"] == 10
        assert body["items"][0]["handoff_status"] == "resolved"
        assert [m["content"] for m in body["items"][0]["messages"]] == ["first", "second"]
        # "all" still restricts to conversations that were handed off at some point.
        compiled = str(db.execute.await_args_list[1].args[0].compile(compile_kwargs={"literal_binds": True}))
        assert "handoff_status IN ('active', 'resolved')" in compiled


class TestStatusGuards:
    def test_detail_requires_a_handed_off_conversation(self, client, db):
        db.execute.return_value = _one(_conversation("none"))

        response = client.get(f"/conversations/{uuid.uuid4()}/handoff")

        assert response.status_code == 400
        assert response.json()["detail"] == "This conversation has not been handed off"

    def test_detail_not_found(self, client, db):
        db.execute.return_value = _one(None)

        response = client.get(f"/conversations/{uuid.uuid4()}/handoff")

        assert response.status_code == 404

    @pytest.mark.parametrize(
        ("action", "current_status", "body"),
        [
            ("reply", "resolved", {"message": "hello"}),
            ("resolve", "none", None),
            ("reopen", "active", None),
            ("assign", "resolved", {"operator_id": "op-1"}),
        ],
    )
    def test_write_actions_reject_wrong_status(self, client, db, action, current_status, body):
        conv = _conversation(current_status)
        db.execute.return_value = _one(conv)

        with patch.object(handoff, "_broadcast", new=AsyncMock()) as broadcast:
            response = client.post(f"/conversations/{conv.id}/handoff/{action}", json=body)

        assert response.status_code == 400
        assert conv.handoff_status == current_status
        db.commit.assert_not_awaited()
        db.add.assert_not_called()
        broadcast.assert_not_awaited()
