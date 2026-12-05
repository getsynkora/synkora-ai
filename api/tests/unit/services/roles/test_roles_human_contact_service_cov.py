"""Unit tests for HumanContactService (DB session fully mocked)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from src.models import HumanContact
from src.services.roles.human_contact_service import HumanContactService


def _result(scalar=None, items=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = scalar
    result.scalars.return_value.all.return_value = items or []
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


@pytest.fixture
def tenant_id():
    return uuid4()


class TestCreateContact:
    @pytest.mark.parametrize(
        ("kwargs", "message"),
        [
            ({}, "At least one contact method"),
            ({"email": "a@b.c", "preferred_channel": "slack", "slack_user_id": "U1"}, "Slack user ID and workspace"),
            ({"email": "a@b.c", "preferred_channel": "whatsapp"}, "WhatsApp number required"),
            ({"whatsapp_number": "+1555", "preferred_channel": "email"}, "Email required"),
        ],
    )
    async def test_validation_errors(self, tenant_id, kwargs, message):
        db = _db()

        with pytest.raises(ValueError, match=message):
            await HumanContactService(db).create_contact(tenant_id, "Ann", **kwargs)
        db.add.assert_not_called()

    async def test_creates_active_contact(self, tenant_id):
        db = _db()

        contact = await HumanContactService(db).create_contact(
            tenant_id, "Ann", slack_user_id="U1", slack_workspace_id="T1", preferred_channel="slack"
        )

        assert isinstance(contact, HumanContact)
        assert contact.name == "Ann"
        assert contact.is_active is True
        assert contact.preferred_channel == "slack"
        assert contact.timezone == "UTC"
        db.add.assert_called_once_with(contact)
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(contact)


class TestLookups:
    async def test_get_contact(self):
        contact = SimpleNamespace()
        db = _db(_result(contact))

        assert await HumanContactService(db).get_contact(uuid4()) is contact

    async def test_get_contact_by_email(self, tenant_id):
        contact = SimpleNamespace()
        db = _db(_result(contact))

        assert await HumanContactService(db).get_contact_by_email(tenant_id, "a@b.c") is contact
        where = _where(db)
        assert "tenant_id" in where and "email" in where

    async def test_get_contact_by_slack_id_with_workspace(self, tenant_id):
        db = _db(_result(None))

        assert await HumanContactService(db).get_contact_by_slack_id(tenant_id, "U1", workspace_id="T1") is None
        assert "slack_workspace_id" in _where(db)

    async def test_get_contact_by_slack_id_without_workspace(self, tenant_id):
        contact = SimpleNamespace()
        db = _db(_result(contact))

        assert await HumanContactService(db).get_contact_by_slack_id(tenant_id, "U1") is contact
        where = _where(db)
        assert "slack_user_id" in where and "slack_workspace_id" not in where

    async def test_list_contacts_active_with_search(self, tenant_id):
        contacts = [SimpleNamespace()]
        db = _db(_result(items=contacts))

        assert await HumanContactService(db).list_contacts(tenant_id, search="ann") == contacts
        where = _where(db)
        assert "is_active" in where
        assert "LIKE" in where.upper()
        assert db.execute.await_args.args[0].compile().params["name_1"] == "%ann%"

    async def test_list_contacts_including_inactive(self, tenant_id):
        db = _db(_result(items=[]))

        assert await HumanContactService(db).list_contacts(tenant_id, active_only=False) == []
        where = _where(db)
        assert "is_active" not in where
        assert "LIKE" not in where.upper()


def _contact(**overrides):
    values = {
        "name": "Ann",
        "email": "a@b.c",
        "preferred_channel": "email",
        "has_slack": False,
        "has_whatsapp": False,
        "has_email": True,
        "is_active": True,
        "id": "untouched",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class TestUpdateContact:
    async def test_not_found(self, tenant_id):
        db = _db(_result(None))

        assert await HumanContactService(db).update_contact(uuid4(), tenant_id, name="x") is None
        db.commit.assert_not_awaited()

    async def test_updates_allowed_fields_only(self, tenant_id):
        contact = _contact()
        db = _db(_result(contact))

        updated = await HumanContactService(db).update_contact(uuid4(), tenant_id, name="Bob", id="hacked")

        assert updated is contact
        assert contact.name == "Bob"
        assert contact.id == "untouched"
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(contact)

    @pytest.mark.parametrize(
        ("channel", "flags", "message"),
        [
            ("slack", {"has_slack": False}, "Slack configuration incomplete"),
            ("whatsapp", {"has_whatsapp": False}, "WhatsApp not configured"),
            ("email", {"has_email": False}, "Email not configured"),
        ],
    )
    async def test_rejects_unavailable_preferred_channel(self, tenant_id, channel, flags, message):
        db = _db(_result(_contact(**flags)))

        with pytest.raises(ValueError, match=message):
            await HumanContactService(db).update_contact(uuid4(), tenant_id, preferred_channel=channel)
        db.commit.assert_not_awaited()

    async def test_deactivate_sets_inactive(self, tenant_id):
        contact = _contact()
        db = _db(_result(contact))

        assert await HumanContactService(db).deactivate_contact(uuid4(), tenant_id) is contact
        assert contact.is_active is False


class TestDeleteContact:
    async def test_not_found(self, tenant_id):
        db = _db(_result(None))

        assert await HumanContactService(db).delete_contact(uuid4(), tenant_id) is False
        db.delete.assert_not_awaited()

    async def test_deletes(self, tenant_id):
        contact = _contact()
        db = _db(_result(contact))

        assert await HumanContactService(db).delete_contact(uuid4(), tenant_id) is True
        db.delete.assert_awaited_once_with(contact)
        db.commit.assert_awaited_once()


class TestGetContactForAgent:
    async def test_agent_missing(self):
        db = _db(_result(None))

        assert await HumanContactService(db).get_contact_for_agent(uuid4()) is None

    async def test_agent_without_contact(self):
        db = _db(_result(SimpleNamespace(human_contact_id=None)))

        assert await HumanContactService(db).get_contact_for_agent(uuid4()) is None
        assert db.execute.await_count == 1

    async def test_returns_linked_contact(self):
        contact = _contact()
        db = _db(_result(SimpleNamespace(human_contact_id=uuid4())), _result(contact))

        assert await HumanContactService(db).get_contact_for_agent(uuid4()) is contact
        assert db.execute.await_count == 2
