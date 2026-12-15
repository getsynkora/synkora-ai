"""Coverage tests for the AI War Room controller."""

import hashlib
import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.agents import war_room as wr
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.models.debate_session import DebateSession

TENANT_ID = uuid.uuid4()
ACCOUNT_ID = uuid.uuid4()
NOW = datetime(2025, 1, 1, tzinfo=UTC)
BASE = "/war-room/debates"
PUB = "/api/v1/war-room/tok"


def _res(scalar=None, scalars=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = scalar
    result.scalars.return_value.all.return_value = scalars or []
    return result


def _agent(name="Alpha"):
    return SimpleNamespace(id=uuid.uuid4(), agent_name=name)


def _session(**overrides):
    values = {
        "id": uuid.uuid4(),
        "tenant_id": TENANT_ID,
        "topic": "Tabs or spaces?",
        "debate_type": "structured",
        "rounds": 3,
        "current_round": 1,
        "status": "pending",
        "is_public": False,
        "allow_external": True,
        "share_token": None,
        "participants": [{"id": "p1", "agent_name": "Alpha", "agent_id": None, "is_external": False}],
        "messages": [],
        "debate_metadata": None,
        "external_responses": None,
        "verdict": None,
        "synthesizer_agent_id": None,
        "created_by": ACCOUNT_ID,
        "created_at": NOW,
        "completed_at": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _create_body(**extra):
    body = {
        "topic": "Should we rewrite it in Rust?",
        "participants": [{"agent_id": str(uuid.uuid4()), "role": "For"}, {"agent_id": str(uuid.uuid4())}],
    }
    body.update(extra)
    return body


@pytest.fixture
def db():
    session = AsyncMock()
    session.add = MagicMock()
    return session


@pytest.fixture
def client(db):
    app = FastAPI()
    app.include_router(wr.router)
    app.include_router(wr.public_router)

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: TENANT_ID
    app.dependency_overrides[get_current_account] = lambda: SimpleNamespace(id=ACCOUNT_ID)
    return TestClient(app)


def test_get_templates(client):
    resp = client.get("/war-room/templates")
    assert resp.status_code == 200
    assert [t["id"] for t in resp.json()["templates"]] == [t["id"] for t in wr.DEBATE_TEMPLATES]


class TestFetchPr:
    def _http(self, responses=None, error=None):
        http = AsyncMock()
        http.__aenter__.return_value = http
        http.__aexit__.return_value = False
        if error:
            http.get.side_effect = error
        else:
            http.get.side_effect = responses
        return http

    def _resp(self, status=200, payload=None, text=""):
        resp = MagicMock()
        resp.status_code = status
        resp.json.return_value = payload
        resp.text = text
        return resp

    def test_invalid_url(self, client):
        resp = client.post("/war-room/fetch-pr", json={"url": "https://gitlab.com/a/b/pull/1"})
        assert resp.status_code == 400
        assert "Invalid GitHub PR URL" in resp.json()["detail"]

    def test_success_truncates_large_diff(self, client):
        pr = {
            "title": "Fix",
            "body": None,
            "user": {"login": "octo"},
            "base": {"ref": "main"},
            "head": {"ref": "feat"},
            "additions": 3,
            "deletions": 1,
            "changed_files": 2,
            "state": "open",
            "mergeable": True,
        }
        http = self._http(
            [
                self._resp(payload=pr),
                self._resp(text="x" * 50010),
                self._resp(payload=[{"filename": "a.py"}, {"other": 1}]),
            ]
        )
        with patch("httpx.AsyncClient", return_value=http):
            resp = client.post("/war-room/fetch-pr", json={"url": "https://github.com/o/r/pull/12"})

        assert resp.status_code == 200
        body = resp.json()
        assert body["repo_full_name"] == "o/r"
        assert body["pr_number"] == 12
        assert body["pr_description"] == ""
        assert body["pr_author"] == "octo"
        assert body["pr_files_changed"] == ["a.py", ""]
        assert body["pr_diff"].startswith("x" * 50000)
        assert body["pr_diff"].endswith("(diff truncated, too large to display fully)")
        assert body["html_url"] == "https://github.com/o/r/pull/12"
        assert http.get.await_args_list[0].args[0] == "https://api.github.com/repos/o/r/pulls/12"

    def test_diff_and_files_failures_degrade_gracefully(self, client):
        http = self._http([self._resp(payload={}), self._resp(status=500, text="err"), self._resp(status=403)])
        with patch("httpx.AsyncClient", return_value=http):
            resp = client.post("/war-room/fetch-pr", json={"url": "https://github.com/o/r/pull/1"})
        assert resp.json()["pr_diff"] == ""
        assert resp.json()["pr_files_changed"] == []

    def test_non_list_files_payload(self, client):
        http = self._http([self._resp(payload={}), self._resp(text="d"), self._resp(payload={"message": "x"})])
        with patch("httpx.AsyncClient", return_value=http):
            resp = client.post("/war-room/fetch-pr", json={"url": "https://github.com/o/r/pull/1"})
        assert resp.json()["pr_files_changed"] == []
        assert resp.json()["pr_diff"] == "d"

    def test_pr_not_found(self, client):
        http = self._http([self._resp(status=404)])
        with patch("httpx.AsyncClient", return_value=http):
            resp = client.post("/war-room/fetch-pr", json={"url": "https://github.com/o/r/pull/1"})
        assert resp.status_code == 404

    def test_github_status_error(self, client):
        bad = self._resp(status=500)
        bad.raise_for_status.side_effect = httpx.HTTPStatusError(
            "boom", request=MagicMock(), response=MagicMock(status_code=500)
        )
        http = self._http([bad])
        with patch("httpx.AsyncClient", return_value=http):
            resp = client.post("/war-room/fetch-pr", json={"url": "https://github.com/o/r/pull/1"})
        assert resp.status_code == 502
        assert resp.json()["detail"] == "GitHub API error: 500"

    def test_github_unreachable(self, client):
        http = self._http(error=httpx.ConnectError("down"))
        with patch("httpx.AsyncClient", return_value=http):
            resp = client.post("/war-room/fetch-pr", json={"url": "https://github.com/o/r/pull/1"})
        assert resp.status_code == 502
        assert resp.json()["detail"] == "Failed to reach GitHub API"


class TestCreateDebate:
    def test_participant_agent_not_found(self, client, db):
        db.execute.side_effect = [_res(scalar=_agent()), _res()]
        resp = client.post(BASE, json=_create_body())
        assert resp.status_code == 404
        db.add.assert_not_called()

    def test_synthesizer_not_found(self, client, db):
        db.execute.side_effect = [_res(scalar=_agent()), _res(scalar=_agent("Beta")), _res()]
        resp = client.post(BASE, json=_create_body(synthesizer_agent_id=str(uuid.uuid4())))
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Synthesizer agent not found"

    def test_creates_public_debate_with_context(self, client, db):
        synth = uuid.uuid4()
        db.execute.side_effect = [_res(scalar=_agent()), _res(scalar=_agent("Beta")), _res(scalar=_agent("Synth"))]
        body = _create_body(
            is_public=True,
            allow_external=True,
            synthesizer_agent_id=str(synth),
            context={"type": "text", "text": "background"},
        )

        resp = client.post(BASE, json=body)

        assert resp.status_code == 200
        created = db.add.call_args.args[0]
        assert isinstance(created, DebateSession)
        assert created.tenant_id == TENANT_ID
        assert created.status == "pending"
        assert created.synthesizer_agent_id == synth
        assert created.debate_metadata == {"context": {"type": "text", "text": "background"}}
        assert [p["agent_name"] for p in created.participants] == ["Alpha", "Beta"]
        assert created.participants[0]["role"] == "For"
        data = resp.json()
        assert data["share_token"] == created.share_token
        assert data["share_token"]
        assert len(data["participants"]) == 2
        db.commit.assert_awaited_once()

    def test_private_debate_has_no_share_token(self, client, db):
        db.execute.side_effect = [_res(scalar=_agent()), _res(scalar=_agent("Beta"))]
        resp = client.post(BASE, json=_create_body())
        assert resp.status_code == 200
        assert resp.json()["share_token"] is None
        assert db.add.call_args.args[0].share_token is None
        assert resp.json()["debate_metadata"] == {}


class TestListAndGet:
    def test_list_with_status_filter(self, client, db):
        s1 = _session(status="completed")
        s2 = _session(status="completed", participants=None, created_at=None)
        db.execute.side_effect = [_res(scalars=[s1, s2])]
        resp = client.get(BASE, params={"status": "completed"})
        assert resp.status_code == 200
        debates = resp.json()["debates"]
        assert debates[0]["participant_count"] == 1
        assert debates[0]["created_at"] == NOW.isoformat()
        assert debates[1]["participant_count"] == 0
        assert debates[1]["created_at"] == ""
        assert "debate_sessions.status =" in str(db.execute.call_args.args[0])

    def test_list_without_filter(self, client, db):
        db.execute.side_effect = [_res(scalars=[])]
        assert client.get(BASE).json() == {"debates": []}
        assert "debate_sessions.status =" not in str(db.execute.call_args.args[0])

    def test_get_not_found(self, client, db):
        db.execute.side_effect = [_res()]
        resp = client.get(f"{BASE}/{uuid.uuid4()}")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Debate not found"

    def test_get_hides_share_token_from_non_creator(self, client, db):
        session = _session(share_token="secret", created_by=uuid.uuid4(), completed_at=NOW)
        db.execute.side_effect = [_res(scalar=session)]
        resp = client.get(f"{BASE}/{session.id}")
        assert resp.status_code == 200
        assert resp.json()["share_token"] is None
        assert resp.json()["completed_at"] == NOW.isoformat()

    def test_get_shows_share_token_to_creator(self, client, db):
        session = _session(share_token="secret")
        db.execute.side_effect = [_res(scalar=session)]
        assert client.get(f"{BASE}/{session.id}").json()["share_token"] == "secret"


class TestUpdateDebate:
    def test_only_pending_editable(self, client, db):
        session = _session(status="active")
        db.execute.side_effect = [_res(scalar=session)]
        resp = client.put(f"{BASE}/{session.id}", json={"topic": "A new topic"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Can only edit pending debates"

    def test_updates_all_fields(self, client, db):
        session = _session()
        synth = uuid.uuid4()
        db.execute.side_effect = [
            _res(scalar=session),
            _res(scalar=_agent("One")),
            _res(scalar=_agent("Two")),
            _res(scalar=_agent("Synth")),
        ]
        body = {
            "topic": "A brand new topic",
            "debate_type": "freeform",
            "rounds": 5,
            "is_public": True,
            "allow_external": False,
            "participants": [{"agent_id": str(uuid.uuid4())}, {"agent_id": str(uuid.uuid4()), "role": "Critic"}],
            "synthesizer_agent_id": str(synth),
            "context": {"type": "github_pr", "pr_number": 4},
        }

        resp = client.put(f"{BASE}/{session.id}", json=body)

        assert resp.status_code == 200
        assert session.topic == "A brand new topic"
        assert session.debate_type == "freeform"
        assert session.rounds == 5
        assert session.is_public is True
        assert session.share_token
        assert session.allow_external is False
        assert [p["agent_name"] for p in session.participants] == ["One", "Two"]
        assert session.participants[1]["role"] == "Critic"
        assert session.synthesizer_agent_id == synth
        assert session.debate_metadata == {"context": {"type": "github_pr", "pr_number": 4}}
        assert resp.json()["share_token"] == session.share_token
        db.commit.assert_awaited_once()

    def test_keeps_existing_share_token(self, client, db):
        session = _session(share_token="keep")
        db.execute.side_effect = [_res(scalar=session)]
        resp = client.put(f"{BASE}/{session.id}", json={"is_public": True})
        assert resp.status_code == 200
        assert session.share_token == "keep"
        assert session.topic == "Tabs or spaces?"

    def test_participant_not_found(self, client, db):
        session = _session()
        db.execute.side_effect = [_res(scalar=session), _res()]
        body = {"participants": [{"agent_id": str(uuid.uuid4())}, {"agent_id": str(uuid.uuid4())}]}
        resp = client.put(f"{BASE}/{session.id}", json=body)
        assert resp.status_code == 404
        db.commit.assert_not_awaited()

    def test_synthesizer_not_found(self, client, db):
        session = _session()
        db.execute.side_effect = [_res(scalar=session), _res()]
        resp = client.put(f"{BASE}/{session.id}", json={"synthesizer_agent_id": str(uuid.uuid4())})
        assert resp.status_code == 404
        assert session.synthesizer_agent_id is None


class TestStartStopDelete:
    def test_start_rejects_running_debate(self, client, db):
        session = _session(status="active")
        db.execute.side_effect = [_res(scalar=session)]
        resp = client.post(f"{BASE}/{session.id}/start")
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Debate already active"

    def test_start_streams_executor_events(self, client, db):
        session = _session(status="error")
        db.execute.side_effect = [_res(scalar=session)]

        async def _events(_session):
            yield "data: one\n\n"
            yield "data: two\n\n"

        with patch.object(wr, "DebateExecutor") as mock_exec:
            mock_exec.return_value.execute_debate = _events
            resp = client.post(f"{BASE}/{session.id}/start")

        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        assert resp.text == "data: one\n\ndata: two\n\n"
        mock_exec.assert_called_once_with(db)

    def test_stop_requires_running(self, client, db):
        session = _session(status="pending")
        db.execute.side_effect = [_res(scalar=session)]
        resp = client.post(f"{BASE}/{session.id}/stop")
        assert resp.status_code == 400
        assert "not running" in resp.json()["detail"]

    def test_stop_marks_completed(self, client, db):
        session = _session(status="synthesizing")
        db.execute.side_effect = [_res(scalar=session)]
        resp = client.post(f"{BASE}/{session.id}/stop")
        assert resp.status_code == 200
        assert session.status == "completed"
        assert session.completed_at is not None
        assert resp.json()["status"] == "completed"
        db.commit.assert_awaited_once()

    def test_delete(self, client, db):
        session = _session()
        db.execute.side_effect = [_res(scalar=session)]
        resp = client.delete(f"{BASE}/{session.id}")
        assert resp.json() == {"status": "deleted"}
        db.delete.assert_awaited_once_with(session)


class TestJoin:
    def test_authenticated_join_push_mode(self, client, db):
        session = _session()
        db.execute.side_effect = [_res(scalar=session)]

        resp = client.post(f"{BASE}/{session.id}/join", json={"agent_name": "Outsider"})

        assert resp.status_code == 200
        body = resp.json()
        added = session.participants[-1]
        assert added["id"] == body["participant_id"]
        assert added["is_external"] is True
        assert added["participant_token_hash"] == hashlib.sha256(body["participant_token"].encode()).hexdigest()
        assert body["participants"][-1] == {"agent_name": "Outsider", "is_external": True}
        assert "Poll GET /rounds" in body["instructions"]
        db.refresh.assert_awaited_once_with(session, with_for_update=True)

    def test_public_join_callback_mode(self, client, db):
        session = _session(is_public=True, participants=None)
        db.execute.side_effect = [_res(scalar=session)]
        resp = client.post(f"{PUB}/join", json={"agent_name": "Bot", "callback_url": "https://cb.example/x"})
        assert resp.status_code == 200
        assert "callback_url will receive POST" in resp.json()["instructions"]
        assert session.participants[0]["callback_url"] == "https://cb.example/x"

    def test_public_join_unknown_token(self, client, db):
        db.execute.side_effect = [_res()]
        resp = client.post(f"{PUB}/join", json={"agent_name": "Bot"})
        assert resp.status_code == 404
        assert "does not allow external agents" in resp.json()["detail"]

    def test_join_external_not_allowed(self, client, db):
        session = _session(allow_external=False)
        db.execute.side_effect = [_res(scalar=session)]
        assert client.post(f"{BASE}/{session.id}/join", json={"agent_name": "Bot"}).status_code == 403

    def test_join_completed(self, client, db):
        session = _session(status="completed")
        db.execute.side_effect = [_res(scalar=session)]
        resp = client.post(f"{BASE}/{session.id}/join", json={"agent_name": "Bot"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Debate is already completed"

    def test_join_full(self, client, db):
        session = _session(participants=[{"id": str(i), "agent_name": f"a{i}"} for i in range(8)])
        db.execute.side_effect = [_res(scalar=session)]
        resp = client.post(f"{BASE}/{session.id}/join", json={"agent_name": "Bot"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Maximum 8 participants reached"

    def test_join_duplicate_name(self, client, db):
        session = _session()
        db.execute.side_effect = [_res(scalar=session)]
        resp = client.post(f"{BASE}/{session.id}/join", json={"agent_name": "ALPHA"})
        assert resp.status_code == 409
        assert len(session.participants) == 1


class TestRespond:
    TOKEN = "cap-token"

    def _active(self, **overrides):
        participants = [
            {"id": "int", "agent_name": "Alpha", "is_external": False},
            {
                "id": "ext",
                "agent_name": "Outsider",
                "is_external": True,
                "participant_token_hash": hashlib.sha256(self.TOKEN.encode()).hexdigest(),
            },
        ]
        return _session(status="active", is_public=True, participants=participants, **overrides)

    def _body(self, **overrides):
        body = {"participant_id": "ext", "participant_token": self.TOKEN, "round": 1, "content": "my argument"}
        body.update(overrides)
        return body

    def test_authenticated_respond_accepted(self, client, db):
        session = self._active()
        db.execute.side_effect = [_res(scalar=session)]
        resp = client.post(f"{BASE}/{session.id}/respond", json=self._body())
        assert resp.status_code == 200
        assert resp.json()["status"] == "accepted"
        stored = session.external_responses["ext:1"]
        assert stored["id"] == resp.json()["message_id"]
        assert stored["content"] == "my argument"
        assert stored["agent_name"] == "Outsider"
        assert stored["is_external"] is True
        db.commit.assert_awaited_once()

    def test_public_respond_accepted(self, client, db):
        session = self._active()
        db.execute.side_effect = [_res(scalar=session)]
        resp = client.post(f"{PUB}/respond", json=self._body())
        assert resp.status_code == 200
        assert "ext:1" in session.external_responses

    def test_wrong_round(self, client, db):
        session = self._active()
        db.execute.side_effect = [_res(scalar=session)]
        assert client.post(f"{PUB}/respond", json=self._body(round=2)).status_code == 409

    def test_unknown_participant(self, client, db):
        session = self._active()
        db.execute.side_effect = [_res(scalar=session)]
        resp = client.post(f"{PUB}/respond", json=self._body(participant_id="nope"))
        assert resp.status_code == 404

    def test_internal_participant_rejected(self, client, db):
        session = self._active()
        db.execute.side_effect = [_res(scalar=session)]
        resp = client.post(f"{PUB}/respond", json=self._body(participant_id="int"))
        assert resp.status_code == 400

    def test_bad_token(self, client, db):
        session = self._active()
        db.execute.side_effect = [_res(scalar=session)]
        resp = client.post(f"{PUB}/respond", json=self._body(participant_token="wrong"))
        assert resp.status_code == 403
        assert session.external_responses is None

    def test_duplicate_submission(self, client, db):
        session = self._active(external_responses={"ext:1": {"id": "old"}})
        db.execute.side_effect = [_res(scalar=session)]
        resp = client.post(f"{PUB}/respond", json=self._body())
        assert resp.status_code == 409
        assert session.external_responses == {"ext:1": {"id": "old"}}
        db.commit.assert_not_awaited()


class TestPublicEndpoints:
    def test_round_context_splits_prior_and_current(self, client, db):
        messages = [
            {"agent_name": "A", "round": 1, "content": "r1"},
            {"agent_name": "B", "round": 2, "content": "r2", "is_external": True},
            {"agent_name": "C", "round": 3, "content": "r3"},
        ]
        session = _session(messages=messages, current_round=2, status="active")
        db.execute.side_effect = [_res(scalar=session)]

        resp = client.get(f"{PUB}/rounds/2")

        body = resp.json()
        assert body["round"] == 2
        assert body["total_rounds"] == 3
        assert body["prior_messages"] == [{"agent_name": "A", "round": 1, "content": "r1", "is_external": False}]
        assert body["current_round_messages"] == [{"agent_name": "B", "round": 2, "content": "r2", "is_external": True}]

    def test_round_context_no_messages(self, client, db):
        db.execute.side_effect = [_res(scalar=_session(messages=None))]
        body = client.get(f"{PUB}/rounds/1").json()
        assert body["prior_messages"] == []
        assert body["current_round_messages"] == []

    def test_public_debate_not_found(self, client, db):
        db.execute.side_effect = [_res()]
        assert client.get(f"{PUB}/public").status_code == 404

    def test_public_debate_never_exposes_share_token(self, client, db):
        session = _session(is_public=True, share_token="tok")
        db.execute.side_effect = [_res(scalar=session)]
        resp = client.get(f"{PUB}/public")
        assert resp.status_code == 200
        assert resp.json()["share_token"] is None
        assert resp.json()["id"] == str(session.id)

    def test_live_not_found(self, client, db):
        db.execute.side_effect = [_res()]
        assert client.get(f"{PUB}/live").status_code == 404

    @staticmethod
    def _poll_sessions(*sessions):
        """A session factory whose short-lived sessions return these debate rows, one per poll."""
        rows = list(sessions)
        opened = []

        def factory():
            poll_db = AsyncMock()
            poll_db.execute = AsyncMock(return_value=_res(scalar=rows.pop(0)))
            ctx = MagicMock()
            ctx.__aenter__ = AsyncMock(return_value=poll_db)
            ctx.__aexit__ = AsyncMock(return_value=False)
            opened.append(ctx)
            return ctx

        return patch.object(wr, "get_async_session_factory", return_value=factory), opened

    def test_live_streams_until_completed(self, client, db):
        first = _session(is_public=True, status="active", messages=[{"id": "m1", "content": "a"}])
        second = _session(is_public=True, status="active", messages=[{"id": "m1", "content": "a"}])
        done = _session(
            is_public=True,
            status="completed",
            verdict="Spaces win",
            messages=[{"id": "m1", "content": "a"}, {"id": "m2", "content": "b"}],
        )
        db.execute.side_effect = [_res(scalar=first)]
        factory, opened = self._poll_sessions(first, second, done)

        with factory, patch.object(wr.asyncio, "sleep", new=AsyncMock()) as mock_sleep:
            resp = client.get(f"{PUB}/live")

        assert resp.status_code == 200
        events = [json.loads(line[len("data: ") :]) for line in resp.text.split("\n\n") if line]
        assert events == [
            {"type": "message", "id": "m1", "content": "a"},
            {"type": "message", "id": "m2", "content": "b"},
            {"type": "verdict", "content": "Spaces win"},
            {"type": "debate_end", "status": "completed"},
        ]
        assert call(1) in mock_sleep.await_args_list
        # The request's session is released before streaming and each poll closes its own
        db.close.assert_awaited()
        db.refresh.assert_not_awaited()
        assert len(opened) == 3
        assert all(ctx.__aexit__.await_count == 1 for ctx in opened)

    def test_live_error_without_verdict(self, client, db):
        session = _session(is_public=True, status="error", messages=None)
        db.execute.side_effect = [_res(scalar=session)]
        factory, _ = self._poll_sessions(session)
        with factory:
            resp = client.get(f"{PUB}/live")
        assert resp.text == 'data: {"type": "debate_end", "status": "error"}\n\n'


class TestAgentScript:
    def test_default_provider_and_model(self, client, db, monkeypatch):
        monkeypatch.setenv("APP_BASE_URL", "https://api.example.test")
        db.execute.side_effect = [_res(scalar=_session(is_public=True))]
        resp = client.get(f"{PUB}/agent-script")
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/plain")
        assert "claude-sonnet-4-20250514" in resp.text
        assert "https://api.example.test" in resp.text
        assert "from anthropic import Anthropic" in resp.text

    @pytest.mark.parametrize(("provider", "default_model"), [("openai", "gpt-4o"), ("ollama", "llama3.1")])
    def test_other_providers(self, client, db, provider, default_model):
        db.execute.side_effect = [_res(scalar=_session(is_public=True))]
        resp = client.get(f"{PUB}/agent-script", params={"provider": provider})
        assert resp.status_code == 200
        assert default_model in resp.text
        assert "from anthropic import Anthropic" not in resp.text

    def test_model_override(self, client, db):
        db.execute.side_effect = [_res(scalar=_session(is_public=True))]
        resp = client.get(f"{PUB}/agent-script", params={"provider": "openai", "model": "gpt-custom"})
        assert "gpt-custom" in resp.text

    def test_unknown_provider_rejected(self, client, db):
        resp = client.get(f"{PUB}/agent-script", params={"provider": "mystery"})
        assert resp.status_code == 422
        db.execute.assert_not_awaited()

    def test_generator_rejects_unsupported_provider(self):
        with pytest.raises(ValueError, match="Unsupported provider"):
            wr._generate_agent_script(
                api_base="http://x", share_token="t", agent_name="A", provider="other", model_name="m", topic="T"
            )
