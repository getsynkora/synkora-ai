"""Additional coverage for RuntimeContext lifecycle, shared state and authenticated-client helpers."""

import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.services.agents import runtime_context as rc_module
from src.services.agents.runtime_context import (
    RuntimeContext,
    clear_authenticated_client,
    get_authenticated_client,
    get_runtime_context,
    set_authenticated_client,
)


@pytest.fixture(autouse=True)
def _no_ambient_context():
    """Run every test from a clean 'outside any runtime context' state and restore whatever was there."""
    ctx_token = rc_module._runtime_context.set(None)
    clients_token = rc_module._authenticated_clients.set(None)
    yield
    rc_module._authenticated_clients.reset(clients_token)
    rc_module._runtime_context.reset(ctx_token)


def _ctx(**kwargs) -> RuntimeContext:
    kwargs.setdefault("db_session", None)
    return RuntimeContext(tenant_id=uuid.uuid4(), agent_id=uuid.uuid4(), **kwargs)


class TestContextManager:
    def test_exit_closes_clients_and_clears_context_even_if_close_fails(self):
        good = MagicMock()
        bad = MagicMock()
        bad.close.side_effect = RuntimeError("socket already closed")
        no_close = object()

        with _ctx() as ctx:
            assert get_runtime_context() is ctx
            set_authenticated_client("good", good)
            set_authenticated_client("bad", bad)
            set_authenticated_client("plain", no_close)
            assert get_authenticated_client("good") is good
            assert get_authenticated_client("missing") is None

        good.close.assert_called_once_with()
        bad.close.assert_called_once_with()
        assert get_runtime_context() is None
        assert get_authenticated_client("good") is None

    def test_set_client_outside_context_is_ignored(self):
        assert rc_module._authenticated_clients.get() is None
        set_authenticated_client("github", MagicMock())
        assert rc_module._authenticated_clients.get() is None
        assert get_authenticated_client("github") is None


class TestClearAuthenticatedClient:
    def test_closes_and_removes_client(self):
        client = MagicMock()
        with _ctx():
            set_authenticated_client("gmail", client)
            clear_authenticated_client("gmail")
            assert get_authenticated_client("gmail") is None
            clear_authenticated_client("gmail")  # second call is a no-op
        client.close.assert_called_once_with()

    def test_close_failure_still_removes_client(self):
        client = MagicMock()
        client.close.side_effect = RuntimeError("boom")
        with _ctx():
            set_authenticated_client("jira", client)
            clear_authenticated_client("jira")
            assert get_authenticated_client("jira") is None
        client.close.assert_called_once_with()

    def test_outside_context_is_noop(self):
        clear_authenticated_client("anything")
        assert rc_module._authenticated_clients.get() is None


class TestSharedState:
    def test_state_helpers_recover_from_cleared_state(self):
        ctx = _ctx()
        ctx.shared_state = None

        assert ctx.get_state("k", "fallback") == "fallback"
        assert ctx.get_all_state() == {}

        ctx.set_state("k", "v")
        assert ctx.shared_state == {"k": "v"}
        assert ctx.get_state("k") == "v"

    def test_get_all_state_returns_copy(self):
        ctx = _ctx(shared_state={"a": 1})
        snapshot = ctx.get_all_state()
        snapshot["a"] = 2
        assert ctx.get_state("a") == 1

    def test_child_context_shares_state_but_not_slug_or_registry(self):
        parent = _ctx(agent_slug="parent", shared_state={"plan": "x"}, tool_registry=object(), event_sequence=5)
        child_id = uuid.uuid4()

        child = parent.create_child_context(child_id)

        assert child.agent_id == child_id
        assert child.tenant_id == parent.tenant_id
        assert child.shared_state is parent.shared_state
        assert child.agent_slug is None
        assert child.tool_registry is None
        assert child.event_sequence == 5


class TestScopedDbContext:
    async def test_existing_session_is_reused(self):
        session = MagicMock()
        factory = MagicMock()
        ctx = _ctx(db_session=session, db_session_factory=factory)

        async with ctx.scoped_db_context() as scoped:
            assert scoped is ctx
        factory.assert_not_called()

    async def test_falls_back_to_global_session_factory(self, monkeypatch):
        session = MagicMock(name="short-lived-session")
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=session)
        cm.__aexit__ = AsyncMock(return_value=False)
        factory = MagicMock(return_value=cm)
        monkeypatch.setattr("src.core.database.get_async_session_factory", lambda: factory)
        ctx = _ctx(shared_state={"k": "v"}, agent_slug="slug", llm_call_index=3)

        async with ctx.scoped_db_context() as scoped:
            assert scoped is not ctx
            assert scoped.db_session is session
            assert scoped.shared_state is ctx.shared_state
            assert scoped.agent_slug == "slug"
            assert scoped.llm_call_index == 3
            cm.__aexit__.assert_not_awaited()

        cm.__aexit__.assert_awaited_once()
        assert ctx.db_session is None
