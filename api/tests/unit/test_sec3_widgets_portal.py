"""Access control on widgets, the portal, API keys, creator payouts, landing pages and the public subscribe routes."""

import time
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.datastructures import Headers

from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.models import AccountRole

pytestmark = pytest.mark.unit

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _route(router, endpoint_name: str):
    matches = [r for r in router.routes if getattr(r, "endpoint", None) and r.endpoint.__name__ == endpoint_name]
    assert matches, endpoint_name
    return matches[0]


def _required_roles(route) -> list[AccountRole]:
    roles = []
    for dep in route.dependant.dependencies:
        if dep.call.__name__ == "check_role":
            roles += [c.cell_contents for c in dep.call.__closure__ or () if isinstance(c.cell_contents, AccountRole)]
    return roles


def _res(scalar=None, items=None):
    result = MagicMock()
    result.scalar_one_or_none.return_value = scalar
    result.scalars.return_value.all.return_value = items or []
    return result


def _request(headers: dict | None = None, peer: str = "203.0.113.50", path: str = "/x"):
    return SimpleNamespace(
        headers=Headers(headers or {}), client=SimpleNamespace(host=peer), url=SimpleNamespace(path=path)
    )


# ---------------------------------------------------------------------------
# Role gates: a member with the lowest role must not manage these
# ---------------------------------------------------------------------------


def _admin_gated():
    from src.controllers import creators, portal, widgets
    from src.controllers.agents import landing_page

    return [
        (widgets.widgets_router, "create_widget"),
        (widgets.widgets_router, "update_widget"),
        (widgets.widgets_router, "delete_widget"),
        (portal.router, "update_portal_settings"),
        (creators.router, "upsert_my_creator_profile"),
        (creators.router, "initiate_stripe_onboarding"),
        (landing_page.router, "upsert_agent_public_profile"),
        (landing_page.router, "publish_agent_public_profile"),
    ]


@pytest.mark.parametrize("router,name", _admin_gated(), ids=lambda v: v if isinstance(v, str) else "")
def test_management_route_requires_admin(router, name):
    assert AccountRole.ADMIN in _required_roles(_route(router, name))


def test_read_routes_stay_open_to_members():
    from src.controllers import creators, portal, widgets

    for router, name in [
        (widgets.widgets_router, "list_widgets"),
        (widgets.widgets_router, "get_widget"),
        (widgets.widgets_router, "get_embed_code"),
        (portal.router, "get_portal_settings"),
        (creators.router, "get_my_creator_profile"),
    ]:
        assert _required_roles(_route(router, name)) == []


def _client_with_role(router, has_role: bool, db=None):
    app = FastAPI()
    app.include_router(router)
    db = db or AsyncMock()

    async def _db():
        yield db

    app.dependency_overrides[get_async_db] = _db
    app.dependency_overrides[get_current_account] = lambda: SimpleNamespace(id=uuid.uuid4())
    app.dependency_overrides[get_current_tenant_id] = lambda: uuid.uuid4()
    return (
        TestClient(app),
        db,
        patch("src.services.auth_service.AuthService.check_permission", new=AsyncMock(return_value=has_role)),
    )


def test_member_cannot_strip_a_widgets_protections():
    from src.controllers.widgets import widgets_router

    client, db, role = _client_with_role(widgets_router, has_role=False)
    body = {"allowed_domains": [], "identity_verification_required": False, "mobile_allowed": True}
    with role:
        assert client.put(f"/widgets/{uuid.uuid4()}", json=body).status_code == 403
        assert client.delete(f"/widgets/{uuid.uuid4()}").status_code == 403
        created = client.post("/widgets", json={"agent_id": str(uuid.uuid4()), "widget_name": "w"})
        assert created.status_code == 403
    db.commit.assert_not_awaited()
    db.delete.assert_not_awaited()


def test_admin_can_still_update_a_widget():
    from src.controllers.widgets import widgets_router

    widget = SimpleNamespace(
        id=uuid.uuid4(),
        widget_name="w",
        allowed_domains=None,
        theme_config={},
        rate_limit=100,
        is_active=True,
        identity_verification_required=False,
        enable_agent_routing=False,
        mobile_allowed=False,
        key_prefix="widget_abc",
        updated_at=NOW,
    )
    client, db, role = _client_with_role(widgets_router, has_role=True)
    db.execute.return_value = _res(widget)
    with role, patch("src.controllers.widgets.invalidate_widget_cache", new=AsyncMock()):
        resp = client.put(f"/widgets/{widget.id}", json={"allowed_domains": ["shop.example"], "rate_limit": 500})
    assert resp.status_code == 200
    assert widget.allowed_domains == ["shop.example"]
    assert widget.rate_limit == 500


def test_member_cannot_switch_on_the_public_portal():
    from src.controllers.portal import router

    client, db, role = _client_with_role(router, has_role=False)
    with role:
        resp = client.put("/api/v1/portal/settings", json={"portal_enabled": True})
    assert resp.status_code == 403
    db.commit.assert_not_awaited()


def test_member_cannot_start_payout_onboarding():
    from src.controllers.creators import router

    client, db, role = _client_with_role(router, has_role=False)
    with role, patch("stripe.Account.create") as create_account:
        resp = client.post(
            "/api/v1/creator-profile/stripe-onboard",
            json={"refresh_url": "https://app.example/r", "return_url": "https://app.example/d"},
        )
        assert resp.status_code == 403
        assert client.put("/api/v1/creator-profile", json={"display_name": "x"}).status_code == 403
    create_account.assert_not_called()


# ---------------------------------------------------------------------------
# Widget hourly limit cannot be set to a value that switches it off
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", [0, -1, 1_000_000_000])
def test_widget_rate_limit_is_bounded(value):
    from src.controllers.widgets import CreateWidgetRequest, UpdateWidgetRequest

    with pytest.raises(ValidationError):
        CreateWidgetRequest(agent_id=str(uuid.uuid4()), widget_name="w", rate_limit=value)
    with pytest.raises(ValidationError):
        UpdateWidgetRequest(rate_limit=value)


def test_normal_widget_rate_limits_accepted():
    from src.controllers.widgets import MAX_WIDGET_RATE_LIMIT, CreateWidgetRequest, UpdateWidgetRequest

    assert CreateWidgetRequest(agent_id=str(uuid.uuid4()), widget_name="w").rate_limit == 100
    assert UpdateWidgetRequest(rate_limit=MAX_WIDGET_RATE_LIMIT).rate_limit == MAX_WIDGET_RATE_LIMIT
    assert UpdateWidgetRequest().rate_limit is None


# ---------------------------------------------------------------------------
# GET /widgets/{id} does not hand out the stored key value
# ---------------------------------------------------------------------------


async def test_get_widget_does_not_return_stored_key():
    from src.controllers.widgets import get_widget

    widget = SimpleNamespace(
        id=uuid.uuid4(),
        widget_name="w",
        api_key="gAAAAA-stored-ciphertext",
        key_prefix="widget_abcdefghijklm",
        agent_id=uuid.uuid4(),
        agent=SimpleNamespace(agent_name="Bot"),
        allowed_domains=None,
        theme_config={},
        rate_limit=100,
        is_active=True,
        identity_verification_required=False,
        enable_agent_routing=False,
        created_at=NOW,
        updated_at=NOW,
    )
    db = AsyncMock()
    db.execute.return_value = _res(widget)
    resp = await get_widget(str(widget.id), tenant_id=uuid.uuid4(), db=db)
    assert "api_key" not in resp.data
    assert "gAAAAA-stored-ciphertext" not in str(resp.data)
    assert resp.data["key_prefix"] == "widget_abcdefghijklm"
    assert resp.data["widget_name"] == "w"


# ---------------------------------------------------------------------------
# Close-session and approval routes apply the widget's domain allow-list and per-visitor limit
# ---------------------------------------------------------------------------


def _widget(**kw):
    base = {
        "id": uuid.uuid4(),
        "agent_id": uuid.uuid4(),
        "allowed_domains": ["shop.example"],
        "mobile_allowed": False,
        "identity_verification_required": False,
    }
    base.update(kw)
    return SimpleNamespace(**base)


def _widget_request(origin: str | None):
    headers = {"X-Widget-API-Key": "widget_key", "X-Widget-Session-Token": "t"}
    if origin:
        headers["Origin"] = origin
    return _request(headers, path="/api/v1/widgets/x")


class TestWidgetKeyRoutesAreGuarded:
    async def _close(self, origin, within_limit=True, db=None):
        from src.controllers import widgets

        db = db or AsyncMock()
        with (
            patch.object(widgets.WidgetAuthMiddleware, "validate_api_key", new=AsyncMock(return_value=_widget())),
            patch.object(widgets, "_visitor_within_limit", new=AsyncMock(return_value=within_limit)),
            patch("src.services.security.widget_identity.conversation_scope", return_value=[]),
        ):
            return await widgets.close_widget_session(str(uuid.uuid4()), _widget_request(origin), db=db)

    async def _approve(self, origin, within_limit=True, db=None):
        from src.controllers import widgets

        db = db or AsyncMock()
        with (
            patch.object(widgets.WidgetAuthMiddleware, "validate_api_key", new=AsyncMock(return_value=_widget())),
            patch.object(widgets, "_visitor_within_limit", new=AsyncMock(return_value=within_limit)),
            patch("src.services.security.widget_identity.conversation_scope", return_value=[]),
        ):
            return await widgets.widget_respond_approval(
                uuid.uuid4(), widgets.WidgetApprovalRespondBody(decision="approved"), _widget_request(origin), db=db
            )

    @pytest.mark.parametrize("origin", ["https://evil.example", None])
    async def test_close_refused_from_a_domain_the_widget_does_not_allow(self, origin):
        db = AsyncMock()
        with pytest.raises(HTTPException) as exc:
            await self._close(origin, db=db)
        assert exc.value.status_code == 403
        db.execute.assert_not_awaited()

    @pytest.mark.parametrize("origin", ["https://evil.example", None])
    async def test_approval_refused_from_a_domain_the_widget_does_not_allow(self, origin):
        db = AsyncMock()
        with pytest.raises(HTTPException) as exc:
            await self._approve(origin, db=db)
        assert exc.value.status_code == 403
        db.execute.assert_not_awaited()
        db.commit.assert_not_awaited()

    async def test_both_are_rate_limited_per_visitor(self):
        for call in (self._close, self._approve):
            db = AsyncMock()
            with pytest.raises(HTTPException) as exc:
                await call("https://shop.example", within_limit=False, db=db)
            assert exc.value.status_code == 429
            db.execute.assert_not_awaited()

    async def test_close_still_works_from_an_allowed_domain(self):
        conversation = SimpleNamespace(closed_at=None, status=None)
        db = AsyncMock()
        db.execute.return_value = _res(conversation)
        resp = await self._close("https://shop.example", db=db)
        assert resp.success is True
        assert conversation.closed_at is not None

    async def test_approval_still_works_from_an_allowed_domain(self):
        from src.models.agent_approval import ApprovalStatus

        db = AsyncMock()
        db.execute.return_value = _res(SimpleNamespace(status=ApprovalStatus.REJECTED))
        assert await self._approve("https://shop.example", db=db) == {"status": ApprovalStatus.REJECTED.value}


# ---------------------------------------------------------------------------
# A key for browsers (allowed_origins) may only chat
# ---------------------------------------------------------------------------


def _key(**kw):
    base = {
        "id": uuid.uuid4(),
        "key_name": "Primary",
        "key_prefix": "sk_live_abcdefghijkl",
        "agent_id": uuid.uuid4(),
        "permissions": ["chat"],
        "rate_limit_per_minute": 60,
        "rate_limit_per_hour": 1000,
        "rate_limit_per_day": 10000,
        "allowed_ips": None,
        "allowed_origins": None,
        "is_active": True,
        "expires_at": None,
        "last_used_at": None,
        "created_at": NOW,
        "updated_at": NOW,
    }
    base.update(kw)
    return SimpleNamespace(**base)


class TestBrowserKeyCanOnlyChat:
    BASE = "/api/v1/agent-api-keys"

    @pytest.fixture
    def ctx(self):
        from src.controllers.agent_api_keys import router

        client, db, role = _client_with_role(router, has_role=True)
        db.add = MagicMock()
        with role:
            yield SimpleNamespace(client=client, db=db)

    @pytest.mark.parametrize("permissions", [["chat", "read"], ["chat", "read", "write"], ["*"], ["knowledge:read"]])
    def test_create_refuses_broad_browser_key(self, ctx, permissions):
        body = {
            "key_name": "web",
            "agent_id": str(uuid.uuid4()),
            "permissions": permissions,
            "allowed_origins": ["https://app.example"],
        }
        with patch("src.controllers.agent_api_keys.AgentApiKeyService.create_api_key", new=AsyncMock()) as create:
            resp = ctx.client.post(self.BASE, json=body)
        assert resp.status_code == 400
        assert "can only chat" in resp.json()["detail"]
        create.assert_not_awaited()

    @pytest.mark.parametrize(
        "permissions,origins",
        [
            (["chat"], ["https://app.example"]),
            (["agent:chat"], ["https://app.example"]),
            # what the dashboard form sends by default
            (["chat", "conversations"], ["https://app.example"]),
            # a server-side key (no origins) keeps its full range
            (["chat", "read", "write"], None),
            (["chat", "read", "write"], []),
        ],
    )
    def test_create_allows_chat_browser_key_and_server_keys(self, ctx, permissions, origins):
        agent_id = uuid.uuid4()
        ctx.db.execute.return_value = _res(SimpleNamespace(id=agent_id))
        created = _key(agent_id=agent_id, permissions=permissions, allowed_origins=origins)
        body = {"key_name": "k", "agent_id": str(agent_id), "permissions": permissions, "allowed_origins": origins}
        with patch(
            "src.controllers.agent_api_keys.AgentApiKeyService.create_api_key",
            new=AsyncMock(return_value=(created, "sk_live_plain")),
        ):
            resp = ctx.client.post(self.BASE, json=body)
        assert resp.status_code == 200

    def test_conversations_label_grants_nothing(self):
        from src.services.agent_api.api_key_service import AgentApiKeyService

        key = SimpleNamespace(agent_id=uuid.uuid4(), permissions=["chat", "conversations", "agent:chat"])
        assert AgentApiKeyService.check_permission(key, "chat")
        for permission in ("read", "write", "knowledge:read", "billing:read", "handoff:read", "webhooks:manage"):
            assert not AgentApiKeyService.check_permission(key, permission)

    def test_update_cannot_add_origins_to_a_broad_key(self, ctx):
        key = _key(permissions=["chat", "read", "write"])
        ctx.db.execute.return_value = _res(key)
        resp = ctx.client.put(f"{self.BASE}/{key.id}", json={"allowed_origins": ["https://app.example"]})
        assert resp.status_code == 400
        assert key.allowed_origins is None
        ctx.db.commit.assert_not_awaited()

    def test_update_cannot_add_permissions_to_a_browser_key(self, ctx):
        key = _key(allowed_origins=["https://app.example"])
        ctx.db.execute.return_value = _res(key)
        resp = ctx.client.put(f"{self.BASE}/{key.id}", json={"permissions": ["chat", "read"]})
        assert resp.status_code == 400
        assert key.permissions == ["chat"]
        ctx.db.commit.assert_not_awaited()

    def test_update_can_turn_a_browser_key_into_a_server_key(self, ctx):
        key = _key(allowed_origins=["https://app.example"])
        ctx.db.execute.return_value = _res(key)
        body = {"permissions": ["chat", "read"], "allowed_origins": []}
        assert ctx.client.put(f"{self.BASE}/{key.id}", json=body).status_code == 200
        assert key.allowed_origins == []

    def test_an_old_broad_browser_key_can_still_be_switched_off(self, ctx):
        key = _key(permissions=["chat", "read"], allowed_origins=["https://app.example"])
        ctx.db.execute.return_value = _res(key)
        resp = ctx.client.put(f"{self.BASE}/{key.id}", json={"is_active": False, "key_name": "old"})
        assert resp.status_code == 200
        assert key.is_active is False


# ---------------------------------------------------------------------------
# API-key IP allow-list is checked against the caller, not the proxy in front of the API
# ---------------------------------------------------------------------------


class TestApiKeyIpAllowList:
    PROXY = "10.0.3.7"

    async def _enforce(self, allowed_ips, peer, forwarded_for=None):
        from src.middleware.agent_api_auth import AgentApiAuthMiddleware
        from src.services.agent_api.api_key_service import AgentApiKeyService

        headers = {"X-Forwarded-For": forwarded_for} if forwarded_for else {}
        key = SimpleNamespace(allowed_ips=allowed_ips, allowed_origins=None)
        with patch.object(AgentApiKeyService, "check_rate_limit", return_value=(True, None)):
            await AgentApiAuthMiddleware.enforce_request_controls(_request(headers, peer=peer), key)

    async def test_listed_caller_behind_the_proxy_is_allowed(self):
        await self._enforce(["203.0.113.9"], peer=self.PROXY, forwarded_for="203.0.113.9")

    async def test_unlisted_caller_behind_the_proxy_is_refused(self):
        with pytest.raises(HTTPException) as exc:
            await self._enforce(["203.0.113.9"], peer=self.PROXY, forwarded_for="198.51.100.20")
        assert exc.value.status_code == 403

    async def test_allow_list_with_the_proxy_range_does_not_admit_everyone(self):
        with pytest.raises(HTTPException) as exc:
            await self._enforce(["10.0.0.0/8"], peer=self.PROXY, forwarded_for="198.51.100.20")
        assert exc.value.status_code == 403

    async def test_forged_leading_entry_is_ignored(self):
        # the caller prepends a listed address; the proxy appends the real one
        with pytest.raises(HTTPException):
            await self._enforce(["203.0.113.9"], peer=self.PROXY, forwarded_for="203.0.113.9, 198.51.100.20")

    async def test_header_from_a_direct_caller_is_not_trusted(self):
        with pytest.raises(HTTPException):
            await self._enforce(["203.0.113.9"], peer="198.51.100.20", forwarded_for="203.0.113.9")

    async def test_direct_listed_caller_and_unrestricted_key_pass(self):
        await self._enforce(["198.51.100.20"], peer="198.51.100.20")
        await self._enforce(None, peer=self.PROXY, forwarded_for="198.51.100.20")


# ---------------------------------------------------------------------------
# Public subscribe: no reports to an address until its owner confirms
# ---------------------------------------------------------------------------


def _agent(**kw):
    base = {
        "id": uuid.uuid4(),
        "tenant_id": uuid.uuid4(),
        "agent_name": "Daily <b>Digest</b>",
        "allow_subscriptions": True,
        "is_public": True,
        "avatar": None,
        "description": "d",
    }
    base.update(kw)
    return SimpleNamespace(**base)


def _sub_db(pricing=None, existing=None):
    """A session for request_subscription: pricing lookup, then the existing-subscription lookup."""
    db = AsyncMock()
    db.add = MagicMock()
    db.execute.side_effect = [_res(pricing), _res(existing)]

    async def _refresh(obj):
        obj.id = obj.id or uuid.uuid4()

    db.refresh.side_effect = _refresh
    return db


class TestSubscribeNeedsConfirmation:
    @pytest.fixture(autouse=True)
    def _mail_and_limits(self):
        from src.controllers import agent_subscriptions as mod

        self.mod = mod
        self.limit_keys = []
        self.blocked_prefix = None

        async def _limit(key, limit):
            self.limit_keys.append((key, limit))
            return not (self.blocked_prefix and key.startswith(self.blocked_prefix))

        with (
            patch.object(mod, "_within_hourly_limit", new=_limit),
            patch.object(mod, "_platform_mail_is_configured", new=AsyncMock(return_value=True)),
            patch("src.tasks.email_tasks.send_email_task") as task,
        ):
            self.send = task.delay
            yield

    async def test_new_address_is_stored_inactive_and_only_gets_a_confirmation_link(self):
        agent = _agent()
        db = _sub_db()
        result = await self.mod.request_subscription(agent, "victim@example.com", _request(), db)

        assert result == {"message": self.mod.SUBSCRIBE_ACCEPTED_MESSAGE}
        added = db.add.call_args.args[0]
        assert added.is_active is False
        assert added.email == "victim@example.com"
        assert added.agent_id == agent.id

        self.send.assert_called_once()
        mail = self.send.call_args.kwargs
        assert mail["to_email"] == "victim@example.com"
        assert mail["tenant_id"] == str(agent.tenant_id)
        assert self.mod.CONFIRM_PATH + "?token=" in mail["html_body"]
        # the tenant's agent name cannot inject markup into the mail
        assert "<b>Digest</b>" not in mail["html_body"]
        assert "&lt;b&gt;Digest&lt;/b&gt;" in mail["html_body"]

    async def test_unsubscribed_address_is_not_reactivated_without_confirming(self):
        existing = SimpleNamespace(
            id=uuid.uuid4(), email="victim@example.com", is_active=False, unsubscribe_token=uuid.uuid4()
        )
        db = _sub_db(existing=existing)
        await self.mod.request_subscription(_agent(), "victim@example.com", _request(), db)
        assert existing.is_active is False
        db.add.assert_not_called()
        self.send.assert_called_once()

    async def test_active_subscriber_gets_the_same_answer_and_no_mail(self):
        existing = SimpleNamespace(id=uuid.uuid4(), email="a@example.com", is_active=True)
        db = _sub_db(existing=existing)
        result = await self.mod.request_subscription(_agent(), "a@example.com", _request(), db)
        assert result == {"message": self.mod.SUBSCRIBE_ACCEPTED_MESSAGE}
        self.send.assert_not_called()

    async def test_limited_per_client_ip_across_agents(self):
        self.blocked_prefix = "agent-sub:ip:"
        db = _sub_db()
        request = _request({"X-Forwarded-For": "198.51.100.77"}, peer="10.0.0.4")
        with pytest.raises(HTTPException) as exc:
            await self.mod.request_subscription(_agent(), "victim@example.com", request, db)
        assert exc.value.status_code == 429
        # the bucket is the real visitor (not the proxy) and does not depend on the agent
        assert self.limit_keys == [("agent-sub:ip:198.51.100.77", self.mod.SUBSCRIBE_PER_IP_PER_HOUR)]
        db.execute.assert_not_awaited()
        self.send.assert_not_called()

    async def test_limited_per_agent(self):
        self.blocked_prefix = "agent-sub:agent:"
        db = _sub_db()
        with pytest.raises(HTTPException) as exc:
            await self.mod.request_subscription(_agent(), "victim@example.com", _request(), db)
        assert exc.value.status_code == 429
        db.add.assert_not_called()
        self.send.assert_not_called()

    async def test_one_address_cannot_be_flooded_with_confirmation_mails(self):
        self.blocked_prefix = "agent-sub:addr:"
        db = _sub_db()
        result = await self.mod.request_subscription(_agent(), "Victim@Example.com", _request(), db)
        assert result == {"message": self.mod.SUBSCRIBE_ACCEPTED_MESSAGE}
        db.add.assert_not_called()
        self.send.assert_not_called()
        # the address bucket is the same for every agent and ignores letter case
        key_a = [k for k, _ in self.limit_keys if k.startswith("agent-sub:addr:")]
        self.limit_keys.clear()
        await self.mod.request_subscription(_agent(), "victim@example.com", _request(), _sub_db())
        assert key_a == [k for k, _ in self.limit_keys if k.startswith("agent-sub:addr:")]

    async def test_disabled_and_paid_reports_are_refused(self):
        with pytest.raises(HTTPException) as exc:
            await self.mod.request_subscription(
                _agent(allow_subscriptions=False), "a@example.com", _request(), _sub_db()
            )
        assert exc.value.status_code == 403

        paid = SimpleNamespace(email_subscription_model="MONTHLY", email_subscription_price_cents=500)
        db = _sub_db(pricing=paid)
        with pytest.raises(HTTPException) as exc:
            await self.mod.request_subscription(_agent(), "a@example.com", _request(), db)
        assert exc.value.status_code == 403
        db.add.assert_not_called()
        self.send.assert_not_called()

    async def test_free_email_pricing_is_accepted(self):
        free = SimpleNamespace(email_subscription_model="FREE", email_subscription_price_cents=None)
        await self.mod.request_subscription(_agent(), "a@example.com", _request(), _sub_db(pricing=free))
        self.send.assert_called_once()


async def test_subscribe_fails_closed_without_the_rate_limiter():
    from src.controllers import agent_subscriptions as mod

    db = _sub_db()
    with (
        patch(
            "src.middleware.widget_auth._get_async_redis_rate_limiter", new=AsyncMock(side_effect=RuntimeError("down"))
        ),
        patch("src.tasks.email_tasks.send_email_task") as task,
        pytest.raises(HTTPException) as exc,
    ):
        await mod.request_subscription(_agent(), "victim@example.com", _request(), db)
    assert exc.value.status_code == 503
    db.add.assert_not_called()
    task.delay.assert_not_called()


class TestConfirmationToken:
    def _sub(self, **kw):
        base = {
            "id": uuid.uuid4(),
            "agent_id": uuid.uuid4(),
            "email": "owner@example.com",
            "is_active": False,
            "unsubscribe_token": uuid.uuid4(),
        }
        base.update(kw)
        return SimpleNamespace(**base)

    @pytest.fixture
    def client(self):
        from src.controllers.agent_subscriptions import public_router

        app = FastAPI()
        app.include_router(public_router)
        db = AsyncMock()

        async def _db():
            yield db

        app.dependency_overrides[get_async_db] = _db
        return SimpleNamespace(http=TestClient(app), db=db)

    def test_opening_the_link_does_not_subscribe(self, client):
        from src.controllers import agent_subscriptions as mod

        sub = self._sub()
        client.db.execute.return_value = _res(sub)
        resp = client.http.get(mod.CONFIRM_PATH, params={"token": mod.make_confirm_token(sub)})
        assert resp.status_code == 200
        assert 'method="post"' in resp.text
        assert sub.is_active is False
        client.db.commit.assert_not_awaited()

    def test_posting_the_mailed_token_subscribes(self, client):
        from src.controllers import agent_subscriptions as mod

        sub = self._sub()
        client.db.execute.return_value = _res(sub)
        resp = client.http.post(mod.CONFIRM_PATH, params={"token": mod.make_confirm_token(sub)})
        assert resp.status_code == 200
        assert sub.is_active is True
        client.db.commit.assert_awaited_once()

    def test_forged_token_is_refused(self, client):
        from src.controllers import agent_subscriptions as mod

        sub = self._sub()
        client.db.execute.return_value = _res(sub)
        expires = int(time.time()) + 3600
        for token in (
            f"{sub.id}.{expires}.{'0' * 64}",
            f"{sub.id}.{expires}",
            "garbage",
            # a real token for another subscription, replayed against this one
            f"{sub.id}." + mod.make_confirm_token(self._sub()).split(".", 1)[1],
        ):
            resp = client.http.post(mod.CONFIRM_PATH, params={"token": token})
            assert resp.status_code == 400, token
        assert sub.is_active is False
        client.db.commit.assert_not_awaited()

    def test_token_is_bound_to_the_address(self, client):
        from src.controllers import agent_subscriptions as mod

        sub = self._sub()
        token = mod.make_confirm_token(sub)
        sub.email = "someone-else@example.com"
        client.db.execute.return_value = _res(sub)
        assert client.http.post(mod.CONFIRM_PATH, params={"token": token}).status_code == 400
        assert sub.is_active is False

    def test_expired_token_is_refused(self, client):
        from src.controllers import agent_subscriptions as mod

        sub = self._sub()
        with patch.object(mod.time, "time", return_value=time.time() - mod.CONFIRM_TOKEN_TTL_SECONDS - 60):
            token = mod.make_confirm_token(sub)
        client.db.execute.return_value = _res(sub)
        assert client.http.post(mod.CONFIRM_PATH, params={"token": token}).status_code == 400
        assert sub.is_active is False

    def test_unknown_subscription_is_refused(self, client):
        from src.controllers import agent_subscriptions as mod

        token = mod.make_confirm_token(self._sub())
        client.db.execute.return_value = _res(None)
        assert client.http.post(mod.CONFIRM_PATH, params={"token": token}).status_code == 400


class TestPublicSubscribeRoutes:
    """Both unauthenticated routes go through the confirmation flow and accept only real addresses."""

    def test_agent_route_uses_the_confirmation_flow(self):
        from src.controllers import agent_subscriptions as mod

        app = FastAPI()
        app.include_router(mod.public_router)
        db = AsyncMock()
        agent = _agent()
        db.execute.return_value = _res(agent)

        async def _db():
            yield db

        app.dependency_overrides[get_async_db] = _db
        client = TestClient(app)
        with patch.object(mod, "request_subscription", new=AsyncMock(return_value={"message": "ok"})) as flow:
            resp = client.post(f"/api/v1/agents/{agent.id}/subscribe", json={"email": "a@example.com"})
            assert resp.status_code == 201
            assert flow.await_args.args[:2] == (agent, "a@example.com")
            bad = client.post(f"/api/v1/agents/{agent.id}/subscribe", json={"email": "not-an-address"})
            assert bad.status_code == 422
        db.add.assert_not_called()

    def test_landing_route_rejects_non_addresses(self):
        from src.controllers.agents import landing_page

        app = FastAPI()
        app.include_router(landing_page.public_router)
        app.dependency_overrides[get_async_db] = lambda: AsyncMock()
        client = TestClient(app)
        for email in ("x", "a@b", "a@example.com\r\nBcc: v@example.com", "<script>@example.com"):
            resp = client.post("/api/public/agents/s/email-subscribe", json={"email": email})
            assert resp.status_code == 422, email

    def test_landing_route_only_for_a_page_that_is_served(self):
        from src.controllers.agents import landing_page

        app = FastAPI()
        app.include_router(landing_page.public_router)
        db = AsyncMock()

        async def _db():
            yield db

        app.dependency_overrides[get_async_db] = _db
        client = TestClient(app)
        private_agent = _agent(is_public=False)
        with patch(
            "src.controllers.agent_subscriptions.request_subscription", new=AsyncMock(return_value={"message": "ok"})
        ) as flow:
            # published profile, agent since made private
            db.execute.side_effect = [_res(SimpleNamespace(agent_id=private_agent.id)), _res(private_agent)]
            resp = client.post("/api/public/agents/s/email-subscribe", json={"email": "a@example.com"})
            assert resp.status_code == 404
            flow.assert_not_awaited()

            public_agent = _agent()
            db.execute.side_effect = [_res(SimpleNamespace(agent_id=public_agent.id)), _res(public_agent)]
            resp = client.post("/api/public/agents/s/email-subscribe", json={"email": "a@example.com"})
            assert resp.status_code == 200
            assert flow.await_args.args[0] is public_agent

    def test_unsubscribe_page_escapes_the_stored_address(self):
        from src.controllers import agent_subscriptions as mod

        app = FastAPI()
        app.include_router(mod.public_router)
        db = AsyncMock()
        sub = SimpleNamespace(email="<img src=x>@example.com", agent_id=uuid.uuid4(), is_active=True)
        db.execute.return_value = _res(sub)

        async def _db():
            yield db

        app.dependency_overrides[get_async_db] = _db
        resp = TestClient(app).get("/unsubscribe", params={"token": str(uuid.uuid4())})
        assert resp.status_code == 200
        assert "<img" not in resp.text
        assert sub.is_active is False


# ---------------------------------------------------------------------------
# A landing page published earlier is not served once the agent is private
# ---------------------------------------------------------------------------


def _landing_profile():
    return SimpleNamespace(
        slug="s",
        tagline="t",
        long_description="secret roadmap",
        hero_image_url=None,
        preview_video_url=None,
        gallery_images=[],
        example_conversations=[],
        creator_bio=None,
        creator_display_name=None,
        seo_title=None,
        seo_description=None,
        og_image_url=None,
        cta_label=None,
        accent_color=None,
        view_count=1,
    )


@pytest.mark.parametrize("module_name", ["landing_page", "agent_public_profile"])
@pytest.mark.parametrize("is_public,expected", [(False, 404), (True, 200)])
def test_published_landing_page_follows_agent_visibility(module_name, is_public, expected):
    import importlib

    module = importlib.import_module(f"src.controllers.agents.{module_name}")
    app = FastAPI()
    app.include_router(module.public_router)
    app.dependency_overrides[get_async_db] = lambda: AsyncMock()
    agent = _agent(is_public=is_public, category=None, tags=[])
    data = {"profile": _landing_profile(), "agent": agent, "pricing": None, "creator": None}
    with (
        patch.object(module.AgentPublicProfileService, "get_public_profile_full", new=AsyncMock(return_value=data)),
        patch.object(module.AgentPublicProfileService, "increment_view_count", new=AsyncMock()),
    ):
        resp = TestClient(app).get("/api/public/agents/s")
    assert resp.status_code == expected
    if not is_public:
        assert "secret roadmap" not in resp.text


def test_creator_page_lists_only_pages_of_public_agents():
    from src.controllers import creators

    app = FastAPI()
    app.include_router(creators.public_router)
    app.dependency_overrides[get_async_db] = lambda: AsyncMock()
    public_agent, private_agent, gone = (
        _agent(agent_name="Open"),
        _agent(agent_name="Hidden", is_public=False),
        uuid.uuid4(),
    )

    def _page(agent_id, slug):
        return SimpleNamespace(agent_id=agent_id, slug=slug, tagline="t", hero_image_url=None, cta_label=None)

    creator = SimpleNamespace(
        username="ann",
        display_name="Ann",
        bio=None,
        avatar_url=None,
        banner_image_url=None,
        website_url=None,
        twitter_url=None,
        linkedin_url=None,
        github_url=None,
        total_earnings_credits=0,
    )
    data = {
        "creator": creator,
        "published_profiles": [_page(public_agent.id, "open"), _page(private_agent.id, "hidden"), _page(gone, "gone")],
        "agents": {public_agent.id: public_agent, private_agent.id: private_agent},
    }
    with patch.object(creators.CreatorProfileService, "get_public_creator_data", new=AsyncMock(return_value=data)):
        body = TestClient(app).get("/creators/ann").json()
    assert [a["slug"] for a in body["agents"]] == ["open"]
    assert body["agents"][0]["agent_name"] == "Open"
