"""Regression tests: API keys record who created them and stop working when that member is removed."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BinaryExpression, BindParameter, BooleanClauseList, True_

from src.models import TenantAccountJoin
from src.models.agent_api_key import AgentApiKey

pytestmark = pytest.mark.unit

TENANT = uuid.uuid4()
OTHER_TENANT = uuid.uuid4()
REMOVED = uuid.uuid4()
COLLEAGUE = uuid.uuid4()
ADMIN = uuid.uuid4()

TEAM = "src.services.team.team_service"
KEYS = "src.services.agent_api.api_key_service"


def _key(tenant_id, created_by, *, active=True, agent_id=None, secret=None) -> AgentApiKey:
    secret = secret or f"sk_live_{uuid.uuid4().hex}{uuid.uuid4().hex}"
    return AgentApiKey(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        agent_id=agent_id,
        key_name="key",
        api_key=secret,  # the tests replace decryption with the identity
        key_prefix=secret[:20],
        permissions=["chat"],
        is_active=active,
        created_by=created_by,
    )


def _row_matches(row, clause) -> bool:
    """Apply the WHERE clause of a query to an in-memory key, so the tests run the real filters."""
    if clause is None:
        return True
    if isinstance(clause, BooleanClauseList):
        assert clause.operator is operators.and_
        return all(_row_matches(row, part) for part in clause.clauses)
    assert isinstance(clause, BinaryExpression), f"unexpected filter {clause}"
    if clause.left.table.name != "agent_api_keys":
        return True  # e.g. the workspace must be active: every workspace in these tests is
    assert clause.operator in (operators.eq, operators.is_), f"unexpected operator in {clause}"
    if isinstance(clause.right, True_):
        expected = True
    else:
        assert isinstance(clause.right, BindParameter), f"unexpected filter {clause}"
        expected = clause.right.value
    return getattr(row, clause.left.key) == expected


class FakeDb:
    """A session over a list of keys and one membership row; records what was true at commit time."""

    def __init__(self, keys, membership=None):
        self.keys = keys
        self.membership = membership
        self.deleted = []
        self.active_at_commit = None

    async def execute(self, stmt):
        entity = stmt.column_descriptions[0]["entity"]
        result = MagicMock()
        if entity is AgentApiKey:
            rows = [key for key in self.keys if _row_matches(key, stmt.whereclause)]
            result.scalars.return_value.all.return_value = rows
        elif entity is TenantAccountJoin:
            result.scalar_one_or_none.return_value = self.membership
        else:
            raise AssertionError(f"unexpected query on {entity}")
        return result

    async def delete(self, obj):
        self.deleted.append(obj)

    async def commit(self):
        self.active_at_commit = {key.id: key.is_active for key in self.keys}


@pytest.fixture
def workspace():
    keys = SimpleNamespace(
        agent_key=_key(TENANT, REMOVED, agent_id=uuid.uuid4()),
        platform_key=_key(TENANT, REMOVED),
        colleague_key=_key(TENANT, COLLEAGUE, agent_id=uuid.uuid4()),
        other_tenant_key=_key(OTHER_TENANT, REMOVED, agent_id=uuid.uuid4()),
        legacy_key=_key(TENANT, None, agent_id=uuid.uuid4()),
    )
    membership = SimpleNamespace(tenant_id=TENANT, account_id=REMOVED)
    db = FakeDb(list(vars(keys).values()), membership)
    return SimpleNamespace(db=db, keys=keys, membership=membership)


@pytest.fixture
def audit():
    with (
        patch("src.services.activity.activity_log_service.ActivityLogService.queue_activity") as queue,
        patch(f"{TEAM}._forget_cached_membership", new=AsyncMock()) as forget,
    ):
        yield SimpleNamespace(queue=queue, forget=forget)


# --- creation records the creator -------------------------------------------------------------------------------


async def test_service_stores_the_creator_on_a_new_key():
    from src.services.agent_api.api_key_service import AgentApiKeyService

    db = MagicMock(commit=AsyncMock(), refresh=AsyncMock())
    with patch(f"{KEYS}.encrypt_value", side_effect=lambda value: value):
        key, plain = await AgentApiKeyService.create_api_key(
            db=db, agent_id=uuid.uuid4(), tenant_id=TENANT, name="ci", permissions=["chat"], created_by=REMOVED
        )
    assert db.add.call_args.args[0] is key
    assert key.created_by == REMOVED and key.tenant_id == TENANT and key.is_active is True
    assert plain.startswith("sk_live_")


async def test_dashboard_key_creator_is_the_signed_in_account_not_request_input():
    from src.controllers import agent_api_keys
    from src.schemas.agent_api import CreateApiKeyRequest

    agent_id = uuid.uuid4()
    # A creator sent in the body is not a field of the request: it is dropped, not stored
    body = CreateApiKeyRequest.model_validate(
        {"key_name": "ci", "agent_id": str(agent_id), "permissions": ["chat"], "created_by": str(COLLEAGUE)}
    )
    assert not hasattr(body, "created_by")

    db = MagicMock()
    db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=SimpleNamespace())))
    created = _key(TENANT, REMOVED, agent_id=agent_id)
    created.rate_limit_per_minute, created.rate_limit_per_hour, created.rate_limit_per_day = 60, 1000, 10000
    created.created_at = created.updated_at = datetime.now(UTC)
    with patch.object(
        agent_api_keys.AgentApiKeyService, "create_api_key", new=AsyncMock(return_value=(created, "sk_live_plain"))
    ) as create:
        await agent_api_keys.create_api_key(
            request=body, current_account=SimpleNamespace(id=REMOVED), tenant_id=TENANT, db=db, _=None
        )
    assert create.await_args.kwargs["created_by"] == REMOVED


async def test_platform_key_creator_is_the_signed_in_account():
    from src.controllers import platform_keys

    db = MagicMock()
    db.scalars = AsyncMock(return_value=MagicMock(all=MagicMock(return_value=[])))
    created = _key(TENANT, REMOVED)
    created.permissions = ["billing:read"]
    created.created_at = datetime.now(UTC)
    with (
        patch.object(
            platform_keys.AgentApiKeyService, "create_api_key", new=AsyncMock(return_value=(created, "sk_live_plain"))
        ) as create,
        patch.object(platform_keys, "_log"),
    ):
        response = await platform_keys.create_platform_key(
            body=platform_keys.CreatePlatformKeyRequest(name="erp", permissions=["billing:read"]),
            request=MagicMock(),
            account=SimpleNamespace(id=REMOVED),
            tenant_id=TENANT,
            db=db,
        )
    assert create.await_args.kwargs["created_by"] == REMOVED
    assert response.created_by == REMOVED  # shown in the list, so an owner can see whose key it is


async def test_regenerating_a_key_makes_the_regenerator_its_creator():
    """The old creator no longer knows the secret; the person who regenerated it does."""
    from src.controllers import agent_api_keys

    key = _key(TENANT, COLLEAGUE, agent_id=uuid.uuid4())
    key.rate_limit_per_minute, key.rate_limit_per_hour, key.rate_limit_per_day = 60, 1000, 10000
    key.created_at = key.updated_at = datetime.now(UTC)
    db = MagicMock(commit=AsyncMock(), refresh=AsyncMock())
    db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=key)))
    with patch(f"{KEYS}.encrypt_value", side_effect=lambda value: value):
        await agent_api_keys.regenerate_api_key(
            key_id=key.id, current_account=SimpleNamespace(id=REMOVED), tenant_id=TENANT, db=db, _=None
        )
    assert key.created_by == REMOVED


# --- removal switches the member's keys off ---------------------------------------------------------------------


async def _remove(workspace):
    from src.services.team.team_service import TeamService

    service = TeamService(workspace.db)
    service._authorize_member_change = AsyncMock()
    await service.remove_team_member(TENANT, str(REMOVED), actor_id=ADMIN)


async def test_removing_a_member_switches_off_only_that_members_keys_in_that_tenant(workspace, audit):
    await _remove(workspace)

    keys = workspace.keys
    assert workspace.db.deleted == [workspace.membership]
    assert keys.agent_key.is_active is False
    assert keys.platform_key.is_active is False
    assert keys.colleague_key.is_active is True  # another member's key
    assert keys.other_tenant_key.is_active is True  # the same person's key in a workspace they are still in
    assert keys.legacy_key.is_active is True  # no recorded creator: left alone


async def test_keys_are_switched_off_in_the_same_commit_as_the_removal(workspace, audit):
    await _remove(workspace)

    at_commit = workspace.db.active_at_commit
    assert at_commit is not None
    assert at_commit[workspace.keys.agent_key.id] is False
    assert at_commit[workspace.keys.platform_key.id] is False
    audit.forget.assert_awaited_once_with(str(REMOVED), TENANT)


async def test_removal_and_the_revoked_keys_are_written_to_the_activity_log(workspace, audit):
    await _remove(workspace)

    entry = audit.queue.call_args.kwargs
    assert entry["tenant_id"] == TENANT and entry["account_id"] == ADMIN
    assert entry["action"] == "team.member_removed" and entry["resource_id"] == REMOVED
    revoked = {item["id"] for item in entry["details"]["revoked_api_keys"]}
    assert revoked == {str(workspace.keys.agent_key.id), str(workspace.keys.platform_key.id)}
    # prefixes identify a key; the secret itself is never logged
    assert workspace.keys.agent_key.api_key not in str(entry)


async def test_a_failing_activity_log_does_not_undo_the_removal(workspace, audit):
    audit.queue.side_effect = RuntimeError("no event loop")
    await _remove(workspace)
    assert workspace.keys.agent_key.is_active is False


async def test_legacy_remove_member_revokes_the_keys_too(workspace, audit):
    from src.services.team.team_service import TeamService

    assert await TeamService(workspace.db).remove_member(TENANT, REMOVED) is True

    assert workspace.db.active_at_commit[workspace.keys.agent_key.id] is False
    assert workspace.keys.colleague_key.is_active is True
    audit.forget.assert_awaited_once_with(REMOVED, TENANT)


async def test_member_not_found_revokes_nothing(workspace, audit):
    workspace.db.membership = None
    with pytest.raises(ValueError):
        await _remove(workspace)
    assert workspace.keys.agent_key.is_active is True
    assert workspace.db.active_at_commit is None


# --- an inactive key is refused ---------------------------------------------------------------------------------


async def test_a_removed_members_key_is_refused_at_authentication(workspace, audit):
    from src.middleware.agent_api_auth import AgentApiAuthMiddleware

    secret = workspace.keys.agent_key.api_key
    colleague_secret = workspace.keys.colleague_key.api_key
    with patch("src.middleware.agent_api_auth.decrypt_value", side_effect=lambda value: value):
        assert await AgentApiAuthMiddleware.validate_api_key(secret, workspace.db) is workspace.keys.agent_key

        await _remove(workspace)

        assert await AgentApiAuthMiddleware.validate_api_key(secret, workspace.db) is None
        # the rest of the workspace keeps working
        found = await AgentApiAuthMiddleware.validate_api_key(colleague_secret, workspace.db)
        assert found is workspace.keys.colleague_key


async def test_an_inactive_key_is_refused_by_the_service_validator():
    from src.services.agent_api.api_key_service import AgentApiKeyService

    key = _key(TENANT, REMOVED, agent_id=uuid.uuid4(), active=False)
    db = FakeDb([key])
    with patch(f"{KEYS}.decrypt_value", side_effect=lambda value: value):
        assert await AgentApiKeyService.validate_api_key(db, key.api_key) is None
        key.is_active = True
        assert await AgentApiKeyService.validate_api_key(db, key.api_key) is key
