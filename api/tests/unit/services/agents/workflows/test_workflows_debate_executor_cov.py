"""Unit tests for DebateExecutor (AI War Room orchestration) — DB, chat stream and HTTP are mocked."""

import json
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from src.services.agents.workflows import debate_executor as debate_mod
from src.services.agents.workflows.debate_executor import DebateExecutor

TENANT_ID = "tenant-1"


def _sse(payload: dict) -> str:
    return f"data: {json.dumps(payload)}\n\n"


def _session(**overrides):
    values = {
        "participants": [],
        "messages": None,
        "topic": "Tabs vs spaces",
        "rounds": 1,
        "debate_metadata": None,
        "tenant_id": TENANT_ID,
        "synthesizer_agent_id": None,
        "status": "pending",
        "current_round": 0,
        "verdict": None,
        "completed_at": None,
        "external_responses": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _db(*agents):
    """AsyncSession mock whose successive execute() calls return the given agents."""
    db = AsyncMock()
    results = []
    for agent in agents:
        result = MagicMock()
        result.scalar_one_or_none.return_value = agent
        results.append(result)
    db.execute.side_effect = results
    return db


class _FakeStream:
    """Stand-in for ChatStreamService: replays scripted SSE lines per call."""

    def __init__(self, scripts):
        self.scripts = list(scripts)
        self.calls: list[dict] = []

    async def stream_agent_response(self, **kwargs):
        self.calls.append(kwargs)
        script = self.scripts.pop(0)
        for item in script:
            if isinstance(item, Exception):
                raise item
            yield item


@pytest.fixture
def patch_services():
    """Patch the lazily imported agent services; returns a setter for the fake stream service."""
    with ExitStack() as stack:
        stack.enter_context(patch("src.services.agents.agent_manager.AgentManager"))
        stack.enter_context(patch("src.services.agents.agent_loader_service.AgentLoaderService"))
        stack.enter_context(patch("src.services.agents.chat_service.ChatService"))
        stream_cls = stack.enter_context(patch("src.services.agents.chat_stream_service.ChatStreamService"))

        def _install(scripts):
            fake = _FakeStream(scripts)
            stream_cls.return_value = fake
            return fake

        yield _install


async def _run(executor, session):
    events = []
    async for raw in executor.execute_debate(session):
        assert raw.startswith("data: ")
        events.append(json.loads(raw[6:]))
    return events


@pytest.mark.unit
class TestExecuteDebateInternalAgents:
    async def test_full_debate_with_pr_context_and_verdict(self, patch_services):
        participants = [
            {"id": "p1", "agent_name": "Pro", "agent_id": "agent-1", "role": "advocate", "color": "#111111"},
            {"id": "p2", "agent_name": "NoAgent"},
            {"id": "p3", "agent_name": "Ghost", "agent_id": "agent-missing"},
        ]
        session = _session(
            participants=participants,
            synthesizer_agent_id="synth-1",
            debate_metadata={
                "context": {
                    "type": "github_pr",
                    "pr_title": "Add caching",
                    "repo_full_name": "acme/api",
                    "pr_author": "dev",
                    "pr_base_branch": "main",
                    "pr_head_branch": "feature",
                    "pr_description": "Speeds things up",
                    "pr_files_changed": ["a.py", "b.py"],
                    "pr_diff": "+cache = {}",
                }
            },
        )
        agent = SimpleNamespace(agent_name="pro-agent", slug="pro-slug")
        synth = SimpleNamespace(agent_name="Judge", slug="judge")
        db = _db(agent, None, synth)
        fake = patch_services(
            [
                [
                    "event: ping\n\n",
                    "data: {not json}\n\n",
                    _sse({"type": "error", "error": "minor"}),
                    _sse({"type": "chunk", "content": "Hello "}),
                    _sse({"type": "status"}),
                    _sse({"type": "chunk", "content": "world"}),
                ],
                [
                    ": keepalive\n\n",
                    "data: {broken\n\n",
                    _sse({"type": "chunk", "content": "Pro "}),
                    _sse({"type": "done"}),
                    _sse({"type": "chunk", "content": "wins"}),
                ],
            ]
        )

        events = await _run(DebateExecutor(db), session)

        assert [e["type"] for e in events] == [
            "debate_start",
            "round_start",
            "participant_start",
            "participant_chunk",
            "participant_chunk",
            "participant_done",
            "round_end",
            "synthesis_start",
            "synthesis_chunk",
            "synthesis_chunk",
            "verdict",
            "debate_end",
        ]
        start = events[0]
        assert start["topic"] == "Tabs vs spaces"
        assert start["rounds"] == 1
        assert [p["id"] for p in start["participants"]] == ["p1", "p2", "p3"]
        assert events[2] == {
            "type": "participant_start",
            "participant_id": "p1",
            "agent_name": "Pro",
            "round": 1,
            "color": "#111111",
        }
        assert events[5]["content"] == "Hello world"
        assert events[10]["content"] == "Pro wins"
        assert events[11]["status"] == "completed"

        # Debate prompt carries topic, role, PR context and the (empty) history marker
        debate_call, synth_call = fake.calls
        prompt = debate_call["message"]
        assert debate_call["agent_name"] == "pro-slug"
        assert debate_call["trigger_source"] == "war_room"
        assert debate_call["db"] is db
        assert "Topic: Tabs vs spaces" in prompt
        assert "Your role in this debate: advocate." in prompt
        assert "This is round 1 of 1." in prompt
        assert "PR Title: Add caching" in prompt
        assert "Repository: acme/api" in prompt
        assert "Author: dev" in prompt
        assert "Branch: feature -> main" in prompt
        assert "PR Description:\nSpeeds things up" in prompt
        assert "Files Changed (2):\n  - a.py\n  - b.py" in prompt
        assert "```diff\n+cache = {}\n```" in prompt
        assert "(No prior messages)" in prompt

        # Synthesizer sees the full transcript plus the context
        assert synth_call["agent_name"] == "Judge"
        assert synth_call["trigger_detail"] == "Verdict synthesis"
        assert "[Pro] (Round 1): Hello world" in synth_call["message"]
        assert "[Context]\nPR Title: Add caching" in synth_call["message"]

        # Session state persisted
        assert session.status == "completed"
        assert session.current_round == 1
        assert session.verdict == "Pro wins"
        assert session.completed_at is not None
        assert len(session.messages) == 2
        debate_msg, verdict_msg = session.messages
        assert debate_msg["participant_id"] == "p1"
        assert debate_msg["content"] == "Hello world"
        assert debate_msg["is_verdict"] is False
        assert debate_msg["is_external"] is False
        assert verdict_msg["participant_id"] == "synthesizer"
        assert verdict_msg["agent_name"] == "Judge"
        assert verdict_msg["round"] == 2
        assert verdict_msg["is_verdict"] is True
        assert db.commit.await_count >= 4
        assert db.execute.await_count == 3

    async def test_text_context_multi_round_history_and_stream_failure(self, patch_services):
        participants = [{"id": "p1", "agent_id": "agent-1", "agent_name": ""}]
        session = _session(
            participants=participants,
            rounds=2,
            messages=[{"agent_name": "Earlier", "round": 0, "content": "seed"}],
            debate_metadata={"context": {"type": "text", "text": "Background brief"}},
            synthesizer_agent_id="synth-missing",
        )
        agent = SimpleNamespace(agent_name="fallback-name", slug=None)
        db = _db(agent, agent, None)
        fake = patch_services(
            [
                [_sse({"type": "chunk", "content": "partial"}), RuntimeError("llm exploded")],
                [_sse({"type": "chunk"})],
            ]
        )

        events = await _run(DebateExecutor(db), session)

        types = [e["type"] for e in events]
        assert types.count("round_start") == 2
        assert types.count("participant_done") == 2
        assert "synthesis_start" in types
        assert "verdict" not in types
        assert types[-1] == "debate_end"

        # Participant name falls back to the DB agent name; default colour applied
        starts = [e for e in events if e["type"] == "participant_start"]
        assert starts[0]["agent_name"] == "fallback-name"
        assert starts[0]["color"] == "#6366f1"

        # A stream failure keeps what was received and the debate carries on
        dones = [e for e in events if e["type"] == "participant_done"]
        assert dones[0]["content"] == "partial"
        assert dones[1]["content"] == ""

        round1, round2 = fake.calls
        assert round1["agent_name"] == "fallback-name"
        assert "[Context]\nBackground brief" in round1["message"]
        assert "Your role in this debate" not in round1["message"]
        assert "[Earlier] (Round 0): seed" in round1["message"]
        assert "[fallback-name] (Round 1): partial" in round2["message"]

        assert session.verdict is None
        assert session.status == "completed"
        assert [m["content"] for m in session.messages] == ["seed", "partial", ""]

    async def test_no_context_and_no_synthesizer(self, patch_services):
        session = _session(
            participants=[{"id": "p1", "agent_id": "agent-1", "agent_name": "Solo"}],
            debate_metadata={"context": {"type": "text"}},
        )
        db = _db(SimpleNamespace(agent_name="solo", slug="solo"))
        fake = patch_services([[_sse({"type": "chunk", "content": "ok"})]])

        events = await _run(DebateExecutor(db), session)

        assert "synthesis_start" not in [e["type"] for e in events]
        assert "[Context]" not in fake.calls[0]["message"]
        assert session.status == "completed"
        assert session.messages[0]["content"] == "ok"


@pytest.mark.unit
class TestExternalParticipants:
    async def test_callback_mode_records_external_message(self, patch_services):
        participant = {
            "id": "ext-1",
            "agent_name": "Outsider",
            "is_external": True,
            "callback_url": "https://agent.example.com/hook",
            "auth_token": "s3cret",
            "color": "#000000",
        }
        session = _session(participants=[participant])
        db = _db()
        patch_services([])
        response = MagicMock()
        response.json.return_value = {"content": "External view"}

        with patch.object(debate_mod, "post_public_json", new=AsyncMock(return_value=response)) as post:
            events = await _run(DebateExecutor(db), session)

        assert [e["type"] for e in events] == [
            "debate_start",
            "round_start",
            "participant_start",
            "participant_chunk",
            "participant_done",
            "round_end",
            "debate_end",
        ]
        assert events[2]["is_external"] is True
        assert events[3]["content"] == "External view"
        assert events[4] == {
            "type": "participant_done",
            "participant_id": "ext-1",
            "agent_name": "Outsider",
            "round": 1,
            "content": "External view",
            "color": "#000000",
            "is_external": True,
        }
        # Credentials never leak into the public debate_start payload
        assert "auth_token" not in events[0]["participants"][0]
        assert "callback_url" not in events[0]["participants"][0]

        args, kwargs = post.await_args
        assert args[0] == "https://agent.example.com/hook"
        assert args[1]["debate_topic"] == "Tabs vs spaces"
        assert args[1]["round"] == 1
        assert args[1]["total_rounds"] == 1
        assert args[1]["prior_messages"] == "(No prior messages)"
        assert kwargs["headers"]["Authorization"] == "Bearer s3cret"
        assert kwargs["timeout"] == debate_mod.EXTERNAL_AGENT_TIMEOUT

        assert session.messages[0]["is_external"] is True
        assert session.messages[0]["content"] == "External view"
        db.execute.assert_not_awaited()

    async def test_push_mode_uses_submitted_response(self):
        session = _session()
        db = AsyncMock()
        executor = DebateExecutor(db)
        participant = {"id": "ext-2", "is_external": True}

        with patch.object(executor, "_wait_for_external_push", new=AsyncMock(return_value="pushed text")) as wait:
            messages: list[dict] = []
            events = [
                json.loads(raw[6:])
                async for raw in executor._handle_external_participant(
                    session, participant, 2, 3, "topic", "ctx", messages
                )
            ]

        wait.assert_awaited_once_with(session=session, participant_id="ext-2", round_num=2)
        assert events[0]["agent_name"] == "External Agent"
        assert events[0]["color"] == "#8b5cf6"
        assert events[1]["content"] == "pushed text"
        assert messages[0]["round"] == 2
        assert session.messages is messages
        db.commit.assert_awaited_once()

    async def test_missing_response_is_replaced_with_placeholder(self):
        session = _session()
        executor = DebateExecutor(AsyncMock())
        participant = {"id": "ext-3", "agent_name": "Silent", "is_external": True, "callback_url": "https://x.test"}

        with patch.object(executor, "_call_external_callback", new=AsyncMock(return_value=None)) as callback:
            messages: list[dict] = []
            events = [
                json.loads(raw[6:])
                async for raw in executor._handle_external_participant(
                    session, participant, 1, 2, "topic", "ctx", messages
                )
            ]

        callback.assert_awaited_once_with(
            callback_url="https://x.test",
            auth_token=None,
            topic="topic",
            round_num=1,
            total_rounds=2,
            context_block="ctx",
        )
        expected = "[Silent did not respond in time for round 1]"
        assert events[1]["content"] == expected
        assert events[2]["content"] == expected
        assert messages[0]["content"] == expected


@pytest.mark.unit
class TestCallExternalCallback:
    async def _call(self, *, auth_token=None, **post_kwargs):
        executor = DebateExecutor(AsyncMock())
        with patch.object(debate_mod, "post_public_json", new=AsyncMock(**post_kwargs)) as post:
            result = await executor._call_external_callback("https://cb.test", auth_token, "T", 1, 3, "prior")
        return result, post

    @pytest.mark.parametrize(
        ("body", "expected"),
        [
            ({"content": "c", "response": "r"}, "c"),
            ({"response": "r", "message": "m"}, "r"),
            ({"message": "m"}, "m"),
            ({"other": 1}, "{'other': 1}"),
            (["a", "b"], "['a', 'b']"),
        ],
    )
    async def test_response_shapes(self, body, expected):
        response = MagicMock()
        response.json.return_value = body
        result, post = await self._call(return_value=response)
        assert result == expected
        kwargs = post.await_args.kwargs
        assert kwargs["headers"] == {"Content-Type": "application/json"}
        assert kwargs["max_bytes"] == 100000
        assert "round 1 of 3" in post.await_args.args[1]["instructions"]

    async def test_auth_token_sent_as_bearer(self):
        response = MagicMock()
        response.json.return_value = {"content": "ok"}
        _, post = await self._call(auth_token="tok", return_value=response)
        assert post.await_args.kwargs["headers"]["Authorization"] == "Bearer tok"

    async def test_timeout_returns_none(self):
        result, _ = await self._call(side_effect=httpx.ReadTimeout("slow"))
        assert result is None

    async def test_other_errors_return_none(self):
        result, _ = await self._call(side_effect=ValueError("blocked host"))
        assert result is None


@pytest.mark.unit
class TestWaitForExternalPush:
    async def test_returns_submission_once_it_appears(self):
        session = _session()
        db = AsyncMock()
        polls = {"n": 0}

        async def refresh(target):
            polls["n"] += 1
            if polls["n"] == 3:
                target.external_responses = {"ext:2": {"content": "late answer"}, "ext:1": {"content": "old"}}

        db.refresh.side_effect = refresh
        with patch.object(debate_mod.asyncio, "sleep", new=AsyncMock()) as sleep:
            result = await DebateExecutor(db)._wait_for_external_push(session, "ext", 2)

        assert result == "late answer"
        assert db.refresh.await_count == 3
        sleep.assert_awaited_with(debate_mod.EXTERNAL_POLL_INTERVAL)

    async def test_submission_without_content_is_empty_string(self):
        session = _session(external_responses={"ext:1": {"submitted": True}})
        with patch.object(debate_mod.asyncio, "sleep", new=AsyncMock()):
            result = await DebateExecutor(AsyncMock())._wait_for_external_push(session, "ext", 1)
        assert result == ""

    async def test_times_out_with_none(self):
        session = _session()
        db = AsyncMock()
        with (
            patch.object(debate_mod.asyncio, "sleep", new=AsyncMock()) as sleep,
            patch.object(debate_mod, "EXTERNAL_AGENT_TIMEOUT", 6),
        ):
            result = await DebateExecutor(db)._wait_for_external_push(session, "ext", 1)

        assert result is None
        assert sleep.await_count == 3
        assert db.refresh.await_count == 3
