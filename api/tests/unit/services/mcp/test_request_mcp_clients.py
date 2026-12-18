"""One reply reuses one MCP connection for all its tool calls, and closes it when the reply ends."""

import asyncio
import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.services.mcp import mcp_client as mcp_client_module
from src.services.mcp.mcp_client import RequestMCPClients

pytestmark = pytest.mark.unit


@asynccontextmanager
async def _fake_db():
    yield MagicMock()


def _db_factory():
    return _fake_db()


@pytest.fixture
def opened(monkeypatch):
    """Every connection the manager opens, in order."""
    clients = []

    async def open_client(agent_id, db, user_token, user_key=None):
        await asyncio.sleep(0)  # let parallel callers interleave
        client = MagicMock()
        client.disconnect = AsyncMock()
        clients.append(client)
        return client

    monkeypatch.setattr(mcp_client_module.mcp_client_manager, "get_agent_client_with_user_token", open_client)
    return clients


async def test_tool_calls_in_one_reply_share_one_connection(opened):
    connections = RequestMCPClients()
    agent_id = uuid.uuid4()

    first = await connections.get(agent_id, "token", _db_factory)
    second = await connections.get(agent_id, "token", _db_factory)

    assert first is second
    assert len(opened) == 1


async def test_parallel_tool_calls_open_one_connection(opened):
    connections = RequestMCPClients()
    agent_id = uuid.uuid4()

    results = await asyncio.gather(*(connections.get(agent_id, "token", _db_factory) for _ in range(3)))

    assert len(opened) == 1
    assert all(client is opened[0] for client in results)


async def test_another_agent_or_token_gets_its_own_connection(opened):
    connections = RequestMCPClients()
    agent_id = uuid.uuid4()

    await connections.get(agent_id, "token", _db_factory)
    await connections.get(uuid.uuid4(), "token", _db_factory)
    await connections.get(agent_id, "other-token", _db_factory)

    assert len(opened) == 3


async def test_a_failed_connection_is_replaced(opened):
    connections = RequestMCPClients()
    agent_id = uuid.uuid4()
    broken = await connections.get(agent_id, "token", _db_factory)

    await connections.discard(agent_id, "token", broken)
    fresh = await connections.get(agent_id, "token", _db_factory)

    broken.disconnect.assert_awaited_once()
    assert fresh is not broken


async def test_closing_the_reply_closes_every_connection_and_opens_no_more(opened):
    connections = RequestMCPClients()
    await connections.get(uuid.uuid4(), "token", _db_factory)
    await connections.get(uuid.uuid4(), "token", _db_factory)

    await connections.close()

    for client in opened:
        client.disconnect.assert_awaited_once()
    assert await connections.get(uuid.uuid4(), "token", _db_factory) is None
    assert len(opened) == 2


async def test_a_connection_that_fails_to_close_does_not_stop_the_others(opened):
    connections = RequestMCPClients()
    await connections.get(uuid.uuid4(), "token", _db_factory)
    await connections.get(uuid.uuid4(), "token", _db_factory)
    opened[0].disconnect.side_effect = RuntimeError("gone")

    await connections.close()

    opened[1].disconnect.assert_awaited_once()


async def test_a_reply_for_a_signed_in_user_closes_its_connections_when_it_ends():
    from src.services.agents.chat_stream_service import ChatStreamService

    service = ChatStreamService.__new__(ChatStreamService)
    seen = {}

    async def fake_stream(*args, _quota_run=None, shared_state=None, **kwargs):
        seen["connections"] = shared_state[mcp_client_module.REQUEST_MCP_CLIENTS_KEY]
        seen["connections"].close = AsyncMock()
        yield 'data: {"type": "done"}\n\n'

    service._stream_agent_response = fake_stream
    events = [event async for event in service.stream_agent_response(shared_state={"mcp_user_token": "jwt"})]

    assert events
    seen["connections"].close.assert_awaited_once()


async def test_a_reply_without_a_user_token_opens_no_shared_connections():
    from src.services.agents.chat_stream_service import ChatStreamService

    service = ChatStreamService.__new__(ChatStreamService)
    state = {}

    async def fake_stream(*args, _quota_run=None, shared_state=None, **kwargs):
        yield 'data: {"type": "done"}\n\n'

    service._stream_agent_response = fake_stream
    [event async for event in service.stream_agent_response(shared_state=state)]

    assert mcp_client_module.REQUEST_MCP_CLIENTS_KEY not in state
