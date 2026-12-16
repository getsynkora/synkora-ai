"""SCIM service tests run against real ORM mappings on an in-memory SQLite database."""

import hashlib
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from src.models.agent_api_key import AgentApiKey
from src.models.scim_membership import SCIMMembership
from src.models.scim_token import SCIMToken
from src.models.tenant import Account, AccountRole, AccountStatus, TenantAccountJoin
from src.services import scim_service as service


@pytest.fixture(autouse=True)
def provisioning_gates(monkeypatch):
    """The domain proof, seat limit and system-role lookup need tables this SQLite schema does not have."""
    from unittest.mock import AsyncMock

    monkeypatch.setattr(service, "tenant_vouches_for_email", AsyncMock(return_value=True))
    monkeypatch.setattr(service, "enforce_seat_limit", AsyncMock())
    monkeypatch.setattr(service, "system_role_id_for", AsyncMock(return_value=None))


@pytest.fixture
def database():
    engine = sa.create_engine("sqlite://")
    metadata = sa.MetaData()
    for model in (Account, TenantAccountJoin, SCIMMembership, SCIMToken, AgentApiKey):
        table = model.__table__.to_metadata(metadata)
        for column in table.columns:
            if isinstance(column.type, (JSONB, sa.ARRAY)):
                column.type = sa.JSON()
        for constraint in list(table.foreign_key_constraints):
            table.constraints.remove(constraint)
        for column in table.columns:
            column.foreign_keys.clear()
        table.foreign_keys.clear()
    metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as session:

        class Adapter:
            def add(self, obj):
                session.add(obj)

            async def execute(self, stmt):
                return session.execute(stmt)

            async def delete(self, obj):
                session.delete(obj)

            async def commit(self):
                session.commit()

            async def flush(self):
                session.flush()

            async def refresh(self, obj):
                session.refresh(obj)

        yield Adapter(), session
    engine.dispose()


def _member(session, tenant_id, email="ada.lovelace@example.invalid", name="Ada Lovelace"):
    user = Account(name=name, email=email, status=AccountStatus.ACTIVE)
    session.add(user)
    session.flush()
    session.add(TenantAccountJoin(tenant_id=tenant_id, account_id=user.id, role=AccountRole.EDITOR))
    session.commit()
    return user


class TestHelpers:
    def test_generate_token_returns_plaintext_and_its_hash(self):
        plaintext, token_hash = service.generate_scim_token()
        assert len(plaintext) >= 43
        assert token_hash == hashlib.sha256(plaintext.encode()).hexdigest()
        assert service.generate_scim_token()[0] != plaintext

    def test_parse_name_prefers_formatted(self):
        assert service._parse_name({"name": {"formatted": "Dr Ada", "givenName": "Ada"}}) == "Dr Ada"

    def test_parse_name_joins_given_and_family(self):
        assert service._parse_name({"name": {"givenName": "Ada", "familyName": "Lovelace"}}) == "Ada Lovelace"

    def test_parse_name_falls_back_to_username(self):
        assert service._parse_name({"userName": "ada@example.invalid"}) == "ada"
        assert service._parse_name({"userName": "ada"}) == "ada"


class TestListAndGet:
    async def test_list_users_username_filter(self, database):
        db, session = database
        tenant = uuid4()
        ada = _member(session, tenant)
        _member(session, tenant, email="grace@example.invalid", name="Grace Hopper")

        everyone = await service.list_users(db, tenant)
        assert everyone["totalResults"] == 2
        assert everyone["itemsPerPage"] == 2

        filtered = await service.list_users(db, tenant, filter_str=' userName eq "ada.lovelace@example.invalid" ')
        assert filtered["totalResults"] == 1
        resource = filtered["Resources"][0]
        assert resource["id"] == str(ada.id)
        assert resource["name"] == {"formatted": "Ada Lovelace", "givenName": "Ada", "familyName": "Lovelace"}
        assert resource["active"] is True

    async def test_list_users_ignores_unsupported_filter(self, database):
        db, session = database
        tenant = uuid4()
        _member(session, tenant)
        result = await service.list_users(db, tenant, filter_str='displayName co "x"')
        assert result["totalResults"] == 1

    async def test_get_user_rejects_malformed_id(self, database):
        db, _ = database
        assert await service.get_user(db, uuid4(), "not-a-uuid") is None

    async def test_mutations_reject_malformed_id(self, database):
        db, _ = database
        tenant = uuid4()
        assert await service.update_user(db, tenant, "not-a-uuid", {"active": True}) is None
        assert await service.patch_user(db, tenant, "not-a-uuid", []) is None
        assert await service.delete_user(db, tenant, "not-a-uuid") is False


class TestCreateUser:
    @pytest.mark.parametrize(
        ("payload", "message"),
        [
            (["userName"], "userName must be a string"),
            ({"userName": 42}, "userName must be a string"),
            ({"userName": "   "}, "userName is required"),
            ({"userName": "new@example.invalid", "active": "yes"}, "active must be a boolean"),
        ],
    )
    async def test_invalid_payloads(self, database, payload, message):
        db, session = database
        with pytest.raises(ValueError, match=message):
            await service.create_user(db, uuid4(), payload)
        assert session.query(Account).count() == 0

    async def test_active_user_gets_membership_and_profile(self, database):
        db, session = database
        tenant = uuid4()
        resource = await service.create_user(
            db, tenant, {"userName": " New.User@Example.invalid ", "name": {"givenName": "New", "familyName": "User"}}
        )
        assert resource["userName"] == "new.user@example.invalid"
        assert resource["displayName"] == "New User"
        assert resource["active"] is True
        account = session.query(Account).one()
        assert account.auth_provider == "scim"
        membership = session.query(TenantAccountJoin).one()
        assert (membership.tenant_id, membership.account_id, membership.role) == (
            tenant,
            account.id,
            AccountRole.NORMAL,
        )
        assert session.query(SCIMMembership).one().display_name == "New User"


class TestValidateFields:
    @pytest.fixture
    def account(self):
        return Account(name="Ada Lovelace", email="ada@example.invalid", status=AccountStatus.ACTIVE)

    @pytest.mark.parametrize(
        ("values", "message"),
        [
            ("not a dict", "Unsupported SCIM fields"),
            ({"password": "x"}, "Unsupported SCIM fields"),
            ({1: "x"}, "Unsupported SCIM fields"),
            ({"userName": "other@example.invalid"}, "cannot change global login identity"),
            ({"emails": [{"value": "other@example.invalid"}]}, "cannot change global login identity"),
            ({"emails": "ada@example.invalid"}, "cannot change global login identity"),
            ({"emails": [{"value": None}]}, "cannot change global login identity"),
            ({"active": "false"}, "active must be a boolean"),
            ({"name": "Ada"}, "name must be an object"),
            ({"displayName": "x" * 256}, "Invalid display name"),
            ({"displayName": 5}, "Invalid display name"),
        ],
    )
    def test_rejected(self, account, values, message):
        with pytest.raises(ValueError, match=message):
            service._validate_fields(account, values)

    def test_accepts_unchanged_identity_and_returns_active_and_name(self, account):
        values = {
            "userName": " ADA@example.invalid ",
            "emails": [{"value": "Ada@Example.invalid", "primary": True}],
            "active": False,
            "name": {"givenName": "Countess", "familyName": "Lovelace"},
        }
        assert service._validate_fields(account, values) == (False, "Countess Lovelace")


class TestPatchAndDelete:
    async def test_patch_rejects_unsupported_operation(self, database):
        db, session = database
        tenant = uuid4()
        user = _member(session, tenant)
        with pytest.raises(ValueError, match="Unsupported SCIM operation"):
            await service.patch_user(db, tenant, str(user.id), [{"op": "remove", "path": "displayName"}])
        with pytest.raises(ValueError, match="Unsupported SCIM operation"):
            await service.patch_user(db, tenant, str(user.id), ["replace"])

    async def test_patch_name_parts_requires_strings(self, database):
        db, session = database
        tenant = uuid4()
        user = _member(session, tenant)
        with pytest.raises(ValueError, match="Invalid name"):
            await service.patch_user(
                db, tenant, str(user.id), [{"op": "replace", "path": "name.givenName", "value": 7}]
            )

    async def test_patch_name_parts_update_tenant_local_display_name_only(self, database):
        db, session = database
        tenant = uuid4()
        user = _member(session, tenant)
        resource = await service.patch_user(
            db,
            tenant,
            str(user.id),
            [
                {"op": "replace", "path": "name.givenName", "value": "Augusta"},
                {"op": "add", "path": "name.familyName", "value": "King"},
            ],
        )
        assert resource["displayName"] == "Augusta King"
        assert resource["name"]["givenName"] == "Augusta"
        assert resource["name"]["familyName"] == "King"
        assert resource["active"] is True
        assert user.name == "Ada Lovelace"
        profile = session.query(SCIMMembership).one()
        assert (profile.display_name, profile.role) == ("Augusta King", "EDITOR")

    async def test_patch_family_name_of_single_word_name(self, database):
        db, session = database
        tenant = uuid4()
        user = _member(session, tenant, name="Ada")
        resource = await service.patch_user(
            db, tenant, str(user.id), [{"op": "replace", "path": "name.givenName", "value": "Grace"}]
        )
        assert resource["displayName"] == "Grace"

    async def test_delete_removes_profile_and_membership(self, database):
        db, session = database
        tenant = uuid4()
        resource = await service.create_user(db, tenant, {"userName": "gone@example.invalid"})
        assert await service.delete_user(db, tenant, resource["id"]) is True
        assert session.query(SCIMMembership).count() == 0
        assert session.query(TenantAccountJoin).count() == 0
        assert session.query(Account).count() == 1
        assert await service.get_user(db, tenant, resource["id"]) is None


def _api_key(session, tenant_id, created_by, name):
    """Insert a key row directly: the mapped ARRAY column cannot be bound by SQLite."""
    key_id = uuid4()
    session.execute(
        sa.text(
            "INSERT INTO agent_api_keys (id, tenant_id, agent_id, key_name, api_key, key_prefix, permissions,"
            " rate_limit_per_minute, rate_limit_per_hour, rate_limit_per_day, is_active, created_by, created_at, updated_at)"
            " VALUES (:id, :tenant, :agent, :name, :secret, 'sk_test', '[]', 60, 1000, 10000, 1, :creator, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ),
        {
            "id": key_id.hex,
            "tenant": tenant_id.hex,
            "agent": uuid4().hex,
            "name": name,
            "secret": f"hash-{uuid4().hex}",
            "creator": created_by.hex if created_by else None,
        },
    )
    session.commit()
    return key_id


def _is_active(session, key_id):
    return bool(
        session.execute(sa.text("SELECT is_active FROM agent_api_keys WHERE id = :id"), {"id": key_id.hex}).scalar()
    )


class TestDeprovisioningEndsTheMembersApiKeys:
    """A deprovisioned person may have copied the API keys they created; those must stop working too."""

    @pytest.mark.parametrize("how", ["deactivate", "delete"])
    async def test_only_that_members_keys_in_that_tenant_are_switched_off(self, database, monkeypatch, how):
        from unittest.mock import AsyncMock

        forget = AsyncMock()
        monkeypatch.setattr(service, "_forget_cached_membership", forget)
        db, session = database
        tenant, other_tenant = uuid4(), uuid4()
        resource = await service.create_user(db, tenant, {"userName": "leaver@example.invalid"})
        leaver = session.query(Account).filter_by(email="leaver@example.invalid").one()
        colleague = _member(session, tenant, email="stays@example.invalid", name="Stays")
        mine = _api_key(session, tenant, leaver.id, "mine")
        colleagues = _api_key(session, tenant, colleague.id, "colleague")
        elsewhere = _api_key(session, other_tenant, leaver.id, "other workspace")
        unowned = _api_key(session, tenant, None, "created before creators were recorded")

        if how == "delete":
            assert await service.delete_user(db, tenant, resource["id"]) is True
        else:
            await service.patch_user(db, tenant, resource["id"], [{"op": "replace", "path": "active", "value": False}])

        assert _is_active(session, mine) is False
        assert _is_active(session, colleagues) is True
        assert _is_active(session, elsewhere) is True
        assert _is_active(session, unowned) is True
        # The cached "is a member" answer is dropped, so an access token issued earlier is refused at once
        forget.assert_awaited_once_with(leaver.id, tenant)


class TestTokens:
    async def test_create_validate_list_and_revoke(self, database):
        db, session = database
        tenant, other = uuid4(), uuid4()
        plaintext, token = await service.create_scim_token(db, tenant, description="Okta")
        assert token.tenant_id == tenant
        assert token.description == "Okta"
        assert token.is_active is True
        assert token.token_hash == hashlib.sha256(plaintext.encode()).hexdigest()
        assert token.last_used_at is None

        assert await service.validate_scim_token(db, "wrong-token") is None
        validated = await service.validate_scim_token(db, plaintext)
        assert validated.id == token.id
        assert validated.last_used_at is not None

        assert [t.id for t in await service.list_scim_tokens(db, tenant)] == [token.id]
        assert await service.list_scim_tokens(db, other) == []

        assert await service.revoke_scim_token(db, other, token.id) is False
        assert await service.revoke_scim_token(db, tenant, uuid4()) is False
        assert await service.revoke_scim_token(db, tenant, token.id) is True
        assert session.query(SCIMToken).one().is_active is False
        assert await service.validate_scim_token(db, plaintext) is None
