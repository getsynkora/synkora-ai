"""Public agents are listed on the home page and in Browse only once a platform admin approves them."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.controllers import platform_settings
from src.controllers.agents import public as public_agents
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, require_platform_admin

ADMIN = MagicMock(id=uuid4())


def _agent(**fields):
    values = {
        "id": uuid4(),
        "agent_name": "testggggg",
        "slug": "testggggg",
        "category": "Research",
        "description": "test",
        "tenant_id": uuid4(),
        "is_public": True,
        "listing_approved": False,
        "usage_count": 7,
        "created_at": datetime(2026, 8, 20, tzinfo=UTC),
    }
    values.update(fields)
    return SimpleNamespace(**values)


@pytest.fixture
def db():
    return AsyncMock()


@pytest.fixture
def client(db):
    app = FastAPI()
    app.include_router(platform_settings.router, prefix="/api/v1")
    app.dependency_overrides[get_async_db] = lambda: db
    app.dependency_overrides[get_current_account] = lambda: ADMIN
    app.dependency_overrides[require_platform_admin] = lambda: None
    return TestClient(app)


def _url(agent_id=None):
    return "/api/v1/platform-settings/public-agents" + (f"/{agent_id}" if agent_id else "")


@pytest.mark.parametrize(("method", "path"), [("get", ""), ("patch", "x")])
def test_only_platform_admins_can_review_listings(method, path):
    app = FastAPI()
    app.include_router(platform_settings.router, prefix="/api/v1")
    app.dependency_overrides[get_async_db] = lambda: AsyncMock()
    app.dependency_overrides[get_current_account] = lambda: MagicMock(is_platform_admin="false")
    client = TestClient(app)
    url = _url(uuid4()) if path else _url()
    response = client.get(url) if method == "get" else client.patch(url, json={"approved": True})
    assert response.status_code == 403


def test_lists_public_agents_with_their_workspace_waiting_ones_first(client, db):
    waiting, approved = _agent(), _agent(agent_name="OpenClaw AI", listing_approved=True)
    result = MagicMock()
    result.all.return_value = [(waiting, "Ana's Workspace"), (approved, "Synkora")]
    db.execute.return_value = result
    response = client.get(_url())
    assert response.status_code == 200
    body = response.json()
    assert [(a["name"], a["workspace_name"], a["listing_approved"]) for a in body] == [
        ("testggggg", "Ana's Workspace", False),
        ("OpenClaw AI", "Synkora", True),
    ]
    query = str(db.execute.await_args.args[0])
    assert "agents.is_public IS true" in query
    assert "ORDER BY agents.listing_approved" in query


def test_approving_lists_the_agent_and_is_logged(client, db):
    agent = _agent()
    db.get.side_effect = [agent, SimpleNamespace(name="Ana's Workspace")]
    with patch.object(platform_settings.ActivityLogService, "queue_activity") as log:
        response = client.patch(_url(agent.id), json={"approved": True})
    assert response.status_code == 200
    assert agent.listing_approved is True
    assert agent.is_public is True  # the agent itself is untouched
    db.commit.assert_awaited_once()
    assert response.json()["listing_approved"] is True
    assert log.call_args.kwargs["action"] == "agent.listing_approved"
    assert log.call_args.kwargs["account_id"] == ADMIN.id


def test_removing_the_listing_keeps_the_agent_public(client, db):
    agent = _agent(listing_approved=True)
    db.get.side_effect = [agent, None]
    with patch.object(platform_settings.ActivityLogService, "queue_activity") as log:
        response = client.patch(_url(agent.id), json={"approved": False})
    assert response.status_code == 200
    assert agent.listing_approved is False
    assert agent.is_public is True
    assert log.call_args.kwargs["action"] == "agent.listing_removed"


def test_a_private_agent_cannot_be_listed(client, db):
    agent = _agent(is_public=False)
    db.get.return_value = agent
    response = client.patch(_url(agent.id), json={"approved": True})
    assert response.status_code == 400
    assert agent.listing_approved is False
    db.commit.assert_not_awaited()


def test_an_unknown_agent_is_not_found(client, db):
    db.get.return_value = None
    assert client.patch(_url(uuid4()), json={"approved": True}).status_code == 404


async def test_the_public_listing_shows_only_approved_agents():
    db = AsyncMock()
    count = MagicMock()
    count.scalar.return_value = 0
    empty = MagicMock()
    empty.scalars.return_value.all.return_value = []
    empty.__iter__ = lambda self: iter([])
    db.execute.side_effect = [count, empty, empty, empty, empty]
    await public_agents.list_public_agents(db=db)
    listing_query = str(db.execute.await_args_list[1].args[0])
    assert "agents.is_public" in listing_query
    assert "agents.listing_approved IS true" in listing_query
