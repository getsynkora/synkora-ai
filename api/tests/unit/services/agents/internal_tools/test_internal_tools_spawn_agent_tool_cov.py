"""Coverage tests for spawn_agent_tool.py."""

import json
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from src.services.agents.internal_tools import spawn_agent_tool as sat

MOD = "src.services.agents.internal_tools.spawn_agent_tool"


def _sse(payload):
    return f"data: {json.dumps(payload)}\n\n"


class TestResolveTargetAgent:
    async def test_no_db_or_name_falls_back(self):
        assert await sat._resolve_target_agent(str(uuid4()), None, str(uuid4()), MagicMock()) == (None, True)
        assert await sat._resolve_target_agent(str(uuid4()), "x", str(uuid4()), None) == (None, True)

    async def test_registered_sub_agent_uses_slug(self):
        rel = MagicMock(sub_agent_id=uuid4())
        exec_result = MagicMock()
        exec_result.scalar_one_or_none.return_value = rel
        db = MagicMock()
        db.execute = AsyncMock(return_value=exec_result)
        db.get = AsyncMock(return_value=MagicMock(slug="researcher", agent_name="Researcher"))
        assert await sat._resolve_target_agent(str(uuid4()), "Researcher", str(uuid4()), db) == ("researcher", False)
        assert db.get.await_args.args[1] == rel.sub_agent_id

    async def test_sub_agent_without_slug_uses_name(self):
        exec_result = MagicMock()
        exec_result.scalar_one_or_none.return_value = MagicMock(sub_agent_id=uuid4())
        db = MagicMock()
        db.execute = AsyncMock(return_value=exec_result)
        db.get = AsyncMock(return_value=MagicMock(slug=None, agent_name="Researcher"))
        assert await sat._resolve_target_agent(str(uuid4()), "Researcher", str(uuid4()), db) == ("Researcher", False)

    async def test_no_match_falls_back(self):
        exec_result = MagicMock()
        exec_result.scalar_one_or_none.return_value = None
        db = MagicMock()
        db.execute = AsyncMock(return_value=exec_result)
        assert await sat._resolve_target_agent(str(uuid4()), "nope", str(uuid4()), db) == (None, True)

    async def test_lookup_error_falls_back(self):
        db = MagicMock()
        db.execute = AsyncMock(side_effect=RuntimeError("db down"))
        assert await sat._resolve_target_agent(str(uuid4()), "x", str(uuid4()), db) == (None, True)

    async def test_invalid_uuid_falls_back(self):
        db = MagicMock()
        db.execute = AsyncMock()
        assert await sat._resolve_target_agent("not-a-uuid", "x", str(uuid4()), db) == (None, True)
        db.execute.assert_not_awaited()


class TestSpawnAndCheck:
    async def test_spawn_error_is_reported(self):
        with patch(f"{MOD}._execute_sub_agent", AsyncMock(side_effect=RuntimeError("kaboom"))):
            result = await sat.internal_spawn_agent(
                "do it", tenant_id="t1", parent_agent_id="a1", parent_agent_name="parent"
            )
        assert result == {"success": False, "error": "kaboom"}

    async def test_spawn_routes_to_registered_sub_agent(self):
        with (
            patch(f"{MOD}._resolve_target_agent", AsyncMock(return_value=("sub", False))),
            patch(f"{MOD}._execute_sub_agent", AsyncMock(return_value="done")) as execute,
        ):
            result = await sat.internal_spawn_agent("do it", agent_name="sub", tenant_id="t1", parent_agent_id="a1")
        assert result == {"success": True, "result": "done"}
        assert execute.await_args.kwargs["target_agent_name"] == "sub"
        assert execute.await_args.kwargs["use_worker_prompt"] is False

    async def _check(self, async_result, stored=b"t1"):
        redis = MagicMock()
        redis.get = AsyncMock(return_value=stored)
        with (
            patch("src.config.redis.get_redis_async", return_value=redis),
            patch("celery.result.AsyncResult", return_value=async_result),
        ):
            return await sat.internal_check_task("task-1", tenant_id="t1")

    async def test_check_task_success_dict_with_error(self):
        ar = MagicMock(state="SUCCESS", result={"success": False, "result": None, "error": "agent failed"})
        ar.successful.return_value = True
        result = await self._check(ar)
        assert result["status"] == "completed"
        assert result["result"] is None
        assert result["error"] == "agent failed"

    async def test_check_task_success_non_dict(self):
        ar = MagicMock(state="SUCCESS", result="plain text")
        ar.successful.return_value = True
        result = await self._check(ar)
        assert result["result"] == "plain text"
        assert "error" not in result

    async def test_check_task_failed_without_result(self):
        ar = MagicMock(state="FAILURE", result=None)
        ar.successful.return_value = False
        ar.failed.return_value = True
        result = await self._check(ar)
        assert result["status"] == "failed"
        assert result["error"] == "Task failed"

    async def test_check_task_other_tenant_not_found(self):
        result = await self._check(MagicMock(), stored=b"other")
        assert result == {"error": "Task not found", "status": "not_found", "success": False}

    async def test_check_task_requires_tenant(self):
        result = await sat.internal_check_task("task-1", tenant_id=None)
        assert result == {"error": "Task not found", "status": "not_found", "success": False}

    async def test_check_task_fails_closed_on_redis_error(self):
        with patch("src.config.redis.get_redis_async", side_effect=RuntimeError("redis down")):
            result = await sat.internal_check_task("task-1", tenant_id="t1")
        assert result == {"success": False, "status": "unknown", "error": "Task ownership could not be verified"}

    async def test_check_task_unexpected_error(self):
        redis = MagicMock()
        redis.get = AsyncMock(return_value="t1")
        with (
            patch("src.config.redis.get_redis_async", return_value=redis),
            patch("celery.result.AsyncResult", side_effect=RuntimeError("backend gone")),
        ):
            result = await sat.internal_check_task("task-1", tenant_id="t1")
        assert result == {"success": False, "error": "backend gone"}


class TestExecuteSubAgent:
    async def _run(self, events, **kwargs):
        captured = {}

        async def fake_stream(**stream_kwargs):
            captured.update(stream_kwargs)
            for event in events:
                yield event

        stream_service = MagicMock()
        stream_service.stream_agent_response = fake_stream
        with (
            patch("src.services.agents.agent_manager.AgentManager"),
            patch("src.services.agents.agent_loader_service.AgentLoaderService"),
            patch("src.services.agents.chat_service.ChatService"),
            patch("src.services.agents.chat_stream_service.ChatStreamService", return_value=stream_service),
        ):
            result = await sat._execute_sub_agent(**kwargs)
        return result, captured

    async def test_requires_target_agent_name(self):
        result = await sat._execute_sub_agent("task", None, True)
        assert result == "Error: target_agent_name is required for sub-agent execution."

    async def test_joins_chunks_and_applies_worker_prompt(self):
        events = [
            _sse({"type": "chunk", "content": "Hello "}),
            _sse({"type": "chunk", "content": ""}),
            "event: ping\n\n",
            "data: {not json",
            _sse({"type": "chunk", "content": "world"}),
            _sse({"type": "done"}),
        ]
        result, captured = await self._run(
            events, task_description="x" * 5000, target_agent_name="parent", use_worker_prompt=True, tenant_id="t1"
        )
        assert result == "Hello world"
        assert captured["agent_name"] == "parent"
        assert captured["tenant_id"] == "t1"
        assert captured["override_system_prompt"] == sat._WORKER_SYSTEM_PROMPT
        assert captured["override_agentic_config"] == {"parallel_tools": True}
        assert "x" * 4000 in captured["message"]
        assert "x" * 4001 not in captured["message"]

    async def test_registered_sub_agent_keeps_own_prompt_and_reports_errors(self):
        events = [_sse({"type": "error", "error": "rate limited"}), _sse({"type": "error"})]
        result, captured = await self._run(
            events, task_description="task", target_agent_name="sub", use_worker_prompt=False
        )
        assert result == "Sub-agent encountered errors: rate limited; Unknown error"
        assert "override_system_prompt" not in captured

    async def test_no_output(self):
        result, _ = await self._run([], task_description="task", target_agent_name="sub", use_worker_prompt=False)
        assert result == "Sub-agent completed but returned no response."
