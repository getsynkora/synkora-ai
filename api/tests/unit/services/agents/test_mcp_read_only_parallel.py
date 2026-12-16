"""Read-only MCP tools called in one model turn run side by side; anything that writes keeps its order."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.services.agents.adk_tools import ADKToolRegistry, is_action_tool
from src.services.agents.config import AgenticConfig
from src.services.agents.function_calling import FunctionCallingHandler, ToolExecutionResult
from src.services.agents.runtime_context import RuntimeContext


def _record(name: str, **extra) -> dict:
    return {
        "server_name": "server",
        "tool_name": name,
        "sanitized_tool_name": name,
        "description": name,
        "input_schema": {},
        **extra,
    }


async def _load(registry: ADKToolRegistry, *, cached=None, discovered=None) -> dict:
    """Load an agent's MCP tools from the cached tool list, or from a server's own tool list."""
    client = SimpleNamespace(config_revision="rev1", discover_tools=AsyncMock(return_value=discovered or []))
    manager = SimpleNamespace(get_agent_client=AsyncMock(return_value=client))
    cache = SimpleNamespace(get_mcp_tools=AsyncMock(return_value=cached), set_mcp_tools=AsyncMock())
    association = SimpleNamespace(mcp_server=SimpleNamespace(status="ACTIVE", name="server"), mcp_config={})
    db = AsyncMock()
    db.execute.return_value = MagicMock(scalars=lambda: MagicMock(all=lambda: [association]))

    @asynccontextmanager
    async def session():
        yield AsyncMock()

    with (
        patch("src.services.mcp.mcp_client_manager", manager),
        patch("src.services.cache.get_agent_cache", return_value=cache),
        patch("src.core.database.get_async_session_factory", return_value=session),
    ):
        await registry.load_agent_mcp_tools(str(uuid4()), db)
    return {"cache": cache}


def _mcp_tool(name: str, read_only):
    annotations = None if read_only is None else SimpleNamespace(readOnlyHint=read_only)
    return SimpleNamespace(name=name, description=name, inputSchema={}, annotations=annotations)


@pytest.mark.asyncio
async def test_a_tool_the_server_marks_read_only_may_run_alongside_others():
    registry = ADKToolRegistry()
    loaded = await _load(
        registry,
        discovered=[_mcp_tool("get_trip", True), _mcp_tool("book_trip", False), _mcp_tool("unmarked", None)],
    )

    assert registry.get_tool("get_trip")["parallel_safe"] is True
    assert registry.get_tool("book_trip")["parallel_safe"] is False
    assert registry.get_tool("unmarked")["parallel_safe"] is False
    # The mark is kept with the cached tool list, so later messages know it without asking the server
    cached = {r["tool_name"]: r["read_only"] for r in loaded["cache"].set_mcp_tools.await_args.args[1]["tools"]}
    assert cached == {"get_trip": True, "book_trip": False, "unmarked": False}


@pytest.mark.asyncio
async def test_the_mark_is_read_back_from_the_cached_tool_list():
    registry = ADKToolRegistry()
    await _load(registry, cached=[_record("get_trip", read_only=True), _record("old_entry")])

    assert registry.get_tool("get_trip")["parallel_safe"] is True
    assert registry.get_tool("old_entry")["parallel_safe"] is False  # cached before the mark existed


def test_the_mark_does_not_change_who_must_approve_a_tool():
    # Approval follows the tool's category and name, never the server's read-only statement
    assert is_action_tool("delete_account", {"tool_category": None, "parallel_safe": True}) is True


def _handler(registry: ADKToolRegistry, names: list[str]) -> FunctionCallingHandler:
    context = RuntimeContext(uuid4(), uuid4(), None, tool_registry=registry)
    return FunctionCallingHandler(
        MagicMock(provider="openai"),
        tools=names,
        runtime_context=context,
        langfuse_service=MagicMock(),
        agentic_config=AgenticConfig(),
    )


async def _run(registry: ADKToolRegistry, names: list[str]) -> tuple[int, list[str]]:
    """Run one call to each tool; return how many ran at the same time and the order they started in."""
    handler = _handler(registry, names)
    active = peak = 0
    started: list[str] = []

    async def execute(name, _args, _trace):
        nonlocal active, peak
        started.append(name)
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        return ToolExecutionResult(name, name, True)

    handler._execute_single_tool_with_retry = execute
    results = await handler._execute_functions([{"name": n, "arguments": {}} for n in names])
    assert [r.result for r in results] == names  # results always match the order of the calls
    return peak, started


@pytest.mark.asyncio
async def test_read_only_mcp_tools_in_one_turn_run_side_by_side():
    registry = ADKToolRegistry()
    for name in ("get_trip", "get_account", "list_orders"):
        registry.register_tool(name, "", {}, AsyncMock(), parallel_safe=True)

    peak, _ = await _run(registry, ["get_trip", "get_account", "list_orders"])
    assert peak == 3


@pytest.mark.asyncio
async def test_one_writing_tool_in_the_turn_keeps_every_call_in_order():
    registry = ADKToolRegistry()
    registry.register_tool("get_trip", "", {}, AsyncMock(), parallel_safe=True)
    registry.register_tool("book_trip", "", {}, AsyncMock())
    registry.register_tool("get_account", "", {}, AsyncMock(), parallel_safe=True)

    peak, started = await _run(registry, ["get_trip", "book_trip", "get_account"])
    assert peak == 1
    assert started == ["get_trip", "book_trip", "get_account"]
