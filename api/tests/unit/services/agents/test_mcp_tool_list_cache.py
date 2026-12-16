"""Loading an agent's MCP tools must not put a remote server's response time in front of the reply: the cached tool
list needs no connection, and a list older than a few minutes is still used while a new one is fetched."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from src.services.agents import adk_tools
from src.services.agents.adk_tools import ADKToolRegistry, _unpack_cached_mcp_tools


def _record(name: str) -> dict:
    return {"server_name": "server", "tool_name": name, "sanitized_tool_name": name, "description": name}


def _mcp_tool(name: str):
    return SimpleNamespace(name=name, description=name, inputSchema={}, annotations=None)


async def _load(*, cached=None, discovered=None, shared_state=None):
    client = SimpleNamespace(
        config_revision="rev1",
        _client=None,
        connect=AsyncMock(),
        discover_tools=AsyncMock(return_value=discovered or []),
    )
    manager = SimpleNamespace(get_agent_client=AsyncMock(return_value=client))
    cache = SimpleNamespace(get_mcp_tools=AsyncMock(return_value=cached), set_mcp_tools=AsyncMock())
    association = SimpleNamespace(mcp_server=SimpleNamespace(status="ACTIVE", name="server"), mcp_config={})
    db = AsyncMock()
    db.execute.return_value = MagicMock(scalars=lambda: MagicMock(all=lambda: [association]))
    registry = ADKToolRegistry()
    refresh = MagicMock()
    with (
        patch("src.services.mcp.mcp_client_manager", manager),
        patch("src.services.cache.get_agent_cache", return_value=cache),
        patch.object(adk_tools, "_refresh_mcp_tool_list_in_background", refresh),
    ):
        names = await registry.load_agent_mcp_tools(str(uuid4()), db, shared_state=shared_state)
        await asyncio.sleep(0)  # let a background connection start
    return SimpleNamespace(names=names, client=client, manager=manager, cache=cache, refresh=refresh)


async def test_a_cached_tool_list_is_used_without_asking_the_server():
    run = await _load(cached={"fetched_at": time.time(), "tools": [_record("get_trip")]})

    assert run.names == ["get_trip"]
    assert run.manager.get_agent_client.await_args.kwargs["connect"] is False
    run.client.discover_tools.assert_not_awaited()
    run.refresh.assert_not_called()


async def test_an_old_tool_list_is_still_used_while_a_new_one_is_fetched():
    old = time.time() - adk_tools.MCP_TOOL_LIST_FRESH_SECONDS - 1
    run = await _load(cached={"fetched_at": old, "tools": [_record("get_trip")]})

    assert run.names == ["get_trip"]  # the reply does not wait for the server
    run.client.discover_tools.assert_not_awaited()
    run.refresh.assert_called_once()
    assert run.refresh.call_args.args[2] == "rev1"


async def test_without_a_cached_list_the_server_is_asked_and_the_answer_is_kept_for_a_day():
    run = await _load(discovered=[_mcp_tool("get_trip")])

    assert run.names == ["get_trip"]
    stored = run.cache.set_mcp_tools.await_args
    assert [r["tool_name"] for r in stored.args[1]["tools"]] == ["get_trip"]
    assert abs(stored.args[1]["fetched_at"] - time.time()) < 5
    assert stored.kwargs["ttl"] == adk_tools.MCP_TOOL_LIST_KEEP_SECONDS


async def test_the_shared_connection_is_opened_in_the_background_when_tool_calls_will_use_it():
    run = await _load(cached={"fetched_at": time.time(), "tools": [_record("get_trip")]})
    run.client.connect.assert_awaited_once()


async def test_a_signed_in_users_reply_does_not_open_the_shared_connection():
    """Their tool calls go out on a connection of their own, with their token."""
    run = await _load(
        cached={"fetched_at": time.time(), "tools": [_record("get_trip")]}, shared_state={"mcp_user_token": "jwt"}
    )
    run.client.connect.assert_not_awaited()


def test_cache_entries_written_before_the_fetch_time_was_stored_are_read_as_fresh():
    tools, fetched_at = _unpack_cached_mcp_tools([_record("get_trip")])
    assert [t["tool_name"] for t in tools] == ["get_trip"] and time.time() - fetched_at < 5
    assert _unpack_cached_mcp_tools(None) == (None, 0.0)
    assert _unpack_cached_mcp_tools({"tools": [], "fetched_at": 12.0}) == ([], 12.0)


async def test_only_one_background_fetch_runs_per_tool_list():
    started = []

    async def never_finishes(**_):
        started.append(1)
        await asyncio.sleep(60)

    manager = SimpleNamespace(get_agent_client=never_finishes)
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=AsyncMock())
    session.__aexit__ = AsyncMock(return_value=False)
    with (
        patch("src.services.mcp.mcp_client_manager", manager),
        patch("src.core.database.get_async_session_factory", return_value=lambda: session),
    ):
        agent = uuid4()
        adk_tools._refresh_mcp_tool_list_in_background(agent, "list-1", "rev1")
        adk_tools._refresh_mcp_tool_list_in_background(agent, "list-1", "rev1")
        await asyncio.sleep(0.01)
        assert started == [1]
        task = adk_tools._mcp_tool_list_refreshes["list-1"]
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert "list-1" not in adk_tools._mcp_tool_list_refreshes


async def test_custom_tools_use_the_tool_rows_the_chat_already_read():
    """The chat reads the agent's enabled tools once; the custom-tool loader must not read them again."""
    db = AsyncMock()
    built_in = SimpleNamespace(enabled=True, custom_tool_id=None)

    await ADKToolRegistry().load_agent_custom_tools(str(uuid4()), db, agent_tools=[built_in])

    db.execute.assert_not_awaited()


async def test_custom_tools_are_read_when_the_caller_has_no_rows():
    db = AsyncMock()
    db.execute.return_value = MagicMock(scalars=lambda: MagicMock(all=lambda: []))

    await ADKToolRegistry().load_agent_custom_tools(str(uuid4()), db)

    db.execute.assert_awaited_once()
