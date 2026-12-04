"""Unit tests for src/services/agents/agent_version_service.py."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from src.services.agents import agent_version_service as svc


def _db(max_version=None, versions=None):
    db = MagicMock()
    result = MagicMock()
    result.scalar.return_value = max_version
    result.scalars.return_value.all.return_value = versions or []
    db.execute = AsyncMock(return_value=result)
    return db


def _agent(**fields):
    defaults = {"id": uuid.uuid4(), "tenant_id": uuid.uuid4(), "agent_name": "bot", "system_prompt": "be nice"}
    defaults.update(fields)
    return SimpleNamespace(**defaults)


async def test_create_first_version_snapshots_set_fields_only():
    db = _db(max_version=None)
    avatar_id = uuid.uuid4()
    agent = _agent(description=None, llm_config={"model": "m"}, avatar=avatar_id, voice_enabled=False)
    account_id = uuid.uuid4()

    version = await svc.create_version(db, agent, account_id, change_description="initial")

    assert version.version_number == 1
    assert version.agent_id == agent.id
    assert version.tenant_id == agent.tenant_id
    assert version.created_by == account_id
    assert version.change_description == "initial"
    assert version.snapshot == {
        "agent_name": "bot",
        "system_prompt": "be nice",
        "llm_config": {"model": "m"},
        "avatar": str(avatar_id),
        "voice_enabled": False,
    }
    db.add.assert_called_once_with(version)


async def test_create_version_increments_existing_number():
    db = _db(max_version=4)
    version = await svc.create_version(db, _agent(), uuid.uuid4())
    assert version.version_number == 5
    assert version.change_description is None


async def test_list_versions_returns_list_with_limit():
    rows = [SimpleNamespace(version_number=2), SimpleNamespace(version_number=1)]
    db = _db(versions=rows)
    result = await svc.list_versions(db, uuid.uuid4(), uuid.uuid4(), limit=7)
    assert result == rows
    stmt = db.execute.await_args.args[0]
    assert stmt._limit_clause.value == 7
    assert "ORDER BY agent_versions.version_number DESC" in str(stmt)


async def test_restore_version_applies_snapshot_and_records_new_version():
    db = _db(max_version=3)
    agent = _agent(agent_name="new name", system_prompt="new prompt")
    old = SimpleNamespace(
        version_number=2, snapshot={"agent_name": "old name", "system_prompt": "old prompt", "unknown_field": 1}
    )
    restored = await svc.restore_version(db, agent, old, uuid.uuid4())
    assert agent.agent_name == "old name"
    assert agent.system_prompt == "old prompt"
    assert not hasattr(agent, "unknown_field")
    assert restored.version_number == 4
    assert restored.change_description == "Restored to version 2"
    assert restored.snapshot["agent_name"] == "old name"


async def test_restore_version_with_empty_snapshot_keeps_agent():
    db = _db(max_version=1)
    agent = _agent()
    restored = await svc.restore_version(db, agent, SimpleNamespace(version_number=1, snapshot=None), uuid.uuid4())
    assert agent.agent_name == "bot"
    assert restored.version_number == 2
