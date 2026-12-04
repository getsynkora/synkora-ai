"""Coverage tests for src/services/agents/internal_tools/email_tools.py (remaining branches)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.internal_tools.email_tools import (
    _configured_senders,
    _is_anonymous_caller,
    _limit,
    _reserve_send_quota,
    internal_send_bulk_emails,
    internal_send_email,
    internal_test_email_connection,
)

MOD = "src.services.agents.internal_tools.email_tools"


@pytest.fixture
def no_quota():
    with patch(f"{MOD}._reserve_send_quota", AsyncMock(return_value=None)) as quota:
        yield quota


def _ctx(**overrides):
    values = {"db_session": MagicMock(), "tenant_id": "tenant-1", "user_id": "user-1", "shared_state": None}
    values.update(overrides)
    return SimpleNamespace(**values)


class TestHelpers:
    def test_is_anonymous_caller(self):
        assert _is_anonymous_caller({"user_id": "u"}) is False
        assert _is_anonymous_caller({"user_id": None}) is True
        assert _is_anonymous_caller({"shared_state": {"task_config": {}}}) is False
        assert _is_anonymous_caller(SimpleNamespace(user_id=None, shared_state={"other": 1})) is True

    def test_limit_falls_back_to_default(self, monkeypatch):
        monkeypatch.delenv("NO_SUCH_EMAIL_LIMIT", raising=False)
        assert _limit("no_such_email_limit", 7) == 7

    def test_limit_reads_env_override(self, monkeypatch):
        monkeypatch.setenv("NO_SUCH_EMAIL_LIMIT", "42")
        assert _limit("no_such_email_limit", 7) == 42

    def test_limit_invalid_value_uses_default(self, monkeypatch):
        monkeypatch.setenv("NO_SUCH_EMAIL_LIMIT", "lots")
        assert _limit("no_such_email_limit", 7) == 7


class TestReserveSendQuota:
    def _redis(self, used):
        redis = MagicMock()
        redis.incrby = AsyncMock(side_effect=used)
        redis.expire = AsyncMock()
        redis.decrby = AsyncMock()
        return redis

    async def test_first_use_sets_expiry(self):
        redis = self._redis([2])
        with patch("src.config.redis.get_redis_async", return_value=redis), patch(f"{MOD}._limit", return_value=10):
            assert await _reserve_send_quota("t1", 2, anonymous=False) is None
        key = redis.incrby.await_args.args[0]
        assert key.startswith("agent_email_rate:all:t1:")
        redis.expire.assert_awaited_once_with(key, 3600)
        redis.decrby.assert_not_awaited()

    async def test_over_anonymous_limit_rolls_back(self):
        redis = self._redis([5, 11])
        with patch("src.config.redis.get_redis_async", return_value=redis), patch(f"{MOD}._limit", return_value=10):
            error = await _reserve_send_quota("t1", 1, anonymous=True)
        assert error == "Email rate limit reached (10 recipients per hour). Try again later."
        rolled_back_key, count = redis.decrby.await_args.args
        assert rolled_back_key.startswith("agent_email_rate:anon:t1:")
        assert count == 1
        redis.expire.assert_not_awaited()

    async def test_redis_failure_allows_send(self):
        with patch("src.config.redis.get_redis_async", side_effect=RuntimeError("redis down")):
            assert await _reserve_send_quota("t1", 1, anonymous=False) is None


class TestConfiguredSenders:
    async def _senders(self, config_data):
        with patch(f"{MOD}.EmailService") as service_cls:
            get = AsyncMock(return_value=config_data)
            service_cls.return_value.config_service.get_active_config_data = get
            result = await _configured_senders("db", "t1")
        get.assert_awaited_once_with(tenant_id="t1", integration_type="email")
        return result

    async def test_no_config(self):
        assert await self._senders(None) == set()

    async def test_collects_valid_addresses_from_config_and_settings(self):
        config = {
            "from_email": " Sales@Example.com ",
            "smtp_username": "apikey",  # not an address -> ignored
            "settings": {"username": "ops@example.com", "from_email": 5},
        }
        assert await self._senders(config) == {"sales@example.com", "ops@example.com"}

    async def test_non_dict_settings_ignored(self):
        assert await self._senders({"from_email": "a@example.com", "settings": "x"}) == {"a@example.com"}


@pytest.mark.usefixtures("no_quota")
class TestSendEmail:
    async def test_dict_context_requires_db_session(self):
        result = await internal_send_email("a@example.com", "S", "B", runtime_context={"tenant_id": "t"})
        assert result == {"success": False, "error": "db_session not available in runtime context"}

    async def test_dict_context_requires_tenant(self):
        result = await internal_send_email("a@example.com", "S", "B", runtime_context={"db_session": MagicMock()})
        assert result == {"success": False, "error": "tenant_id not available in runtime context"}

    @pytest.mark.parametrize(
        ("kwargs", "error"),
        [
            ({"subject": "Hi\r\nBcc: x@evil.com"}, "Line breaks are not allowed in email headers"),
            ({"cc": "ok@example.com, not-an-email"}, "Invalid cc/bcc email address"),
            ({"from_name": "Evil <x@y.z>"}, "Invalid sender name"),
        ],
    )
    async def test_header_validation(self, kwargs, error):
        params = {"to_email": "a@example.com", "subject": "S", "body": "B", **kwargs}
        result = await internal_send_email(**params, runtime_context=_ctx())
        assert result == {"success": False, "error": error, "to_email": "a@example.com"}

    async def test_anonymous_recipient_cap(self):
        ctx = _ctx(user_id=None)
        cc = ",".join(f"c{i}@example.com" for i in range(5))
        result = await internal_send_email("a@example.com", "S", "B", cc=cc, runtime_context=ctx)
        assert result["success"] is False
        assert result["error"] == "Maximum 5 recipients allowed per email"

    async def test_quota_error_blocks_send(self, no_quota):
        no_quota.return_value = "Email rate limit reached"
        with patch("src.tasks.email_tasks.send_email_task") as task:
            result = await internal_send_email("a@example.com", "S", "B", runtime_context=_ctx())
        assert result == {"success": False, "error": "Email rate limit reached", "to_email": "a@example.com"}
        task.delay.assert_not_called()

    async def test_unconfigured_from_email_is_dropped(self):
        with (
            patch(f"{MOD}._configured_senders", AsyncMock(return_value={"real@example.com"})),
            patch("src.tasks.email_tasks.send_email_task") as task,
        ):
            task.delay.return_value = MagicMock(id="task-1")
            result = await internal_send_email(
                "a@example.com", "S", "B", from_email="spoof@bank.com", runtime_context=_ctx()
            )
        assert result["success"] is True
        assert task.delay.call_args.kwargs["from_email"] is None

    async def test_configured_from_email_is_kept(self):
        with (
            patch(f"{MOD}._configured_senders", AsyncMock(return_value={"real@example.com"})),
            patch("src.tasks.email_tasks.send_email_task") as task,
        ):
            task.delay.return_value = MagicMock(id="task-1")
            await internal_send_email("a@example.com", "S", "B", from_email="Real@Example.com", runtime_context=_ctx())
        assert task.delay.call_args.kwargs["from_email"] == "Real@Example.com"

    async def test_sender_lookup_failure_drops_from_email(self):
        with (
            patch(f"{MOD}._configured_senders", AsyncMock(side_effect=RuntimeError("db"))),
            patch("src.tasks.email_tasks.send_email_task") as task,
        ):
            task.delay.return_value = MagicMock(id="task-1")
            await internal_send_email("a@example.com", "S", "B", from_email="real@example.com", runtime_context=_ctx())
        assert task.delay.call_args.kwargs["from_email"] is None

    async def test_agent_template_applied_disables_branding(self):
        ctx = _ctx(email_template_id="tpl-1", agent_id="agent-1")
        template = object()
        apply = AsyncMock(return_value=("<html>wrapped</html>", True))
        with (
            patch(
                "src.services.email.email_template_apply_service.resolve_agent_email_template",
                AsyncMock(return_value=template),
            ) as resolve,
            patch("src.services.email.email_template_apply_service.apply_template_to_html", apply),
            patch("src.tasks.email_tasks.send_email_task") as task,
        ):
            task.delay.return_value = MagicMock(id="task-1")
            result = await internal_send_email("a@example.com", "Subj", "line1\nline2", runtime_context=ctx)

        assert result["success"] is True
        resolve.assert_awaited_once_with("agent-1", ctx.db_session)
        assert apply.await_args.args == ("<p>line1<br>line2</p>", template)
        assert apply.await_args.kwargs["subject"] == "Subj"
        sent = task.delay.call_args.kwargs
        assert sent["html_body"] == "<html>wrapped</html>"
        assert sent["text_body"] is None
        assert sent["apply_branding"] is False

    async def test_template_failure_sends_plain_email(self):
        ctx = _ctx(email_template_id="tpl-1", agent_id="agent-1")
        with (
            patch(
                "src.services.email.email_template_apply_service.resolve_agent_email_template",
                AsyncMock(side_effect=RuntimeError("template store down")),
            ),
            patch("src.tasks.email_tasks.send_email_task") as task,
        ):
            task.delay.return_value = MagicMock(id="task-1")
            result = await internal_send_email("a@example.com", "S", "Body", runtime_context=ctx)

        assert result["success"] is True
        sent = task.delay.call_args.kwargs
        assert sent["html_body"] == "<p>Body</p>"
        assert sent["apply_branding"] is True

    async def test_captures_email_into_shared_state(self):
        ctx = _ctx(shared_state={"captured_email": None, "task_config": {}})
        with patch("src.tasks.email_tasks.send_email_task") as task:
            task.delay.return_value = MagicMock(id="task-1")
            await internal_send_email("a@example.com", "Subj", "<b>x</b>", html=True, runtime_context=ctx)
        assert ctx.shared_state["captured_email"] == {"subject": "Subj", "html_body": "<b>x</b>"}

    async def test_attachments_are_base64_encoded_for_celery(self):
        config = {
            "attachments": [
                {"filename": "a.bin", "content": b"\x00\x01"},
                {"filename": "b.txt", "content": "already-text"},
            ]
        }
        with patch("src.tasks.email_tasks.send_email_task") as task:
            task.delay.return_value = MagicMock(id="task-1")
            result = await internal_send_email("a@example.com", "S", "B", runtime_context=_ctx(), config=config)
        assert result["task_id"] == "task-1"
        assert task.delay.call_args.kwargs["attachments"] == [
            {"filename": "a.bin", "content": "AAE="},
            {"filename": "b.txt", "content": "already-text"},
        ]


class TestBulkAndConnection:
    async def test_bulk_unexpected_error(self):
        with patch(f"{MOD}.internal_send_email", AsyncMock(side_effect=RuntimeError("smtp crashed"))):
            result = await internal_send_bulk_emails(["a@example.com"], "S", "B", runtime_context=_ctx())
        assert result == {"success": False, "error": "Bulk email send failed: smtp crashed"}

    async def test_bulk_anonymous_cap(self):
        recipients = [f"u{i}@example.com" for i in range(6)]
        result = await internal_send_bulk_emails(recipients, "S", "B", runtime_context=_ctx(user_id=None))
        assert result == {"success": False, "error": "Maximum 5 recipients allowed per bulk send"}

    async def test_connection_dict_context_success(self):
        db = MagicMock()
        with patch(f"{MOD}.EmailService") as service_cls:
            service_cls.return_value.test_connection = AsyncMock(
                return_value={"success": True, "message": "ok", "provider": "smtp"}
            )
            result = await internal_test_email_connection(runtime_context={"db_session": db, "tenant_id": "t1"})
        assert result == {"success": True, "message": "ok", "provider": "smtp"}
        service_cls.assert_called_once_with(db)
        service_cls.return_value.test_connection.assert_awaited_once_with(tenant_id="t1")

    async def test_connection_requires_db_session(self):
        result = await internal_test_email_connection(runtime_context=SimpleNamespace(db_session=None, tenant_id="t"))
        assert result == {"success": False, "error": "db_session not available in runtime context"}

    async def test_connection_requires_tenant(self):
        ctx = SimpleNamespace(db_session=MagicMock(), tenant_id=None)
        result = await internal_test_email_connection(runtime_context=ctx)
        assert result == {"success": False, "error": "tenant_id not available in runtime context"}
