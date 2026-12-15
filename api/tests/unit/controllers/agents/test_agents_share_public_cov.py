"""Coverage tests for the public shared-conversation controller."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.agents import share_public as mod
from src.core.database import get_async_db

NOW = datetime(2026, 1, 1, tzinfo=UTC)
TENANT_ID = uuid.uuid4()


@pytest.fixture
def db():
    return AsyncMock()


@pytest.fixture
def client(db):
    app = FastAPI()
    app.include_router(mod.share_public_router)

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    return TestClient(app)


@pytest.fixture
def validate():
    with patch.object(mod.ConversationShareService, "validate_token", new_callable=AsyncMock) as m:
        yield m


def _share():
    return SimpleNamespace(id=uuid.uuid4(), conversation_id=uuid.uuid4(), tenant_id=TENANT_ID, expires_at=NOW)


def _msg(role, content="hi", metadata=None):
    m = MagicMock()
    m.id = uuid.uuid4()
    m.role = role
    m.content = content
    m.created_at = NOW
    m.message_metadata = metadata
    m.to_dict.return_value = {"role": role, "content": content}
    return m


def _wire(db, conversation, messages, agent_row=None):
    conv_res = MagicMock()
    conv_res.scalar_one_or_none.return_value = conversation
    msg_res = MagicMock()
    msg_res.scalars.return_value.all.return_value = messages
    agent_res = MagicMock()
    agent_res.first.return_value = agent_row
    db.execute.side_effect = [conv_res, msg_res, agent_res]


class TestGetSharedConversation:
    def test_invalid_token(self, client, validate):
        validate.return_value = None
        resp = client.get("/api/v1/public/share/tok")
        assert resp.status_code == 404

    def test_conversation_missing(self, client, db, validate):
        validate.return_value = _share()
        _wire(db, None, [])
        resp = client.get("/api/v1/public/share/tok")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Conversation not found"

    def test_success_filters_messages(self, client, db, validate):
        share = _share()
        validate.return_value = share
        conversation = SimpleNamespace(agent_id=uuid.uuid4(), name="My chat", created_at=NOW, status="ACTIVE")
        messages = [
            _msg("user"),
            _msg("assistant", "answer", {"mindset_result": {"score": 3}, "tool": "secret"}),
            _msg("tool", "internal"),
        ]
        agent_row = SimpleNamespace(agent_name="Bot", avatar="a.png", description="d", tenant_id=TENANT_ID)
        _wire(db, conversation, messages, agent_row)

        resp = client.get("/api/v1/public/share/tok")

        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["conversation"] == {"title": "My chat", "name": "My chat", "created_at": NOW.isoformat()}
        assert [m["role"] for m in data["messages"]] == ["user", "assistant"]
        assert data["messages"][1]["metadata"] == {"mindset_result": {"score": 3}}
        assert "metadata" not in data["messages"][0]
        assert data["agent"] == {"name": "Bot", "avatar": "a.png", "description": "d"}
        assert data["share_id"] == str(share.id)

    def test_agent_from_other_tenant_is_hidden(self, client, db, validate):
        validate.return_value = _share()
        conversation = SimpleNamespace(agent_id=uuid.uuid4(), name="n", created_at=None, status="ACTIVE")
        agent_row = SimpleNamespace(agent_name="Bot", avatar=None, description=None, tenant_id=uuid.uuid4())
        _wire(db, conversation, [], agent_row)
        assert client.get("/api/v1/public/share/tok").status_code == 404

    def test_unexpected_error_is_500(self, client, validate):
        validate.side_effect = RuntimeError("db down")
        resp = client.get("/api/v1/public/share/tok")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to load conversation"


class TestSharedImage:
    def test_renders_png(self, client, db, validate):
        validate.return_value = _share()
        conversation = SimpleNamespace(agent_id=None, name="Chat", created_at=NOW, status="ACTIVE")
        _wire(db, conversation, [_msg("user", "q")])
        with (
            patch.object(mod, "extract_share_card_data", return_value={"card": 1}) as extract,
            patch.object(mod, "render_share_card_png", return_value=b"\x89PNG") as render,
        ):
            resp = client.get("/api/v1/public/share/tok/image")
        assert resp.status_code == 200
        assert resp.content == b"\x89PNG"
        assert resp.headers["content-type"] == "image/png"
        assert resp.headers["cache-control"] == "no-cache, no-store"
        extract.assert_called_once_with(
            conversation_name="Chat", agent_name=None, messages=[{"role": "user", "content": "q"}]
        )
        render.assert_called_once_with({"card": 1})

    def test_not_found_passthrough(self, client, validate):
        validate.return_value = None
        assert client.get("/api/v1/public/share/tok/image").status_code == 404

    def test_render_failure_is_500(self, client, db, validate):
        validate.return_value = _share()
        _wire(db, SimpleNamespace(agent_id=None, name="Chat", created_at=NOW, status="ACTIVE"), [])
        with patch.object(mod, "extract_share_card_data", side_effect=RuntimeError("font missing")):
            resp = client.get("/api/v1/public/share/tok/image")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to render share image"
