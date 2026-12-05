"""Unit tests for the video generation tool."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from src.models.video_generation_job import VideoJobStatus
from src.services.agents.internal_tools import video_generate_tool as mod


def _ctx(apps=()):
    db = MagicMock()
    results = []
    for app in apps:
        res = MagicMock()
        res.scalar_one_or_none.return_value = app
        results.append(res)
    db.execute = AsyncMock(side_effect=results)
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    return SimpleNamespace(
        db_session=db,
        tenant_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        conversation_id=uuid.uuid4(),
    )


class TestGenerateVideo:
    async def test_no_runtime_context(self):
        assert await mod.internal_generate_video("p") == {"success": False, "error": "No runtime context available"}

    async def test_requires_conversation(self):
        ctx = _ctx()
        ctx.conversation_id = None
        result = await mod.internal_generate_video("p", config={"_runtime_context": ctx})
        assert result == {"success": False, "error": "Video generation requires an active conversation"}

    async def test_unknown_provider(self):
        result = await mod.internal_generate_video("p", provider="sora", config={"_runtime_context": _ctx()})
        assert result == {"success": False, "error": "Unknown provider 'sora'. Supported: kling, minimax_video"}

    async def test_missing_credentials(self):
        ctx = _ctx()
        with (
            patch.object(mod, "_resolve_credentials", AsyncMock(return_value=None)) as resolve,
            patch.object(mod, "_create_job", AsyncMock()) as create,
        ):
            result = await mod.internal_generate_video("p", provider="minimax_video", config={"_runtime_context": ctx})

        resolve.assert_awaited_once_with("minimax_video", ctx)
        create.assert_not_awaited()
        assert result["success"] is False
        assert "No active Minimax Video integration found" in result["error"]
        assert "provider 'minimax_video'" in result["error"]

    async def test_success_clamps_duration_and_dispatches(self):
        ctx = _ctx()
        job = SimpleNamespace(id=uuid.uuid4())
        with (
            patch.object(mod, "_resolve_credentials", AsyncMock(return_value={"found": True})),
            patch.object(mod, "_create_job", AsyncMock(return_value=job)) as create,
            patch("src.tasks.video_tasks.run_video_job") as task,
        ):
            result = await mod.internal_generate_video("a cat", duration=99, config={"_runtime_context": ctx})

        create.assert_awaited_once_with("a cat", "kling", 10, ctx)
        task.delay.assert_called_once_with(str(job.id))
        assert result["success"] is True
        assert result["job_id"] == str(job.id)
        assert "Kling AI" in result["message"]

    async def test_duration_lower_bound(self):
        ctx = _ctx()
        job = SimpleNamespace(id=uuid.uuid4())
        with (
            patch.object(mod, "_resolve_credentials", AsyncMock(return_value={"found": True})),
            patch.object(mod, "_create_job", AsyncMock(return_value=job)) as create,
            patch("src.tasks.video_tasks.run_video_job"),
        ):
            await mod.internal_generate_video("a cat", duration=-3, config={"_runtime_context": ctx})

        assert create.await_args.args[2] == 1


class TestResolveCredentials:
    async def test_tenant_app_found(self):
        ctx = _ctx([SimpleNamespace(api_token="tok")])
        assert await mod._resolve_credentials("kling", ctx) == {"found": True}
        assert ctx.db_session.execute.await_count == 1

    async def test_falls_back_to_platform_app(self):
        ctx = _ctx([None, SimpleNamespace(api_token="tok")])
        assert await mod._resolve_credentials("kling", ctx) == {"found": True}
        assert ctx.db_session.execute.await_count == 2

    async def test_app_without_token_is_ignored(self):
        ctx = _ctx([SimpleNamespace(api_token=None), None])
        assert await mod._resolve_credentials("kling", ctx) is None
        assert ctx.db_session.execute.await_count == 2


class TestCreateJob:
    async def test_creates_and_persists_pending_job(self):
        ctx = _ctx()
        job = await mod._create_job("a dog", "kling", 7, ctx)

        assert job.prompt == "a dog"
        assert job.provider == "kling"
        assert job.duration == 7
        assert job.status == VideoJobStatus.PENDING
        assert job.tenant_id == ctx.tenant_id
        assert job.agent_id == ctx.agent_id
        assert job.conversation_id == ctx.conversation_id
        ctx.db_session.add.assert_called_once_with(job)
        ctx.db_session.commit.assert_awaited_once()
        ctx.db_session.refresh.assert_awaited_once_with(job)
