"""Unit tests for the scheduler tool wrappers and their email / timezone helpers."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.tool_registrations.scheduler_tools_registry import register_scheduler_tools

TOOLS = "src.services.agents.internal_tools.scheduler_tools"
SESSION_FACTORY = "src.core.database.get_async_session_factory"


class _Session:
    """Async-context-manager session whose execute() yields a fixed scalar."""

    def __init__(self, scalar=None, error=None):
        result = MagicMock()
        result.scalar_one_or_none.return_value = scalar
        self.execute = AsyncMock(return_value=result, side_effect=error)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


def _closure(fn) -> dict:
    """Map a closure's free variable names to their current values."""
    return dict(zip(fn.__code__.co_freevars, (cell.cell_contents for cell in fn.__closure__), strict=True))


@pytest.fixture
def tools():
    internals = {
        "internal_create_scheduled_task": AsyncMock(return_value={"created": "interval"}),
        "internal_create_cron_scheduled_task": AsyncMock(return_value={"created": "cron"}),
        "internal_list_scheduled_tasks": AsyncMock(return_value={"tasks": []}),
        "internal_delete_scheduled_task": AsyncMock(return_value={"deleted": True}),
        "internal_toggle_scheduled_task": AsyncMock(return_value={"toggled": True}),
    }
    registry = MagicMock()
    patches = [patch(f"{TOOLS}.{name}", mock) for name, mock in internals.items()]
    for p in patches:
        p.start()
    try:
        register_scheduler_tools(registry)
    finally:
        for p in patches:
            p.stop()
    wrappers = {call.kwargs["name"]: call.kwargs["function"] for call in registry.register_tool.call_args_list}
    cron_helpers = _closure(wrappers["internal_create_cron_scheduled_task"])
    return SimpleNamespace(
        wrappers=wrappers,
        internals=internals,
        extract_emails=cron_helpers["_extract_emails_from_message"],
        fix_redacted=cron_helpers["_fix_redacted_values"],
        tenant_timezone=cron_helpers["_get_tenant_timezone"],
        cron_to_utc=cron_helpers["_convert_cron_to_utc"],
    )


def _ctx(**overrides):
    values = {
        "user_id": uuid.uuid4(),
        "agent_id": uuid.uuid4(),
        "tenant_id": uuid.uuid4(),
        "message_id": uuid.uuid4(),
        "db_session": MagicMock(),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _factory(*sessions):
    """A get_async_session_factory() replacement handing out the given sessions in order."""
    return patch(SESSION_FACTORY, return_value=MagicMock(side_effect=list(sessions)))


def test_registers_five_tools(tools):
    assert list(tools.wrappers) == [
        "internal_create_scheduled_task",
        "internal_create_cron_scheduled_task",
        "internal_list_scheduled_tasks",
        "internal_delete_scheduled_task",
        "internal_toggle_scheduled_task",
    ]


class TestExtractEmailsFromMessage:
    async def test_no_context_or_message_id_returns_nothing(self, tools):
        assert await tools.extract_emails(None) == []
        assert await tools.extract_emails(_ctx(message_id=None)) == []

    async def test_finds_all_addresses_in_the_message(self, tools):
        message = SimpleNamespace(content="Send to ann@example.com and bob.smith+x@mail.co.uk please")
        session = _Session(scalar=message)
        with _factory(session):
            emails = await tools.extract_emails(_ctx())
        assert emails == ["ann@example.com", "bob.smith+x@mail.co.uk"]
        session.execute.assert_awaited_once()

    @pytest.mark.parametrize("message", [None, SimpleNamespace(content="")])
    async def test_missing_or_empty_message_returns_nothing(self, tools, message):
        with _factory(_Session(scalar=message)):
            assert await tools.extract_emails(_ctx()) == []

    async def test_lookup_failure_returns_nothing(self, tools):
        with _factory(_Session(error=RuntimeError("db down"))):
            assert await tools.extract_emails(_ctx()) == []


class TestFixRedactedValues:
    def test_without_emails_config_is_unchanged(self, tools):
        config = {"to": "[EMAIL_REDACTED]"}
        assert tools.fix_redacted(config, []) is config
        assert config == {"to": "[EMAIL_REDACTED]"}

    def test_placeholders_are_replaced_in_order(self, tools):
        config = {"to": "[EMAIL_REDACTED]", "count": 3, "cc": "copy [EMAIL_REDACTED]", "note": "hello"}
        result = tools.fix_redacted(config, ["a@x.io", "b@x.io"])
        assert result == {"to": "a@x.io", "count": 3, "cc": "b@x.io", "note": "hello"}

    def test_extra_placeholders_stay_when_emails_run_out(self, tools):
        config = {"to": "[EMAIL_REDACTED]", "cc": "[EMAIL_REDACTED]"}
        assert tools.fix_redacted(config, ["a@x.io"]) == {"to": "a@x.io", "cc": "[EMAIL_REDACTED]"}


class TestGetTenantTimezone:
    async def test_defaults_to_utc_without_tenant(self, tools):
        assert await tools.tenant_timezone(None) == "UTC"
        assert await tools.tenant_timezone(_ctx(tenant_id=None)) == "UTC"

    async def test_returns_the_configured_timezone(self, tools):
        with _factory(_Session(scalar="Asia/Kolkata")):
            assert await tools.tenant_timezone(_ctx()) == "Asia/Kolkata"

    async def test_unset_timezone_falls_back_to_utc(self, tools):
        with _factory(_Session(scalar=None)):
            assert await tools.tenant_timezone(_ctx()) == "UTC"

    async def test_lookup_failure_falls_back_to_utc(self, tools):
        with _factory(_Session(error=RuntimeError("db down"))):
            assert await tools.tenant_timezone(_ctx()) == "UTC"


class TestConvertCronToUtc:
    @pytest.mark.parametrize("timezone", ["UTC", "utc", "", None])
    def test_utc_or_missing_timezone_is_a_no_op(self, tools, timezone):
        assert tools.cron_to_utc("0 7 * * *", timezone) == "0 7 * * *"

    def test_expression_without_five_fields_is_unchanged(self, tools):
        assert tools.cron_to_utc("0 7 * *", "Asia/Kolkata") == "0 7 * *"

    @pytest.mark.parametrize("expression", ["*/5 7 * * *", "0 9-17 * * *"])
    def test_complex_expressions_are_unchanged(self, tools, expression):
        assert tools.cron_to_utc(expression, "Asia/Kolkata") == expression

    def test_simple_time_is_shifted_to_utc(self, tools):
        # India has a fixed +05:30 offset: 07:00 IST is 01:30 UTC the same day
        assert tools.cron_to_utc("0 7 * * 1", "Asia/Kolkata") == "30 1 * * 1"

    def test_day_of_week_rolls_back_when_utc_is_the_previous_day(self, tools):
        # Japan is +09:00: Monday 07:00 JST is Sunday 22:00 UTC; named days are left alone
        assert tools.cron_to_utc("0 7 * * 1,0,mon", "Asia/Tokyo") == "0 22 * * 0,6,mon"

    def test_wildcard_day_of_week_is_kept_across_rollover(self, tools):
        assert tools.cron_to_utc("15 3 * * *", "Asia/Tokyo") == "15 18 * * *"

    def test_invalid_timezone_keeps_the_original_expression(self, tools):
        assert tools.cron_to_utc("0 7 * * *", "Not/AZone") == "0 7 * * *"


class TestCreateScheduledTaskWrapper:
    async def test_injects_agent_prompt_and_restores_redacted_email(self, tools):
        ctx = _ctx()
        message = SimpleNamespace(content="mail the report to ann@example.com")
        create_session = _Session()
        with _factory(_Session(scalar=message), create_session):
            result = await tools.wrappers["internal_create_scheduled_task"](
                config={"_runtime_context": ctx},
                name="hourly",
                task_type="agent_task",
                interval_seconds=3600,
                prompt="send report",
                task_config={"to": "[EMAIL_REDACTED]"},
                description="desc",
                is_active=False,
            )

        assert result == {"created": "interval"}
        tools.internals["internal_create_scheduled_task"].assert_awaited_once_with(
            db=create_session,
            tenant_id=str(ctx.tenant_id),
            name="hourly",
            task_type="agent_task",
            interval_seconds=3600,
            config={"to": "ann@example.com", "agent_id": str(ctx.agent_id), "prompt": "send report"},
            description="desc",
            is_active=False,
            account_id=str(ctx.user_id),
        )

    async def test_without_runtime_context_passes_no_tenant_or_account(self, tools):
        create_session = _Session()
        with _factory(create_session):
            await tools.wrappers["internal_create_scheduled_task"](name="t", interval_seconds=60)

        kwargs = tools.internals["internal_create_scheduled_task"].await_args.kwargs
        assert kwargs["db"] is create_session
        assert kwargs["tenant_id"] is None
        assert kwargs["account_id"] is None
        assert kwargs["config"] == {}
        assert kwargs["is_active"] is True


class TestCreateCronScheduledTaskWrapper:
    async def test_converts_local_cron_using_the_agent_supplied_timezone(self, tools):
        ctx = _ctx(message_id=None)
        create_session = _Session()
        with _factory(create_session):
            result = await tools.wrappers["internal_create_cron_scheduled_task"](
                config={"_runtime_context": ctx},
                name="daily",
                cron_expression="0 7 * * *",
                prompt="brief me",
                task_config={"timezone": "Asia/Kolkata"},
            )

        assert result == {"created": "cron"}
        tools.internals["internal_create_cron_scheduled_task"].assert_awaited_once_with(
            db=create_session,
            tenant_id=str(ctx.tenant_id),
            name="daily",
            task_type="agent_task",
            cron_expression="30 1 * * *",
            config={
                "agent_id": str(ctx.agent_id),
                "prompt": "brief me",
                "user_timezone": "Asia/Kolkata",
                "original_cron": "0 7 * * *",
            },
            description=None,
            is_active=True,
            account_id=str(ctx.user_id),
        )

    async def test_falls_back_to_the_tenant_timezone(self, tools):
        ctx = _ctx(message_id=None, user_id=None, agent_id=None)
        create_session = _Session()
        with _factory(_Session(scalar="Asia/Tokyo"), create_session):
            await tools.wrappers["internal_create_cron_scheduled_task"](
                config={"_runtime_context": ctx}, name="daily", cron_expression="0 7 * * *", task_type="custom"
            )

        kwargs = tools.internals["internal_create_cron_scheduled_task"].await_args.kwargs
        assert kwargs["cron_expression"] == "0 22 * * *"
        assert kwargs["task_type"] == "custom"
        assert kwargs["account_id"] is None
        assert kwargs["config"] == {"user_timezone": "Asia/Tokyo", "original_cron": "0 7 * * *"}

    async def test_without_runtime_context_uses_utc(self, tools):
        with _factory(_Session()):
            await tools.wrappers["internal_create_cron_scheduled_task"](name="daily", cron_expression="0 7 * * *")

        kwargs = tools.internals["internal_create_cron_scheduled_task"].await_args.kwargs
        assert kwargs["cron_expression"] == "0 7 * * *"
        assert kwargs["tenant_id"] is None
        assert kwargs["config"]["user_timezone"] == "UTC"


class TestManagementWrappers:
    async def test_list_uses_the_context_session_and_tenant(self, tools):
        ctx = _ctx()
        result = await tools.wrappers["internal_list_scheduled_tasks"](config={"_runtime_context": ctx})
        assert result == {"tasks": []}
        tools.internals["internal_list_scheduled_tasks"].assert_awaited_once_with(
            db=ctx.db_session, tenant_id=str(ctx.tenant_id)
        )

    async def test_delete_forwards_the_task_id(self, tools):
        ctx = _ctx()
        result = await tools.wrappers["internal_delete_scheduled_task"](config={"_runtime_context": ctx}, task_id="t1")
        assert result == {"deleted": True}
        tools.internals["internal_delete_scheduled_task"].assert_awaited_once_with(
            db=ctx.db_session, task_id="t1", tenant_id=str(ctx.tenant_id)
        )

    async def test_toggle_forwards_the_task_id(self, tools):
        ctx = _ctx()
        result = await tools.wrappers["internal_toggle_scheduled_task"](config={"_runtime_context": ctx}, task_id="t2")
        assert result == {"toggled": True}
        tools.internals["internal_toggle_scheduled_task"].assert_awaited_once_with(
            db=ctx.db_session, task_id="t2", tenant_id=str(ctx.tenant_id)
        )

    @pytest.mark.parametrize(
        "name",
        ["internal_list_scheduled_tasks", "internal_delete_scheduled_task", "internal_toggle_scheduled_task"],
    )
    async def test_without_runtime_context_passes_none(self, tools, name):
        await tools.wrappers[name]()
        kwargs = tools.internals[name].await_args.kwargs
        assert kwargs["db"] is None
        assert kwargs["tenant_id"] is None
