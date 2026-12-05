"""Coverage tests for push_notification_tools.py."""

import sys
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.services.agents.internal_tools import push_notification_tools as mod

WIDGET_ID = "11111111-2222-3333-4444-555555555555"
WIDGET_TOPIC = "synkora_w_11111111222233334444555555555555"
TENANT_ID = str(uuid.uuid4())


def _db(widget):
    result = MagicMock()
    result.scalar_one_or_none.return_value = widget
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    return db


def _ctx(widget=None, **overrides):
    ctx = {
        "widget_id": WIDGET_ID,
        "tenant_id": TENANT_ID,
        "db_session": _db(widget if widget is not None else SimpleNamespace(fcm_server_key="enc-key")),
        "user_id": "account-1",
        "widget_user_id": None,
    }
    ctx.update(overrides)
    return ctx


@pytest.fixture
def firebase(monkeypatch):
    fake = MagicMock()
    fake.get_app.return_value = "APP"
    fake.messaging.Message.side_effect = lambda **kw: SimpleNamespace(**kw)
    fake.messaging.Notification.side_effect = lambda **kw: SimpleNamespace(**kw)
    monkeypatch.setitem(sys.modules, "firebase_admin", fake)
    monkeypatch.setattr("src.services.agents.security.decrypt_value", lambda v: f"dec:{v}")
    return fake


class TestValidation:
    async def test_requires_runtime_context(self):
        result = await mod.internal_send_push_notification("t", "b")
        assert result == {"success": False, "error": "Runtime context is required"}

    async def test_requires_tenant(self):
        result = await mod.internal_send_push_notification("t", "b", runtime_context=_ctx(tenant_id=None))
        assert result == {"success": False, "error": "tenant_id not available in runtime context"}

    async def test_requires_widget_object_context(self):
        ctx = SimpleNamespace(tenant_id=TENANT_ID, widget_id=None, db_session=MagicMock(), user_id="u")
        result = await mod.internal_send_push_notification("t", "b", runtime_context=ctx)
        assert result["success"] is False
        assert "widget_id not available" in result["error"]

    async def test_requires_db(self):
        result = await mod.internal_send_push_notification("t", "b", runtime_context=_ctx(db_session=None))
        assert result == {"success": False, "error": "db_session not available in runtime context"}

    @pytest.mark.parametrize(("title", "body"), [("", "b"), ("t", "")])
    async def test_requires_title_and_body(self, title, body):
        result = await mod.internal_send_push_notification(title, body, runtime_context=_ctx())
        assert result == {"success": False, "error": "title and body are required"}

    async def test_missing_fcm_key(self):
        ctx = _ctx(widget=SimpleNamespace(fcm_server_key=None))
        result = await mod.internal_send_push_notification("t", "b", runtime_context=ctx)
        assert result["success"] is False
        assert "FCM server key not configured" in result["error"]


class TestSend:
    async def test_explicit_topic_with_data(self, firebase):
        result = await mod.internal_send_push_notification(
            "Title", "Body", topic="promo", conversation_id="c-1", data={"n": 5}, runtime_context=_ctx()
        )
        assert result == {"success": True, "topic": "promo"}
        message = firebase.messaging.send.call_args.args[0]
        assert message.topic == "promo"
        assert message.notification.title == "Title"
        assert message.notification.body == "Body"
        assert message.data == {"widget_id": WIDGET_ID, "type": "agent_push", "conversation_id": "c-1", "n": "5"}
        assert firebase.messaging.send.call_args.kwargs == {"app": "APP"}

    async def test_broadcast_to_widget_topic(self, firebase):
        result = await mod.internal_send_push_notification("t", "b", runtime_context=_ctx())
        assert result == {"success": True, "topic": WIDGET_TOPIC}

    async def test_per_user_topic_is_sanitized(self, firebase):
        result = await mod.internal_send_push_notification("t", "b", user_id="a b@c", runtime_context=_ctx())
        assert result == {"success": True, "topic": f"{WIDGET_TOPIC}_u_a_b_c"}

    async def test_initializes_firebase_app_when_missing(self, firebase):
        firebase.get_app.side_effect = ValueError("no app")
        firebase.credentials.Certificate.return_value = "CRED"
        firebase.initialize_app.return_value = "NEW_APP"
        result = await mod.internal_send_push_notification("t", "b", runtime_context=_ctx())
        assert result["success"] is True
        firebase.credentials.Certificate.assert_called_once_with("dec:enc-key")
        assert firebase.initialize_app.call_args.args == ("CRED",)
        assert firebase.initialize_app.call_args.kwargs["name"].startswith("synkora_")
        assert firebase.messaging.send.call_args.kwargs == {"app": "NEW_APP"}

    async def test_plaintext_key_fallback_when_decrypt_fails(self, firebase, monkeypatch):
        def _boom(_value):
            raise ValueError("not encrypted")

        monkeypatch.setattr("src.services.agents.security.decrypt_value", _boom)
        firebase.get_app.side_effect = ValueError("no app")
        result = await mod.internal_send_push_notification("t", "b", runtime_context=_ctx())
        assert result["success"] is True
        firebase.credentials.Certificate.assert_called_once_with("enc-key")

    async def test_send_failure_is_reported(self, firebase):
        firebase.messaging.send.side_effect = RuntimeError("fcm rejected")
        result = await mod.internal_send_push_notification("t", "b", runtime_context=_ctx())
        assert result == {"success": False, "error": "fcm rejected"}
