"""A chat must not sit on a pool connection between steps: holding one while waiting for another stalls every chat
once as many are in progress as the pool has connections."""

import inspect
from unittest.mock import AsyncMock, MagicMock

from src.services.agents import chat_stream_service as module
from src.services.agents.chat_stream_service import ChatStreamService, _release_connection


def _session(in_transaction: bool) -> MagicMock:
    session = MagicMock()
    session.in_transaction.return_value = in_transaction
    session.commit = AsyncMock()
    return session


async def test_an_open_transaction_is_ended_so_the_connection_goes_back_to_the_pool():
    session = _session(in_transaction=True)
    await _release_connection(session)
    session.commit.assert_awaited_once()


async def test_a_session_holding_nothing_is_left_alone():
    session = _session(in_transaction=False)
    await _release_connection(session)
    session.commit.assert_not_awaited()


async def test_a_failure_to_release_never_breaks_the_chat():
    session = _session(in_transaction=True)
    session.commit.side_effect = RuntimeError("connection lost")
    await _release_connection(session)  # no exception


def test_the_reply_path_releases_before_every_step_that_opens_its_own_session():
    """The order in the source is the contract: the release comes before the paused-chat, billing and quota checks,
    again after the agent's tools are loaded, and once more for a caller's session before the model is called."""
    source = inspect.getsource(ChatStreamService._stream_agent_response)
    releases = [i for i in range(len(source)) if source.startswith("await _release_connection(db)", i)]
    assert len(releases) == 3
    assert releases[0] < source.index("await _chat_paused(")
    assert source.index("self._load_agent_resources(") < releases[1] < source.index("self._retrieve_rag_context(")
    assert source.index("await asyncio.shield(db.close())") < releases[2] < source.index("self._stream_with_tools(")


def test_loading_the_agents_tools_gives_the_connection_back_before_its_own_reads():
    # The reads run together on sessions of their own; the caller's connection must be released first, or each
    # chat would hold one connection while waiting for another.
    source = inspect.getsource(ChatStreamService._load_agent_resources)
    assert source.index("await _release_connection(db)") < source.index("asyncio.gather(")
    assert "get_async_session_factory" not in source
    assert hasattr(module, "_release_connection")
