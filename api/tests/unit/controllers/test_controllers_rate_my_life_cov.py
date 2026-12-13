"""Coverage tests for the Rate My Life controller."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.controllers import rate_my_life as rml
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.models.agent import Agent
from src.models.agent_llm_config import AgentLLMConfig
from src.models.debate_session import DebateSession

TENANT_ID = uuid.uuid4()
ACCOUNT_ID = uuid.uuid4()
NOW = datetime(2025, 5, 1, tzinfo=UTC)
SLUGS = [d["slug"] for d in rml.LIFE_AUDIT_AGENTS]
SCORES_LINE = "[SCORES] Career: 8, Financial: 6, Physical: 4, Mental: 7, Relationships: 9, Growth: 5"


def _result(scalar=None, items=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = scalar
    result.scalars.return_value.all.return_value = items or []
    return result


def _session(**overrides):
    data = {
        "id": uuid.uuid4(),
        "status": "completed",
        "debate_metadata": {"type": "life-audit", "answers": [{"dimension": "career", "score": 5, "context": ""}]},
        "messages": [],
        "verdict": None,
        "share_token": "tok",
        "created_at": NOW,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def _answers(n=6):
    dims = ["career", "financial", "physical", "mental", "relationships", "growth", "extra"]
    return [{"dimension": d, "score": 5, "context": "ok" if i == 0 else ""} for i, d in enumerate(dims[:n])]


@pytest.fixture
def db():
    session = AsyncMock()
    session.add = MagicMock()
    session.execute = AsyncMock(return_value=_result())
    return session


@pytest.fixture
def client(db):
    app = FastAPI()
    app.include_router(rml.router)

    async def _db():
        yield db

    account = MagicMock()
    account.id = ACCOUNT_ID
    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: TENANT_ID
    app.dependency_overrides[get_current_account] = lambda: account
    return TestClient(app, raise_server_exceptions=False)


class TestCreateLifeAudit:
    def test_requires_six_answers(self, client, db):
        resp = client.post("/rate-my-life", json={"answers": _answers(5)})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Exactly 6 dimension answers required"
        db.add.assert_not_called()

    def test_success(self, client, db):
        agent_map = {slug: SimpleNamespace(id=uuid.uuid4()) for slug in SLUGS}
        with patch.object(rml, "_ensure_life_audit_agents", new=AsyncMock(return_value=agent_map)) as ensure:
            resp = client.post("/rate-my-life", json={"answers": _answers()})

        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "pending"
        ensure.assert_awaited_once_with(db, TENANT_ID)

        session = db.add.call_args.args[0]
        assert isinstance(session, DebateSession)
        assert data["id"] == str(session.id)
        assert data["share_token"] == session.share_token
        assert session.tenant_id == TENANT_ID
        assert session.created_by == ACCOUNT_ID
        assert session.synthesizer_agent_id == agent_map["life_audit_synthesizer"].id
        assert len(session.participants) == 4
        assert [p["agent_name"] for p in session.participants] == [
            d["name"] for d in rml.LIFE_AUDIT_AGENTS if not d.get("is_synthesizer")
        ]
        assert session.debate_metadata["type"] == "life-audit"
        assert len(session.debate_metadata["answers"]) == 6
        context_text = session.debate_metadata["context"]["text"]
        assert '- career: 5/10 -- "ok"' in context_text
        assert "- financial: 5/10\n" in context_text
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(session)


class TestStream:
    def test_stream_success(self, client, db):
        session = _session(status="pending")
        db.execute.return_value = _result(scalar=session)

        async def _events(_session):
            yield "data: one\n\n"
            yield "data: two\n\n"

        with patch.object(rml, "DebateExecutor") as executor_cls:
            executor_cls.return_value.execute_debate = _events
            resp = client.post(f"/rate-my-life/{session.id}/stream")

        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        assert resp.headers["cache-control"] == "no-cache, no-transform"
        assert resp.text == "data: one\n\ndata: two\n\n"
        executor_cls.assert_called_once_with(db)

    def test_stream_rejects_finished_audit(self, client, db):
        db.execute.return_value = _result(scalar=_session(status="completed"))
        resp = client.post(f"/rate-my-life/{uuid.uuid4()}/stream")
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Audit already completed"

    def test_stream_not_found(self, client):
        resp = client.post(f"/rate-my-life/{uuid.uuid4()}/stream")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Life audit not found"


class TestGetAndList:
    def test_get(self, client, db):
        session = _session()
        db.execute.return_value = _result(scalar=session)
        resp = client.get(f"/rate-my-life/{session.id}")
        assert resp.status_code == 200
        data = resp.json()
        assert data["id"] == str(session.id)
        assert data["created_at"] == NOW.isoformat()
        assert data["scores"]["overall"] == 0

    def test_get_not_found(self, client):
        resp = client.get(f"/rate-my-life/{uuid.uuid4()}")
        assert resp.status_code == 404

    def test_history(self, client, db):
        sessions = [_session(), _session(status="pending")]
        db.execute.return_value = _result(items=sessions)
        resp = client.get("/rate-my-life/history/list?limit=5")
        assert resp.status_code == 200
        audits = resp.json()["audits"]
        assert [a["id"] for a in audits] == [str(s.id) for s in sessions]
        assert audits[1]["status"] == "pending"

    def test_public(self, client, db):
        session = _session(verdict=SCORES_LINE)
        db.execute.return_value = _result(scalar=session)
        resp = client.get("/rate-my-life/public/tok")
        assert resp.status_code == 200
        assert resp.json()["scores"]["relationships"] == 9

    def test_public_not_found(self, client):
        resp = client.get("/rate-my-life/public/missing")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Life audit not found"

    def test_public_not_a_life_audit(self, client, db):
        db.execute.return_value = _result(scalar=_session(debate_metadata=None))
        resp = client.get("/rate-my-life/public/tok")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Not a life audit"


class TestEnsureAgents:
    async def test_all_exist(self, db):
        agents = [SimpleNamespace(slug=slug) for slug in SLUGS]
        db.execute.return_value = _result(items=agents)
        result = await rml._ensure_life_audit_agents(db, TENANT_ID)
        assert set(result) == set(SLUGS)
        db.add.assert_not_called()
        db.commit.assert_not_called()

    async def test_no_llm_config(self, db):
        with (
            patch.object(rml, "_get_pe_llm_config", new=AsyncMock(return_value=None)),
            pytest.raises(HTTPException) as exc,
        ):
            await rml._ensure_life_audit_agents(db, TENANT_ID)
        assert exc.value.status_code == 400
        assert "No LLM configuration found" in exc.value.detail
        db.add.assert_not_called()

    async def test_creates_missing_agents(self, db):
        existing_agent = SimpleNamespace(slug=SLUGS[0])
        db.execute.return_value = _result(items=[existing_agent])
        pe_cfg = SimpleNamespace(
            provider="openai",
            model_name="gpt-x",
            api_key="enc-key",
            api_base=None,
            top_p=None,
            additional_params=None,
        )
        with patch.object(rml, "_get_pe_llm_config", new=AsyncMock(return_value=pe_cfg)):
            result = await rml._ensure_life_audit_agents(db, TENANT_ID)

        assert set(result) == set(SLUGS)
        assert result[SLUGS[0]] is existing_agent
        added = [c.args[0] for c in db.add.call_args_list]
        agents = [a for a in added if isinstance(a, Agent)]
        configs = [a for a in added if isinstance(a, AgentLLMConfig)]
        assert [a.slug for a in agents] == SLUGS[1:]
        assert len(configs) == 4
        assert all(a.tenant_id == TENANT_ID and a.llm_config["model_name"] == "gpt-x" for a in agents)
        assert {c.agent_id for c in configs} == {a.id for a in agents}
        assert all(c.top_p == 1.0 and c.additional_params == {} and c.name == "Primary gpt-x" for c in configs)
        assert db.flush.await_count == 4
        db.commit.assert_awaited_once()


class TestGetPeLlmConfig:
    async def test_no_platform_engineer(self, db):
        assert await rml._get_pe_llm_config(db, TENANT_ID) is None
        assert db.execute.await_count == 1

    async def test_returns_config(self, db):
        cfg = SimpleNamespace(provider="openai")
        db.execute.side_effect = [_result(scalar=SimpleNamespace(id=uuid.uuid4())), _result(scalar=cfg)]
        assert await rml._get_pe_llm_config(db, TENANT_ID) is cfg
        assert db.execute.await_count == 2


class TestScoreParsing:
    def test_no_match(self):
        assert rml._parse_scores_from_message("no scores here") is None

    def test_parse_and_clamp(self):
        scores = rml._parse_scores_from_message(
            "[scores] career: 15, financial: 0, physical: 4, mental: 7, relationships: 9, growth: 5, overall: 6"
        )
        assert scores == {
            "career": 10,
            "financial": 1,
            "physical": 4,
            "mental": 7,
            "relationships": 9,
            "growth": 5,
            "overall": 6,
        }

    def test_parse_without_overall(self):
        scores = rml._parse_scores_from_message(SCORES_LINE)
        assert "overall" not in scores
        assert scores["career"] == 8

    def test_highlight_quote_skips_short_and_scores_lines(self):
        long_line = "This is a sufficiently long line of analysis to be quoted."
        content = f"short\n{SCORES_LINE}\n  {long_line}  \nanother long line that should not be selected at all"
        assert rml._extract_highlight_quote(content) == long_line

    def test_highlight_quote_truncates(self):
        assert rml._extract_highlight_quote("x" * 50, max_len=40) == "x" * 40 + "..."

    def test_highlight_quote_fallback(self):
        assert rml._extract_highlight_quote("tiny\nbits", max_len=6) == "tiny\nb"


class TestBuildAuditResult:
    def test_average_of_agent_scores(self):
        msg1 = {
            "agent_name": "Career Strategist",
            "content": f"A long opening argument about the career path.\n{SCORES_LINE}",
        }
        msg2 = {
            "agent_name": "Wellness Coach",
            "content": "[SCORES] Career: 6, Financial: 6, Physical: 10, Mental: 7, Relationships: 5, Growth: 5",
        }
        verdict_msg = {"is_verdict": True, "content": SCORES_LINE}
        plain = {"agent_name": "Nobody", "content": "no scores"}
        session = _session(messages=[msg1, msg2, verdict_msg, plain])

        result = rml._build_audit_result(session)

        assert result["scores"] == {
            "career": 7.0,
            "financial": 6.0,
            "physical": 7.0,
            "mental": 7.0,
            "relationships": 7.0,
            "growth": 5.0,
            "overall": 6.5,
        }
        assert result["agent_highlights"] == [
            {
                "agent_name": "Career Strategist",
                "dimension": "Relationships",
                "quote": "A long opening argument about the career path.",
                "score": 9,
            },
            {
                "agent_name": "Wellness Coach",
                "dimension": "Physical Health",
                "quote": msg2["content"][:200],
                "score": 10,
            },
        ]
        assert result["answers"] == session.debate_metadata["answers"]
        assert result["share_token"] == "tok"

    def test_verdict_scores_preferred_and_overall_computed(self):
        other = {
            "agent_name": "A",
            "content": "[SCORES] Career: 1, Financial: 1, Physical: 1, Mental: 1, Relationships: 1, Growth: 1",
        }
        session = _session(messages=[other], verdict=f"Final verdict.\n{SCORES_LINE}")
        result = rml._build_audit_result(session)
        assert result["scores"]["career"] == 8
        assert result["scores"]["overall"] == 6.5
        assert result["verdict"].startswith("Final verdict.")

    def test_verdict_explicit_overall(self):
        session = _session(verdict=f"{SCORES_LINE}, Overall: 3")
        assert rml._build_audit_result(session)["scores"]["overall"] == 3

    def test_empty_session(self):
        session = _session(debate_metadata=None, messages=None, created_at=None)
        result = rml._build_audit_result(session)
        assert result["created_at"] == ""
        assert result["answers"] == []
        assert result["agent_highlights"] == []
        assert set(result["scores"].values()) == {0}


class TestGetAuditSession:
    async def test_found(self, db):
        session = _session()
        db.execute.return_value = _result(scalar=session)
        assert await rml._get_audit_session(db, session.id, TENANT_ID, ACCOUNT_ID) is session

    async def test_filters_by_owner_and_tenant(self, db):
        with pytest.raises(HTTPException) as exc:
            await rml._get_audit_session(db, uuid.uuid4(), TENANT_ID, ACCOUNT_ID)
        assert exc.value.status_code == 404
        sql = str(db.execute.call_args.args[0])
        assert "created_by" in sql
        assert "tenant_id" in sql
