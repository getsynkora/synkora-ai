"""Coverage tests for src/tasks/notification_tasks.py.

The Slack/Teams/WhatsApp/in-app tasks import service/model modules lazily. Those modules are provided
here as stand-ins through sys.modules (restored by monkeypatch) so the task logic itself is exercised.
"""

import json
import sys
import types
import uuid
from unittest.mock import MagicMock, patch

import pytest
from celery.exceptions import MaxRetriesExceededError, Retry

from src.tasks import notification_tasks as nt

MOD = "src.tasks.notification_tasks"
TENANT = "22222222-2222-2222-2222-222222222222"


def _fn(task):
    """Unbound function behind a bind=True task."""
    return task.run.__func__


def _self(retries=0):
    s = MagicMock()
    s.request.id = "task-7"
    s.request.retries = retries
    s.retry.side_effect = Retry("retrying")
    return s


def _stub_module(monkeypatch, name, **attrs):
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    monkeypatch.setitem(sys.modules, name, module)
    return module


class TestStoreFailedNotification:
    def test_stores_truncated_entry(self):
        redis = MagicMock()
        with patch("src.config.redis.get_redis", return_value=redis):
            nt._store_failed_notification("slack", "C1", TENANT, "m" * 300, "e" * 600, "task-1", {"method": "POST"})
        key, mapping = redis.zadd.call_args.args
        assert key == nt.NOTIFICATION_DLQ_KEY
        payload = json.loads(next(iter(mapping)))
        assert payload["notification_type"] == "slack"
        assert payload["destination"] == "C1"
        assert len(payload["message_preview"]) == 200
        assert len(payload["error"]) == 500
        assert payload["extra"] == {"method": "POST"}

    def test_no_message_and_no_extra(self):
        redis = MagicMock()
        with patch("src.config.redis.get_redis", return_value=redis):
            nt._store_failed_notification("webhook", "https://x", None, None, "err", "task-1")
        payload = json.loads(next(iter(redis.zadd.call_args.args[1])))
        assert payload["message_preview"] is None
        assert "extra" not in payload

    def test_redis_unavailable(self):
        with patch("src.config.redis.get_redis", return_value=None) as get_redis:
            nt._store_failed_notification("slack", "C1", TENANT, "m", "err", "task-1")
        get_redis.assert_called_once()

    def test_redis_error_swallowed(self):
        redis = MagicMock()
        redis.zadd.side_effect = RuntimeError("down")
        with patch("src.config.redis.get_redis", return_value=redis):
            nt._store_failed_notification("slack", "C1", TENANT, "m", "err", "task-1")
        redis.zadd.assert_called_once()


CHANNEL_CASES = [
    pytest.param(
        "send_slack_notification_task",
        "src.services.slack.slack_service",
        "SlackService",
        ("C123", "hello", TENANT),
        {"channel_id": "C123", "text": "hello", "thread_ts": None, "blocks": None},
        {"success": True, "channel_id": "C123", "ts": "1.2"},
        "slack",
        id="slack",
    ),
    pytest.param(
        "send_teams_notification_task",
        "src.services.teams.teams_service",
        "TeamsService",
        ("conv-1", "hello", TENANT),
        {"conversation_id": "conv-1", "text": "hello", "reply_to_id": None},
        {"success": True, "conversation_id": "conv-1", "ts": "1.2"},
        "teams",
        id="teams",
    ),
    pytest.param(
        "send_whatsapp_notification_task",
        "src.services.whatsapp.whatsapp_service",
        "WhatsAppService",
        ("+15550001", "hello", TENANT),
        {"phone_number": "+15550001", "text": "hello"},
        {"success": True, "phone_number": "+15550001", "ts": "1.2"},
        "whatsapp",
        id="whatsapp",
    ),
]


@pytest.mark.parametrize(("task_name", "module", "cls", "args", "send_kwargs", "expected", "kind"), CHANNEL_CASES)
class TestChannelNotificationTasks:
    def test_sends_message(self, monkeypatch, task_name, module, cls, args, send_kwargs, expected, kind):
        service_cls = MagicMock()
        service_cls.return_value.send_message.return_value = {"ts": "1.2"}
        _stub_module(monkeypatch, module, **{cls: service_cls})
        db = MagicMock()
        with patch(f"{MOD}.SessionLocal", return_value=db):
            result = _fn(getattr(nt, task_name))(_self(), *args)
        assert result == expected
        service_cls.assert_called_once_with(db, tenant_id=uuid.UUID(TENANT))
        service_cls.return_value.send_message.assert_called_once_with(**send_kwargs)
        db.close.assert_called_once()

    def test_failure_schedules_backoff_retry(
        self, monkeypatch, task_name, module, cls, args, send_kwargs, expected, kind
    ):
        service_cls = MagicMock()
        service_cls.return_value.send_message.side_effect = RuntimeError("api down")
        _stub_module(monkeypatch, module, **{cls: service_cls})
        db = MagicMock()
        task_self = _self(retries=2)
        with (
            patch(f"{MOD}.SessionLocal", return_value=db),
            patch(f"{MOD}._store_failed_notification") as store,
            pytest.raises(Retry),
        ):
            _fn(getattr(nt, task_name))(task_self, *args)
        retry_kwargs = task_self.retry.call_args.kwargs
        assert str(retry_kwargs["exc"]) == "api down"
        assert 240 <= retry_kwargs["countdown"] <= 270
        store.assert_not_called()
        db.close.assert_called_once()

    def test_exhausted_retries_go_to_dlq(self, monkeypatch, task_name, module, cls, args, send_kwargs, expected, kind):
        service_cls = MagicMock()
        service_cls.return_value.send_message.side_effect = RuntimeError("api down")
        _stub_module(monkeypatch, module, **{cls: service_cls})
        task_self = _self()
        task_self.retry.side_effect = MaxRetriesExceededError()
        with (
            patch(f"{MOD}.SessionLocal", return_value=MagicMock()),
            patch(f"{MOD}._store_failed_notification") as store,
            pytest.raises(MaxRetriesExceededError),
        ):
            _fn(getattr(nt, task_name))(task_self, *args)
        store.assert_called_once_with(
            notification_type=kind,
            destination=args[0],
            tenant_id=TENANT,
            message="hello",
            error="api down",
            task_id="task-7",
        )


class TestWebhookNotificationTask:
    def test_success_merges_headers_and_truncates_response(self):
        response = MagicMock(status_code=200, text="x" * 900)
        with patch("requests.request", return_value=response) as request:
            result = _fn(nt.send_webhook_notification_task)(
                _self(), "https://hook", {"a": 1}, headers={"X-Sig": "s"}, method="PUT"
            )
        assert result["success"] is True
        assert result["status_code"] == 200
        assert len(result["response"]) == 500
        kwargs = request.call_args.kwargs
        assert kwargs["method"] == "PUT"
        assert kwargs["url"] == "https://hook"
        assert kwargs["json"] == {"a": 1}
        assert kwargs["headers"] == {"Content-Type": "application/json", "X-Sig": "s"}
        assert kwargs["timeout"] == 30

    def test_http_error_retries(self):
        response = MagicMock()
        response.raise_for_status.side_effect = RuntimeError("500 Server Error")
        task_self = _self()
        with (
            patch("requests.request", return_value=response),
            patch(f"{MOD}._store_failed_notification") as store,
            pytest.raises(Retry),
        ):
            _fn(nt.send_webhook_notification_task)(task_self, "https://hook", {})
        assert 60 <= task_self.retry.call_args.kwargs["countdown"] <= 90
        store.assert_not_called()

    def test_exhausted_retries_go_to_dlq(self):
        task_self = _self()
        task_self.retry.side_effect = MaxRetriesExceededError()
        with (
            patch("requests.request", side_effect=RuntimeError("dns failure")),
            patch(f"{MOD}._store_failed_notification") as store,
            pytest.raises(MaxRetriesExceededError),
        ):
            _fn(nt.send_webhook_notification_task)(task_self, "https://hook", {}, method="PATCH")
        store.assert_called_once_with(
            notification_type="webhook",
            destination="https://hook",
            tenant_id=None,
            message=None,
            error="dns failure",
            task_id="task-7",
            extra_data={"method": "PATCH"},
        )


class _FakeNotification:
    def __init__(self, **kwargs):
        self.id = None
        self.__dict__.update(kwargs)


class TestInAppNotificationTask:
    def test_creates_unread_notification(self, monkeypatch):
        _stub_module(monkeypatch, "src.models.notification", Notification=_FakeNotification)
        db = MagicMock()
        new_id = uuid.uuid4()
        db.refresh.side_effect = lambda obj: setattr(obj, "id", new_id)
        account_id = str(uuid.uuid4())
        with patch(f"{MOD}.SessionLocal", return_value=db):
            result = nt.send_in_app_notification_task.run(account_id, "Title", "Body", "warning", "/go")
        assert result == {"success": True, "notification_id": str(new_id), "account_id": account_id}
        created = db.add.call_args.args[0]
        assert created.account_id == uuid.UUID(account_id)
        assert created.title == "Title"
        assert created.type == "warning"
        assert created.action_url == "/go"
        assert created.is_read is False
        db.commit.assert_called_once()
        db.close.assert_called_once()

    def test_invalid_account_id_rolls_back(self, monkeypatch):
        _stub_module(monkeypatch, "src.models.notification", Notification=_FakeNotification)
        db = MagicMock()
        with patch(f"{MOD}.SessionLocal", return_value=db):
            result = nt.send_in_app_notification_task.run("not-a-uuid", "Title", "Body")
        assert result["success"] is False
        assert "badly formed" in result["error"]
        db.add.assert_not_called()
        db.rollback.assert_called_once()
        db.close.assert_called_once()


class TestBulkNotificationsTask:
    def test_counts_sent_and_failed(self):
        with patch(f"{MOD}.send_in_app_notification_task") as in_app:
            in_app.delay.side_effect = [None, RuntimeError("broker down"), None]
            result = nt.send_bulk_notifications_task.run(["a", "b", "c"], "T", "M", "success")
        assert result == {"total": 3, "sent": 2, "failed": 1}
        assert in_app.delay.call_args_list[0].kwargs == {
            "account_id": "a",
            "title": "T",
            "message": "M",
            "notification_type": "success",
        }

    def test_non_iterable_input_reports_error(self):
        result = nt.send_bulk_notifications_task.run(None, "T", "M")
        assert result["success"] is False
        assert "NoneType" in result["error"]


class TestSendTaskNotification:
    def _db(self, execution):
        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = execution
        return db

    @pytest.mark.parametrize("task", [None, MagicMock(notifications=None), MagicMock(notifications={})])
    def test_nothing_configured(self, task):
        db = self._db(MagicMock(task=task))
        with patch(f"{MOD}.SessionLocal", return_value=db):
            result = _fn(nt.send_task_notification)(_self(), 5)
        assert result == {"success": True, "message": "No notifications configured"}
        db.close.assert_called_once()

    def test_missing_execution_retries(self):
        db = self._db(None)
        task_self = _self(retries=1)
        with (
            patch(f"{MOD}.SessionLocal", return_value=db),
            patch(f"{MOD}._store_failed_notification") as store,
            pytest.raises(Retry),
        ):
            _fn(nt.send_task_notification)(task_self, 5)
        assert str(task_self.retry.call_args.kwargs["exc"]) == "Task execution 5 not found"
        assert 120 <= task_self.retry.call_args.kwargs["countdown"] <= 150
        store.assert_not_called()
        db.close.assert_called_once()

    def test_exhausted_retries_go_to_dlq(self):
        db = self._db(None)
        task_self = _self()
        task_self.retry.side_effect = MaxRetriesExceededError()
        with (
            patch(f"{MOD}.SessionLocal", return_value=db),
            patch(f"{MOD}._store_failed_notification") as store,
            pytest.raises(MaxRetriesExceededError),
        ):
            _fn(nt.send_task_notification)(task_self, 5)
        store.assert_called_once_with(
            notification_type="task_notification",
            destination="5",
            tenant_id=None,
            message=None,
            error="Task execution 5 not found",
            task_id="task-7",
        )


class TestSendFcmPushTask:
    WIDGET = str(uuid.uuid4())
    CONV = str(uuid.uuid4())

    def _db(self, widget, subs=None):
        db = MagicMock()
        query = db.query.return_value.filter.return_value
        query.first.return_value = widget
        query.all.return_value = subs or []
        return db

    def _call(self, db, task_self=None, preview="**Hello** _there_", language=None):
        with patch(f"{MOD}.SessionLocal", return_value=db):
            return _fn(nt.send_fcm_push_task)(task_self or _self(), self.WIDGET, self.CONV, "Agent", preview, language)

    @pytest.mark.parametrize("widget", [None, MagicMock(fcm_server_key=None)])
    def test_skips_without_fcm_key(self, widget):
        db = self._db(widget)
        assert self._call(db) == {"skipped": True, "reason": "no_fcm_key"}
        db.close.assert_called_once()

    def test_skips_on_decrypt_error(self):
        db = self._db(MagicMock(fcm_server_key="enc"))
        with patch("src.services.agents.security.decrypt_value", side_effect=ValueError("bad token")):
            assert self._call(db) == {"skipped": True, "reason": "decrypt_error"}

    def test_skips_without_subscriptions(self):
        db = self._db(MagicMock(fcm_server_key="enc"), subs=[])
        with patch("src.services.agents.security.decrypt_value", return_value="key"):
            assert self._call(db) == {"skipped": True, "reason": "no_subscriptions"}

    def test_sends_multicast_with_new_app(self):
        subs = [MagicMock(fcm_token="tok-1"), MagicMock(fcm_token="tok-2")]
        db = self._db(MagicMock(fcm_server_key="enc"), subs=subs)
        response = MagicMock(success_count=2, failure_count=0)
        with (
            patch("src.services.agents.security.decrypt_value", return_value="PRIVATE"),
            patch("firebase_admin.get_app", side_effect=ValueError("no app")),
            patch("firebase_admin.credentials.Certificate") as cert,
            patch("firebase_admin.initialize_app") as init_app,
            patch("firebase_admin.messaging.send_each_for_multicast", return_value=response) as send,
        ):
            result = self._call(db)
        assert result == {"success_count": 2, "failure_count": 0}
        cert.assert_called_once_with({"private_key": "PRIVATE"})
        init_app.assert_called_once_with(cert.return_value, name=f"widget_{self.WIDGET}")
        batch = send.call_args.args[0]
        assert batch.tokens == ["tok-1", "tok-2"]
        assert batch.notification.title == "Agent"
        assert batch.notification.body == "Hello there"
        assert batch.data == {"widget_id": self.WIDGET, "conversation_id": self.CONV, "type": "agent_reply"}
        assert send.call_args.kwargs["app"] is init_app.return_value

    def test_reuses_existing_app_and_falls_back_to_translated_body(self):
        db = self._db(MagicMock(fcm_server_key="enc"), subs=[MagicMock(fcm_token="tok-1")])
        response = MagicMock(success_count=0, failure_count=1)
        with (
            patch("src.services.agents.security.decrypt_value", return_value={"private_key": "k"}),
            patch("firebase_admin.get_app") as get_app,
            patch("firebase_admin.initialize_app") as init_app,
            patch("firebase_admin.messaging.send_each_for_multicast", return_value=response) as send,
            patch(f"{MOD}.translate", return_value="Your answer is ready") as translate,
        ):
            result = self._call(db, preview="***", language="es")
        assert result == {"success_count": 0, "failure_count": 1}
        init_app.assert_not_called()
        translate.assert_called_once_with("answer_ready", "es")
        assert send.call_args.args[0].notification.body == "Your answer is ready"
        assert send.call_args.kwargs["app"] is get_app.return_value

    def test_failure_returns_error_after_requesting_retry(self):
        db = MagicMock()
        db.query.side_effect = RuntimeError("db unavailable")
        task_self = _self()
        result = self._call(db, task_self=task_self)
        assert result == {"error": "db unavailable"}
        assert str(task_self.retry.call_args.kwargs["exc"]) == "db unavailable"
        db.close.assert_called_once()
