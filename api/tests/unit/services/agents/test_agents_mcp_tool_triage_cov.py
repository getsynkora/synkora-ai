"""Additional coverage for MCP tool triage fail-open paths."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from src.services.agents import mcp_tool_triage
from src.services.agents.mcp_tool_triage import _build_state, filter_mcp_tools


def _registry():
    registry = MagicMock()
    registry.get_tool.side_effect = lambda name: {"description": f"desc of {name}"}
    return registry


class TestBuildState:
    def test_history_is_summarised_from_last_five_truncated_messages(self):
        history = [{"role": "user", "content": f"m{i}"} for i in range(7)]
        history.append({"content": "x" * 300})

        state = _build_state("q" * 900, SimpleNamespace(description=None), history)

        parts = state["recent_history"].split(" | ")
        assert parts[:4] == ["user: m3", "user: m4", "user: m5", "user: m6"]
        assert parts[4] == "?: " + "x" * 100
        assert state["agent_purpose"] == "General purpose agent"
        assert state["query"] == "q" * mcp_tool_triage._MAX_QUERY_CHARS

    def test_no_history_gives_empty_summary(self):
        state = _build_state("hello", SimpleNamespace(description="Support bot"), None)
        assert state == {"agent_purpose": "Support bot", "query": "hello", "recent_history": ""}


class TestFilterFailOpen:
    async def _run(self, client, **kwargs):
        return await filter_mcp_tools(
            client=client,
            tool_names=["mcp_a", "mcp_b"],
            registry=_registry(),
            query="do something",
            agent=SimpleNamespace(description="agent"),
            **kwargs,
        )

    async def test_no_questions_built_returns_all_tools(self, monkeypatch):
        monkeypatch.setattr(mcp_tool_triage, "_build_questions", lambda names, registry: {})
        client = MagicMock()
        client.evaluate = AsyncMock()

        assert await self._run(client) == ["mcp_a", "mcp_b"]
        client.evaluate.assert_not_awaited()

    async def test_client_exception_returns_all_tools(self):
        client = MagicMock()
        client.evaluate = AsyncMock(side_effect=RuntimeError("upstream 500"))

        assert await self._run(client) == ["mcp_a", "mcp_b"]
        client.evaluate.assert_awaited_once()

    async def test_timeout_returns_all_tools(self):
        client = MagicMock()
        client.evaluate = AsyncMock(side_effect=TimeoutError())

        assert await self._run(client) == ["mcp_a", "mcp_b"]

    async def test_questions_sent_to_client_describe_each_tool(self):
        client = MagicMock()
        client.evaluate = AsyncMock(return_value={"answers": {"tool_mcp_a": {"answer": "YES"}, "tool_mcp_b": "no"}})

        assert await self._run(client, history=[{"role": "user", "content": "hi"}]) == ["mcp_a"]

        sent = client.evaluate.await_args.kwargs
        assert set(sent["questions"]) == {"tool_mcp_a", "tool_mcp_b"}
        assert "desc of mcp_a" in sent["questions"]["tool_mcp_a"]["question"]
        assert sent["state"]["recent_history"] == "user: hi"
