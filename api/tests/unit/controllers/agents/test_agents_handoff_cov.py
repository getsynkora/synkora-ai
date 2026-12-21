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
        phones = MagicMock()
        phones.all.return_value = []
        db.execute.side_effect = [count, rows, phones]

        with patch.object(handoff.chat_protection, "is_blocked", new=AsyncMock(return_value=True)) as is_blocked:
            response = client.get("/conversations/handoffs", params={"status": "all", "page_size": 10})

        assert response.status_code == 200
        body = response.json()
        # Each item says whether its user is blocked from its assistant, and whether it was handed over for abuse
        assert body["items"][0]["user_blocked"] is True
        assert body["items"][0]["flagged_abuse"] is False
        assert is_blocked.await_args.args == (conv.agent_id, [handoff.chat_protection.Subject("user", ":u1")])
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


class TestBlockingAConversationsUser:
    def _conversation(self, db, **changes):
        conv = _conversation("active")
        for name, value in changes.items():
            setattr(conv, name, value)
        conv.account_id = None
        conv.external_org_id = None
        conv.session_id = "s-1"
        db.execute.return_value = _one(conv)
        db.scalar.return_value = None  # not a WhatsApp chat
        return conv

    def test_block_is_on_the_conversations_assistant_for_the_hours_asked(self, client, db):
        conv = self._conversation(db)
        made = SimpleNamespace(
            id=uuid.uuid4(),
            agent_id=conv.agent_id,
            conversation_id=conv.id,
            subject_kind="user",
            subject_value=":u1",
            display_name="Ada",
            reason="operator",
            note="spam",
            blocked_by="api_key",
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
            expires_at=None,
        )
        api_key = HandoffAccess(tenant_id=TENANT_ID, agent_id=conv.agent_id, permissions=frozenset({"handoff:write"}))
        client.app.dependency_overrides[require_handoff_write] = lambda: api_key
        with patch.object(handoff.chat_protection, "block", new=AsyncMock(return_value=[made])) as block:
            response = client.post(f"/conversations/{conv.id}/block", json={"hours": 24, "note": "spam"})

        assert response.status_code == 200
        assert response.json()["blocks"][0]["user"] == ":u1"
        kwargs = block.await_args.kwargs
        assert kwargs["agent_id"] == conv.agent_id and kwargs["tenant_id"] == TENANT_ID
        assert kwargs["subjects"] == [handoff.chat_protection.Subject("user", ":u1")]
        assert kwargs["duration"].total_seconds() == 24 * 3600
        assert (kwargs["reason"], kwargs["blocked_by"], kwargs["note"]) == ("operator", "api_key", "spam")

    def test_a_whatsapp_user_is_blocked_by_phone_number(self, client, db):
        conv = self._conversation(db, external_user_id=None, source="whatsapp")
        db.scalar.return_value = "8801700000000"
        api_key = HandoffAccess(tenant_id=TENANT_ID, agent_id=conv.agent_id, permissions=frozenset({"handoff:write"}))
        client.app.dependency_overrides[require_handoff_write] = lambda: api_key
        with patch.object(handoff.chat_protection, "block", new=AsyncMock(return_value=[])) as block:
            response = client.post(f"/conversations/{conv.id}/block", json={})

        assert response.status_code == 200
        assert block.await_args.kwargs["subjects"] == [handoff.chat_protection.Subject("phone", "8801700000000")]
        assert block.await_args.kwargs["duration"] is None  # until lifted

    def test_a_conversation_of_a_workspace_member_has_nobody_to_block(self, client, db):
        conv = self._conversation(db)
        conv.account_id = uuid.uuid4()
        with patch.object(handoff.chat_protection, "block", new=AsyncMock()) as block:
            response = client.post(f"/conversations/{conv.id}/block", json={})

        assert response.status_code == 400
        block.assert_not_awaited()

    def test_another_workspaces_conversation_is_not_found(self, client, db):
        db.execute.return_value = _one(None)
        with patch.object(handoff.chat_protection, "block", new=AsyncMock()) as block:
            response = client.post(f"/conversations/{uuid.uuid4()}/block", json={})

        assert response.status_code == 404
        block.assert_not_awaited()

    @pytest.mark.parametrize("hours", [0, -1, 9000])
    def test_hours_out_of_range_are_rejected(self, client, hours):
        assert client.post(f"/conversations/{uuid.uuid4()}/block", json={"hours": hours}).status_code == 422

    def test_unblock_lifts_the_blocks_of_that_user_on_that_assistant(self, client, db):
        conv = self._conversation(db)
        api_key = HandoffAccess(tenant_id=TENANT_ID, agent_id=conv.agent_id, permissions=frozenset({"handoff:write"}))
        client.app.dependency_overrides[require_handoff_write] = lambda: api_key
        with patch.object(handoff.chat_protection, "unblock", new=AsyncMock(return_value=1)) as unblock:
            response = client.post(f"/conversations/{conv.id}/unblock")

        assert response.json() == {"status": "unblocked", "lifted": 1}
        assert unblock.await_args.kwargs["agent_id"] == conv.agent_id
        assert unblock.await_args.kwargs["subject_keys"] == [handoff.chat_protection.Subject("user", ":u1").key]


class TestBlockedList:
    def test_a_key_sees_and_lifts_only_its_own_assistants_blocks(self, client, db):
        own_agent = uuid.uuid4()
        api_key = HandoffAccess(
            tenant_id=TENANT_ID, agent_id=own_agent, permissions=frozenset({"handoff:read", "handoff:write"})
        )
        client.app.dependency_overrides[require_handoff_read] = lambda: api_key
        client.app.dependency_overrides[require_handoff_write] = lambda: api_key
        count = MagicMock()
        count.scalar_one.return_value = 0
        db.execute.return_value = count
        db.scalars.return_value = MagicMock(all=MagicMock(return_value=[]))

        assert client.get("/chat-blocks").json() == {"items": [], "total": 0, "page": 1, "page_size": 50}
        listed = str(db.scalars.await_args.args[0].compile(compile_kwargs={"literal_binds": True})).replace("-", "")
        assert f"agents.tenant_id = '{TENANT_ID.hex}'" in listed
        assert f"agents.id = '{own_agent.hex}'" in listed
        assert "chat_user_blocks.lifted_at IS NULL" in listed

        db.scalar.return_value = None  # the block is on another assistant: not in this key's reach
        with patch.object(handoff.chat_protection, "unblock", new=AsyncMock()) as unblock:
            assert client.post(f"/chat-blocks/{uuid.uuid4()}/lift").status_code == 404
        unblock.assert_not_awaited()
        lifted = str(db.scalar.await_args.args[0].compile(compile_kwargs={"literal_binds": True})).replace("-", "")
        assert f"agents.id = '{own_agent.hex}'" in lifted
