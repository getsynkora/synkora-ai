"""Unit tests for src/services/websocket_auth_service.py."""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services import websocket_auth_service as svc

MODULE = "src.services.websocket_auth_service"


def _result(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


@pytest.fixture
def db():
    """Patch the async session factory and yield the session mock."""
    session = MagicMock()
    session.execute = AsyncMock()

    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=session)
    ctx.__aexit__ = AsyncMock(return_value=False)
    factory = MagicMock(return_value=ctx)

    with patch(f"{MODULE}.get_async_session_factory", return_value=factory):
        yield session


class TestAuthorizeRoomAccess:
    async def test_conversation_room_delegates(self):
        user_id, tenant_id, conv_id = uuid.uuid4(), uuid.uuid4(), str(uuid.uuid4())
        with patch(f"{MODULE}._authorize_conversation_access", AsyncMock(return_value=True)) as check:
            assert await svc.authorize_room_access(f"conversation:{conv_id}", user_id, tenant_id) is True
        check.assert_awaited_once_with(conv_id, user_id, tenant_id)

    async def test_agent_room_delegates(self):
        user_id, tenant_id, agent_id = uuid.uuid4(), uuid.uuid4(), str(uuid.uuid4())
        with patch(f"{MODULE}._authorize_agent_access", AsyncMock(return_value=False)) as check:
            assert await svc.authorize_room_access(f"agent:{agent_id}", user_id, tenant_id) is False
        check.assert_awaited_once_with(agent_id, tenant_id)

    async def test_tenant_room_requires_matching_tenant(self):
        tenant_id = uuid.uuid4()
        assert await svc.authorize_room_access(f"tenant:{tenant_id}", uuid.uuid4(), tenant_id) is True
        assert await svc.authorize_room_access(f"tenant:{uuid.uuid4()}", uuid.uuid4(), tenant_id) is False

    @pytest.mark.parametrize("room_id", ["lobby", "user:abc", "conversation:NOT-HEX!", "tenant:", ""])
    async def test_unknown_room_denied(self, room_id):
        assert await svc.authorize_room_access(room_id, uuid.uuid4(), uuid.uuid4()) is False


class TestAuthorizeConversationAccess:
    async def test_invalid_uuid_denied_without_db(self, db):
        assert await svc._authorize_conversation_access("abc-123", uuid.uuid4(), uuid.uuid4()) is False
        db.execute.assert_not_awaited()

    async def test_conversation_not_found(self, db):
        db.execute.return_value = _result(None)
        assert await svc._authorize_conversation_access(str(uuid.uuid4()), uuid.uuid4(), uuid.uuid4()) is False
        assert db.execute.await_count == 1

    async def test_owner_allowed(self, db):
        user_id = uuid.uuid4()
        conversation = MagicMock(account_id=user_id, agent_id=uuid.uuid4())
        db.execute.return_value = _result(conversation)

        assert await svc._authorize_conversation_access(str(uuid.uuid4()), user_id, uuid.uuid4()) is True
        assert db.execute.await_count == 1  # agent lookup not needed

    async def test_same_tenant_agent_allowed(self, db):
        tenant_id = uuid.uuid4()
        conversation = MagicMock(account_id=uuid.uuid4(), agent_id=uuid.uuid4())
        agent = MagicMock(tenant_id=tenant_id, is_public=False)
        db.execute.side_effect = [_result(conversation), _result(agent)]

        assert await svc._authorize_conversation_access(str(uuid.uuid4()), uuid.uuid4(), tenant_id) is True
        assert db.execute.await_count == 2

    async def test_public_agent_in_other_tenant_denied(self, db):
        conversation = MagicMock(account_id=uuid.uuid4(), agent_id=uuid.uuid4())
        agent = MagicMock(tenant_id=uuid.uuid4(), is_public=True)
        db.execute.side_effect = [_result(conversation), _result(agent)]

        assert await svc._authorize_conversation_access(str(uuid.uuid4()), uuid.uuid4(), uuid.uuid4()) is False

    async def test_agent_missing_denied(self, db):
        conversation = MagicMock(account_id=uuid.uuid4(), agent_id=uuid.uuid4())
        db.execute.side_effect = [_result(conversation), _result(None)]

        assert await svc._authorize_conversation_access(str(uuid.uuid4()), uuid.uuid4(), uuid.uuid4()) is False

    async def test_conversation_without_agent_denied(self, db):
        conversation = MagicMock(account_id=uuid.uuid4(), agent_id=None)
        db.execute.return_value = _result(conversation)

        assert await svc._authorize_conversation_access(str(uuid.uuid4()), uuid.uuid4(), uuid.uuid4()) is False
        assert db.execute.await_count == 1

    async def test_db_error_denied(self, db):
        db.execute.side_effect = RuntimeError("db down")
        assert await svc._authorize_conversation_access(str(uuid.uuid4()), uuid.uuid4(), uuid.uuid4()) is False


class TestAuthorizeAgentAccess:
    async def test_invalid_uuid_denied_without_db(self, db):
        assert await svc._authorize_agent_access("abc", uuid.uuid4()) is False
        db.execute.assert_not_awaited()

    async def test_agent_not_found(self, db):
        db.execute.return_value = _result(None)
        assert await svc._authorize_agent_access(str(uuid.uuid4()), uuid.uuid4()) is False

    async def test_same_tenant_allowed(self, db):
        tenant_id = uuid.uuid4()
        db.execute.return_value = _result(MagicMock(tenant_id=tenant_id, is_public=False))
        assert await svc._authorize_agent_access(str(uuid.uuid4()), tenant_id) is True

    async def test_public_agent_allowed(self, db):
        db.execute.return_value = _result(MagicMock(tenant_id=uuid.uuid4(), is_public=True))
        assert await svc._authorize_agent_access(str(uuid.uuid4()), uuid.uuid4()) is True

    async def test_private_agent_other_tenant_denied(self, db):
        db.execute.return_value = _result(MagicMock(tenant_id=uuid.uuid4(), is_public=False))
        assert await svc._authorize_agent_access(str(uuid.uuid4()), uuid.uuid4()) is False

    async def test_db_error_denied(self, db):
        db.execute.side_effect = RuntimeError("db down")
        assert await svc._authorize_agent_access(str(uuid.uuid4()), uuid.uuid4()) is False


class TestSetup:
    def test_registers_authorization_callback(self):
        from src.core.websocket import connection_manager

        with patch.object(connection_manager, "set_room_authorization_callback") as setter:
            svc.setup_websocket_authorization()

        setter.assert_called_once_with(svc.authorize_room_access)
