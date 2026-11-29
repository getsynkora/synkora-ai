"""Tests for handoff_tools_registry's concurrent credential resolution.

Regression for: handoff_to_human() fans out six _try_create_*_ticket/lead/
conversation helpers via asyncio.gather(), and each one built a
CredentialResolver straight off the shared runtime_context -- meaning all six
concurrent coroutines hit the ONE shared AsyncSession at the same time.
SQLAlchemy's AsyncSession isn't safe for concurrent use, so whenever two
configured providers needed the DB at once, this raised:

    InvalidRequestError: This session is provisioning a new connection;
    concurrent operations are not permitted

Production trace: /api/v1/widgets/chat -> credential_resolver.get_intercom_credentials.
"""

import asyncio
from unittest.mock import patch

import pytest

from src.services.agents.tool_registrations.handoff_tools_registry import (
    _isolated_credential_context,
    _try_create_intercom_conversation,
    _try_create_zendesk_ticket,
)


class _PoisonedSession:
    """Stands in for runtime_context's shared session -- touching it directly is a bug."""

    async def execute(self, *args, **kwargs):
        raise AssertionError("shared runtime_context.db_session must not be used directly")


class _FakeSession:
    def __init__(self, session_id: int):
        self.session_id = session_id
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        self.closed = True


class _FakeRuntimeContext:
    def __init__(self, db_session, db_session_factory=None, shared_state=None):
        self.db_session = db_session
        self.db_session_factory = db_session_factory
        self.shared_state = shared_state or {}

    def with_db_session(self, session):
        return _FakeRuntimeContext(
            db_session=session, db_session_factory=self.db_session_factory, shared_state=self.shared_state
        )


@pytest.mark.unit
@pytest.mark.asyncio
class TestIsolatedCredentialContext:
    async def test_opens_a_fresh_session_instead_of_the_shared_one(self):
        shared_session = _PoisonedSession()
        created: list[_FakeSession] = []

        def factory():
            session = _FakeSession(len(created))
            created.append(session)
            return session

        rc = _FakeRuntimeContext(db_session=shared_session, db_session_factory=factory)

        async with _isolated_credential_context(rc) as isolated_ctx:
            assert isolated_ctx.db_session is not shared_session
            assert isolated_ctx.db_session is created[0]

        assert created[0].closed is True

    async def test_falls_back_to_global_session_factory_when_none_set(self):
        rc = _FakeRuntimeContext(db_session=_PoisonedSession(), db_session_factory=None)
        fallback_session = _FakeSession(99)

        with patch(
            "src.core.database.get_async_session_factory",
            return_value=lambda: fallback_session,
        ):
            async with _isolated_credential_context(rc) as isolated_ctx:
                assert isolated_ctx.db_session is fallback_session

    async def test_concurrent_calls_each_get_their_own_session(self):
        """Two overlapping isolated contexts must never hand out the same session."""
        shared_session = _PoisonedSession()
        created: list[_FakeSession] = []
        lock_order: list[int] = []

        def factory():
            session = _FakeSession(len(created))
            created.append(session)
            return session

        rc = _FakeRuntimeContext(db_session=shared_session, db_session_factory=factory)

        async def resolve_one(tag: int):
            async with _isolated_credential_context(rc) as isolated_ctx:
                lock_order.append(tag)
                await asyncio.sleep(0)  # yield control, simulating real DB latency
                return isolated_ctx.db_session

        s1, s2 = await asyncio.gather(resolve_one(1), resolve_one(2))
        assert s1 is not s2
        assert s1 is not shared_session
        assert s2 is not shared_session


@pytest.mark.unit
@pytest.mark.asyncio
class TestHandoffHelpersRunConcurrentlyWithoutSharingASession:
    async def test_zendesk_and_intercom_helpers_never_touch_the_shared_session(self):
        """The actual production bug: each helper must build its resolver off an
        isolated session, not runtime_context's shared one -- catches a regression
        back to `CredentialResolver(runtime_context)`."""
        shared_session = _PoisonedSession()
        seen_sessions: list[object] = []

        def factory():
            return _FakeSession(id(object()))

        rc = _FakeRuntimeContext(db_session=shared_session, db_session_factory=factory)

        class _RecordingResolver:
            def __init__(self, ctx):
                seen_sessions.append(ctx.db_session)
                self.ctx = ctx

            async def get_zendesk_credentials(self, _name):
                return None

            async def get_intercom_credentials(self, _name):
                return None

        with patch(
            "src.services.agents.credential_resolver.CredentialResolver",
            _RecordingResolver,
        ):
            results = await asyncio.gather(
                _try_create_zendesk_ticket(rc, "refund request", ""),
                _try_create_intercom_conversation(rc, "refund request", ""),
            )

        assert results == [None, None]
        assert len(seen_sessions) == 2
        assert all(s is not shared_session for s in seen_sessions)


class _HandoffSession:
    """A session holding one conversation and its agent's tenant."""

    def __init__(self, conversation, tenant_id):
        from unittest.mock import MagicMock

        self.conversation = conversation
        self.tenant_id = tenant_id
        self.committed = False
        self._result = MagicMock()
        self._result.scalar_one_or_none.return_value = conversation
        self._result.scalars.return_value.all.return_value = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def execute(self, *args, **kwargs):
        return self._result

    async def commit(self):
        self.committed = True

    async def scalar(self, *args, **kwargs):
        return self.tenant_id


@pytest.mark.unit
@pytest.mark.asyncio
class TestHandoffTellsTheWorkspacesWebhooks:
    async def _run(self, status):
        import uuid
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from src.services.agents.tool_registrations import handoff_tools_registry as module

        conversation = SimpleNamespace(id=uuid.uuid4(), agent_id=uuid.uuid4(), handoff_status=status)
        tenant_id = uuid.uuid4()
        session = _HandoffSession(conversation, tenant_id)
        runtime_context = _FakeRuntimeContext(
            db_session=_PoisonedSession(), shared_state={"conversation_id": str(conversation.id)}
        )
        helpers = [name for name in dir(module) if name.startswith("_try_create_")]
        patches = [patch.object(module, name, AsyncMock(return_value=None)) for name in helpers]
        for p in patches:
            p.start()
        try:
            with (
                patch("src.core.database.get_async_session_factory", return_value=lambda: session),
                patch("src.services.outbound_webhooks.emit_event", new=AsyncMock(return_value=1)) as emit,
            ):
                await module.handoff_to_human("rider wants a refund", {"_runtime_context": runtime_context})
        finally:
            for p in patches:
                p.stop()
        return emit, conversation, tenant_id

    async def test_a_new_handoff_sends_handoff_created_to_the_agents_tenant(self):
        emit, conversation, tenant_id = await self._run("none")
        emit.assert_awaited_once()
        _db, sent_tenant, event_type, data = emit.await_args.args
        assert (sent_tenant, event_type) == (tenant_id, "handoff.created")
        assert data == {"conversation_id": str(conversation.id), "agent_id": str(conversation.agent_id)}

    async def test_an_already_active_handoff_sends_nothing(self):
        emit, _conversation, _tenant = await self._run("active")
        emit.assert_not_awaited()
