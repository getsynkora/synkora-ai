"""Coverage tests for src/tasks/scheduled_tasks.py (all I/O mocked)."""

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.agent import Agent
from src.models.agent_approval import AgentApprovalRequest
from src.models.agent_subscription import AgentSubscription
from src.models.agent_webhook import AgentWebhookEvent
from src.models.database_connection import DatabaseConnection, DatabaseConnectionType
from src.models.scheduled_task import ScheduledTask, TaskExecution, TaskStatus
from src.models.tenant import Account, AccountStatus
from src.tasks import scheduled_tasks as st

MOD = "src.tasks.scheduled_tasks"
EXECUTOR = "src.services.scheduler.task_executor"
TARGET_CHECK = "src.services.security.url_validator.check_database_target"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_db(mapping: dict | None = None) -> MagicMock:
    """Sync session mock whose query(Model) chain resolves from ``mapping``."""
    mapping = mapping or {}
    db = MagicMock()
    queries: dict = {}

    def _query(model):
        if model in queries:
            return queries[model]
        q = MagicMock()
        for chained in ("filter", "order_by", "limit", "offset"):
            getattr(q, chained).return_value = q
        value = mapping.get(model)
        if isinstance(value, list):
            q.all.return_value = value
            q.first.return_value = value[0] if value else None
        else:
            q.first.return_value = value
            q.all.return_value = []
        queries[model] = q
        return q

    db.query.side_effect = _query
    db.queries = queries
    return db


def _make_task(task_type: str = "agent_task", **overrides) -> SimpleNamespace:
    base = {
        "id": uuid.uuid4(),
        "tenant_id": uuid.uuid4(),
        "name": "Nightly report",
        "description": "desc prompt",
        "is_active": True,
        "task_type": task_type,
        "config": {"agent_id": str(uuid.uuid4()), "prompt": "do the thing"},
        "created_by": None,
        "database_connection_id": None,
        "query": "SELECT 1",
        "last_run_at": None,
        "cron_expression": None,
        "interval_seconds": None,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _make_agent(**overrides) -> SimpleNamespace:
    base = {
        "id": uuid.uuid4(),
        "agent_name": "reporter",
        "slug": "reporter-slug",
        "execution_backend": None,
        "allow_subscriptions": False,
        "llm_config": {"model": "gpt-4o"},
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _execution(db: MagicMock) -> TaskExecution:
    return db.add.call_args_list[0].args[0]


def _sse(payload: dict) -> str:
    return f"data: {json.dumps(payload)}"


def _stream_service_cls(events: list[str], captured: dict | None = None, hook=None) -> MagicMock:
    def stream_agent_response(**kwargs):
        async def _gen():
            if captured is not None:
                captured.update(kwargs)
            if hook:
                hook(kwargs)
            for event in events:
                yield event

        return _gen()

    instance = MagicMock()
    instance.stream_agent_response = stream_agent_response
    return MagicMock(return_value=instance)


def _session_factory(async_db) -> MagicMock:
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=async_db)
    cm.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=cm)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("SYNKORA_DIRECT_EXECUTION", raising=False)
    yield
    # execute_scheduled_task installs (and closes) its own loops; don't leak them.
    asyncio.set_event_loop(None)


@pytest.fixture
def agent_env():
    """Patch the agent/chat stack used by the agent_task and autonomous paths."""
    env = SimpleNamespace(events=[], captured={}, hook=None, async_db=MagicMock())
    env.async_db.execute = AsyncMock()
    env.async_db.commit = AsyncMock()

    def _cls(*_args, **_kwargs):
        return _stream_service_cls(env.events, env.captured, env.hook).return_value

    with (
        patch("src.services.agents.agent_manager.AgentManager"),
        patch("src.services.agents.agent_loader_service.AgentLoaderService"),
        patch("src.services.agents.chat_service.ChatService"),
        patch("src.services.agents.chat_stream_service.ChatStreamService", side_effect=_cls),
        patch("src.core.database.reset_async_engine") as reset_engine,
        patch("src.core.database.create_celery_async_session") as create_session,
    ):
        create_session.return_value = _session_factory(env.async_db)
        env.reset_engine = reset_engine
        yield env


def _run(db, task_id="task-1", **kwargs):
    with patch(f"{MOD}.get_db", return_value=iter([db])):
        return st.execute_scheduled_task.run(task_id, **kwargs)


# ---------------------------------------------------------------------------
# execute_scheduled_task: guards
# ---------------------------------------------------------------------------


class TestExecuteGuards:
    def test_task_not_found_raises_and_closes(self):
        db = _make_db()
        with pytest.raises(ValueError, match="not found"):
            _run(db)
        db.close.assert_called_once()
        db.add.assert_not_called()

    def test_inactive_task_skipped(self):
        db = _make_db({ScheduledTask: _make_task(is_active=False)})
        assert _run(db) == {"status": "skipped", "reason": "Task is not active"}
        db.add.assert_not_called()
        db.close.assert_called_once()

    def test_missing_database_connection_id_marks_failed(self):
        task = _make_task("database_query", config=None)
        db = _make_db({ScheduledTask: task})
        with pytest.raises(ValueError, match="database_connection_id is required"):
            _run(db)
        execution = _execution(db)
        assert execution.status == TaskStatus.FAILED
        assert "database_connection_id" in execution.error_message
        assert execution.completed_at is not None
        assert task.last_run_at is not None


# ---------------------------------------------------------------------------
# execute_scheduled_task: external backend routing
# ---------------------------------------------------------------------------


class TestExternalBackend:
    def test_dispatches_to_external_backend(self):
        task = _make_task("agent_task")
        agent = _make_agent(execution_backend="Lambda")
        db = _make_db({ScheduledTask: task, Agent: agent})
        backend = MagicMock()
        backend.is_supported_task_type.return_value = True
        backend.dispatch = AsyncMock(return_value="ext-42")

        with patch("src.services.agents.execution_backends.get_execution_backend", return_value=backend) as get_be:
            result = _run(db)

        assert result == {"status": "dispatched_externally", "backend": "lambda"}
        get_be.assert_called_once_with("lambda")
        backend.dispatch.assert_awaited_once_with(
            str(task.id), "agent_task", task.config["agent_id"], str(task.tenant_id)
        )
        execution = _execution(db)
        assert execution.status == TaskStatus.SUCCESS
        assert execution.result == {"external_id": "ext-42", "backend": "lambda"}
        assert task.last_run_at is not None

    def test_unsupported_task_type_fails(self):
        task = _make_task("autonomous_agent")
        db = _make_db({ScheduledTask: task, Agent: _make_agent(execution_backend="lambda")})
        backend = MagicMock()
        backend.is_supported_task_type.return_value = False

        with (
            patch("src.services.agents.execution_backends.get_execution_backend", return_value=backend),
            pytest.raises(ValueError, match="does not support task type"),
        ):
            _run(db)
        assert _execution(db).status == TaskStatus.FAILED

    def test_direct_execution_env_skips_routing(self, monkeypatch):
        monkeypatch.setenv("SYNKORA_DIRECT_EXECUTION", "true")
        task = _make_task("autonomous_agent")
        db = _make_db({ScheduledTask: task, Agent: _make_agent(execution_backend="lambda")})

        with (
            patch("src.services.agents.execution_backends.get_execution_backend") as get_be,
            patch(f"{MOD}._run_autonomous_agent", new=AsyncMock(return_value={"status": "success"})),
        ):
            result = _run(db)

        get_be.assert_not_called()
        assert result == {"status": "success"}


# ---------------------------------------------------------------------------
# execute_scheduled_task: followup reminders
# ---------------------------------------------------------------------------


class TestFollowupReminder:
    def test_success_disables_task_when_requested(self):
        task = _make_task("followup_reminder")
        db = _make_db({ScheduledTask: task})
        payload = {"success": True, "should_disable_task": True}
        with patch(f"{MOD}.execute_followup_reminder", return_value=payload) as reminder:
            result = _run(db)

        assert result == payload
        reminder.assert_called_once_with(
            task_id=str(task.id),
            tenant_id=str(task.tenant_id),
            agent_id=task.config["agent_id"],
            task_config=task.config,
        )
        assert task.is_active is False
        assert _execution(db).status == TaskStatus.SUCCESS
        assert _execution(db).result == payload

    def test_failure_records_error(self):
        task = _make_task("followup_reminder")
        db = _make_db({ScheduledTask: task})
        with patch(f"{MOD}.execute_followup_reminder", return_value={"success": False}):
            _run(db)
        execution = _execution(db)
        assert execution.status == TaskStatus.FAILED
        assert execution.error_message == "Unknown error"
        assert task.is_active is True

    def test_missing_agent_id_raises(self):
        task = _make_task("followup_reminder", config={})
        db = _make_db({ScheduledTask: task})
        with pytest.raises(ValueError, match="agent_id not found"):
            _run(db)
        assert _execution(db).status == TaskStatus.FAILED


# ---------------------------------------------------------------------------
# execute_scheduled_task: agent_task
# ---------------------------------------------------------------------------


class TestAgentTask:
    def test_missing_agent_id_deactivates(self):
        task = _make_task(config={"prompt": "x"})
        db = _make_db({ScheduledTask: task})
        result = _run(db)
        assert result["status"] == "failed"
        assert "agent_id not found" in result["reason"]
        assert task.is_active is False
        assert _execution(db).status == TaskStatus.FAILED

    def test_missing_prompt_raises(self):
        task = _make_task(config={"agent_id": "a1"}, description=None)
        db = _make_db({ScheduledTask: task, Agent: _make_agent()})
        with pytest.raises(ValueError, match="prompt or task_description"):
            _run(db)
        assert _execution(db).error_message.startswith("prompt or task_description")

    def test_agent_not_found_deactivates(self):
        task = _make_task()
        db = _make_db({ScheduledTask: task})
        result = _run(db)
        assert result == {
            "status": "failed",
            "reason": f"Agent {task.config['agent_id']} not found — task deactivated",
        }
        assert task.is_active is False
        assert _execution(db).status == TaskStatus.FAILED

    def test_success_builds_prompt_and_collects_chunks(self, agent_env):
        creator_id = uuid.uuid4()
        task = _make_task(
            created_by=creator_id,
            config={
                "agent_id": "a1",
                "prompt": "summarise sales",
                "recipient": "[EMAIL_REDACTED]",
                "region": "emea",
            },
        )
        agent = _make_agent()
        db = _make_db({ScheduledTask: task, Agent: agent, Account: SimpleNamespace(email="owner@example.com")})
        agent_env.events.extend(
            [
                _sse({"type": "chunk", "content": "Hello "}),
                _sse({"type": "chunk", "content": "world"}),
                _sse({"type": "error", "error_code": "OUT_OF_CREDITS", "error": "no credits"}),
                "data: {not json",
                "event: ping",
            ]
        )

        result = _run(db)

        assert result["status"] == "success"
        assert result["response_preview"] == "Hello world"
        assert result["has_response"] is True
        assert result["agent_name"] == "reporter"
        kwargs = agent_env.captured
        assert kwargs["agent_name"] == "reporter-slug"
        assert kwargs["user_id"] == str(creator_id)
        assert kwargs["tenant_id"] == task.tenant_id
        assert kwargs["trigger_source"] == "scheduler"
        assert kwargs["db"] is agent_env.async_db
        assert kwargs["shared_state"]["task_config"] == {"recipient": "owner@example.com", "region": "emea"}
        assert "summarise sales" in kwargs["message"]
        assert "## Task Configuration" in kwargs["message"]
        assert "This task was created by: owner@example.com" in kwargs["message"]
        agent_env.reset_engine.assert_called_once()
        execution = _execution(db)
        assert execution.status == TaskStatus.SUCCESS
        assert execution.result is result
        assert execution.execution_time_seconds >= 0

    def test_refusal_without_response_fails(self, agent_env):
        task = _make_task()
        db = _make_db({ScheduledTask: task, Agent: _make_agent(slug=None)})
        agent_env.events.append(_sse({"type": "error", "error_code": "OUT_OF_CREDITS", "error": "no credits"}))

        with pytest.raises(RuntimeError, match="OUT_OF_CREDITS: no credits"):
            _run(db)

        assert agent_env.captured["agent_name"] == "reporter"
        assert agent_env.captured["user_id"] is None
        execution = _execution(db)
        assert execution.status == TaskStatus.FAILED
        assert execution.error_message == "OUT_OF_CREDITS: no credits"

    def test_no_text_response_still_succeeds(self, agent_env):
        task = _make_task(config={"agent_id": "a1", "task_description": "from description"})
        db = _make_db({ScheduledTask: task, Agent: _make_agent()})

        result = _run(db)

        assert result["has_response"] is False
        assert result["response_preview"] is None
        assert "from description" in agent_env.captured["message"]
        assert "## Task Configuration" not in agent_env.captured["message"]

    def test_no_subscribers_sends_nothing(self, agent_env):
        task = _make_task()
        db = _make_db({ScheduledTask: task, Agent: _make_agent(allow_subscriptions=True), AgentSubscription: []})
        with patch("src.tasks.email_tasks.send_email_task") as send_email:
            result = _run(db)
        send_email.delay.assert_not_called()
        assert result["status"] == "success"

    def _callback_task(self):
        return _make_task(
            config={
                "agent_id": "a1",
                "prompt": "p",
                "callback_url": "https://cb.example.com/hook",
                "callback_data": {"extra": 1},
            }
        )

    def test_callback_posted_when_url_safe(self, agent_env):
        task = self._callback_task()
        db = _make_db({ScheduledTask: task, Agent: _make_agent()})
        agent_env.events.append(_sse({"type": "chunk", "content": "done"}))
        # The callback goes through the pinned request (connects to the checked address).
        pinned = AsyncMock(return_value=SimpleNamespace(status_code=202, text="accepted"))

        with (
            patch(
                "src.services.agents.internal_tools.web_tools._is_url_safe", new=AsyncMock(return_value=(True, None))
            ),
            patch("src.services.security.public_http.request_checked_url", new=pinned),
            patch("httpx.Client") as plain_client,
        ):
            result = _run(db)

        plain_client.assert_not_called()
        assert pinned.await_args.args == ("POST", "https://cb.example.com/hook")
        body = pinned.await_args.kwargs["json"]
        assert body["agent_response"] == "done"
        assert body["extra"] == 1
        assert body["task_id"] == str(task.id)
        assert result["callback_status"] == 202
        # The reply body is not stored: the caller chose the URL and can read executions back.
        assert "callback_response" not in result

    def test_callback_blocked_by_ssrf_guard(self, agent_env):
        db = _make_db({ScheduledTask: self._callback_task(), Agent: _make_agent()})
        with (
            patch(
                "src.services.agents.internal_tools.web_tools._is_url_safe",
                new=AsyncMock(return_value=(False, "private address")),
            ),
            patch("httpx.Client") as client_cls,
        ):
            result = _run(db)
        client_cls.assert_not_called()
        assert result["callback_error"] == "Callback URL blocked: private address"
        assert result["status"] == "success"

    def test_callback_exception_recorded(self, agent_env):
        db = _make_db({ScheduledTask: self._callback_task(), Agent: _make_agent()})
        with (
            patch(
                "src.services.agents.internal_tools.web_tools._is_url_safe", new=AsyncMock(return_value=(True, None))
            ),
            patch(
                "src.services.security.public_http.request_checked_url",
                new=AsyncMock(side_effect=RuntimeError("connect refused")),
            ),
        ):
            result = _run(db)
        assert result["callback_error"] == "connect refused"
        assert _execution(db).status == TaskStatus.SUCCESS


# ---------------------------------------------------------------------------
# execute_scheduled_task: autonomous agent dispatch
# ---------------------------------------------------------------------------


class TestAutonomousDispatch:
    @pytest.mark.parametrize(
        ("payload", "expected_status", "expected_error"),
        [
            ({"status": "success"}, TaskStatus.SUCCESS, None),
            ({"status": "awaiting_approval"}, TaskStatus.AWAITING_APPROVAL, None),
            ({"status": "failed", "error": "boom"}, TaskStatus.FAILED, "boom"),
        ],
    )
    def test_status_mapping(self, payload, expected_status, expected_error):
        task = _make_task("autonomous_agent", is_active=False)
        db = _make_db({ScheduledTask: task, Agent: _make_agent()})
        runner = AsyncMock(return_value=payload)

        with patch(f"{MOD}._run_autonomous_agent", new=runner):
            result = _run(db, approval_id="appr-1", feedback_text="tweak it")

        assert result == payload
        runner.assert_awaited_once_with(task, db, approval_id="appr-1", feedback_text="tweak it")
        execution = _execution(db)
        assert execution.status == expected_status
        assert execution.error_message == expected_error
        assert execution.result == payload
        assert task.last_run_at is not None


# ---------------------------------------------------------------------------
# execute_scheduled_task: database query tasks
# ---------------------------------------------------------------------------


class TestDatabaseQueryTask:
    def _connector(self, rows):
        connector = MagicMock()
        connector.connect = AsyncMock()
        connector.disconnect = AsyncMock()
        connector.execute_query = AsyncMock(return_value={"rows": rows})
        return connector

    def test_postgres_query_with_chart(self):
        task = _make_task("database_query", database_connection_id="c1", config={"chart_config": {"type": "bar"}})
        connection = SimpleNamespace(database_type=DatabaseConnectionType.POSTGRESQL, host="db.example.com", port=5432)
        db = _make_db({ScheduledTask: task, DatabaseConnection: connection})
        rows = [{"a": 1}, {"a": 2}]
        connector = self._connector(rows)

        with (
            patch(f"{EXECUTOR}.PostgreSQLConnector", return_value=connector) as pg_cls,
            patch(TARGET_CHECK, return_value=None),
            patch(f"{MOD}.ChartService") as chart_cls,
        ):
            chart_cls.return_value.generate_chart.return_value = {"png": "abc"}
            result = _run(db)

        pg_cls.assert_called_once_with(connection, read_only=True)
        connector.execute_query.assert_awaited_once_with("SELECT 1")
        connector.disconnect.assert_awaited_once()
        chart_cls.return_value.generate_chart.assert_called_once_with(data=rows, chart_config={"type": "bar"})
        assert result["status"] == "success"
        assert result["rows_affected"] == 2
        assert result["has_chart"] is True
        execution = _execution(db)
        assert execution.status == TaskStatus.SUCCESS
        assert execution.result["chart_data"] == {"png": "abc"}

    def test_elasticsearch_query_without_chart(self):
        task = _make_task("database_query", database_connection_id="c1", config=None)
        connection = SimpleNamespace(
            database_type=DatabaseConnectionType.ELASTICSEARCH, host="es.example.com", port=9200
        )
        db = _make_db({ScheduledTask: task, DatabaseConnection: connection})
        connector = self._connector([])

        with (
            patch(f"{EXECUTOR}.ElasticsearchConnector", return_value=connector) as es_cls,
            patch(TARGET_CHECK, return_value=None),
            patch(f"{MOD}.ChartService") as chart_cls,
        ):
            result = _run(db)

        es_cls.assert_called_once_with(connection)
        chart_cls.assert_not_called()
        assert result["rows_affected"] == 0
        assert result["has_chart"] is False

    def test_connection_not_found(self):
        task = _make_task("database_query", database_connection_id="c1", config=None)
        db = _make_db({ScheduledTask: task})
        with pytest.raises(ValueError, match="Database connection c1 not found"):
            _run(db)
        assert _execution(db).status == TaskStatus.FAILED

    def test_unsupported_database_type(self):
        task = _make_task("database_query", database_connection_id="c1", config=None)
        db = _make_db({ScheduledTask: task, DatabaseConnection: SimpleNamespace(database_type="oracle")})
        with pytest.raises(ValueError, match="Unsupported database type"):
            _run(db)
        db.close.assert_called_once()


# ---------------------------------------------------------------------------
# _run_autonomous_agent
# ---------------------------------------------------------------------------


@pytest.fixture
def auto_env(agent_env):
    """agent_env plus the collaborators only _run_autonomous_agent uses."""
    guard = SimpleNamespace(
        should_block=False, should_summarize=False, should_warn=False, message="", remaining_percentage=0.5
    )
    memory = {"summary": None, "messages": []}
    count_result = MagicMock()
    count_result.scalar.return_value = 2
    conv_result = MagicMock()
    conv_result.scalar_one_or_none.return_value = object()
    agent_env.async_db.execute = AsyncMock(side_effect=[conv_result, count_result])
    agent_env.guard = guard
    agent_env.memory = memory
    agent_env.conv_result = conv_result
    agent_env.count_result = count_result

    with (
        patch("src.services.agents.conversation_memory_service.ConversationMemoryService") as mem_cls,
        patch("src.services.agents.context_window_guard.ContextWindowGuard") as guard_cls,
        patch("src.services.agents.agent_trace_service.reset_trace_client") as reset_trace,
        patch("src.services.agents.agent_trace_service.flush_trace_tasks", new=AsyncMock()) as flush,
        patch("src.services.agent_output_service.AgentOutputService") as output_cls,
    ):
        mem_cls.return_value.get_conversation_context = AsyncMock(return_value=memory)
        guard_cls.return_value.evaluate.return_value = guard
        output_cls.return_value.send_outputs = AsyncMock()
        agent_env.mem_cls = mem_cls
        agent_env.guard_cls = guard_cls
        agent_env.reset_trace = reset_trace
        agent_env.flush = flush
        agent_env.output_cls = output_cls
        yield agent_env


class TestRunAutonomousAgent:
    async def test_agent_not_found_deactivates_task(self):
        task = _make_task("autonomous_agent", config=None)
        db = _make_db()
        result = await st._run_autonomous_agent(task, db)
        assert result == {"status": "failed", "error": "Agent None not found — task deactivated"}
        assert task.is_active is False
        db.commit.assert_called_once()

    async def test_existing_conversation_success_with_memory(self, auto_env):
        conv_id = str(uuid.uuid4())
        task = _make_task(
            "autonomous_agent",
            created_by=uuid.uuid4(),
            config={"agent_id": "a1", "goal": "watch HN", "max_steps": 7, "autonomous_conversation_id": conv_id},
        )
        agent = _make_agent()
        db = _make_db({Agent: agent})
        auto_env.memory.update(
            {"summary": "earlier summary", "messages": [{"role": "user", "content": "hi"}, {"content": "anon"}]}
        )
        auto_env.events.extend(
            [
                _sse({"type": "chunk", "content": 'Report [REMEMBER]{"seen": 3}[/REMEMBER]'}),
                _sse({"type": "chunk", "content": " tail [REMEMBER]not json[/REMEMBER]"}),
                _sse({"type": "done"}),
                "data: {broken",
                ": keepalive",
            ]
        )

        result = await st._run_autonomous_agent(task, db)

        assert result["status"] == "success"
        assert result["run_number"] == 3
        assert result["agent_name"] == "reporter"
        assert result["has_response"] is True
        assert result["response_preview"].startswith("Report [REMEMBER]")
        prompt = auto_env.captured["message"]
        assert prompt.startswith("[AUTONOMOUS MODE]\nGoal: watch HN\nRun #3")
        assert "Max tool-call budget: 7" in prompt
        assert "[Summary of previous runs]\nearlier summary" in prompt
        assert "USER: hi" in prompt
        assert "UNKNOWN: anon" in prompt
        assert auto_env.captured["conversation_id"] == conv_id
        assert auto_env.captured["shared_state"] == {}
        assert auto_env.captured["user_id"] == str(task.created_by)
        auto_env.guard_cls.return_value.evaluate.assert_called_once()
        assert auto_env.guard_cls.return_value.evaluate.call_args.args[0] == "gpt-4o"

        added = [c.args[0] for c in auto_env.async_db.add.call_args_list]
        assert [m.content for m in added] == ['[AUTONOMOUS MEMORY] {"seen": 3}', "[AUTONOMOUS MEMORY] not json"]
        assert all(m.message_metadata == {"source": "autonomous_remember", "run": 3} for m in added)
        send = auto_env.output_cls.return_value.send_outputs
        send.assert_awaited_once()
        assert send.await_args.kwargs["agent_response"] == "Report  tail"
        assert send.await_args.kwargs["agent_id"] == agent.id
        assert send.await_args.kwargs["trigger_type"] == "webhook"
        auto_env.reset_trace.assert_called_once()
        auto_env.flush.assert_awaited_once()
        db.commit.assert_not_called()

    async def test_creates_conversation_when_missing(self, auto_env):
        task = _make_task("autonomous_agent", config={"agent_id": "a1", "autonomous_conversation_id": "stale"})
        agent = _make_agent(llm_config=None, slug=None)
        db = _make_db({Agent: agent})
        auto_env.conv_result.scalar_one_or_none.return_value = None
        auto_env.count_result.scalar.return_value = None

        result = await st._run_autonomous_agent(task, db)

        new_conv = auto_env.async_db.add.call_args_list[0].args[0]
        assert new_conv.name == "[Autonomous] reporter"
        assert new_conv.agent_id == agent.id
        assert task.config["autonomous_conversation_id"] == str(new_conv.id)
        db.commit.assert_called_once()
        assert result["run_number"] == 1
        assert result["has_response"] is False
        assert result["response_preview"] is None
        assert auto_env.captured["agent_name"] == "reporter"
        assert auto_env.captured["user_id"] is None
        assert "(no prior memory)" in auto_env.captured["message"]
        assert auto_env.guard_cls.return_value.evaluate.call_args.args[0] == "default"

    async def test_context_guard_blocks_run(self, auto_env):
        task = _make_task("autonomous_agent", config={"agent_id": "a1", "autonomous_conversation_id": "c1"})
        db = _make_db({Agent: _make_agent()})
        auto_env.guard.should_block = True
        auto_env.guard.message = "context exhausted"

        result = await st._run_autonomous_agent(task, db)

        assert result["status"] == "failed"
        assert result["error"] == "context exhausted"
        assert result["has_response"] is False
        assert auto_env.captured == {}
        auto_env.flush.assert_not_awaited()

    async def test_memory_conversation_must_belong_to_no_person(self, auto_env):
        """A config pointing at a member's private chat must not make that chat the agent's memory."""
        task = _make_task(
            "autonomous_agent", config={"agent_id": "a1", "autonomous_conversation_id": str(uuid.uuid4())}
        )
        db = _make_db({Agent: _make_agent()})
        auto_env.guard.should_block = True

        await st._run_autonomous_agent(task, db)

        lookup = str(auto_env.async_db.execute.await_args_list[0].args[0])
        assert "conversations.agent_id =" in lookup
        assert "conversations.account_id IS NULL" in lookup

    async def test_context_guard_compacts_memory(self, auto_env):
        task = _make_task("autonomous_agent", config={"agent_id": "a1", "autonomous_conversation_id": "c1"})
        db = _make_db({Agent: _make_agent()})
        auto_env.guard.should_summarize = True
        auto_env.memory.update(
            {
                "summary": "sum",
                "messages": [{"role": "assistant", "content": f"m{i}"} for i in range(5)],
            }
        )

        await st._run_autonomous_agent(task, db)

        prompt = auto_env.captured["message"]
        assert "[Recent messages (compacted due to context limits)]" in prompt
        assert "[NOTE: Conversation history was compacted. Focus on the goal below.]" in prompt
        assert "ASSISTANT: m4" in prompt
        assert "ASSISTANT: m1" not in prompt
        assert "[Summary of previous runs]\nsum" in prompt

    async def test_context_guard_warning_still_runs(self, auto_env):
        task = _make_task("autonomous_agent", config={"agent_id": "a1", "autonomous_conversation_id": "c1"})
        db = _make_db({Agent: _make_agent()})
        auto_env.guard.should_warn = True
        auto_env.events.append(_sse({"type": "chunk", "content": "ok"}))

        result = await st._run_autonomous_agent(task, db)

        assert result["status"] == "success"
        assert result["response_preview"] == "ok"

    async def test_approval_resume_injects_approved_action(self, auto_env):
        task = _make_task(
            "autonomous_agent",
            config={
                "agent_id": "a1",
                "autonomous_conversation_id": "c1",
                "require_approval": True,
                "approval_channel": "chat",
            },
        )
        approval = SimpleNamespace(
            id=uuid.uuid4(), tool_name="send_email", tool_args={"to": "x@example.com"}, notification_channel="slack"
        )
        db = _make_db({Agent: _make_agent(), AgentApprovalRequest: approval})

        def _trigger(kwargs):
            kwargs["shared_state"]["approval_triggered"] = True

        auto_env.hook = _trigger

        result = await st._run_autonomous_agent(task, db, approval_id=str(approval.id))

        assert result["status"] == "awaiting_approval"
        prompt = auto_env.captured["message"]
        assert prompt.startswith("[APPROVED ACTION]\nA human approved the following action via slack.")
        assert "Tool: send_email" in prompt
        assert 'Arguments: {"to": "x@example.com"}' in prompt
        approval_config = auto_env.captured["shared_state"]["approval_config"]
        assert approval_config["agent_name"] == "reporter"
        assert approval_config["approval_mode"] == "smart"
        assert approval_config["approval_timeout_minutes"] == 60
        assert approval_config["approval_channel_config"] == {"conversation_id": "c1"}
        assert approval_config["task_id"] == str(task.id)

    async def test_unknown_approval_falls_back_to_feedback_prefix(self, auto_env):
        task = _make_task("autonomous_agent", config={"agent_id": "a1", "autonomous_conversation_id": "c1"})
        db = _make_db({Agent: _make_agent()})

        await st._run_autonomous_agent(task, db, approval_id="missing", feedback_text="shorter please")

        prompt = auto_env.captured["message"]
        assert prompt.startswith("[USER FEEDBACK ON PREVIOUS DRAFT]")
        assert '"shorter please"' in prompt

    async def test_require_approval_mode_prefix_and_non_chat_channel(self, auto_env):
        task = _make_task(
            "autonomous_agent",
            config={
                "agent_id": "a1",
                "autonomous_conversation_id": "c1",
                "require_approval": True,
                "approval_channel": "slack",
                "approval_channel_config": {"channel": "#ops"},
            },
        )
        db = _make_db({Agent: _make_agent()})

        await st._run_autonomous_agent(task, db)

        assert auto_env.captured["message"].startswith("[HUMAN APPROVAL MODE]")
        approval_config = auto_env.captured["shared_state"]["approval_config"]
        assert approval_config["approval_channel_config"] == {"channel": "#ops"}

    async def test_output_delivery_failure_is_swallowed(self, auto_env):
        task = _make_task("autonomous_agent", config={"agent_id": "a1", "autonomous_conversation_id": "c1"})
        db = _make_db({Agent: _make_agent()})
        auto_env.output_cls.return_value.send_outputs = AsyncMock(side_effect=RuntimeError("slack down"))
        auto_env.events.append(_sse({"type": "chunk", "content": "answer"}))

        result = await st._run_autonomous_agent(task, db)

        assert result["status"] == "success"
        assert result["response_preview"] == "answer"
        auto_env.flush.assert_awaited_once()


# ---------------------------------------------------------------------------
# check_scheduled_tasks / _is_task_due_sync
# ---------------------------------------------------------------------------


class TestCheckScheduledTasks:
    def _check(self, db):
        with (
            patch(f"{MOD}.get_db", return_value=iter([db])),
            patch.object(st.execute_scheduled_task, "delay") as delay,
        ):
            return st.check_scheduled_tasks.run(), delay

    def test_no_active_tasks(self):
        db = _make_db({ScheduledTask: []})
        result, delay = self._check(db)
        assert result == {"status": "success", "due_tasks": 0, "queued_tasks": 0}
        delay.assert_not_called()
        db.commit.assert_not_called()
        db.close.assert_called_once()

    def test_queues_due_tasks_across_batches(self, monkeypatch):
        monkeypatch.setattr(st, "_CHECK_BATCH_SIZE", 2)
        now = datetime.now(UTC)
        due = _make_task(interval_seconds=60)
        not_due = _make_task(interval_seconds=3600, last_run_at=now)
        broken = _make_task(interval_seconds=60)
        db = _make_db({ScheduledTask: []})
        db.query(ScheduledTask).all.side_effect = [[due, not_due], [broken]]
        real_due = st._is_task_due_sync

        def _due(task, when):
            if task is broken:
                raise RuntimeError("bad schedule")
            return real_due(task, when)

        with patch(f"{MOD}._is_task_due_sync", side_effect=_due):
            result, delay = self._check(db)

        assert result == {"status": "success", "due_tasks": 1, "queued_tasks": 1}
        delay.assert_called_once_with(str(due.id))
        assert due.last_run_at is not None
        assert db.commit.call_count == 2
        assert [c.args[0] for c in db.query(ScheduledTask).offset.call_args_list] == [0, 2]

    def test_query_error_rolls_back(self):
        db = _make_db()
        db.query.side_effect = RuntimeError("db down")
        with pytest.raises(RuntimeError, match="db down"):
            self._check(db)
        db.rollback.assert_called_once()
        db.close.assert_called_once()


class TestIsTaskDueSync:
    NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)

    def test_cron_never_run_is_due(self):
        assert st._is_task_due_sync(_make_task(cron_expression="*/5 * * * *"), self.NOW) is True

    def test_cron_due_with_naive_datetimes(self):
        task = _make_task(cron_expression="*/5 * * * *", last_run_at=datetime(2026, 1, 1, 11, 50))
        assert st._is_task_due_sync(task, datetime(2026, 1, 1, 12, 0)) is True

    def test_cron_not_due_yet(self):
        task = _make_task(cron_expression="0 0 * * *", last_run_at=self.NOW - timedelta(minutes=1))
        assert st._is_task_due_sync(task, self.NOW) is False

    def test_invalid_cron_is_not_due(self):
        task = _make_task(cron_expression="not a cron", last_run_at=self.NOW - timedelta(days=1))
        assert st._is_task_due_sync(task, self.NOW) is False

    def test_interval_never_run_is_due(self):
        assert st._is_task_due_sync(_make_task(interval_seconds=30), self.NOW) is True

    @pytest.mark.parametrize(("elapsed", "expected"), [(29, False), (30, True), (90, True)])
    def test_interval_elapsed(self, elapsed, expected):
        task = _make_task(interval_seconds=30, last_run_at=self.NOW - timedelta(seconds=elapsed))
        assert st._is_task_due_sync(task, self.NOW) is expected

    def test_no_schedule_is_never_due(self):
        assert st._is_task_due_sync(_make_task(interval_seconds=0), self.NOW) is False


# ---------------------------------------------------------------------------
# Cleanup / maintenance tasks
# ---------------------------------------------------------------------------


class TestCleanupOldExecutions:
    def test_deletes_and_commits(self):
        db = _make_db()
        db.query(TaskExecution).delete.return_value = 7
        with patch(f"{MOD}.get_db", return_value=iter([db])):
            result = st.cleanup_old_executions.run(days=10)
        assert result == {"status": "success", "deleted_count": 7}
        db.commit.assert_called_once()
        db.close.assert_called_once()

    def test_error_rolls_back(self):
        db = _make_db()
        db.query(TaskExecution).delete.side_effect = RuntimeError("locked")
        with patch(f"{MOD}.get_db", return_value=iter([db])), pytest.raises(RuntimeError, match="locked"):
            st.cleanup_old_executions.run()
        db.rollback.assert_called_once()
        db.commit.assert_not_called()
        db.close.assert_called_once()


class TestCleanupAuditLogs:
    def test_deletes_using_env_retention(self, monkeypatch):
        monkeypatch.setenv("AUDIT_LOG_RETENTION_DAYS", "45")
        session = MagicMock()
        with (
            patch("src.core.database.get_async_session_factory", return_value=_session_factory(session)),
            patch("src.services.activity.activity_log_service.ActivityLogService") as svc_cls,
        ):
            svc_cls.return_value.delete_old_logs = AsyncMock(return_value=12)
            result = st.cleanup_audit_logs.run()

        assert result == {"status": "success", "deleted_count": 12, "retention_days": 45}
        svc_cls.assert_called_once_with(session)
        svc_cls.return_value.delete_old_logs.assert_awaited_once_with(days=45)

    def test_error_propagates(self, monkeypatch):
        monkeypatch.delenv("AUDIT_LOG_RETENTION_DAYS", raising=False)
        with (
            patch("src.core.database.get_async_session_factory", return_value=_session_factory(MagicMock())),
            patch("src.services.activity.activity_log_service.ActivityLogService") as svc_cls,
        ):
            svc_cls.return_value.delete_old_logs = AsyncMock(side_effect=RuntimeError("es down"))
            with pytest.raises(RuntimeError, match="es down"):
                st.cleanup_audit_logs.run()
        svc_cls.return_value.delete_old_logs.assert_awaited_once_with(days=365)


class TestCleanupStaleWebhookEvents:
    def test_marks_stale_events_failed(self):
        events = [
            SimpleNamespace(status="processing", error_message=None, processing_completed_at=None) for _ in range(2)
        ]
        db = _make_db({AgentWebhookEvent: events})
        with patch(f"{MOD}.get_db", return_value=iter([db])):
            result = st.cleanup_stale_webhook_events.run(stale_minutes=15)

        assert result == {"status": "success", "recovered": 2}
        for event in events:
            assert event.status == "failed"
            assert "timed out after 15 minutes" in event.error_message
            assert event.processing_completed_at is not None
        db.commit.assert_called_once()
        db.close.assert_called_once()

    def test_nothing_stale_does_not_commit(self):
        db = _make_db({AgentWebhookEvent: []})
        with patch(f"{MOD}.get_db", return_value=iter([db])):
            result = st.cleanup_stale_webhook_events.run()
        assert result == {"status": "success", "recovered": 0}
        db.commit.assert_not_called()

    def test_error_rolls_back(self):
        db = _make_db()
        db.query.side_effect = RuntimeError("db gone")
        with patch(f"{MOD}.get_db", return_value=iter([db])), pytest.raises(RuntimeError, match="db gone"):
            st.cleanup_stale_webhook_events.run()
        db.rollback.assert_called_once()
        db.close.assert_called_once()


class TestDisableDormantAccounts:
    def test_disables_dormant_accounts(self, monkeypatch):
        monkeypatch.setenv("DORMANT_ACCOUNT_DAYS", "30")
        accounts = [
            SimpleNamespace(id=i, email=f"u{i}@example.com", last_login_at="2020-01-01", status=AccountStatus.ACTIVE)
            for i in range(2)
        ]
        db = _make_db({Account: accounts})
        with patch(f"{MOD}.get_db", return_value=iter([db])):
            result = st.disable_dormant_accounts.run()

        assert result == {"status": "success", "disabled_count": 2, "dormant_days": 30}
        assert all(a.status == AccountStatus.INACTIVE for a in accounts)
        db.commit.assert_called_once()
        db.close.assert_called_once()

    def test_no_dormant_accounts(self, monkeypatch):
        monkeypatch.delenv("DORMANT_ACCOUNT_DAYS", raising=False)
        db = _make_db({Account: []})
        with patch(f"{MOD}.get_db", return_value=iter([db])):
            result = st.disable_dormant_accounts.run()
        assert result == {"status": "success", "disabled_count": 0, "dormant_days": 90}
        db.commit.assert_not_called()

    def test_error_rolls_back(self):
        db = _make_db()
        db.query.side_effect = RuntimeError("db gone")
        with patch(f"{MOD}.get_db", return_value=iter([db])), pytest.raises(RuntimeError, match="db gone"):
            st.disable_dormant_accounts.run()
        db.rollback.assert_called_once()
        db.close.assert_called_once()
