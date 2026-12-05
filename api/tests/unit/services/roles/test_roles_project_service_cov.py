"""Unit tests for ProjectService (DB session fully mocked)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.models import Project, ProjectAgent, ProjectStatus
from src.services.roles.project_service import ProjectService

FLAG_MODIFIED = "sqlalchemy.orm.attributes.flag_modified"


def _result(scalar=None, items=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = scalar
    result.scalars.return_value.all.return_value = items or []
    result.unique.return_value = result
    return result


def _db(*results):
    db = MagicMock()
    db.execute = AsyncMock(side_effect=list(results))
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    db.delete = AsyncMock()
    return db


def _where(db, call_index=0):
    return str(db.execute.await_args_list[call_index].args[0]).split("WHERE")[1]


def _agent(**overrides):
    values = {"id": uuid4(), "agent_name": "bot", "agent_type": "LLM", "role_id": None, "human_contact_id": None}
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.fixture
def tenant_id():
    return uuid4()


class TestCreateProject:
    async def test_creates_with_defaults(self, tenant_id):
        db = _db()

        project = await ProjectService(db).create_project(tenant_id, "Apollo")

        assert isinstance(project, Project)
        assert project.name == "Apollo"
        assert project.status == ProjectStatus.ACTIVE.value
        assert project.external_project_ref == {}
        assert project.shared_context == {}
        assert project.project_settings == {}
        db.execute.assert_not_awaited()
        db.add.assert_called_once_with(project)
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(project)

    async def test_validates_knowledge_base_ownership(self, tenant_id):
        db = _db(_result(7))

        project = await ProjectService(db).create_project(tenant_id, "Apollo", knowledge_base_id=7)

        assert project.knowledge_base_id == 7
        assert "tenant_id" in _where(db)

    async def test_foreign_knowledge_base_rejected(self, tenant_id):
        db = _db(_result(None))

        with pytest.raises(ValueError, match="Knowledge base not found"):
            await ProjectService(db).create_project(tenant_id, "Apollo", knowledge_base_id=7)
        db.add.assert_not_called()


class TestGetProject:
    async def test_tenant_scoped(self, tenant_id):
        project = SimpleNamespace()
        db = _db(_result(project))

        assert await ProjectService(db).get_project(uuid4(), tenant_id=tenant_id) is project
        assert "tenant_id" in _where(db)

    async def test_unscoped(self):
        db = _db(_result(None))

        assert await ProjectService(db).get_project(uuid4()) is None
        assert "tenant_id" not in _where(db)

    async def test_with_agents_not_found(self, tenant_id):
        db = _db(_result(None))

        assert await ProjectService(db).get_project_with_agents(uuid4(), tenant_id=tenant_id) is None

    async def test_with_agents_serialises_linked_agents(self):
        role_id, contact_id = uuid4(), uuid4()
        plain = _agent()
        rich = _agent(agent_name="pm", role_id=role_id, human_contact_id=contact_id)
        project = MagicMock()
        project.to_dict.return_value = {"name": "Apollo"}
        project.agents = [SimpleNamespace(agent=plain), SimpleNamespace(agent=None), SimpleNamespace(agent=rich)]
        db = _db(_result(project))

        data = await ProjectService(db).get_project_with_agents(uuid4())

        assert data["project"] == {"name": "Apollo"}
        assert data["agents"] == [
            {"id": str(plain.id), "name": "bot", "type": "LLM", "role_id": None, "human_contact_id": None},
            {
                "id": str(rich.id),
                "name": "pm",
                "type": "LLM",
                "role_id": str(role_id),
                "human_contact_id": str(contact_id),
            },
        ]


class TestListProjects:
    async def test_filters_by_status_and_search(self, tenant_id):
        projects = [SimpleNamespace()]
        db = _db(_result(items=projects))

        assert await ProjectService(db).list_projects(tenant_id, status="active", search="apo") == projects
        where = _where(db)
        assert "projects.status" in where
        assert "LIKE" in where.upper()
        assert "%apo%" in db.execute.await_args.args[0].compile().params.values()

    async def test_no_filters(self, tenant_id):
        db = _db(_result(items=[]))

        assert await ProjectService(db).list_projects(tenant_id) == []
        where = _where(db).split("ORDER BY")[0]
        assert "projects.status" not in where
        assert "LIKE" not in where.upper()


class TestUpdateProject:
    async def test_not_found(self, tenant_id):
        db = _db(_result(None))

        assert await ProjectService(db).update_project(uuid4(), tenant_id, name="x") is None
        db.commit.assert_not_awaited()

    async def test_updates_allowed_fields_only(self, tenant_id):
        project = SimpleNamespace(name="old", tenant_id="keep", knowledge_base_id=None)
        db = _db(_result(project), _result(3))

        updated = await ProjectService(db).update_project(
            uuid4(), tenant_id, name="new", knowledge_base_id=3, tenant_id_override="x", shared_context={"a": 1}
        )

        assert updated is project
        assert project.name == "new"
        assert project.knowledge_base_id == 3
        assert not hasattr(project, "shared_context")
        assert not hasattr(project, "tenant_id_override")
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(project)

    async def test_update_rejects_foreign_knowledge_base(self, tenant_id):
        project = SimpleNamespace(name="old", knowledge_base_id=None)
        db = _db(_result(project), _result(None))

        with pytest.raises(ValueError, match="Knowledge base not found"):
            await ProjectService(db).update_project(uuid4(), tenant_id, knowledge_base_id=9)
        assert project.knowledge_base_id is None
        db.commit.assert_not_awaited()

    async def test_archive_sets_archived_status(self, tenant_id):
        project = SimpleNamespace(status="active")
        db = _db(_result(project))

        assert await ProjectService(db).archive_project(uuid4(), tenant_id) is project
        assert project.status == ProjectStatus.ARCHIVED.value


class TestDeleteProject:
    async def test_not_found(self, tenant_id):
        db = _db(_result(None))

        assert await ProjectService(db).delete_project(uuid4(), tenant_id) is False
        db.delete.assert_not_awaited()

    async def test_deletes(self, tenant_id):
        project = SimpleNamespace()
        db = _db(_result(project))

        assert await ProjectService(db).delete_project(uuid4(), tenant_id) is True
        db.delete.assert_awaited_once_with(project)
        db.commit.assert_awaited_once()


class TestSharedContext:
    async def test_get_context_not_found(self, tenant_id):
        db = _db(_result(None))

        assert await ProjectService(db).get_context(uuid4(), tenant_id) is None

    @pytest.mark.parametrize(("stored", "expected"), [(None, {}), ({"k": "v"}, {"k": "v"})])
    async def test_get_context(self, stored, expected):
        db = _db(_result(SimpleNamespace(shared_context=stored)))

        assert await ProjectService(db).get_context(uuid4()) == expected

    async def test_update_context_not_found(self, tenant_id):
        db = _db(_result(None))

        assert await ProjectService(db).update_context(uuid4(), tenant_id, {"a": 1}) is None
        db.commit.assert_not_awaited()

    async def test_update_context_replaces(self, tenant_id):
        project = SimpleNamespace(shared_context={"old": 1})
        db = _db(_result(project))

        assert await ProjectService(db).update_context(uuid4(), tenant_id, {"a": 1}) is project
        assert project.shared_context == {"a": 1}
        db.commit.assert_awaited_once()

    async def test_set_context_value_not_found(self, tenant_id):
        db = _db(_result(None))

        assert await ProjectService(db).set_context_value(uuid4(), tenant_id, "k", "v") is None
        db.commit.assert_not_awaited()

    async def test_set_context_value_initialises_missing_context(self, tenant_id):
        project = SimpleNamespace(shared_context=None)
        db = _db(_result(project))

        with patch(FLAG_MODIFIED) as flag_modified:
            assert await ProjectService(db).set_context_value(uuid4(), tenant_id, "k", "v") is project

        assert project.shared_context == {"k": "v"}
        flag_modified.assert_called_once_with(project, "shared_context")
        db.commit.assert_awaited_once()

    async def test_delete_context_key_project_missing(self, tenant_id):
        db = _db(_result(None))

        assert await ProjectService(db).delete_context_key(uuid4(), tenant_id, "k") is None

    async def test_delete_context_key_empty_context_is_noop(self, tenant_id):
        project = SimpleNamespace(shared_context={})
        db = _db(_result(project))

        assert await ProjectService(db).delete_context_key(uuid4(), tenant_id, "k") is project
        db.commit.assert_not_awaited()

    async def test_delete_context_key_removes_key(self, tenant_id):
        project = SimpleNamespace(shared_context={"k": 1, "other": 2})
        db = _db(_result(project))

        with patch(FLAG_MODIFIED) as flag_modified:
            assert await ProjectService(db).delete_context_key(uuid4(), tenant_id, "k") is project

        assert project.shared_context == {"other": 2}
        flag_modified.assert_called_once_with(project, "shared_context")
        db.commit.assert_awaited_once()

    async def test_delete_context_key_unknown_key_skips_commit(self, tenant_id):
        project = SimpleNamespace(shared_context={"other": 2})
        db = _db(_result(project))

        assert await ProjectService(db).delete_context_key(uuid4(), tenant_id, "k") is project
        assert project.shared_context == {"other": 2}
        db.commit.assert_not_awaited()


class TestProjectAgents:
    async def test_add_project_not_found(self, tenant_id):
        db = _db(_result(None))

        assert await ProjectService(db).add_agent_to_project(uuid4(), uuid4(), tenant_id) is None
        db.add.assert_not_called()

    async def test_add_agent_not_in_tenant(self, tenant_id):
        db = _db(_result(SimpleNamespace()), _result(None))

        assert await ProjectService(db).add_agent_to_project(uuid4(), uuid4(), tenant_id) is None
        db.add.assert_not_called()

    async def test_add_returns_existing_link(self, tenant_id):
        existing = SimpleNamespace()
        db = _db(_result(SimpleNamespace()), _result(SimpleNamespace()), _result(existing))

        assert await ProjectService(db).add_agent_to_project(uuid4(), uuid4(), tenant_id) is existing
        db.add.assert_not_called()
        db.commit.assert_not_awaited()

    async def test_add_creates_link(self, tenant_id):
        project_id, agent_id = uuid4(), uuid4()
        db = _db(_result(SimpleNamespace()), _result(SimpleNamespace()), _result(None))

        link = await ProjectService(db).add_agent_to_project(project_id, agent_id, tenant_id)

        assert isinstance(link, ProjectAgent)
        assert (link.project_id, link.agent_id) == (project_id, agent_id)
        db.add.assert_called_once_with(link)
        db.commit.assert_awaited_once()

    async def test_remove_project_not_found(self, tenant_id):
        db = _db(_result(None))

        assert await ProjectService(db).remove_agent_from_project(uuid4(), uuid4(), tenant_id) is False

    async def test_remove_link_not_found(self, tenant_id):
        db = _db(_result(SimpleNamespace()), _result(None))

        assert await ProjectService(db).remove_agent_from_project(uuid4(), uuid4(), tenant_id) is False
        db.delete.assert_not_awaited()

    async def test_remove_deletes_link(self, tenant_id):
        link = SimpleNamespace()
        db = _db(_result(SimpleNamespace()), _result(link))

        assert await ProjectService(db).remove_agent_from_project(uuid4(), uuid4(), tenant_id) is True
        db.delete.assert_awaited_once_with(link)
        db.commit.assert_awaited_once()

    async def test_get_project_agents_not_found(self, tenant_id):
        db = _db(_result(None))

        assert await ProjectService(db).get_project_agents(uuid4(), tenant_id=tenant_id) == []
        assert "tenant_id" in _where(db)

    async def test_get_project_agents_skips_dangling_links(self):
        agent = _agent()
        project = SimpleNamespace(agents=[SimpleNamespace(agent=agent), SimpleNamespace(agent=None)])
        db = _db(_result(project))

        assert await ProjectService(db).get_project_agents(uuid4()) == [agent]

    async def test_get_agent_projects(self):
        project = SimpleNamespace()
        links = [SimpleNamespace(project=project), SimpleNamespace(project=None)]
        db = _db(_result(items=links))

        assert await ProjectService(db).get_agent_projects(uuid4()) == [project]
