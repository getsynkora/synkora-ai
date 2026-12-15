"""Coverage tests for the agent eval controller."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.agents.eval import router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id

DATASETS = "src.services.eval.dataset_service"
JUDGE = "src.services.eval.judge_service"
TENANT_ID = uuid.uuid4()
AGENT_ID = uuid.uuid4()


def _one(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


@pytest.fixture
def db():
    session = AsyncMock()
    session.execute.return_value = _one(SimpleNamespace(id=AGENT_ID))
    return session


@pytest.fixture
def client(db):
    app = FastAPI()
    app.include_router(router)

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: TENANT_ID
    app.dependency_overrides[get_current_account] = lambda: SimpleNamespace(id=uuid.uuid4())
    # Dataset writes and run triggers are admin-only: the caller here is an admin
    with patch("src.middleware.auth_middleware.AuthService.check_permission", new=AsyncMock(return_value=True)):
        yield TestClient(app)


class TestFeedbackAndOutcome:
    def test_feedback_agent_not_found(self, client, db):
        db.execute.return_value = _one(None)

        response = client.post("/missing/feedback", json={"message_id": str(uuid.uuid4()), "rating": 1})

        assert response.status_code == 404
        assert response.json()["detail"] == "Agent not found"

    def test_feedback_message_not_owned(self, client, db):
        db.execute.side_effect = [_one(SimpleNamespace(id=AGENT_ID)), _one(None)]

        with patch("src.services.eval.feedback_service.record_feedback") as record:
            response = client.post("/a/feedback", json={"message_id": str(uuid.uuid4()), "rating": 1})

        assert response.status_code == 404
        assert response.json()["detail"] == "Message not found"
        record.assert_not_called()

    def test_feedback_recorded_without_client_trace_id(self, client, db):
        message_id = uuid.uuid4()
        db.execute.side_effect = [_one(SimpleNamespace(id=AGENT_ID)), _one(message_id)]

        with patch("src.services.eval.feedback_service.record_feedback") as record:
            response = client.post(
                "/a/feedback",
                json={"message_id": str(message_id), "rating": -1, "comment": "bad", "trace_id": "spoofed"},
            )

        assert response.status_code == 204
        record.assert_called_once_with(
            message_id=str(message_id),
            agent_id=AGENT_ID,
            tenant_id=TENANT_ID,
            channel="console",
            rating=-1,
            comment="bad",
            trace_id=None,
        )

    def test_outcome_conversation_not_owned(self, client, db):
        db.execute.side_effect = [_one(SimpleNamespace(id=AGENT_ID)), _one(None)]

        with patch("src.services.eval.outcome_service.record_explicit_outcome") as record:
            response = client.post("/a/outcome", json={"conversation_id": str(uuid.uuid4()), "helpful": True})

        assert response.status_code == 404
        assert response.json()["detail"] == "Conversation not found"
        record.assert_not_called()

    def test_outcome_recorded(self, client, db):
        conversation_id = uuid.uuid4()
        db.execute.side_effect = [_one(SimpleNamespace(id=AGENT_ID)), _one(conversation_id)]

        with patch("src.services.eval.outcome_service.record_explicit_outcome") as record:
            response = client.post(
                "/a/outcome", json={"conversation_id": str(conversation_id), "helpful": False, "trace_id": "x"}
            )

        assert response.status_code == 204
        record.assert_called_once_with(
            conversation_id=conversation_id, agent_id=AGENT_ID, tenant_id=TENANT_ID, helpful=False, trace_id=None
        )


class TestDatasets:
    def test_list_datasets(self, client):
        with patch(f"{DATASETS}.list_datasets", new=AsyncMock(return_value=[{"id": "d1"}, {"id": "d2"}])) as svc:
            response = client.get("/a/eval/datasets")

        assert response.status_code == 200
        assert response.json() == {"datasets": [{"id": "d1"}, {"id": "d2"}], "total": 2}
        svc.assert_awaited_once_with(agent_id=AGENT_ID, tenant_id=TENANT_ID)

    def test_create_dataset(self, client):
        with patch(f"{DATASETS}.create_dataset", new=AsyncMock(return_value={"id": "d1", "name": "smoke"})) as svc:
            response = client.post("/a/eval/datasets", json={"name": "smoke", "description": "desc"})

        assert response.status_code == 201
        assert response.json() == {"id": "d1", "name": "smoke"}
        svc.assert_awaited_once_with(agent_id=AGENT_ID, tenant_id=TENANT_ID, name="smoke", description="desc")

    def test_get_dataset(self, client):
        with patch(f"{DATASETS}.get_dataset", new=AsyncMock(return_value={"id": "d1"})) as svc:
            response = client.get("/a/eval/datasets/d1")

        assert response.json() == {"id": "d1"}
        svc.assert_awaited_once_with(dataset_id="d1", tenant_id=TENANT_ID)

    def test_get_dataset_not_found(self, client):
        with patch(f"{DATASETS}.get_dataset", new=AsyncMock(return_value=None)):
            response = client.get("/a/eval/datasets/d1")

        assert response.status_code == 404
        assert response.json()["detail"] == "Dataset not found"

    def test_update_dataset(self, client):
        with patch(f"{DATASETS}.update_dataset", new=AsyncMock(return_value={"id": "d1", "name": "new"})) as svc:
            response = client.put("/a/eval/datasets/d1", json={"name": "new"})

        assert response.json() == {"id": "d1", "name": "new"}
        svc.assert_awaited_once_with(dataset_id="d1", tenant_id=TENANT_ID, name="new", description=None)

    def test_update_dataset_not_found(self, client):
        with patch(f"{DATASETS}.update_dataset", new=AsyncMock(return_value=None)):
            response = client.put("/a/eval/datasets/d1", json={"name": "new"})

        assert response.status_code == 404

    def test_delete_dataset(self, client):
        with patch(f"{DATASETS}.delete_dataset", new=AsyncMock(return_value=True)) as svc:
            response = client.delete("/a/eval/datasets/d1")

        assert response.status_code == 204
        svc.assert_awaited_once_with(dataset_id="d1", tenant_id=TENANT_ID)

    def test_delete_dataset_not_found(self, client):
        with patch(f"{DATASETS}.delete_dataset", new=AsyncMock(return_value=False)):
            response = client.delete("/a/eval/datasets/d1")

        assert response.status_code == 404
        assert response.json()["detail"] == "Dataset not found"


class TestCases:
    BODY = {"input": "hi", "expected_criteria": "greets back", "tags": ["smoke"]}

    def test_create_case(self, client):
        with patch(f"{DATASETS}.create_case", new=AsyncMock(return_value={"id": "c1"})) as svc:
            response = client.post("/a/eval/datasets/d1/cases", json=self.BODY)

        assert response.status_code == 201
        assert response.json() == {"id": "c1"}
        svc.assert_awaited_once_with(
            dataset_id="d1",
            agent_id=AGENT_ID,
            tenant_id=TENANT_ID,
            input="hi",
            expected_criteria="greets back",
            tags=["smoke"],
        )

    def test_create_case_unknown_dataset(self, client):
        with patch(f"{DATASETS}.create_case", new=AsyncMock(side_effect=ValueError("no dataset"))):
            response = client.post("/a/eval/datasets/d1/cases", json=self.BODY)

        assert response.status_code == 404
        assert response.json()["detail"] == "Dataset not found"

    def test_list_cases(self, client):
        with patch(f"{DATASETS}.list_cases", new=AsyncMock(return_value=[{"id": "c1"}])) as svc:
            response = client.get("/a/eval/datasets/d1/cases")

        assert response.json() == {"cases": [{"id": "c1"}], "total": 1}
        svc.assert_awaited_once_with(dataset_id="d1", tenant_id=TENANT_ID)

    def test_delete_case(self, client):
        with patch(f"{DATASETS}.delete_case", new=AsyncMock(return_value=True)) as svc:
            response = client.delete("/a/eval/datasets/d1/cases/c1")

        assert response.status_code == 204
        svc.assert_awaited_once_with(case_id="c1", tenant_id=TENANT_ID)

    def test_delete_case_not_found(self, client):
        with patch(f"{DATASETS}.delete_case", new=AsyncMock(return_value=False)):
            response = client.delete("/a/eval/datasets/d1/cases/c1")

        assert response.status_code == 404
        assert response.json()["detail"] == "Case not found"


class TestRuns:
    def test_trigger_run_dataset_not_found(self, client):
        with (
            patch(f"{DATASETS}.get_dataset", new=AsyncMock(return_value=None)),
            patch("src.tasks.eval_tasks.run_eval_dataset_task") as task,
        ):
            response = client.post("/a/eval/datasets/d1/run")

        assert response.status_code == 404
        task.delay.assert_not_called()

    def test_trigger_run_enqueues_task(self, client):
        with (
            patch(f"{DATASETS}.get_dataset", new=AsyncMock(return_value={"id": "d1"})),
            patch("src.tasks.eval_tasks.run_eval_dataset_task") as task,
        ):
            response = client.post("/a/eval/datasets/d1/run")

        assert response.status_code == 202
        body = response.json()
        assert body["status"] == "pending"
        assert body["dataset_id"] == "d1"
        assert uuid.UUID(body["run_id"])
        task.delay.assert_called_once_with(
            run_id=body["run_id"], dataset_id="d1", agent_id=str(AGENT_ID), tenant_id=str(TENANT_ID)
        )

    def test_list_runs(self, client):
        with patch(f"{JUDGE}.list_runs", new=AsyncMock(return_value=[{"run_id": "r1"}])) as svc:
            response = client.get("/a/eval/runs")

        assert response.json() == {"runs": [{"run_id": "r1"}], "total": 1}
        svc.assert_awaited_once_with(agent_id=AGENT_ID, tenant_id=TENANT_ID)

    def test_get_run(self, client):
        with patch(f"{JUDGE}.get_run", new=AsyncMock(return_value={"run_id": "r1"})) as svc:
            response = client.get("/a/eval/runs/r1")

        assert response.json() == {"run_id": "r1"}
        svc.assert_awaited_once_with(run_id="r1", tenant_id=TENANT_ID)

    def test_get_run_not_found(self, client):
        with patch(f"{JUDGE}.get_run", new=AsyncMock(return_value=None)):
            response = client.get("/a/eval/runs/r1")

        assert response.status_code == 404
        assert response.json()["detail"] == "Run not found"

    def test_get_run_results(self, client):
        with patch(f"{JUDGE}.get_run_results", new=AsyncMock(return_value=[{"score": 1}, {"score": 0}])) as svc:
            response = client.get("/a/eval/runs/r1/results")

        assert response.json() == {"results": [{"score": 1}, {"score": 0}], "total": 2}
        svc.assert_awaited_once_with(run_id="r1", tenant_id=TENANT_ID)
