"""Coverage tests for tool_discovery_tools.py (JEV discovery path and edge cases)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from src.services.agents.internal_tools import tool_discovery_tools as tdt

JEV = "src.services.agents.tool_registrations.tool_discovery_registry.jev_discover_tools"

TOOLS = [
    {"name": "internal_slack_send_message", "description": "Send a message to Slack " + "x" * 300},
    {"name": "internal_search_available_tools", "description": "Discovery tool"},
    {"name": "internal_get_weather", "description": None},
]


class TestJevDiscovery:
    async def test_uses_jev_client_from_shared_state(self):
        ctx = SimpleNamespace(all_available_tools=TOOLS, shared_state={"_jev_client": "jev"})
        with patch(JEV, AsyncMock(return_value=[TOOLS[0], TOOLS[2]])) as discover:
            result = await tdt.internal_search_available_tools("send slack", runtime_context=ctx)
        assert result["success"] is True
        assert result["count"] == 2
        assert result["tools"][0]["name"] == "internal_slack_send_message"
        assert len(result["tools"][0]["description"]) == 200
        assert result["tools"][0]["relevance"] == 1.0
        assert result["tools"][1]["description"] == ""
        kwargs = discover.await_args.kwargs
        assert kwargs["typesafe_client"] == "jev"
        assert [t["name"] for t in kwargs["candidate_tools"]] == ["internal_slack_send_message", "internal_get_weather"]

    async def test_jev_client_from_config_and_overflow_respects_limit(self):
        many = [{"name": f"internal_tool_{i}", "description": "d"} for i in range(55)]
        config = {"_all_available_tools": many, "_jev_client": "jev"}
        with patch(JEV, AsyncMock(return_value=[many[3]])) as discover:
            result = await tdt.internal_search_available_tools("anything", limit=3, config=config)
        assert len(discover.await_args.kwargs["candidate_tools"]) == 50
        assert [t["name"] for t in result["tools"]] == ["internal_tool_3", "internal_tool_50", "internal_tool_51"]

    async def test_jev_no_results(self):
        config = {"_all_available_tools": TOOLS, "_jev_client": "jev"}
        with patch(JEV, AsyncMock(return_value=[])):
            result = await tdt.internal_search_available_tools("nothing", config=config)
        assert result == {"success": True, "message": "No tools found matching 'nothing'.", "tools": [], "count": 0}

    async def test_jev_failure_is_reported(self):
        config = {"_all_available_tools": TOOLS, "_jev_client": "jev"}
        with patch(JEV, AsyncMock(side_effect=RuntimeError("jev down"))):
            result = await tdt.internal_search_available_tools("x", config=config)
        assert result == {"success": False, "error": "jev down"}


class TestListCategories:
    async def test_reads_tools_from_config_and_handles_generic_prefix(self):
        config = {
            "_all_available_tools": [
                {"name": "internal_get_weather"},
                {"name": "internal_list"},
                {"name": "internal_slack_send"},
            ]
        }
        result = await tdt.internal_list_tool_categories(config=config)
        assert result["success"] is True
        assert result["total_tools"] == 3
        assert [c["category"] for c in result["categories"]] == ["general", "slack", "weather"]

    async def test_no_registry(self):
        assert await tdt.internal_list_tool_categories() == {"success": False, "error": "No tool registry available."}

    async def test_malformed_tool_entry_reports_error(self):
        result = await tdt.internal_list_tool_categories(config={"_all_available_tools": ["not-a-dict"]})
        assert result["success"] is False
        assert "get" in result["error"]
