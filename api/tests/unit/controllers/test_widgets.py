"""Tests for widgets controller."""

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI, status
from fastapi.testclient import TestClient

from src.controllers.widgets import widgets_router
from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id
from src.services.auth_service import AuthService


@pytest.fixture(autouse=True)
def admin_role(monkeypatch):
    """Management routes are ADMIN-gated; callers here are tenant admins unless a test says otherwise."""
    check = AsyncMock(return_value=True)
    monkeypatch.setattr(AuthService, "check_permission", check)
    return check


@pytest.fixture
def mock_db_session():
    mock_db = AsyncMock()
    mock_db.add = MagicMock()  # add is synchronous
    return mock_db


@pytest.fixture
def client(mock_db_session):
    app = FastAPI()
    app.include_router(widgets_router)

    tenant_id = uuid.uuid4()

    async def mock_db():
        yield mock_db_session

    app.dependency_overrides[get_async_db] = mock_db
    app.dependency_overrides[get_current_tenant_id] = lambda: tenant_id
    app.dependency_overrides[get_current_account] = lambda: MagicMock(id=uuid.uuid4())

    return TestClient(app), tenant_id, mock_db_session


def _create_mock_agent(agent_id, tenant_id):
    """Helper to create a mock agent."""
    agent = MagicMock()
    agent.id = agent_id
    agent.tenant_id = tenant_id
    agent.agent_name = "Test Agent"
    return agent


def _create_mock_widget(widget_id, agent_id, tenant_id):
    """Helper to create a mock widget."""
    widget = MagicMock()
    widget.id = widget_id
    widget.agent_id = agent_id
    widget.tenant_id = tenant_id
    widget.widget_name = "Test Widget"
    widget.api_key = "widget_test_api_key_12345"
    widget.allowed_domains = ["example.com"]
    widget.theme_config = {"primary_color": "#000000"}
    widget.rate_limit = 100
    widget.is_active = True
    widget.created_at = datetime.now(UTC)
    widget.updated_at = datetime.now(UTC)

    mock_agent = MagicMock()
    mock_agent.agent_name = "Test Agent"
    widget.agent = mock_agent

    return widget


class TestCreateWidget:
    """Tests for creating widgets."""

    def test_create_widget_success(self, client):
        """Test successfully creating a widget."""
        test_client, tenant_id, mock_db = client

        agent_id = uuid.uuid4()
        widget_id = uuid.uuid4()

        mock_agent = _create_mock_agent(agent_id, tenant_id)

        # Mock db.execute -> result.scalar_one_or_none() for agent lookup
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_agent
        mock_db.execute = AsyncMock(return_value=mock_result)
        mock_db.commit = AsyncMock()

        def mock_add(widget):
            widget.id = widget_id
            widget.created_at = datetime.now(UTC)

        mock_db.add.side_effect = mock_add
        mock_db.refresh = AsyncMock()

        response = test_client.post(
            "/widgets",
            json={
                "agent_id": str(agent_id),
                "widget_name": "My Widget",
                "allowed_domains": ["example.com"],
                "rate_limit": 50,
            },
        )

        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()
        assert data["success"] is True
        assert "api_key" in data["data"]

    def test_create_widget_invalid_agent_id(self, client):
        """Test creating widget with invalid agent ID format."""
        test_client, tenant_id, mock_db = client

        response = test_client.post("/widgets", json={"agent_id": "not-a-uuid", "widget_name": "My Widget"})

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_widget_agent_not_found(self, client):
        """Test creating widget for non-existent agent."""
        test_client, tenant_id, mock_db = client

        # Mock db.execute -> result.scalar_one_or_none() returns None
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute = AsyncMock(return_value=mock_result)

        response = test_client.post("/widgets", json={"agent_id": str(uuid.uuid4()), "widget_name": "My Widget"})

        assert response.status_code == status.HTTP_404_NOT_FOUND


class TestListWidgets:
    """Tests for listing widgets."""

    def test_list_widgets_success(self, client):
        """Test successfully listing widgets."""
        test_client, tenant_id, mock_db = client

        widget_id = uuid.uuid4()
        agent_id = uuid.uuid4()
        mock_widget = _create_mock_widget(widget_id, agent_id, tenant_id)

        # First call for main query, second for count
        mock_result_widgets = MagicMock()
        mock_result_widgets.scalars.return_value.unique.return_value.all.return_value = [mock_widget]

        mock_result_count = MagicMock()
        mock_result_count.scalar.return_value = 1

        mock_db.execute = AsyncMock(side_effect=[mock_result_count, mock_result_widgets])

        response = test_client.get("/widgets")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["success"] is True
        assert len(data["data"]["widgets"]) == 1

    def test_list_widgets_by_agent(self, client):
        """Test listing widgets filtered by agent."""
        test_client, tenant_id, mock_db = client

        agent_id = uuid.uuid4()
        mock_agent = _create_mock_agent(agent_id, tenant_id)

        # First call for agent lookup returns agent
        mock_result_agent = MagicMock()
        mock_result_agent.scalar_one_or_none.return_value = mock_agent

        # Second call for count
        mock_result_count = MagicMock()
        mock_result_count.scalar.return_value = 0

        # Third call for widget listing
        mock_result_widgets = MagicMock()
        mock_result_widgets.scalars.return_value.unique.return_value.all.return_value = []

        mock_db.execute = AsyncMock(side_effect=[mock_result_agent, mock_result_count, mock_result_widgets])

        response = test_client.get(f"/widgets?agent_id={agent_id}")

        assert response.status_code == status.HTTP_200_OK


class TestGetWidget:
    """Tests for getting a specific widget."""

    def test_get_widget_success(self, client):
        """Test successfully getting a widget."""
        test_client, tenant_id, mock_db = client

        widget_id = uuid.uuid4()
        agent_id = uuid.uuid4()
        mock_widget = _create_mock_widget(widget_id, agent_id, tenant_id)

        # Mock db.execute -> result.scalar_one_or_none()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_widget
        mock_db.execute = AsyncMock(return_value=mock_result)

        response = test_client.get(f"/widgets/{widget_id}")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["success"] is True
        assert data["data"]["widget_id"] == str(widget_id)

    def test_get_widget_not_found(self, client):
        """Test getting non-existent widget."""
        test_client, tenant_id, mock_db = client

        # Mock db.execute -> result.scalar_one_or_none() returns None
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute = AsyncMock(return_value=mock_result)

        response = test_client.get(f"/widgets/{uuid.uuid4()}")

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_get_widget_invalid_id(self, client):
        """Test getting widget with invalid ID format."""
        test_client, tenant_id, mock_db = client

        response = test_client.get("/widgets/not-a-uuid")

        assert response.status_code == status.HTTP_400_BAD_REQUEST


class TestUpdateWidget:
    """Tests for updating widgets."""

    def test_update_widget_success(self, client):
        """Test successfully updating a widget."""
        test_client, tenant_id, mock_db = client

        widget_id = uuid.uuid4()
        agent_id = uuid.uuid4()
        mock_widget = _create_mock_widget(widget_id, agent_id, tenant_id)

        # Mock db.execute -> result.scalar_one_or_none()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_widget
        mock_db.execute = AsyncMock(return_value=mock_result)
        mock_db.commit = AsyncMock()
        mock_db.refresh = AsyncMock()

        response = test_client.put(
            f"/widgets/{widget_id}", json={"widget_name": "Updated Widget Name", "rate_limit": 200}
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["success"] is True

    def test_update_widget_not_found(self, client):
        """Test updating non-existent widget."""
        test_client, tenant_id, mock_db = client

        # Mock db.execute -> result.scalar_one_or_none() returns None
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute = AsyncMock(return_value=mock_result)

        response = test_client.put(f"/widgets/{uuid.uuid4()}", json={"widget_name": "Updated"})

        assert response.status_code == status.HTTP_404_NOT_FOUND


class TestDeleteWidget:
    """Tests for deleting widgets."""

    def test_delete_widget_success(self, client):
        """Test successfully deleting a widget."""
        test_client, tenant_id, mock_db = client

        widget_id = uuid.uuid4()
        agent_id = uuid.uuid4()
        mock_widget = _create_mock_widget(widget_id, agent_id, tenant_id)

        # Mock db.execute -> result.scalar_one_or_none()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_widget
        mock_db.execute = AsyncMock(return_value=mock_result)
        mock_db.delete = AsyncMock()
        mock_db.commit = AsyncMock()

        response = test_client.delete(f"/widgets/{widget_id}")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["success"] is True

    def test_delete_widget_not_found(self, client):
        """Test deleting non-existent widget."""
        test_client, tenant_id, mock_db = client

        # Mock db.execute -> result.scalar_one_or_none() returns None
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute = AsyncMock(return_value=mock_result)

        response = test_client.delete(f"/widgets/{uuid.uuid4()}")

        assert response.status_code == status.HTTP_404_NOT_FOUND


class TestRegenerateApiKey:
    """Tests for regenerating widget API key."""

    def test_regenerate_api_key_success(self, client):
        """Test successfully regenerating API key."""
        test_client, tenant_id, mock_db = client

        widget_id = uuid.uuid4()
        agent_id = uuid.uuid4()
        mock_widget = _create_mock_widget(widget_id, agent_id, tenant_id)

        # Mock db.execute -> result.scalar_one_or_none()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_widget
        mock_db.execute = AsyncMock(return_value=mock_result)
        mock_db.commit = AsyncMock()
        mock_db.refresh = AsyncMock()

        response = test_client.post(f"/widgets/{widget_id}/regenerate-key")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["success"] is True
        assert "api_key" in data["data"]


class TestGetEmbedCode:
    """Tests for getting widget embed code."""

    def test_get_embed_code_success(self, client):
        """Test successfully getting embed code."""
        test_client, tenant_id, mock_db = client

        widget_id = uuid.uuid4()
        agent_id = uuid.uuid4()
        mock_widget = _create_mock_widget(widget_id, agent_id, tenant_id)

        # Mock db.execute -> result.scalar_one_or_none()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_widget
        mock_db.execute = AsyncMock(return_value=mock_result)

        response = test_client.get(f"/widgets/{widget_id}/embed-code")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["success"] is True
        assert "embed_code" in data["data"]
        assert "SynkoraWidget" in data["data"]["embed_code"]


class TestGetWidgetAnalytics:
    """Tests for getting widget analytics."""

    def test_get_widget_analytics_success(self, client):
        """Test successfully getting widget analytics."""
        test_client, tenant_id, mock_db = client

        widget_id = uuid.uuid4()
        agent_id = uuid.uuid4()
        mock_widget = _create_mock_widget(widget_id, agent_id, tenant_id)

        mock_analytics = MagicMock()
        mock_analytics.session_id = "session_123"
        mock_analytics.messages_count = 5
        mock_analytics.domain = "example.com"
        mock_analytics.user_agent = "Mozilla/5.0"
        mock_analytics.created_at = datetime.now(UTC)

        # First call for widget lookup
        mock_result_widget = MagicMock()
        mock_result_widget.scalar_one_or_none.return_value = mock_widget

        # Second call for analytics
        mock_result_analytics = MagicMock()
        mock_result_analytics.scalars.return_value.all.return_value = [mock_analytics]

        mock_db.execute = AsyncMock(side_effect=[mock_result_widget, mock_result_analytics])

        response = test_client.get(f"/widgets/{widget_id}/analytics")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["success"] is True
        assert "summary" in data["data"]


class TestWidgetChatRequestPageContext:
    """Tests for WidgetChatRequest.page_context field."""

    def test_page_context_defaults_to_none(self):
        from src.controllers.widgets import WidgetChatRequest

        request = WidgetChatRequest(message="hello")
        assert request.page_context is None

    def test_page_context_accepts_arbitrary_dict(self):
        from src.controllers.widgets import WidgetChatRequest

        request = WidgetChatRequest(message="hello", page_context={"entity_id": "usr_123", "type": "user_detail"})
        assert request.page_context == {"entity_id": "usr_123", "type": "user_detail"}


class TestCapPageContext:
    """Tests for _cap_page_context."""

    def test_none_returns_none(self):
        from src.controllers.widgets import _cap_page_context

        assert _cap_page_context(None) is None

    def test_small_dict_returned_unchanged(self):
        from src.controllers.widgets import _cap_page_context

        pc = {"entity_id": "usr_123"}
        assert _cap_page_context(pc) == pc

    def test_oversized_dict_returns_none(self):
        from src.controllers.widgets import _cap_page_context

        pc = {"blob": "x" * 1000}
        assert _cap_page_context(pc) is None

    def test_non_json_serializable_returns_none(self):
        from src.controllers.widgets import _cap_page_context

        pc = {"bad": object()}
        assert _cap_page_context(pc) is None


class TestWidgetChatTenantId:
    """Regression test: /widgets/chat must pass tenant_id to stream_agent_response
    so Agent Lens can record the real session name instead of falling back to
    the "Conversation" placeholder.
    """

    def test_widget_chat_passes_tenant_id_to_stream_agent_response(self, client, monkeypatch):
        test_client, tenant_id, mock_db = client

        agent_id = uuid.uuid4()
        widget_id = uuid.uuid4()
        mock_widget = _create_mock_widget(widget_id, agent_id, tenant_id)
        mock_widget.enable_agent_routing = False
        mock_widget.identity_verification_required = False
        mock_widget.identity_secret = "test-secret"
        monkeypatch.setattr(
            "src.services.security.widget_identity.decrypt_value",
            lambda value: "synthetic-widget-test-key-longer-than-32-bytes",
        )
        mock_widget.mobile_allowed = False

        mock_agent = _create_mock_agent(agent_id, tenant_id)
        mock_agent.slug = "test-agent"

        from src.middleware.widget_auth import WidgetAuthMiddleware

        monkeypatch.setattr(WidgetAuthMiddleware, "validate_api_key", AsyncMock(return_value=mock_widget))
        monkeypatch.setattr(WidgetAuthMiddleware, "validate_domain", MagicMock(return_value=True))
        monkeypatch.setattr(WidgetAuthMiddleware, "check_rate_limit_async", AsyncMock(return_value=True))

        from src.services.security.advanced_prompt_scanner import advanced_prompt_scanner

        monkeypatch.setattr(
            advanced_prompt_scanner,
            "scan_comprehensive_async",
            AsyncMock(return_value={"is_safe": True, "risk_score": 0}),
        )

        agent_result = MagicMock()
        agent_result.scalar_one_or_none.return_value = mock_agent

        analytics_result = MagicMock()
        analytics_result.scalar_one_or_none.return_value = None

        hc_result = MagicMock()
        hc_result.scalar_one_or_none.return_value = None

        mock_db.execute = AsyncMock(side_effect=[agent_result, analytics_result, hc_result])
        mock_db.commit = AsyncMock()
        mock_db.close = AsyncMock()

        def mock_add(obj):
            if not getattr(obj, "id", None):
                obj.id = uuid.uuid4()

        mock_db.add.side_effect = mock_add
        mock_db.refresh = AsyncMock()

        from src.services.conversation_service import ConversationService

        monkeypatch.setattr(ConversationService, "get_conversation_history_cached", AsyncMock(return_value=[]))

        async def _empty_stream(*args, **kwargs):
            return
            yield  # pragma: no cover

        captured = {}

        def fake_stream_agent_response(*args, **kwargs):
            captured["kwargs"] = kwargs
            captured["args"] = args
            return _empty_stream()

        from src.services.agents.chat_stream_service import ChatStreamService

        monkeypatch.setattr(ChatStreamService, "stream_agent_response", fake_stream_agent_response)

        response = test_client.post(
            "/widgets/chat",
            headers={"X-Widget-API-Key": "widget_test_api_key_12345"},
            json={"message": "Hello there"},
        )

        assert response.status_code == 200
        assert captured["kwargs"].get("tenant_id") == mock_widget.tenant_id


class TestEndUserError:
    """A widget user never sees the workspace's billing state."""

    @pytest.mark.parametrize("code", ["QUOTA_EXCEEDED", "SUBSCRIPTION_INACTIVE", "INSUFFICIENT_CREDITS"])
    def test_billing_errors_become_a_neutral_message(self, code):
        from src.controllers.widgets import _end_user_error

        shown = _end_user_error(
            {"type": "error", "error": "You've used all the messages in your plan.", "error_code": code, "details": {}}
        )

        assert shown == {
            "type": "error",
            "error": "The assistant can't reply right now. Please try again later.",
            "error_code": "ASSISTANT_UNAVAILABLE",
        }

    @pytest.mark.parametrize("event", [{"type": "error", "error": "Timed out"}, {"type": "error", "error_code": "X"}])
    def test_other_errors_go_out_unchanged(self, event):
        from src.controllers.widgets import _end_user_error

        assert _end_user_error(event) is None

    @pytest.mark.parametrize("code", ["QUOTA_EXCEEDED", "INSUFFICIENT_CREDITS"])
    def test_a_user_who_may_see_usage_learns_the_allowance_is_used_up_by_the_code_only(self, code):
        from src.controllers.widgets import _end_user_error

        shown = _end_user_error({"type": "error", "error": "You've used all 100 messages.", "error_code": code}, True)

        assert shown == {
            "type": "error",
            "error": "The assistant can't reply right now. Please try again later.",
            "error_code": "USAGE_LIMIT_REACHED",
        }

    def test_other_billing_reasons_stay_neutral_for_a_user_who_may_see_usage(self):
        from src.controllers.widgets import _end_user_error

        shown = _end_user_error({"type": "error", "error": "Suspended", "error_code": "SUBSCRIPTION_SUSPENDED"}, True)

        assert shown["error_code"] == "ASSISTANT_UNAVAILABLE"


_IDENTITY_KEY = "synthetic-widget-test-key-longer-than-32-bytes"


def _identity_token(widget_id, user_id="u1", key=_IDENTITY_KEY, **claims):
    import time

    import jwt

    now = int(time.time())
    payload = {"sub": user_id, "aud": f"synkora-widget:{widget_id}", "iat": now, "exp": now + 3600, **claims}
    return jwt.encode(payload, key, algorithm="HS256")


class TestWidgetUsage:
    """GET /widgets/usage: only for a user whose signed identity carries the usage claim."""

    @pytest.fixture
    def usage(self, client, monkeypatch):
        from src.controllers import widgets as controller
        from src.middleware.widget_auth import WidgetAuthMiddleware
        from src.services.billing.chat_billing_service import ChatAllowance, ChatBillingService

        test_client, tenant_id, mock_db = client
        widget = _create_mock_widget(uuid.uuid4(), uuid.uuid4(), tenant_id)
        widget.enable_agent_routing = False
        widget.identity_secret = "stored-secret"
        monkeypatch.setattr("src.services.security.widget_identity.decrypt_value", lambda value: _IDENTITY_KEY)
        monkeypatch.setattr(WidgetAuthMiddleware, "validate_api_key", AsyncMock(return_value=widget))
        monkeypatch.setattr(controller, "_guard_widget_read", AsyncMock())
        agent_row = MagicMock()
        agent_row.first.return_value = MagicMock(quota_pool="support")
        mock_db.execute = AsyncMock(return_value=agent_row)
        allowance = AsyncMock(
            return_value=ChatAllowance(limit=143, used=10, renews_at=datetime(2026, 5, 1, tzinfo=UTC))
        )
        monkeypatch.setattr(ChatBillingService, "chat_allowance", allowance)

        def get(token=None, user_id="u1", api_key="widget_test_api_key_12345"):
            headers = {}
            if api_key:
                headers["X-Widget-API-Key"] = api_key
            if user_id:
                headers["X-Widget-User-Id"] = user_id
            if token:
                headers["X-Widget-Identity-Token"] = token
            return test_client.get("/widgets/usage", headers=headers)

        return get, widget, allowance, mock_db

    def test_answers_a_user_whose_identity_carries_the_claim(self, usage):
        get, widget, allowance, _ = usage

        response = get(_identity_token(widget.id, view_usage=True, organization_id="org1"))

        assert response.status_code == 200
        assert response.json() == {
            "usage": {"limit": 143, "used": 10, "remaining": 133, "renews_at": "2026-05-01T00:00:00+00:00"}
        }
        allowance.assert_awaited_once_with(widget.tenant_id, widget.agent_id, "support")

    def test_says_nothing_to_show_when_chats_are_not_metered(self, usage):
        get, widget, allowance, _ = usage
        allowance.return_value = None

        response = get(_identity_token(widget.id, view_usage=True))

        assert response.status_code == 200
        assert response.json() == {"usage": None}

    @pytest.mark.parametrize("claims", [{}, {"view_usage": False}, {"view_usage": "true"}, {"view_usage": 1}])
    def test_refuses_a_user_without_the_claim(self, usage, claims):
        get, widget, allowance, _ = usage

        response = get(_identity_token(widget.id, **claims))

        assert response.status_code == 403
        allowance.assert_not_awaited()

    def test_refuses_a_claim_signed_with_another_key(self, usage):
        get, widget, allowance, _ = usage

        response = get(_identity_token(widget.id, key="another-key-that-is-also-longer-than-32-bytes", view_usage=True))

        assert response.status_code == 403
        allowance.assert_not_awaited()

    def test_refuses_a_token_made_for_another_widget_or_user(self, usage):
        get, widget, allowance, _ = usage

        assert get(_identity_token(uuid.uuid4(), view_usage=True)).status_code == 403
        assert get(_identity_token(widget.id, user_id="someone-else", view_usage=True)).status_code == 403
        allowance.assert_not_awaited()

    def test_refuses_a_request_without_a_signed_token(self, usage):
        get, _, allowance, _ = usage

        assert get(token=None).status_code == 403
        assert get(token="x", user_id=None).status_code == 403
        allowance.assert_not_awaited()

    def test_requires_the_widget_key(self, usage):
        get, widget, _, _ = usage

        assert get(_identity_token(widget.id, view_usage=True), api_key=None).status_code == 401

    def test_counts_the_agent_the_users_organisation_is_routed_to(self, usage):
        get, widget, allowance, mock_db = usage
        widget.enable_agent_routing = True
        routed_agent_id = uuid.uuid4()
        route = MagicMock()
        route.scalar_one_or_none.return_value = MagicMock(agent_id=routed_agent_id)
        agent_row = MagicMock()
        agent_row.first.return_value = MagicMock(quota_pool=None)
        mock_db.execute = AsyncMock(side_effect=[route, agent_row])

        response = get(_identity_token(widget.id, view_usage=True, organization_id="org1"))

        assert response.status_code == 200
        allowance.assert_awaited_once_with(widget.tenant_id, routed_agent_id, None)


def test_non_admin_member_gets_403_on_gated_route(admin_role):
    admin_role.return_value = False
    app = FastAPI()
    app.include_router(widgets_router)
    db = AsyncMock()
    app.dependency_overrides[get_async_db] = lambda: db
    app.dependency_overrides[get_current_tenant_id] = lambda: uuid.uuid4()
    app.dependency_overrides[get_current_account] = lambda: MagicMock(id=uuid.uuid4())

    response = TestClient(app).post(f"/widgets/{uuid.uuid4()}/regenerate-key")

    assert response.status_code == status.HTTP_403_FORBIDDEN
    admin_role.assert_awaited_once()
    db.commit.assert_not_awaited()
