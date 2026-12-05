"""Extra coverage for the teams controller: permission guards, error mapping, reset links, domain settings."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers.teams import TeamMemberUpdate, router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.models.tenant import AccountRole, AccountStatus
from src.services.billing import PlanRestrictionError

TENANT_ID = uuid.uuid4()
NOW = datetime(2026, 1, 1, tzinfo=UTC).isoformat()
RESTRICTIONS = "src.services.billing.PlanRestrictionService"
EMAIL_TASK = "src.tasks.email_tasks.send_password_reset_email_task"
BASE_URL = "src.utils.config_helper.get_app_base_url"
ACTIVITY = "src.services.activity.activity_log_service.ActivityLogService.queue_activity"
TOKEN = "t" * 40


def _member(role="owner", account_id=None):
    return {
        "id": str(uuid.uuid4()),
        "account_id": str(account_id or uuid.uuid4()),
        "account_name": "Member",
        "account_email": "member@example.com",
        "account_avatar_url": None,
        "role": role,
        "custom_permissions": None,
        "invited_by": None,
        "joined_at": NOW,
        "created_at": NOW,
    }


def _invitation():
    return {
        "id": str(uuid.uuid4()),
        "tenant_id": str(TENANT_ID),
        "email": "new@example.com",
        "role": "ADMIN",
        "custom_permissions": None,
        "token": TOKEN,
        "invited_by": None,
        "invited_by_name": "Owner",
        "expires_at": NOW,
        "accepted_at": None,
        "created_at": NOW,
        "updated_at": NOW,
    }


def _scalar(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


@pytest.fixture
def account():
    return SimpleNamespace(
        id=uuid.uuid4(), email="owner@acme.io", email_verified_at=datetime.now(UTC), status=AccountStatus.ACTIVE
    )


@pytest.fixture
def db():
    return AsyncMock()


@pytest.fixture
def team():
    with patch("src.controllers.teams.TeamService") as cls:
        cls.return_value = AsyncMock()
        yield cls.return_value


@pytest.fixture
def restrictions():
    with patch(RESTRICTIONS) as cls:
        cls.return_value = AsyncMock()
        yield cls.return_value


@pytest.fixture
def client(db, account, team):
    app = FastAPI()
    app.include_router(router)

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_tenant_id] = lambda: TENANT_ID
    app.dependency_overrides[get_current_account] = lambda: account
    return TestClient(app)


def test_update_model_without_role_normalizes_to_none():
    assert TeamMemberUpdate(custom_permissions=["x"]).get_normalized_role() is None
    assert TeamMemberUpdate(role="member").get_normalized_role() == "NORMAL"


class TestMembers:
    def test_list_failure_is_500(self, client, team):
        team.list_team_members.side_effect = RuntimeError("down")
        resp = client.get("/teams/members")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to list team members"

    def test_get_failure_is_500(self, client, team):
        team.get_team_member.side_effect = RuntimeError("down")
        resp = client.get(f"/teams/members/{uuid.uuid4()}")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to get team member"

    def test_admin_cannot_promote_to_owner(self, client, team):
        team.get_team_member.return_value = _member("admin")
        resp = client.put(f"/teams/members/{uuid.uuid4()}", json={"role": "owner"})
        assert resp.status_code == 403
        assert resp.json()["detail"] == "Only organization owners can transfer ownership"
        team.update_team_member.assert_not_called()

    def test_owner_can_promote_to_owner(self, client, team, account):
        target = str(uuid.uuid4())
        team.get_team_member.return_value = _member("owner")
        team.update_team_member.return_value = _member("owner", target)
        resp = client.put(f"/teams/members/{target}", json={"role": "owner"})
        assert resp.status_code == 200
        team.update_team_member.assert_awaited_once_with(TENANT_ID, target, actor_id=account.id, role="OWNER")

    def test_explicit_null_role_is_passed_through_as_none(self, client, team, account):
        target = str(uuid.uuid4())
        team.get_team_member.return_value = _member("admin")
        team.update_team_member.return_value = _member("member", target)
        resp = client.put(f"/teams/members/{target}", json={"role": None, "custom_permissions": ["a"]})
        assert resp.status_code == 200
        team.update_team_member.assert_awaited_once_with(
            TENANT_ID, target, actor_id=account.id, role=None, custom_permissions=["a"]
        )

    @pytest.mark.parametrize(
        "error,status_code,detail",
        [
            (PermissionError("cannot change an owner"), 403, "cannot change an owner"),
            (ValueError("unknown role"), 400, "unknown role"),
            (RuntimeError("down"), 500, "Failed to update team member"),
        ],
    )
    def test_update_error_mapping(self, client, team, error, status_code, detail):
        team.get_team_member.return_value = _member("owner")
        team.update_team_member.side_effect = error
        resp = client.put(f"/teams/members/{uuid.uuid4()}", json={"role": "admin"})
        assert resp.status_code == status_code
        assert resp.json()["detail"] == detail

    @pytest.mark.parametrize(
        "error,status_code,detail",
        [
            (PermissionError("cannot remove the owner"), 403, "cannot remove the owner"),
            (ValueError("last owner"), 400, "last owner"),
            (RuntimeError("down"), 500, "Failed to remove team member"),
        ],
    )
    def test_remove_error_mapping(self, client, team, error, status_code, detail):
        team.get_team_member.return_value = _member("owner")
        team.remove_team_member.side_effect = error
        resp = client.delete(f"/teams/members/{uuid.uuid4()}")
        assert resp.status_code == status_code
        assert resp.json()["detail"] == detail


class TestInvitations:
    PAYLOAD = {"email": "new@example.com", "role": "admin"}

    def test_plan_limit_blocks_the_invitation(self, client, team, restrictions):
        restrictions.enforce_team_member_limit.side_effect = PlanRestrictionError("Team member limit reached")
        resp = client.post("/teams/invitations", json=self.PAYLOAD)
        assert resp.status_code == 403
        assert resp.json()["detail"] == "Team member limit reached"
        team.create_invitation.assert_not_called()

    def test_member_cannot_invite(self, client, team, restrictions):
        team.get_team_member.return_value = _member("member")
        resp = client.post("/teams/invitations", json=self.PAYLOAD)
        assert resp.status_code == 403
        assert resp.json()["detail"] == "Insufficient permissions to invite team members"
        team.create_invitation.assert_not_called()

    def test_admin_cannot_invite_an_owner(self, client, team, restrictions):
        team.get_team_member.return_value = _member("admin")
        resp = client.post("/teams/invitations", json={"email": "new@example.com", "role": "OWNER"})
        assert resp.status_code == 403
        assert resp.json()["detail"] == "Only organization owners can invite members with the owner role"
        team.create_invitation.assert_not_called()

    def test_owner_invites_member_as_normal_role(self, client, team, restrictions, account):
        team.get_team_member.return_value = _member("owner")
        team.create_invitation.return_value = _invitation()
        resp = client.post("/teams/invitations", json={"email": "new@example.com", "role": "member"})
        assert resp.status_code == 201
        restrictions.enforce_team_member_limit.assert_awaited_once_with(TENANT_ID)
        team.create_invitation.assert_awaited_once_with(
            tenant_id=TENANT_ID,
            email="new@example.com",
            role="NORMAL",
            invited_by=str(account.id),
            custom_permissions=None,
        )

    @pytest.mark.parametrize(
        "error,status_code,detail",
        [
            (ValueError("already a member"), 400, "already a member"),
            (RuntimeError("x"), 500, "Failed to create invitation"),
        ],
    )
    def test_create_error_mapping(self, client, team, restrictions, error, status_code, detail):
        team.get_team_member.return_value = _member("owner")
        team.create_invitation.side_effect = error
        resp = client.post("/teams/invitations", json=self.PAYLOAD)
        assert resp.status_code == status_code
        assert resp.json()["detail"] == detail

    def test_list_failure_is_500(self, client, team):
        team.get_team_member.return_value = _member("owner")
        team.list_invitations.side_effect = RuntimeError("down")
        resp = client.get("/teams/invitations")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to list invitations"

    def test_member_cannot_cancel(self, client, team):
        team.get_team_member.return_value = _member("member")
        resp = client.delete(f"/teams/invitations/{uuid.uuid4()}")
        assert resp.status_code == 403
        team.cancel_invitation.assert_not_called()

    @pytest.mark.parametrize(
        "error,status_code,detail",
        [
            (ValueError("Invitation not found"), 404, "Invitation not found"),
            (RuntimeError("x"), 500, "Failed to cancel invitation"),
        ],
    )
    def test_cancel_error_mapping(self, client, team, error, status_code, detail):
        team.get_team_member.return_value = _member("admin")
        team.cancel_invitation.side_effect = error
        resp = client.delete(f"/teams/invitations/{uuid.uuid4()}")
        assert resp.status_code == status_code
        assert resp.json()["detail"] == detail

    @pytest.mark.parametrize(
        "error,status_code,detail",
        [
            (ValueError("Invitation expired"), 400, "Invitation expired"),
            (RuntimeError("x"), 500, "Failed to accept invitation"),
        ],
    )
    def test_accept_error_mapping(self, client, team, error, status_code, detail):
        team.accept_invitation.side_effect = error
        resp = client.post("/teams/invitations/accept", json={"token": TOKEN})
        assert resp.status_code == status_code
        assert resp.json()["detail"] == detail

    def test_accept_uses_the_callers_account(self, client, team, account):
        team.accept_invitation.return_value = _member("member", account.id)
        resp = client.post("/teams/invitations/accept", json={"token": TOKEN})
        assert resp.status_code == 200
        team.accept_invitation.assert_awaited_once_with(token=TOKEN, account_id=str(account.id))

    def test_member_cannot_resend(self, client, team):
        team.get_team_member.return_value = None
        resp = client.post(f"/teams/invitations/{uuid.uuid4()}/resend")
        assert resp.status_code == 403
        team.resend_invitation.assert_not_called()

    def test_resend(self, client, team):
        invitation_id = str(uuid.uuid4())
        team.get_team_member.return_value = _member("admin")
        team.resend_invitation.return_value = _invitation()
        resp = client.post(f"/teams/invitations/{invitation_id}/resend")
        assert resp.status_code == 200
        assert resp.json()["email"] == "new@example.com"
        team.resend_invitation.assert_awaited_once_with(invitation_id, TENANT_ID)

    @pytest.mark.parametrize(
        "error,status_code,detail",
        [
            (ValueError("Invitation not found"), 404, "Invitation not found"),
            (RuntimeError("x"), 500, "Failed to resend invitation"),
        ],
    )
    def test_resend_error_mapping(self, client, team, error, status_code, detail):
        team.get_team_member.return_value = _member("admin")
        team.resend_invitation.side_effect = error
        resp = client.post(f"/teams/invitations/{uuid.uuid4()}/resend")
        assert resp.status_code == status_code
        assert resp.json()["detail"] == detail


class TestResetPasswordLink:
    def _url(self, account_id=None):
        return f"/teams/members/{account_id or uuid.uuid4()}/reset-password-link"

    def _target(self, **overrides):
        fields = {"email": "member@acme.io", "is_platform_admin": False, "reset_token": None}
        fields.update(overrides)
        return SimpleNamespace(**fields)

    def test_member_is_refused(self, client, team, db):
        team.get_team_member.return_value = _member("member")
        resp = client.post(self._url())
        assert resp.status_code == 403
        db.execute.assert_not_called()

    def test_invalid_account_id(self, client, team, db):
        team.get_team_member.return_value = _member("admin")
        resp = client.post(self._url("not-a-uuid"))
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid account_id format."
        db.execute.assert_not_called()

    def test_account_outside_the_tenant(self, client, team, db):
        team.get_team_member.return_value = _member("admin")
        db.execute.return_value = _scalar(None)
        resp = client.post(self._url())
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Account not found in this tenant."

    def test_admin_cannot_reset_an_owner(self, client, team, db):
        team.get_team_member.return_value = _member("admin")
        db.execute.return_value = _scalar(SimpleNamespace(role=AccountRole.OWNER))
        resp = client.post(self._url())
        assert resp.status_code == 403
        assert resp.json()["detail"] == "Only owners can generate reset links for other owners."
        db.commit.assert_not_called()

    def test_plain_string_role_is_also_recognised_as_owner(self, client, team, db):
        team.get_team_member.return_value = _member("admin")
        db.execute.return_value = _scalar(SimpleNamespace(role="OWNER"))
        resp = client.post(self._url())
        assert resp.status_code == 403
        db.commit.assert_not_called()

    def test_membership_without_account_row(self, client, team, db):
        team.get_team_member.return_value = _member("admin")
        db.execute.side_effect = [_scalar(SimpleNamespace(role=AccountRole.NORMAL)), _scalar(None)]
        resp = client.post(self._url())
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Account not found."

    def test_platform_admin_cannot_be_reset(self, client, team, db):
        target = self._target(is_platform_admin=True)
        team.get_team_member.return_value = _member("owner")
        db.execute.side_effect = [_scalar(SimpleNamespace(role=AccountRole.ADMIN)), _scalar(target)]
        resp = client.post(self._url())
        assert resp.status_code == 403
        assert target.reset_token is None
        db.commit.assert_not_called()

    def test_link_is_emailed_to_the_member_and_never_returned(self, client, team, db, account):
        target_id = uuid.uuid4()
        target = self._target()
        team.get_team_member.return_value = _member("owner")
        db.execute.side_effect = [_scalar(SimpleNamespace(role=AccountRole.OWNER)), _scalar(target)]
        with (
            patch(BASE_URL, AsyncMock(return_value="https://app.example.com")),
            patch(EMAIL_TASK) as task,
            patch(ACTIVITY) as activity,
        ):
            resp = client.post(self._url(target_id))
        assert resp.status_code == 200
        body = resp.json()
        assert body["account_id"] == str(target_id)
        assert body["account_email"] == "member@acme.io"
        assert body["reset_link"] is None
        sent = task.delay.call_args.kwargs
        assert sent["email"] == "member@acme.io"
        assert sent["base_url"] == "https://app.example.com"
        # only a hash of the emailed token is stored
        assert target.reset_token and target.reset_token != sent["reset_token"]
        assert sent["reset_token"] not in resp.text
        assert target.reset_token_expires_at == body["expires_at"]
        db.commit.assert_awaited_once()
        audit = activity.call_args.kwargs
        assert audit["action"] == "admin_generated_password_reset_link"
        assert audit["account_id"] == account.id
        assert audit["resource_id"] == target_id

    def test_base_url_lookup_failure_falls_back_to_settings(self, client, team, db, monkeypatch):
        from src.config.settings import settings

        monkeypatch.setattr(settings, "app_base_url", "https://fallback.example.com")
        team.get_team_member.return_value = _member("owner")
        db.execute.side_effect = [_scalar(SimpleNamespace(role=AccountRole.NORMAL)), _scalar(self._target())]
        with (
            patch(BASE_URL, AsyncMock(side_effect=RuntimeError("no config"))),
            patch(EMAIL_TASK) as task,
            patch(ACTIVITY, side_effect=RuntimeError("audit queue down")),
        ):
            resp = client.post(self._url())
        # neither the config lookup nor the audit log failure blocks the reset
        assert resp.status_code == 200
        assert task.delay.call_args.kwargs["base_url"] == "https://fallback.example.com"

    def test_email_queue_failure_is_503(self, client, team, db):
        team.get_team_member.return_value = _member("owner")
        db.execute.side_effect = [_scalar(SimpleNamespace(role=AccountRole.NORMAL)), _scalar(self._target())]
        with (
            patch(BASE_URL, AsyncMock(return_value="https://app.example.com")),
            patch(EMAIL_TASK) as task,
            patch(ACTIVITY) as activity,
        ):
            task.delay.side_effect = RuntimeError("broker down")
            resp = client.post(self._url())
        assert resp.status_code == 503
        assert "Could not send the password reset email" in resp.json()["detail"]
        activity.assert_not_called()


class TestDomainSettings:
    def _tenant(self, **overrides):
        fields = {"domain": "acme.io", "auto_assign_domain_users": "true"}
        fields.update(overrides)
        return SimpleNamespace(**fields)

    def test_get(self, client, team, db):
        team.get_team_member.return_value = _member("admin")
        db.execute.return_value = _scalar(self._tenant())
        resp = client.get("/teams/settings/domain")
        assert resp.status_code == 200
        assert resp.json() == {"domain": "acme.io", "auto_assign_domain_users": True}

    def test_get_requires_owner_or_admin(self, client, team, db):
        team.get_team_member.return_value = _member("member")
        resp = client.get("/teams/settings/domain")
        assert resp.status_code == 403
        db.execute.assert_not_called()

    def test_get_missing_tenant(self, client, team, db):
        team.get_team_member.return_value = _member("owner")
        db.execute.return_value = _scalar(None)
        resp = client.get("/teams/settings/domain")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Tenant not found"

    def test_get_failure_is_500(self, client, team):
        team.get_team_member.side_effect = RuntimeError("down")
        resp = client.get("/teams/settings/domain")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to get domain settings"

    def test_update_is_owner_only(self, client, team, db):
        team.get_team_member.return_value = _member("admin")
        resp = client.put("/teams/settings/domain", json={"domain": "acme.io"})
        assert resp.status_code == 403
        assert resp.json()["detail"] == "Only the owner can configure domain settings"
        db.commit.assert_not_called()

    def test_update_missing_tenant(self, client, team, db):
        team.get_team_member.return_value = _member("owner")
        db.execute.return_value = _scalar(None)
        resp = client.put("/teams/settings/domain", json={"domain": "acme.io"})
        assert resp.status_code == 404

    def test_public_mail_provider_cannot_be_claimed(self, client, team, db):
        tenant = self._tenant(domain=None, auto_assign_domain_users="false")
        team.get_team_member.return_value = _member("owner")
        db.execute.return_value = _scalar(tenant)
        resp = client.put("/teams/settings/domain", json={"domain": "gmail.com", "auto_assign_domain_users": True})
        assert resp.status_code == 400
        assert "Public email providers" in resp.json()["detail"]
        assert tenant.domain is None
        db.commit.assert_not_called()

    def test_owner_must_have_a_verified_address_on_the_domain(self, client, team, db, account):
        account.email = "owner@elsewhere.io"
        tenant = self._tenant(domain=None, auto_assign_domain_users="false")
        team.get_team_member.return_value = _member("owner")
        db.execute.return_value = _scalar(tenant)
        resp = client.put("/teams/settings/domain", json={"domain": "acme.io", "auto_assign_domain_users": True})
        assert resp.status_code == 400
        assert "verified address" in resp.json()["detail"]
        assert tenant.domain is None
        db.commit.assert_not_called()

    def test_domain_of_another_tenant_is_refused(self, client, team, db):
        tenant = self._tenant(domain=None, auto_assign_domain_users="false")
        team.get_team_member.return_value = _member("owner")
        db.execute.side_effect = [_scalar(tenant), _scalar(SimpleNamespace(id=uuid.uuid4()))]
        resp = client.put("/teams/settings/domain", json={"domain": "acme.io", "auto_assign_domain_users": True})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "This domain is already configured for another organization"
        assert tenant.domain is None
        db.commit.assert_not_called()

    def test_update_claims_the_domain_in_lower_case(self, client, team, db):
        tenant = self._tenant(domain=None, auto_assign_domain_users="false")
        team.get_team_member.return_value = _member("owner")
        db.execute.side_effect = [_scalar(tenant), _scalar(None)]
        resp = client.put("/teams/settings/domain", json={"domain": "Acme.IO", "auto_assign_domain_users": True})
        assert resp.status_code == 200
        assert resp.json() == {"domain": "acme.io", "auto_assign_domain_users": True}
        assert (tenant.domain, tenant.auto_assign_domain_users) == ("acme.io", "true")
        db.commit.assert_awaited_once()

    def test_clearing_the_domain(self, client, team, db):
        tenant = self._tenant()
        team.get_team_member.return_value = _member("owner")
        db.execute.return_value = _scalar(tenant)
        resp = client.put("/teams/settings/domain", json={"domain": None})
        assert resp.status_code == 200
        assert resp.json() == {"domain": None, "auto_assign_domain_users": False}
        assert (tenant.domain, tenant.auto_assign_domain_users) == (None, "false")
        assert db.execute.await_count == 1  # no uniqueness lookup without a domain

    def test_update_failure_is_500(self, client, team, db):
        team.get_team_member.return_value = _member("owner")
        db.execute.return_value = _scalar(self._tenant())
        db.commit.side_effect = RuntimeError("down")
        resp = client.put("/teams/settings/domain", json={"domain": None})
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to update domain settings"
