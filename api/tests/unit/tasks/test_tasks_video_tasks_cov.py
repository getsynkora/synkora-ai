"""Coverage tests for src/tasks/video_tasks.py (all I/O mocked)."""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.video_generation_job import VideoJobStatus
from src.tasks import video_tasks


def _session_factory(session):
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=session)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=ctx)


def _scalar(value):
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    return res


@pytest.fixture
def adb():
    session = MagicMock()
    session.execute = AsyncMock()
    session.commit = AsyncMock()
    with patch("src.core.database.create_celery_async_session", return_value=_session_factory(session)):
        yield session


@pytest.fixture(autouse=True)
def fast_polling(monkeypatch):
    monkeypatch.setattr(video_tasks, "_POLL_INTERVAL", 0)
    monkeypatch.setattr(video_tasks, "_MAX_POLLS", 2)


def _job(provider="kling"):
    job = MagicMock()
    job.id = uuid.uuid4()
    job.tenant_id = uuid.uuid4()
    job.conversation_id = uuid.uuid4()
    job.provider = provider
    job.prompt = "a cat"
    job.duration = 5
    job.status = VideoJobStatus.PENDING
    job.video_url = None
    job.error = None
    return job


def test_load_job_queries_first():
    db = MagicMock()
    sentinel = object()
    db.query.return_value.filter.return_value.first.return_value = sentinel
    assert video_tasks._load_job("jid", db) is sentinel
    db.query.assert_called_once_with(video_tasks.VideoGenerationJob)


class TestGetCredentials:
    async def test_tenant_app_with_config(self, adb):
        app = MagicMock(api_token="enc", config={"secret_key": "sk", "n": 3})
        adb.execute.return_value = _scalar(app)
        with patch("src.services.agents.security.decrypt_value", return_value="plain") as dec:
            creds = await video_tasks._get_credentials("kling", uuid.uuid4())
        assert creds == {"api_token": "plain", "secret_key": "sk", "n": "3"}
        dec.assert_called_once_with("enc")
        assert adb.execute.await_count == 1

    async def test_falls_back_to_platform_app_without_config(self, adb):
        app = MagicMock(api_token="enc", config=None)
        adb.execute.side_effect = [_scalar(None), _scalar(app)]
        with patch("src.services.agents.security.decrypt_value", return_value="plain"):
            creds = await video_tasks._get_credentials("kling", uuid.uuid4())
        assert creds == {"api_token": "plain"}
        assert adb.execute.await_count == 2

    async def test_none_when_no_app_or_no_token(self, adb):
        adb.execute.side_effect = [_scalar(MagicMock(api_token=None)), _scalar(None)]
        with patch("src.services.agents.security.decrypt_value") as dec:
            assert await video_tasks._get_credentials("kling", uuid.uuid4()) is None
        dec.assert_not_called()


class TestRunKling:
    CREDS = {"api_token": "ak", "secret_key": "sk"}

    async def _run(self, poll_results):
        job = _job()
        with (
            patch("src.services.video.kling_client.submit_text_to_video", AsyncMock(return_value="t1")) as submit,
            patch("src.services.video.kling_client.poll_task", AsyncMock(side_effect=poll_results)) as poll,
            patch.object(video_tasks, "_update_external_task_id", AsyncMock()) as upd,
        ):
            try:
                return await video_tasks._run_kling(job, self.CREDS)
            finally:
                submit.assert_awaited_once_with(prompt="a cat", duration=5, access_key="ak", secret_key="sk")
                upd.assert_awaited_once_with(str(job.id), "t1")
                poll.assert_awaited_with("t1", "ak", "sk")

    async def test_success_after_processing(self):
        url = await self._run([{"status": "processing"}, {"status": "succeed", "video_url": "http://v"}])
        assert url == "http://v"

    async def test_success_without_url(self):
        with pytest.raises(ValueError, match="no video URL"):
            await self._run([{"status": "succeed"}])

    async def test_failed(self):
        with pytest.raises(ValueError, match="Kling task failed"):
            await self._run([{"status": "failed", "raw": {"e": 1}}])

    async def test_timeout(self):
        with pytest.raises(TimeoutError, match="Kling"):
            await self._run([{"status": "processing"}, {"status": "processing"}])


class TestRunMinimax:
    CREDS = {"api_token": "key", "group_id": "g1"}

    async def _run(self, poll_results):
        job = _job("minimax_video")
        with (
            patch("src.services.video.minimax_client.submit_text_to_video", AsyncMock(return_value="t2")) as submit,
            patch("src.services.video.minimax_client.poll_task", AsyncMock(side_effect=poll_results)) as poll,
            patch.object(video_tasks, "_update_external_task_id", AsyncMock()) as upd,
        ):
            try:
                return await video_tasks._run_minimax(job, self.CREDS)
            finally:
                submit.assert_awaited_once_with(prompt="a cat", duration=5, group_id="g1", api_key="key")
                upd.assert_awaited_once_with(str(job.id), "t2")
                poll.assert_awaited_with("t2", "g1", "key")

    async def test_success_after_processing(self):
        url = await self._run([{"status": "Processing"}, {"status": "Success", "video_url": "http://m"}])
        assert url == "http://m"

    async def test_success_without_url(self):
        with pytest.raises(ValueError, match="no video URL"):
            await self._run([{"status": "Success"}])

    async def test_failed(self):
        with pytest.raises(ValueError, match="Minimax task failed"):
            await self._run([{"status": "Fail"}])

    async def test_timeout(self):
        with pytest.raises(TimeoutError, match="Minimax"):
            await self._run([{"status": "Processing"}, {"status": "Processing"}])


class TestUpdateExternalTaskId:
    async def test_sets_id_and_commits(self, adb):
        job = MagicMock()
        adb.execute.return_value = _scalar(job)
        await video_tasks._update_external_task_id(str(uuid.uuid4()), "ext-1")
        assert job.external_task_id == "ext-1"
        adb.commit.assert_awaited_once()

    async def test_missing_job_does_not_commit(self, adb):
        adb.execute.return_value = _scalar(None)
        await video_tasks._update_external_task_id(str(uuid.uuid4()), "ext-1")
        adb.commit.assert_not_awaited()


class TestUploadToS3:
    def _client(self, resp):
        client = MagicMock()
        client.get = AsyncMock(return_value=resp)
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=client)
        ctx.__aexit__ = AsyncMock(return_value=False)
        return ctx, client

    async def test_uploads_and_returns_presigned_url(self):
        resp = MagicMock(content=b"mp4")
        ctx, client = self._client(resp)
        s3 = MagicMock()
        s3.generate_presigned_url.return_value = "https://signed"
        with (
            patch("httpx.AsyncClient", return_value=ctx),
            patch("src.services.storage.s3_storage.get_s3_storage", return_value=s3),
        ):
            url = await video_tasks._upload_to_s3("http://provider/v.mp4", "tenant-1")

        assert url == "https://signed"
        client.get.assert_awaited_once_with("http://provider/v.mp4", follow_redirects=True)
        upload = s3.upload_file.call_args.kwargs
        assert upload["file_content"] == b"mp4"
        assert upload["content_type"] == "video/mp4"
        assert upload["key"].startswith("generated-videos/tenant-1/")
        assert upload["key"].endswith(".mp4")
        s3.generate_presigned_url.assert_called_once_with(key=upload["key"], expiration=86400 * 7)

    async def test_failure_returns_provider_url(self):
        resp = MagicMock()
        resp.raise_for_status.side_effect = RuntimeError("404")
        ctx, _ = self._client(resp)
        with patch("httpx.AsyncClient", return_value=ctx):
            url = await video_tasks._upload_to_s3("http://provider/v.mp4", "tenant-1")
        assert url == "http://provider/v.mp4"


async def test_save_result_as_message(adb):
    job = _job()
    with patch("src.services.agents.chat_service.ChatService.save_assistant_message", AsyncMock()) as save:
        await video_tasks._save_result_as_message(job, "hello")
    save.assert_awaited_once_with(conversation_id=job.conversation_id, content="hello", db=adb)


class TestNotifyConversation:
    async def test_sends_event(self):
        job = _job()
        job.status = VideoJobStatus.COMPLETED
        job.video_url = "http://v"
        with patch("src.core.websocket.connection_manager.send_to_room", AsyncMock()) as send:
            await video_tasks._notify_conversation(job)
        room, payload = send.await_args.args
        assert room == f"conversation:{job.conversation_id}"
        assert payload == {
            "type": "video_job_completed",
            "data": {
                "job_id": str(job.id),
                "conversation_id": str(job.conversation_id),
                "status": "completed",
                "video_url": "http://v",
            },
        }

    async def test_send_failure_is_swallowed(self):
        job = _job()
        with patch("src.core.websocket.connection_manager.send_to_room", AsyncMock(side_effect=RuntimeError)) as send:
            assert await video_tasks._notify_conversation(job) is None
        send.assert_awaited_once()


class TestRunVideoJob:
    @pytest.fixture
    def db(self):
        session = MagicMock()
        with patch.object(video_tasks, "get_db", return_value=iter([session])):
            yield session

    @pytest.fixture
    def helpers(self):
        with (
            patch.object(video_tasks, "_get_credentials", AsyncMock(return_value={"api_token": "k"})) as creds,
            patch.object(video_tasks, "_run_kling", AsyncMock(return_value="http://raw-k")) as kling,
            patch.object(video_tasks, "_run_minimax", AsyncMock(return_value="http://raw-m")) as minimax,
            patch.object(video_tasks, "_upload_to_s3", AsyncMock(return_value="http://s3")) as upload,
            patch.object(video_tasks, "_save_result_as_message", AsyncMock()) as save,
            patch.object(video_tasks, "_notify_conversation", AsyncMock()) as notify,
        ):
            yield MagicMock(creds=creds, kling=kling, minimax=minimax, upload=upload, save=save, notify=notify)

    def test_job_not_found(self, db):
        with patch.object(video_tasks, "_load_job", return_value=None):
            result = video_tasks.run_video_job("missing")
        assert result == {"status": "error", "reason": "job not found"}
        db.close.assert_called_once()
        db.commit.assert_not_called()

    def test_kling_success(self, db, helpers):
        job = _job("kling")
        with patch.object(video_tasks, "_load_job", return_value=job):
            result = video_tasks.run_video_job("jid")

        assert result == {"status": "completed", "job_id": "jid"}
        assert job.video_url == "http://s3"
        assert job.started_at is not None
        assert job.completed_at is not None
        helpers.kling.assert_awaited_once()
        helpers.minimax.assert_not_awaited()
        helpers.upload.assert_awaited_once_with("http://raw-k", str(job.tenant_id))
        content = helpers.save.await_args.args[1]
        assert "Kling AI" in content
        assert "http://s3" in content
        helpers.notify.assert_awaited_once_with(job)
        assert db.commit.call_count == 2
        db.close.assert_called_once()

    def test_minimax_success(self, db, helpers):
        job = _job("minimax_video")
        with patch.object(video_tasks, "_load_job", return_value=job):
            result = video_tasks.run_video_job("jid")

        assert result["status"] == "completed"
        helpers.minimax.assert_awaited_once()
        helpers.upload.assert_awaited_once_with("http://raw-m", str(job.tenant_id))
        assert "Minimax Video" in helpers.save.await_args.args[1]

    def test_missing_credentials_marks_failed(self, db, helpers):
        helpers.creds.return_value = None
        job = _job("kling")
        with patch.object(video_tasks, "_load_job", return_value=job):
            result = video_tasks.run_video_job("jid")

        assert result == {"status": "failed", "job_id": "jid"}
        assert "No active kling integration" in job.error
        assert helpers.save.await_args.args[1].startswith("Video generation failed:")
        helpers.notify.assert_awaited_once_with(job)
        helpers.kling.assert_not_awaited()

    def test_unsupported_provider_and_notification_failure(self, db, helpers):
        helpers.save.side_effect = RuntimeError("chat down")
        job = _job("sora")
        with patch.object(video_tasks, "_load_job", return_value=job):
            result = video_tasks.run_video_job("jid")

        assert result == {"status": "failed", "job_id": "jid"}
        assert job.error == "Unsupported video provider: sora"
        helpers.notify.assert_not_awaited()
        db.close.assert_called_once()
