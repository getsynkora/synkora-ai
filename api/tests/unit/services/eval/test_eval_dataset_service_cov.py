"""Unit tests for the eval dataset/case CRUD helpers (Elasticsearch mocked)."""

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from elasticsearch import NotFoundError

from src.config.settings import settings
from src.services.eval import dataset_service

INDEX = settings.agent_eval_datasets_index


def _not_found():
    return NotFoundError("not found", MagicMock(), {})


@pytest.fixture
def es(monkeypatch):
    client = AsyncMock()
    monkeypatch.setattr(dataset_service, "_get_es_client", AsyncMock(return_value=client))
    return client


class TestGetEsClient:
    async def test_creates_and_caches_client(self, monkeypatch):
        monkeypatch.setattr(dataset_service, "_es_client", None)
        with patch("elasticsearch.AsyncElasticsearch") as es_cls:
            first = await dataset_service._get_es_client()
            second = await dataset_service._get_es_client()

        assert first is es_cls.return_value
        assert second is first
        es_cls.assert_called_once()
        assert es_cls.call_args.args[0] == [settings.elasticsearch_url]
        assert es_cls.call_args.kwargs["request_timeout"] == 10

    async def test_returns_existing_client(self, monkeypatch):
        sentinel = object()
        monkeypatch.setattr(dataset_service, "_es_client", sentinel)
        assert await dataset_service._get_es_client() is sentinel


class TestDatasetCrud:
    async def test_create_dataset(self, es):
        agent_id, tenant_id = uuid4(), uuid4()

        doc = await dataset_service.create_dataset(agent_id=agent_id, tenant_id=tenant_id, name="Golden")

        assert doc["agent_id"] == str(agent_id)
        assert doc["tenant_id"] == str(tenant_id)
        assert doc["name"] == "Golden"
        assert doc["description"] == ""
        assert doc["case_count"] == 0
        assert doc["doc_type"] == "dataset"
        es.index.assert_awaited_once_with(
            index=INDEX, id=f"dataset:{doc['dataset_id']}", document=doc, refresh="wait_for"
        )

    async def test_get_dataset_owned(self, es):
        tenant_id = uuid4()
        source = {"dataset_id": "d1", "tenant_id": str(tenant_id)}
        es.get.return_value = {"_source": source}

        assert await dataset_service.get_dataset(dataset_id="d1", tenant_id=tenant_id) == source
        es.get.assert_awaited_once_with(index=INDEX, id="dataset:d1")

    async def test_get_dataset_other_tenant(self, es):
        es.get.return_value = {"_source": {"tenant_id": str(uuid4())}}
        assert await dataset_service.get_dataset(dataset_id="d1", tenant_id=uuid4()) is None

    async def test_get_dataset_not_found(self, es):
        es.get.side_effect = _not_found()
        assert await dataset_service.get_dataset(dataset_id="d1", tenant_id=uuid4()) is None

    async def test_list_datasets(self, es):
        agent_id, tenant_id = uuid4(), uuid4()
        es.search.return_value = {"hits": {"hits": [{"_source": {"name": "a"}}, {"_source": {"name": "b"}}]}}

        result = await dataset_service.list_datasets(agent_id=agent_id, tenant_id=tenant_id)

        assert result == [{"name": "a"}, {"name": "b"}]
        body = es.search.call_args.kwargs["body"]
        assert {"term": {"agent_id.keyword": str(agent_id)}} in body["query"]["bool"]["filter"]
        assert {"term": {"tenant_id.keyword": str(tenant_id)}} in body["query"]["bool"]["filter"]

    async def test_list_datasets_missing_index(self, es):
        es.search.side_effect = _not_found()
        assert await dataset_service.list_datasets(agent_id=uuid4(), tenant_id=uuid4()) == []

    async def test_update_dataset_not_found(self, es):
        es.get.side_effect = _not_found()
        assert await dataset_service.update_dataset(dataset_id="d1", tenant_id=uuid4(), name="x") is None
        es.update.assert_not_awaited()

    async def test_update_dataset_applies_changes(self, es):
        tenant_id = uuid4()
        es.get.return_value = {"_source": {"tenant_id": str(tenant_id), "name": "old", "description": "old"}}

        updated = await dataset_service.update_dataset(
            dataset_id="d1", tenant_id=tenant_id, name="new", description="desc"
        )

        assert updated["name"] == "new"
        assert updated["description"] == "desc"
        es.update.assert_awaited_once_with(
            index=INDEX, id="dataset:d1", body={"doc": {"name": "new", "description": "desc"}}
        )

    async def test_update_dataset_without_changes_skips_es_update(self, es):
        tenant_id = uuid4()
        es.get.return_value = {"_source": {"tenant_id": str(tenant_id), "name": "old"}}

        updated = await dataset_service.update_dataset(dataset_id="d1", tenant_id=tenant_id)

        assert updated["name"] == "old"
        es.update.assert_not_awaited()

    async def test_delete_dataset_not_found(self, es):
        es.get.side_effect = _not_found()
        assert await dataset_service.delete_dataset(dataset_id="d1", tenant_id=uuid4()) is False
        es.delete.assert_not_awaited()

    async def test_delete_dataset_removes_cases_then_dataset(self, es):
        tenant_id = uuid4()
        es.get.return_value = {"_source": {"tenant_id": str(tenant_id)}}

        assert await dataset_service.delete_dataset(dataset_id="d1", tenant_id=tenant_id) is True

        dbq = es.delete_by_query.call_args.kwargs
        assert dbq["conflicts"] == "proceed"
        assert {"term": {"dataset_id.keyword": "d1"}} in dbq["body"]["query"]["bool"]["filter"]
        assert {"term": {"doc_type.keyword": "case"}} in dbq["body"]["query"]["bool"]["filter"]
        es.delete.assert_awaited_once_with(index=INDEX, id="dataset:d1")


class TestCaseCrud:
    async def test_create_case_requires_parent_dataset(self, es):
        es.get.side_effect = _not_found()
        with pytest.raises(ValueError, match="Dataset not found"):
            await dataset_service.create_case(
                dataset_id="d1", agent_id=uuid4(), tenant_id=uuid4(), input="q", expected_criteria="c"
            )
        es.index.assert_not_awaited()

    async def test_create_case_rejects_other_agents_dataset(self, es):
        tenant_id = uuid4()
        es.get.return_value = {"_source": {"tenant_id": str(tenant_id), "agent_id": str(uuid4())}}
        with pytest.raises(ValueError, match="Dataset not found"):
            await dataset_service.create_case(
                dataset_id="d1", agent_id=uuid4(), tenant_id=tenant_id, input="q", expected_criteria="c"
            )

    async def test_create_case_indexes_and_increments_count(self, es):
        agent_id, tenant_id = uuid4(), uuid4()
        es.get.return_value = {"_source": {"tenant_id": str(tenant_id), "agent_id": str(agent_id)}}

        doc = await dataset_service.create_case(
            dataset_id="d1", agent_id=agent_id, tenant_id=tenant_id, input="q", expected_criteria="c", tags=["t"]
        )

        assert doc["dataset_id"] == "d1"
        assert doc["input"] == "q"
        assert doc["expected_criteria"] == "c"
        assert doc["tags"] == ["t"]
        assert doc["doc_type"] == "case"
        es.index.assert_awaited_once_with(index=INDEX, id=f"case:{doc['case_id']}", document=doc, refresh="wait_for")
        update = es.update.call_args.kwargs
        assert update["id"] == "dataset:d1"
        assert "case_count += 1" in update["body"]["script"]["source"]
        assert update["body"]["script"]["params"] == {"tenant": str(tenant_id), "agent": str(agent_id)}

    async def test_create_case_survives_counter_failure(self, es):
        agent_id, tenant_id = uuid4(), uuid4()
        es.get.return_value = {"_source": {"tenant_id": str(tenant_id), "agent_id": str(agent_id)}}
        es.update.side_effect = RuntimeError("conflict")

        doc = await dataset_service.create_case(
            dataset_id="d1", agent_id=agent_id, tenant_id=tenant_id, input="q", expected_criteria="c"
        )

        assert doc["tags"] == []
        es.index.assert_awaited_once()

    async def test_list_cases(self, es):
        tenant_id = uuid4()
        es.search.return_value = {"hits": {"hits": [{"_source": {"case_id": "c1"}}]}}

        assert await dataset_service.list_cases(dataset_id="d1", tenant_id=tenant_id) == [{"case_id": "c1"}]
        body = es.search.call_args.kwargs["body"]
        assert body["size"] == 500
        assert {"term": {"dataset_id.keyword": "d1"}} in body["query"]["bool"]["filter"]

    async def test_list_cases_missing_index(self, es):
        es.search.side_effect = _not_found()
        assert await dataset_service.list_cases(dataset_id="d1", tenant_id=uuid4()) == []

    async def test_delete_case_not_found(self, es):
        es.get.side_effect = _not_found()
        assert await dataset_service.delete_case(case_id="c1", tenant_id=uuid4()) is False

    async def test_delete_case_other_tenant(self, es):
        es.get.return_value = {"_source": {"tenant_id": str(uuid4()), "dataset_id": "d1", "agent_id": "a"}}
        assert await dataset_service.delete_case(case_id="c1", tenant_id=uuid4()) is False
        es.delete.assert_not_awaited()

    async def test_delete_case_parent_agent_mismatch(self, es):
        tenant_id = uuid4()
        es.get.side_effect = [
            {"_source": {"tenant_id": str(tenant_id), "dataset_id": "d1", "agent_id": "agent-a"}},
            {"_source": {"tenant_id": str(tenant_id), "agent_id": "agent-b"}},
        ]
        assert await dataset_service.delete_case(case_id="c1", tenant_id=tenant_id) is False
        es.delete.assert_not_awaited()

    async def test_delete_case_deletes_and_decrements(self, es):
        tenant_id = uuid4()
        es.get.side_effect = [
            {"_source": {"tenant_id": str(tenant_id), "dataset_id": "d1", "agent_id": "agent-a"}},
            {"_source": {"tenant_id": str(tenant_id), "agent_id": "agent-a"}},
        ]

        assert await dataset_service.delete_case(case_id="c1", tenant_id=tenant_id) is True

        es.delete.assert_awaited_once_with(index=INDEX, id="case:c1")
        update = es.update.call_args.kwargs
        assert update["id"] == "dataset:d1"
        assert "case_count -= 1" in update["body"]["script"]["source"]
        assert update["body"]["script"]["params"] == {"tenant": str(tenant_id), "agent": "agent-a"}

    async def test_delete_case_survives_counter_failure(self, es):
        tenant_id = uuid4()
        es.get.side_effect = [
            {"_source": {"tenant_id": str(tenant_id), "dataset_id": "d1", "agent_id": "agent-a"}},
            {"_source": {"tenant_id": str(tenant_id), "agent_id": "agent-a"}},
        ]
        es.update.side_effect = RuntimeError("conflict")

        assert await dataset_service.delete_case(case_id="c1", tenant_id=tenant_id) is True
        es.delete.assert_awaited_once()
