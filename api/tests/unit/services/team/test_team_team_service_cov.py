"""Additional unit tests for TeamService (authorization rules, invitations, membership helpers)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.team_invitation import InvitationStatus
from src.services.team.team_service import TeamService


def _member(role, account_id=None):
    member = MagicMock()
    member.account_id = account_id or uuid.uuid4()
    member.role = role
    return member


def _scalar_result(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


def _members_result(members):
    result = MagicMock()
    result.scalars.return_value.all.return_value = members
    return result


def _invitation(tenant_id, **overrides):
    invitation = MagicMock()
    invitation.id = uuid.uuid4()
    invitation.tenant_id = tenant_id
    invitation.email = "invitee@example.com"
    invitation.role = "EDITOR"
    invitation.token = "tok-123"
    invitation.invited_by = uuid.uuid4()
    invitation.status = InvitationStatus.PENDING
    invitation.expires_at = datetime(2026, 1, 1, tzinfo=UTC)
    invitation.accepted_at = None
    invitation.created_at = datetime(2025, 12, 1, tzinfo=UTC)
    invitation.updated_at = None
    for key, value in overrides.items():
        setattr(invitation, key, value)
    return invitation


@pytest.fixture
def db():
    session = AsyncMock(spec=AsyncSession)
    session.add = MagicMock()
    return session


@pytest.fixture
def service(db):
    return TeamService(db)


class TestAuthorizeMemberChange:
    def _setup(self, db, members):
        db.execute.side_effect = [MagicMock(), _members_result(members)]

    async def test_admin_can_change_regular_member(self, service, db):
        actor, target = _member("ADMIN"), _member("NORMAL")
        self._setup(db, [actor, target])
        result = await service._authorize_member_change(
            uuid.uuid4(), str(target.account_id), actor.account_id, new_role="editor"
        )
        assert result is None
        assert db.execute.await_count == 2
        assert "FOR UPDATE" in str(db.execute.await_args_list[0].args[0])

    async def test_non_admin_actor_is_rejected(self, service, db):
        actor, target = _member("EDITOR"), _member("NORMAL")
        self._setup(db, [actor, target])
        with pytest.raises(PermissionError, match="Insufficient permissions"):
            await service._authorize_member_change(uuid.uuid4(), str(target.account_id), actor.account_id)

    async def test_actor_outside_tenant_is_rejected(self, service, db):
        target = _member("NORMAL")
        self._setup(db, [target])
        with pytest.raises(PermissionError, match="Insufficient permissions"):
            await service._authorize_member_change(uuid.uuid4(), str(target.account_id), uuid.uuid4())

    async def test_unknown_target_raises(self, service, db):
        actor = _member("OWNER")
        self._setup(db, [actor])
        with pytest.raises(ValueError, match="Team member not found"):
            await service._authorize_member_change(uuid.uuid4(), str(uuid.uuid4()), actor.account_id)

    async def test_invalid_role_raises(self, service, db):
        actor, target = _member("OWNER"), _member("NORMAL")
        self._setup(db, [actor, target])
        with pytest.raises(ValueError, match="Invalid role"):
            await service._authorize_member_change(
                uuid.uuid4(), str(target.account_id), actor.account_id, new_role="superuser"
            )

    async def test_admin_cannot_modify_owner(self, service, db):
        actor, target = _member("ADMIN"), _member("OWNER")
        self._setup(db, [actor, target])
        with pytest.raises(PermissionError, match="Only organization owners can manage owners"):
            await service._authorize_member_change(
                uuid.uuid4(), str(target.account_id), actor.account_id, new_role="member"
            )

    async def test_admin_cannot_promote_to_owner(self, service, db):
        actor, target = _member("ADMIN"), _member("NORMAL")
        self._setup(db, [actor, target])
        with pytest.raises(PermissionError, match="Only organization owners can manage owners"):
            await service._authorize_member_change(
                uuid.uuid4(), str(target.account_id), actor.account_id, new_role="owner"
            )

    async def test_cannot_remove_self(self, service, db):
        actor = _member("ADMIN")
        self._setup(db, [actor, _member("OWNER")])
        with pytest.raises(ValueError, match="Cannot remove yourself"):
            await service._authorize_member_change(uuid.uuid4(), str(actor.account_id), actor.account_id, removing=True)

    async def test_last_owner_cannot_be_demoted(self, service, db):
        owner = _member("OWNER")
        self._setup(db, [owner, _member("ADMIN")])
        with pytest.raises(ValueError, match="Cannot remove or demote the last owner"):
            await service._authorize_member_change(
                uuid.uuid4(), str(owner.account_id), owner.account_id, new_role="admin"
            )

    async def test_owner_can_remove_another_owner_when_several_exist(self, service, db):
        actor, target = _member("OWNER"), _member("OWNER")
        self._setup(db, [actor, target])
        assert (
            await service._authorize_member_change(
                uuid.uuid4(), str(target.account_id), actor.account_id, removing=True
            )
            is None
        )


class TestMemberMutationsAfterAuthorization:
    async def test_update_team_member_missing_after_authorization(self, service, db):
        service._authorize_member_change = AsyncMock()
        db.execute.return_value = _scalar_result(None)
        tenant_id, account_id, actor_id = uuid.uuid4(), str(uuid.uuid4()), uuid.uuid4()

        with pytest.raises(ValueError, match="Team member not found"):
            await service.update_team_member(tenant_id, account_id, role="admin", actor_id=actor_id)

        service._authorize_member_change.assert_awaited_once_with(tenant_id, account_id, actor_id, new_role="admin")
        db.commit.assert_not_awaited()

    async def test_update_team_member_sets_custom_permissions_only(self, service, db):
        service._authorize_member_change = AsyncMock()
        member = _member("EDITOR")
        member.id = uuid.uuid4()
        member.account.name = "Bob"
        member.account.email = "bob@example.com"
        member.account.avatar_url = None
        member.custom_permissions = None
        member.invited_by = None
        member.joined_at = None
        member.created_at = datetime(2025, 1, 1, tzinfo=UTC)
        db.execute.return_value = _scalar_result(member)

        result = await service.update_team_member(
            uuid.uuid4(), str(member.account_id), custom_permissions=["agents.read"], actor_id=uuid.uuid4()
        )

        assert member.role == "EDITOR"
        assert member.custom_permissions == ["agents.read"]
        assert result["custom_permissions"] == ["agents.read"]
        assert result["role"] == "editor"
        assert result["account_name"] == "Bob"
        assert result["invited_by"] is None
        assert result["joined_at"] == ""
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(member)

    async def test_remove_team_member_missing_after_authorization(self, service, db):
        service._authorize_member_change = AsyncMock()
        db.execute.return_value = _scalar_result(None)
        tenant_id, account_id, actor_id = uuid.uuid4(), str(uuid.uuid4()), uuid.uuid4()

        with pytest.raises(ValueError, match="Team member not found"):
            await service.remove_team_member(tenant_id, account_id, actor_id=actor_id)

        service._authorize_member_change.assert_awaited_once_with(tenant_id, account_id, actor_id, removing=True)
        db.delete.assert_not_awaited()


class TestPendingInvitations:
    async def test_get_pending_invitations_returns_list(self, service, db):
        invitations = [MagicMock(), MagicMock()]
        db.execute.return_value = _members_result(invitations)

        assert await service.get_pending_invitations(uuid.uuid4()) == invitations

        sql = str(db.execute.await_args.args[0])
        assert "team_invitations.status =" in sql
        assert "team_invitations.expires_at >" in sql


class TestCreateInvitationEmailFailure:
    async def test_invitation_is_still_created_when_email_queue_fails(self, service, db):
        tenant_id, inviter_id = uuid.uuid4(), uuid.uuid4()

        def _persist(obj):
            obj.id = uuid.uuid4()
            obj.created_at = datetime.now(UTC)

        db.add.side_effect = _persist
        db.execute.side_effect = [
            _scalar_result(None),  # not already a member
            _scalar_result(None),  # no pending invitation
            _scalar_result(None),  # inviter lookup
            _scalar_result(None),  # tenant lookup
        ]

        with (
            patch("src.tasks.email_tasks.send_team_invitation_email_task") as task,
            patch("src.utils.config_helper.get_app_base_url", AsyncMock(return_value="https://app.example.com")),
        ):
            task.delay.side_effect = RuntimeError("broker unavailable")
            result = await service.create_invitation(
                tenant_id=tenant_id,
                email="new@example.com",
                role="ADMIN",
                invited_by=str(inviter_id),
                custom_permissions=["agents.read"],
                expires_in_days=3,
            )

        task.delay.assert_called_once()
        assert task.delay.call_args.kwargs["inviter_name"] == "A team member"
        assert task.delay.call_args.kwargs["base_url"] == "https://app.example.com"
        assert task.delay.call_args.kwargs["invitation_token"] == result["token"]
        assert result["email"] == "new@example.com"
        assert result["role"] == "admin"
        assert result["custom_permissions"] == ["agents.read"]
        assert result["invited_by"] == str(inviter_id)
        assert result["invited_by_name"] == "Unknown"
        assert result["accepted_at"] is None
        expires_at = datetime.fromisoformat(result["expires_at"])
        assert timedelta(days=2, hours=23) < expires_at - datetime.now(UTC) <= timedelta(days=3)


class TestResendInvitation:
    async def test_not_found_raises(self, service, db):
        db.execute.return_value = _scalar_result(None)
        with pytest.raises(ValueError, match="Invitation not found"):
            await service.resend_invitation(str(uuid.uuid4()), uuid.uuid4())
        db.commit.assert_not_awaited()

    async def test_extends_expiry_and_queues_email(self, service, db):
        tenant_id = uuid.uuid4()
        invitation = _invitation(tenant_id)
        inviter = MagicMock()
        inviter.name = "Alice"
        db.execute.side_effect = [_scalar_result(invitation), _scalar_result(inviter), _scalar_result(MagicMock())]

        with (
            patch("src.tasks.email_tasks.send_team_invitation_email_task") as task,
            patch("src.utils.config_helper.get_app_base_url", AsyncMock(return_value="https://app.example.com")),
        ):
            result = await service.resend_invitation(str(invitation.id), tenant_id)

        assert timedelta(days=6, hours=23) < invitation.expires_at - datetime.now(UTC) <= timedelta(days=7)
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(invitation)
        task.delay.assert_called_once_with(
            tenant_id=str(tenant_id),
            to_email="invitee@example.com",
            inviter_name="Alice",
            invitation_token="tok-123",
            base_url="https://app.example.com",
        )
        assert result["id"] == str(invitation.id)
        assert result["tenant_id"] == str(tenant_id)
        assert result["email"] == "invitee@example.com"
        assert result["role"] == "editor"
        assert result["custom_permissions"] is None
        assert result["token"] == "tok-123"
        assert result["invited_by"] == str(invitation.invited_by)
        assert result["invited_by_name"] == "Alice"
        assert result["expires_at"] == invitation.expires_at.isoformat()
        assert result["accepted_at"] is None
        assert result["created_at"] == invitation.created_at.isoformat()
        assert result["updated_at"] == invitation.created_at.isoformat()

    async def test_email_failure_does_not_fail_resend(self, service, db):
        tenant_id = uuid.uuid4()
        updated_at = datetime(2025, 12, 5, tzinfo=UTC)
        accepted_at = datetime(2025, 12, 6, tzinfo=UTC)
        invitation = _invitation(tenant_id, invited_by=None, updated_at=updated_at, accepted_at=accepted_at)
        db.execute.side_effect = [_scalar_result(invitation), _scalar_result(None), _scalar_result(None)]

        with (
            patch("src.tasks.email_tasks.send_team_invitation_email_task") as task,
            patch("src.utils.config_helper.get_app_base_url", AsyncMock(side_effect=RuntimeError("no config"))),
        ):
            result = await service.resend_invitation(str(invitation.id), tenant_id)

        task.delay.assert_not_called()
        assert result["invited_by"] is None
        assert result["invited_by_name"] == "Unknown"
        assert result["updated_at"] == updated_at.isoformat()
        assert result["accepted_at"] == accepted_at.isoformat()


class TestRevokeInvitation:
    async def test_revokes_pending_invitation_scoped_to_tenant(self, service, db):
        tenant_id = uuid.uuid4()
        invitation = _invitation(tenant_id)
        db.execute.return_value = _scalar_result(invitation)

        assert await service.revoke_invitation(invitation.id, tenant_id=tenant_id) is True

        assert invitation.status == InvitationStatus.REVOKED
        db.commit.assert_awaited_once()
        assert "team_invitations.tenant_id =" in str(db.execute.await_args.args[0])

    async def test_without_tenant_filters_by_id_only(self, service, db):
        invitation = _invitation(uuid.uuid4())
        db.execute.return_value = _scalar_result(invitation)

        assert await service.revoke_invitation(invitation.id) is True

        where = str(db.execute.await_args.args[0]).split("WHERE", 1)[1]
        assert "team_invitations.id =" in where
        assert "tenant_id" not in where

    async def test_not_found_returns_false(self, service, db):
        db.execute.return_value = _scalar_result(None)
        assert await service.revoke_invitation(uuid.uuid4(), tenant_id=uuid.uuid4()) is False
        db.commit.assert_not_awaited()


class TestMembershipHelpers:
    async def test_update_member_role_not_found(self, service, db):
        db.execute.return_value = _scalar_result(None)
        assert await service.update_member_role(uuid.uuid4(), uuid.uuid4(), "admin") is None
        db.commit.assert_not_awaited()

    async def test_remove_member_deletes_membership(self, service, db):
        membership = MagicMock()
        db.execute.return_value = _scalar_result(membership)
        assert await service.remove_member(uuid.uuid4(), uuid.uuid4()) is True
        db.delete.assert_awaited_once_with(membership)
        db.commit.assert_awaited_once()

    async def test_remove_member_not_found(self, service, db):
        db.execute.return_value = _scalar_result(None)
        assert await service.remove_member(uuid.uuid4(), uuid.uuid4()) is False
        db.delete.assert_not_awaited()
        db.commit.assert_not_awaited()

    async def test_update_custom_permissions(self, service, db):
        membership = MagicMock()
        membership.custom_permissions = []
        db.execute.return_value = _scalar_result(membership)

        result = await service.update_custom_permissions(uuid.uuid4(), uuid.uuid4(), ["agents.read", "kb.write"])

        assert result is membership
        assert membership.custom_permissions == ["agents.read", "kb.write"]
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(membership)

    async def test_update_custom_permissions_not_found(self, service, db):
        db.execute.return_value = _scalar_result(None)
        assert await service.update_custom_permissions(uuid.uuid4(), uuid.uuid4(), ["x"]) is None
        db.commit.assert_not_awaited()
