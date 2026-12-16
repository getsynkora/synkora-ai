"""Coverage tests for src/controllers/agents/conversations.py."""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.agents.conversations import agents_conversations_router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id

SERVICE = "src.services.conversation_service.ConversationService"
BILLING = "src.services.billing.ChatBillingService"
CONV_ID = str(uuid.uuid4())
AGENT_ID = str(uuid.uuid4())


def _result(value=None, items=None):
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    res.scalars.return_value.all.return_value = items if items is not None else []
    return res


@pytest.fixture
def ctx():
    app = FastAPI()
    app.include_router(agents_conversations_router)
    db = AsyncMock()
    tenant_id = uuid.uuid4()
    account = MagicMock(id=uuid.uuid4())

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: tenant_id
    app.dependency_overrides[get_current_account] = lambda: account
    return TestClient(app), db, tenant_id, account


def _billing_ok(billing_cls):
    billing_cls.return_value.validate_conversation_creation = AsyncMock(return_value=MagicMock(is_valid=True))


class TestCreateConversation:
    def test_invalid_agent_id(self, ctx):
        client, *_ = ctx
        resp = client.post("/conversations", json={"agent_id": "nope"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid agent ID format"

    def test_billing_blocked(self, ctx):
        client, db, *_ = ctx
        error = MagicMock(message="Out of credits", details={"credits_needed": 3})
        error.error_code.value = "INSUFFICIENT_CREDITS"
        with patch(BILLING) as billing_cls:
            billing_cls.return_value.validate_conversation_creation = AsyncMock(
                return_value=MagicMock(is_valid=False, error=error)
            )
            resp = client.post("/conversations", json={"agent_id": AGENT_ID})
        assert resp.status_code == 402
        assert resp.json()["detail"] == {
            "error": "INSUFFICIENT_CREDITS",
            "message": "Out of credits",
            "error_code": "INSUFFICIENT_CREDITS",
            "credits_needed": 3,
        }
        db.execute.assert_not_awaited()

    def test_unknown_source_falls_back_to_web(self, ctx):
        client, db, tenant_id, account = ctx
        db.execute = AsyncMock(return_value=_result(MagicMock()))
        conv = MagicMock()
        conv.to_dict.return_value = {"id": CONV_ID}
        with patch(BILLING) as billing_cls, patch(SERVICE) as svc:
            _billing_ok(billing_cls)
            svc.create_conversation = AsyncMock(return_value=conv)
            resp = client.post("/conversations", json={"agent_id": AGENT_ID, "source": "carrier-pigeon"})
        assert resp.status_code == 201
        kwargs = svc.create_conversation.await_args.kwargs
        assert kwargs["source"] == "web"
        assert kwargs["account_id"] == account.id
        assert kwargs["app_id"] == tenant_id
        assert kwargs["agent_id"] == uuid.UUID(AGENT_ID)

    def test_service_error(self, ctx):
        client, db, *_ = ctx
        db.execute = AsyncMock(return_value=_result(MagicMock()))
        with patch(BILLING) as billing_cls, patch(SERVICE) as svc:
            _billing_ok(billing_cls)
            svc.create_conversation = AsyncMock(side_effect=RuntimeError("db"))
            resp = client.post("/conversations", json={"agent_id": AGENT_ID})
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to create conversation"


class TestListConversations:
    URL = f"/{AGENT_ID}/conversations"

    def test_invalid_agent_id(self, ctx):
        client, *_ = ctx
        assert client.get("/nope/conversations").status_code == 400

    def test_agent_not_found(self, ctx):
        client, db, *_ = ctx
        db.execute = AsyncMock(return_value=_result(None))
        assert client.get(self.URL).status_code == 404

    def test_channel_source_rejected_for_foreign_public_agent(self, ctx):
        client, db, *_ = ctx
        db.execute = AsyncMock(return_value=_result(MagicMock(tenant_id=uuid.uuid4())))
        resp = client.get(self.URL, params={"source": "slack"})
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Agent not found"
        assert db.execute.await_count == 1

    def test_channel_source_for_owned_agent(self, ctx):
        client, db, tenant_id, _ = ctx
        conv = MagicMock()
        conv.to_dict.return_value = {"id": CONV_ID, "source": "slack"}
        # agent lookup, the caller's membership (an admin sees the whole channel inbox), then the conversations
        db.execute = AsyncMock(
            side_effect=[
                _result(MagicMock(tenant_id=tenant_id)),
                _result(MagicMock(is_admin=True)),
                _result(items=[conv]),
            ]
        )
        resp = client.get(self.URL, params={"source": "slack", "limit": 5})
        assert resp.status_code == 200
        assert resp.json()["data"]["conversations"] == [{"id": CONV_ID, "source": "slack"}]
        stmt = str(db.execute.await_args_list[2].args[0])
        assert "conversations.source" in stmt
        assert "account_id" not in stmt.split("WHERE")[1]

    def test_web_source_scoped_to_account(self, ctx):
        client, db, tenant_id, _ = ctx
        db.execute = AsyncMock(side_effect=[_result(MagicMock(tenant_id=tenant_id)), _result(items=[])])
        resp = client.get(self.URL, params={"source": "web"})
        assert resp.status_code == 200
        assert resp.json()["message"] == "Found 0 conversations"
        where = str(db.execute.await_args_list[1].args[0]).split("WHERE")[1]
        assert "account_id" in where
        assert "source IS NULL" in where

    def test_unknown_source_returns_empty_without_query(self, ctx):
        client, db, tenant_id, _ = ctx
        db.execute = AsyncMock(return_value=_result(MagicMock(tenant_id=tenant_id)))
        resp = client.get(self.URL, params={"source": "telepathy"})
        assert resp.status_code == 200
        assert resp.json()["data"] == {"conversations": []}
        assert db.execute.await_count == 1

    def test_error(self, ctx):
        client, db, *_ = ctx
        db.execute = AsyncMock(side_effect=RuntimeError("db"))
        resp = client.get(self.URL)
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to list conversations"


class TestGetConversation:
    URL = f"/conversations/{CONV_ID}"

    def test_invalid_id(self, ctx):
        client, *_ = ctx
        assert client.get("/conversations/nope").status_code == 400

    def test_service_returns_none(self, ctx):
        client, db, *_ = ctx
        db.execute = AsyncMock(return_value=_result(MagicMock()))
        with patch(SERVICE) as svc:
            svc.get_conversation = AsyncMock(return_value=None)
            resp = client.get(self.URL)
        assert resp.status_code == 404

    def test_error(self, ctx):
        client, db, *_ = ctx
        db.execute = AsyncMock(side_effect=RuntimeError("db"))
        resp = client.get(self.URL)
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to get conversation"


class TestUpdateConversation:
    URL = f"/conversations/{CONV_ID}"

    def test_invalid_id(self, ctx):
        client, *_ = ctx
        assert client.put("/conversations/nope", json={"name": "x"}).status_code == 400

    def test_not_owned(self, ctx):
        client, db, *_ = ctx
        db.execute = AsyncMock(return_value=_result(None))
        with patch(SERVICE) as svc:
            svc.update_conversation = AsyncMock()
            resp = client.put(self.URL, json={"name": "x"})
        assert resp.status_code == 404
        svc.update_conversation.assert_not_awaited()

    def test_service_returns_none(self, ctx):
        client, db, *_ = ctx
        db.execute = AsyncMock(return_value=_result(MagicMock()))
        with patch(SERVICE) as svc:
            svc.update_conversation = AsyncMock(return_value=None)
            resp = client.put(self.URL, json={"name": "x", "summary": "s"})
        assert resp.status_code == 404
        kwargs = svc.update_conversation.await_args.kwargs
        assert kwargs["name"] == "x"
        assert kwargs["summary"] == "s"
        assert kwargs["conversation_id"] == uuid.UUID(CONV_ID)

    def test_error(self, ctx):
        client, db, *_ = ctx
        db.execute = AsyncMock(return_value=_result(MagicMock()))
        with patch(SERVICE) as svc:
            svc.update_conversation = AsyncMock(side_effect=RuntimeError("db"))
            resp = client.put(self.URL, json={"name": "x"})
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to update conversation"


class TestDeleteConversation:
    URL = f"/conversations/{CONV_ID}"

    def test_invalid_id(self, ctx):
        client, *_ = ctx
        assert client.delete("/conversations/nope").status_code == 400

    def test_service_reports_not_deleted(self, ctx):
        client, db, *_ = ctx
        db.execute = AsyncMock(return_value=_result(MagicMock()))
        with patch(SERVICE) as svc:
            svc.delete_conversation = AsyncMock(return_value=False)
            resp = client.delete(self.URL)
        assert resp.status_code == 404
        assert svc.delete_conversation.await_args.kwargs["soft_delete"] is True

    def test_error(self, ctx):
        client, db, *_ = ctx
        db.execute = AsyncMock(return_value=_result(MagicMock()))
        with patch(SERVICE) as svc:
            svc.delete_conversation = AsyncMock(side_effect=RuntimeError("db"))
            resp = client.delete(self.URL)
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to delete conversation"


class TestGetMessages:
    URL = f"/conversations/{CONV_ID}/messages"

    def test_invalid_id(self, ctx):
        client, *_ = ctx
        assert client.get("/conversations/nope/messages").status_code == 400

    def test_admin_fallback_sees_channel_conversation(self, ctx):
        client, db, *_ = ctx
        msg = MagicMock()
        msg.to_dict.return_value = {"id": "m1"}
        db.execute = AsyncMock(side_effect=[_result(None), _result(MagicMock(is_admin=True)), _result(MagicMock())])
        with patch(SERVICE) as svc:
            svc.get_conversation_messages = AsyncMock(return_value=[msg])
            resp = client.get(self.URL, params={"limit": 9999})
        assert resp.status_code == 200
        assert resp.json()["data"] == {"messages": [{"id": "m1"}]}
        # limit is clamped
        assert svc.get_conversation_messages.await_args.kwargs["limit"] == 500
        # admins are not restricted to agents they created
        assert "created_by" not in str(db.execute.await_args_list[2].args[0]).split("WHERE")[1]

    def test_non_admin_fallback_restricted_to_own_agents(self, ctx):
        client, db, *_ = ctx
        db.execute = AsyncMock(side_effect=[_result(None), _result(None), _result(None)])
        with patch(SERVICE) as svc:
            svc.get_conversation_messages = AsyncMock()
            resp = client.get(self.URL)
        assert resp.status_code == 404
        assert "created_by" in str(db.execute.await_args_list[2].args[0]).split("WHERE")[1]
        svc.get_conversation_messages.assert_not_awaited()

    def test_default_limit(self, ctx):
        client, db, *_ = ctx
        db.execute = AsyncMock(return_value=_result(MagicMock()))
        with patch(SERVICE) as svc:
            svc.get_conversation_messages = AsyncMock(return_value=[])
            resp = client.get(self.URL)
        assert resp.status_code == 200
        assert svc.get_conversation_messages.await_args.kwargs["limit"] == 100

    def test_error(self, ctx):
        client, db, *_ = ctx
        db.execute = AsyncMock(side_effect=RuntimeError("db"))
        resp = client.get(self.URL)
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to get messages"


class TestDeleteMessage:
    MSG_ID = str(uuid.uuid4())
    URL = f"/conversations/{CONV_ID}/messages/{MSG_ID}"

    def test_invalid_ids(self, ctx):
        client, *_ = ctx
        resp = client.delete(f"/conversations/{CONV_ID}/messages/nope")
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid ID format"

    def test_conversation_not_found(self, ctx):
        client, db, *_ = ctx
        db.execute = AsyncMock(side_effect=[_result(None)])
        resp = client.delete(self.URL)
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Conversation not found"

    def test_message_not_found(self, ctx):
        client, db, *_ = ctx
        db.execute = AsyncMock(side_effect=[_result(MagicMock()), _result(None)])
        resp = client.delete(self.URL)
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Message not found"
        db.delete.assert_not_awaited()

    def test_success(self, ctx):
        client, db, *_ = ctx
        message = MagicMock()
        db.execute = AsyncMock(side_effect=[_result(MagicMock()), _result(message)])
        resp = client.delete(self.URL)
        assert resp.status_code == 200
        assert resp.json()["message"] == "Message deleted successfully"
        db.delete.assert_awaited_once_with(message)
        db.commit.assert_awaited_once()

    def test_error(self, ctx):
        client, db, *_ = ctx
        db.execute = AsyncMock(side_effect=RuntimeError("db"))
        resp = client.delete(self.URL)
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to delete message"
