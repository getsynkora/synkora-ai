"""Coverage tests for the agent skills controller."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from botocore.exceptions import ClientError
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.agents.skills import agents_skills_router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.services.auth_service import AuthService

TENANT_ID = uuid.uuid4()
BODY = {"skill_id": "pdf", "skill_name": "PDF", "skill_category": "docs"}
S3 = "src.services.storage.s3_storage.S3StorageService"
PROCESSOR = "src.services.agents.context_file_processor.AgentContextFileProcessor"


@pytest.fixture
def db():
    return AsyncMock()


@pytest.fixture
def client(db, monkeypatch):
    app = FastAPI()
    app.include_router(agents_skills_router)

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_account] = lambda: MagicMock(id=uuid.uuid4())
    app.dependency_overrides[get_current_tenant_id] = lambda: TENANT_ID
    monkeypatch.setattr(AuthService, "check_permission", AsyncMock(return_value=True))
    return TestClient(app)


def _set_agent(db, agent):
    res = MagicMock()
    res.scalar_one_or_none.return_value = agent
    db.execute.return_value = res


def _s3(content: bytes | None = None, error: Exception | None = None):
    svc = MagicMock()
    svc.bucket_name = "bucket"
    if error:
        svc.s3_client.get_object.side_effect = error
    else:
        svc.s3_client.get_object.return_value = {"Body": MagicMock(read=MagicMock(return_value=content))}
    return svc


def test_agent_not_found(client, db):
    _set_agent(db, None)
    with patch(S3), patch(PROCESSOR):
        resp = client.post("/my-agent/skills/add", json=BODY)
    assert resp.status_code == 404


def test_forbidden_without_admin_role(client, db, monkeypatch):
    monkeypatch.setattr(AuthService, "check_permission", AsyncMock(return_value=False))
    assert client.post("/my-agent/skills/add", json=BODY).status_code == 403
    db.execute.assert_not_awaited()


def test_success(client, db):
    agent = SimpleNamespace(id=uuid.uuid4())
    _set_agent(db, agent)
    s3 = _s3(b"# Skill body")
    file_id = uuid.uuid4()
    with patch(S3, return_value=s3), patch(PROCESSOR) as processor_cls:
        processor_cls.return_value.process_file = AsyncMock(
            return_value=SimpleNamespace(
                id=file_id, filename="skill-pdf.md", file_size=12, extraction_status="COMPLETED"
            )
        )
        resp = client.post("/my-agent/skills/add", json=BODY)

    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["data"]["file_id"] == str(file_id)
    assert body["data"]["skill_id"] == "pdf"
    s3.s3_client.get_object.assert_called_once_with(Bucket="bucket", Key="claude-skills/docs/pdf/SKILL.md")
    kwargs = processor_cls.return_value.process_file.await_args.kwargs
    assert kwargs["agent"] is agent
    assert kwargs["filename"] == "skill-pdf.md"
    assert kwargs["content_type"] == "text/markdown"
    assert kwargs["file"].read() == b"# Skill body"


@pytest.mark.parametrize("code,expected", [("NoSuchKey", 404), ("AccessDenied", 500)])
def test_s3_errors(client, db, code, expected):
    _set_agent(db, SimpleNamespace(id=uuid.uuid4()))
    err = ClientError({"Error": {"Code": code}}, "GetObject")
    with patch(S3, return_value=_s3(error=err)), patch(PROCESSOR):
        resp = client.post("/my-agent/skills/add", json=BODY)
    assert resp.status_code == expected
    if expected == 500:
        assert "AccessDenied" in resp.json()["detail"]


def test_empty_skill_content(client, db):
    _set_agent(db, SimpleNamespace(id=uuid.uuid4()))
    with patch(S3, return_value=_s3(b"   \n")), patch(PROCESSOR):
        resp = client.post("/my-agent/skills/add", json=BODY)
    assert resp.status_code == 400
    assert resp.json()["detail"] == "Skill content is empty"


@pytest.mark.parametrize("exc,expected", [(ValueError("too large"), 400), (RuntimeError("boom"), 500)])
def test_processor_errors(client, db, exc, expected):
    _set_agent(db, SimpleNamespace(id=uuid.uuid4()))
    with patch(S3, return_value=_s3(b"content")), patch(PROCESSOR) as processor_cls:
        processor_cls.return_value.process_file = AsyncMock(side_effect=exc)
        resp = client.post("/my-agent/skills/add", json=BODY)
    assert resp.status_code == expected
    assert resp.json()["detail"] == ("too large" if expected == 400 else "Failed to add skill")
