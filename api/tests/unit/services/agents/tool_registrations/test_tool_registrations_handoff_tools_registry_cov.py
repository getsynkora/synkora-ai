"""Unit tests for the human-handoff tool: provider ticket helpers, summary building and registration."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agents.tool_registrations import handoff_tools_registry as module
from src.services.agents.tool_registrations.handoff_tools_registry import (
    _get_user_info,
    _try_create_freshdesk_ticket,
    _try_create_hubspot_ticket,
    _try_create_intercom_conversation,
    _try_create_salesforce_case,
    _try_create_zendesk_ticket,
    _try_create_zoho_lead,
    handoff_to_human,
    register_handoff_tools,
)

RESOLVER = "src.services.agents.credential_resolver.CredentialResolver"
TOOLS = "src.services.agents.internal_tools"
HELPERS = [name for name in dir(module) if name.startswith("_try_create_")]


class _Session:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


class _Ctx:
    """Runtime context with its own session factory, as the helpers expect."""

    def __init__(self, shared_state=None, db_session=None):
        self.shared_state = shared_state
        self.db_session = db_session
        self.db_session_factory = _Session

    def with_db_session(self, session):
        return _Ctx(shared_state=self.shared_state, db_session=session)


def _resolver(method, credentials):
    """Patch CredentialResolver so `method` resolves to `credentials`."""
    resolver = MagicMock()
    setattr(resolver, method, AsyncMock(return_value=credentials))
    return patch(RESOLVER, return_value=resolver), resolver


USER_STATE = {"external_user_name": "Ada Lovelace", "external_user_email": "ada@example.com"}


class TestGetUserInfo:
    def test_defaults_without_context_or_state(self):
        assert _get_user_info(None) == ("Support Request", None)
        assert _get_user_info(_Ctx(shared_state={})) == ("Support Request", None)

    def test_reads_name_and_email_from_shared_state(self):
        assert _get_user_info(_Ctx(shared_state=USER_STATE)) == ("Ada Lovelace", "ada@example.com")

    def test_blank_name_falls_back_to_default(self):
        state = {"external_user_name": "", "external_user_email": "ada@example.com"}
        assert _get_user_info(_Ctx(shared_state=state)) == ("Support Request", "ada@example.com")


class TestZendesk:
    async def test_not_configured_returns_none(self):
        resolver_patch, resolver = _resolver("get_zendesk_credentials", None)
        with resolver_patch, patch(f"{TOOLS}.zendesk_tools._make_zendesk_request", AsyncMock()) as request:
            assert await _try_create_zendesk_ticket(_Ctx(), "refund", "") is None
        resolver.get_zendesk_credentials.assert_awaited_once_with("internal_create_zendesk_ticket")
        request.assert_not_awaited()

    async def test_creates_ticket_with_summary(self):
        creds = {"subdomain": "acme"}
        resolver_patch, _ = _resolver("get_zendesk_credentials", creds)
        request = AsyncMock(return_value={"ticket": {"id": 42}})
        with resolver_patch, patch(f"{TOOLS}.zendesk_tools._make_zendesk_request", request):
            ref = await _try_create_zendesk_ticket(_Ctx(), "r" * 100, "User: hi")

        assert ref == "Zendesk ticket #42 (https://acme.zendesk.com/agent/tickets/42)"
        method, path, passed_creds = request.await_args.args
        assert (method, path, passed_creds) == ("POST", "/tickets.json", creds)
        ticket = request.await_args.kwargs["json_data"]["ticket"]
        assert ticket["subject"] == "Support Request: " + "r" * 80
        assert ticket["comment"]["body"].endswith("\n\nConversation summary:\nUser: hi")
        assert ticket["tags"] == ["ai_handoff"]

    async def test_response_without_ticket_id_returns_none(self):
        resolver_patch, _ = _resolver("get_zendesk_credentials", {"subdomain": "acme"})
        request = AsyncMock(return_value={})
        with resolver_patch, patch(f"{TOOLS}.zendesk_tools._make_zendesk_request", request):
            assert await _try_create_zendesk_ticket(_Ctx(), "refund", "") is None
        assert "Conversation summary" not in request.await_args.kwargs["json_data"]["ticket"]["comment"]["body"]

    async def test_api_failure_returns_none(self):
        resolver_patch, _ = _resolver("get_zendesk_credentials", {"subdomain": "acme"})
        request = AsyncMock(side_effect=RuntimeError("503"))
        with resolver_patch, patch(f"{TOOLS}.zendesk_tools._make_zendesk_request", request):
            assert await _try_create_zendesk_ticket(_Ctx(), "refund", "") is None


class TestZoho:
    async def test_not_configured_returns_none(self):
        resolver_patch, resolver = _resolver("get_zoho_crm_credentials", None)
        with resolver_patch, patch(f"{TOOLS}.zoho_crm_tools._make_zoho_request", AsyncMock()) as request:
            assert await _try_create_zoho_lead(_Ctx(), "refund", "") is None
        resolver.get_zoho_crm_credentials.assert_awaited_once_with("internal_create_zoho_crm_record")
        request.assert_not_awaited()

    async def test_creates_lead_for_known_user(self):
        creds = {"token": "t"}
        resolver_patch, _ = _resolver("get_zoho_crm_credentials", creds)
        request = AsyncMock(return_value={"data": [{"status": "success", "details": {"id": "L1"}}]})
        with resolver_patch, patch(f"{TOOLS}.zoho_crm_tools._make_zoho_request", request):
            ref = await _try_create_zoho_lead(_Ctx(shared_state=USER_STATE), "refund", "User: hi")

        assert ref == "Zoho CRM lead #L1"
        assert request.await_args.args == ("POST", "/Leads", creds)
        fields = request.await_args.kwargs["json_data"]["data"][0]
        assert fields["Last_Name"] == "Ada Lovelace"
        assert fields["Email"] == "ada@example.com"
        assert fields["Lead_Source"] == "AI Agent Handoff"
        assert "Reason: refund" in fields["Description"]
        assert fields["Description"].endswith("Conversation summary:\nUser: hi")

    async def test_anonymous_user_has_no_email_and_failed_status_returns_none(self):
        resolver_patch, _ = _resolver("get_zoho_crm_credentials", {"token": "t"})
        request = AsyncMock(return_value={"data": [{"status": "error", "details": {"id": "L1"}}]})
        with resolver_patch, patch(f"{TOOLS}.zoho_crm_tools._make_zoho_request", request):
            assert await _try_create_zoho_lead(_Ctx(), "refund", "") is None
        fields = request.await_args.kwargs["json_data"]["data"][0]
        assert "Email" not in fields
        assert fields["Last_Name"] == "Support Request"

    async def test_empty_response_returns_none(self):
        resolver_patch, _ = _resolver("get_zoho_crm_credentials", {"token": "t"})
        with resolver_patch, patch(f"{TOOLS}.zoho_crm_tools._make_zoho_request", AsyncMock(return_value={})):
            assert await _try_create_zoho_lead(_Ctx(), "refund", "") is None

    async def test_api_failure_returns_none(self):
        resolver_patch, _ = _resolver("get_zoho_crm_credentials", {"token": "t"})
        request = AsyncMock(side_effect=RuntimeError("503"))
        with resolver_patch, patch(f"{TOOLS}.zoho_crm_tools._make_zoho_request", request):
            assert await _try_create_zoho_lead(_Ctx(), "refund", "") is None


class TestFreshdesk:
    async def test_not_configured_returns_none(self):
        resolver_patch, resolver = _resolver("get_freshdesk_credentials", None)
        with resolver_patch, patch(f"{TOOLS}.freshdesk_tools.create_freshdesk_ticket", AsyncMock()) as create:
            assert await _try_create_freshdesk_ticket(_Ctx(), "refund", "") is None
        resolver.get_freshdesk_credentials.assert_awaited_once_with("internal_create_freshdesk_ticket")
        create.assert_not_awaited()

    async def test_creates_ticket(self):
        resolver_patch, _ = _resolver("get_freshdesk_credentials", {"subdomain": "acme", "api_key": "k"})
        create = AsyncMock(return_value={"id": 7, "url": "https://acme.freshdesk.com/a/tickets/7"})
        with resolver_patch, patch(f"{TOOLS}.freshdesk_tools.create_freshdesk_ticket", create):
            ref = await _try_create_freshdesk_ticket(_Ctx(shared_state=USER_STATE), "refund", "User: hi")

        assert ref == "Freshdesk ticket #7 (https://acme.freshdesk.com/a/tickets/7)"
        kwargs = create.await_args.kwargs
        assert (kwargs["subdomain"], kwargs["api_key"]) == ("acme", "k")
        assert kwargs["subject"] == "Support Request: refund"
        assert kwargs["requester_email"] == "ada@example.com"
        assert kwargs["description"].endswith("Conversation summary:\nUser: hi")
        assert (kwargs["priority"], kwargs["tags"]) == ("normal", ["ai_handoff"])

    async def test_response_without_id_returns_none(self):
        resolver_patch, _ = _resolver("get_freshdesk_credentials", {"subdomain": "acme", "api_key": "k"})
        create = AsyncMock(return_value={})
        with resolver_patch, patch(f"{TOOLS}.freshdesk_tools.create_freshdesk_ticket", create):
            assert await _try_create_freshdesk_ticket(_Ctx(), "refund", "") is None
        assert create.await_args.kwargs["requester_email"] is None

    async def test_api_failure_returns_none(self):
        resolver_patch, _ = _resolver("get_freshdesk_credentials", {"subdomain": "acme", "api_key": "k"})
        create = AsyncMock(side_effect=RuntimeError("503"))
        with resolver_patch, patch(f"{TOOLS}.freshdesk_tools.create_freshdesk_ticket", create):
            assert await _try_create_freshdesk_ticket(_Ctx(), "refund", "") is None


class TestHubspot:
    async def test_not_configured_returns_none(self):
        resolver_patch, resolver = _resolver("get_hubspot_credentials", None)
        with resolver_patch, patch(f"{TOOLS}.hubspot_tools.create_hubspot_ticket", AsyncMock()) as create:
            assert await _try_create_hubspot_ticket(_Ctx(), "refund", "") is None
        resolver.get_hubspot_credentials.assert_awaited_once_with("internal_create_hubspot_ticket")
        create.assert_not_awaited()

    async def test_creates_ticket(self):
        resolver_patch, _ = _resolver("get_hubspot_credentials", {"access_token": "tok"})
        create = AsyncMock(return_value={"id": "55", "url": "https://app.hubspot.com/t/55"})
        with resolver_patch, patch(f"{TOOLS}.hubspot_tools.create_hubspot_ticket", create):
            ref = await _try_create_hubspot_ticket(_Ctx(shared_state=USER_STATE), "refund", "User: hi")

        assert ref == "HubSpot ticket #55 (https://app.hubspot.com/t/55)"
        kwargs = create.await_args.kwargs
        assert kwargs["access_token"] == "tok"
        assert kwargs["subject"] == "Support Request: refund"
        assert kwargs["contact_email"] == "ada@example.com"
        assert kwargs["content"].endswith("Conversation summary:\nUser: hi")
        assert kwargs["priority"] == "normal"

    async def test_response_without_id_returns_none(self):
        resolver_patch, _ = _resolver("get_hubspot_credentials", {"access_token": "tok"})
        with resolver_patch, patch(f"{TOOLS}.hubspot_tools.create_hubspot_ticket", AsyncMock(return_value={})):
            assert await _try_create_hubspot_ticket(_Ctx(), "refund", "") is None

    async def test_api_failure_returns_none(self):
        resolver_patch, _ = _resolver("get_hubspot_credentials", {"access_token": "tok"})
        create = AsyncMock(side_effect=RuntimeError("503"))
        with resolver_patch, patch(f"{TOOLS}.hubspot_tools.create_hubspot_ticket", create):
            assert await _try_create_hubspot_ticket(_Ctx(), "refund", "") is None


class TestSalesforce:
    CREDS = {"instance_url": "https://acme.my.salesforce.com", "access_token": "tok"}

    async def test_not_configured_returns_none(self):
        resolver_patch, resolver = _resolver("get_salesforce_credentials", None)
        with resolver_patch, patch(f"{TOOLS}.salesforce_tools.create_salesforce_case", AsyncMock()) as create:
            assert await _try_create_salesforce_case(_Ctx(), "refund", "") is None
        resolver.get_salesforce_credentials.assert_awaited_once_with("internal_create_salesforce_case")
        create.assert_not_awaited()

    async def test_creates_case_for_known_user(self):
        resolver_patch, _ = _resolver("get_salesforce_credentials", self.CREDS)
        create = AsyncMock(return_value={"id": "500x", "url": "https://acme.my.salesforce.com/500x"})
        with resolver_patch, patch(f"{TOOLS}.salesforce_tools.create_salesforce_case", create):
            ref = await _try_create_salesforce_case(_Ctx(shared_state=USER_STATE), "refund", "User: hi")

        assert ref == "Salesforce case (https://acme.my.salesforce.com/500x)"
        kwargs = create.await_args.kwargs
        assert kwargs["instance_url"] == "https://acme.my.salesforce.com"
        assert kwargs["access_token"] == "tok"
        assert kwargs["origin"] == "Chat"
        assert kwargs["contact_email"] == "ada@example.com"
        assert kwargs["contact_name"] == "Ada Lovelace"
        assert kwargs["description"].endswith("Conversation summary:\nUser: hi")

    async def test_anonymous_user_has_no_contact_name(self):
        resolver_patch, _ = _resolver("get_salesforce_credentials", self.CREDS)
        create = AsyncMock(return_value={})
        with resolver_patch, patch(f"{TOOLS}.salesforce_tools.create_salesforce_case", create):
            assert await _try_create_salesforce_case(_Ctx(), "refund", "") is None
        assert create.await_args.kwargs["contact_name"] is None
        assert create.await_args.kwargs["contact_email"] is None

    async def test_api_failure_returns_none(self):
        resolver_patch, _ = _resolver("get_salesforce_credentials", self.CREDS)
        create = AsyncMock(side_effect=RuntimeError("503"))
        with resolver_patch, patch(f"{TOOLS}.salesforce_tools.create_salesforce_case", create):
            assert await _try_create_salesforce_case(_Ctx(), "refund", "") is None


class TestIntercom:
    async def test_not_configured_returns_none(self):
        resolver_patch, resolver = _resolver("get_intercom_credentials", None)
        with resolver_patch, patch(f"{TOOLS}.intercom_tools.create_intercom_conversation", AsyncMock()) as create:
            assert await _try_create_intercom_conversation(_Ctx(), "refund", "") is None
        resolver.get_intercom_credentials.assert_awaited_once_with("internal_create_intercom_conversation")
        create.assert_not_awaited()

    async def test_creates_conversation(self):
        resolver_patch, _ = _resolver("get_intercom_credentials", {"access_token": "tok"})
        create = AsyncMock(return_value={"id": "c9"})
        with resolver_patch, patch(f"{TOOLS}.intercom_tools.create_intercom_conversation", create):
            ref = await _try_create_intercom_conversation(_Ctx(shared_state=USER_STATE), "refund", "User: hi")

        assert ref == "Intercom conversation #c9"
        kwargs = create.await_args.kwargs
        assert kwargs["access_token"] == "tok"
        assert kwargs["contact_email"] == "ada@example.com"
        assert kwargs["contact_name"] == "Ada Lovelace"
        assert kwargs["message_body"].startswith("Support handoff initiated by AI agent.\n\nReason: refund")
        assert kwargs["message_body"].endswith("Conversation summary:\nUser: hi")

    async def test_response_without_id_returns_none(self):
        resolver_patch, _ = _resolver("get_intercom_credentials", {"access_token": "tok"})
        create = AsyncMock(return_value={})
        with resolver_patch, patch(f"{TOOLS}.intercom_tools.create_intercom_conversation", create):
            assert await _try_create_intercom_conversation(_Ctx(), "refund", "") is None
        assert create.await_args.kwargs["contact_name"] is None

    async def test_api_failure_returns_none(self):
        resolver_patch, _ = _resolver("get_intercom_credentials", {"access_token": "tok"})
        create = AsyncMock(side_effect=RuntimeError("503"))
        with resolver_patch, patch(f"{TOOLS}.intercom_tools.create_intercom_conversation", create):
            assert await _try_create_intercom_conversation(_Ctx(), "refund", "") is None


class _ConversationSession(_Session):
    """Session returning one conversation, then its recent messages (newest first)."""

    def __init__(self, conversation, messages, tenant_id=None, error=None):
        conv_result = MagicMock()
        conv_result.scalar_one_or_none.return_value = conversation
        msgs_result = MagicMock()
        msgs_result.scalars.return_value.all.return_value = messages
        self.execute = AsyncMock(side_effect=error or [conv_result, msgs_result])
        self.commit = AsyncMock()
        self.scalar = AsyncMock(return_value=tenant_id)


@pytest.fixture
def helpers(monkeypatch):
    """Replace every provider helper with a mock that reports 'not configured'."""
    mocks = {name: AsyncMock(return_value=None) for name in HELPERS}
    for name, mock in mocks.items():
        monkeypatch.setattr(module, name, mock)
    return mocks


class TestHandoffToHuman:
    async def test_without_runtime_context_returns_plain_confirmation(self, helpers):
        message = await handoff_to_human("refund")
        assert message.startswith("I've connected you with a support agent. They'll review")
        for helper in helpers.values():
            helper.assert_not_awaited()

    async def test_summary_of_recent_messages_is_sent_to_providers(self, helpers):
        conversation = SimpleNamespace(id=uuid.uuid4(), agent_id=uuid.uuid4(), handoff_status="none")
        newest_first = [
            SimpleNamespace(role=SimpleNamespace(value="x"), content="odd role"),
            SimpleNamespace(role="OPERATOR", content=None),
            SimpleNamespace(role="assistant", content="How can I help?"),
            SimpleNamespace(role="user", content="h" * 400),
        ]
        session = _ConversationSession(conversation, newest_first, tenant_id=None)
        state = {"conversation_id": str(conversation.id)}
        ctx = _Ctx(shared_state=state)
        helpers["_try_create_zendesk_ticket"].return_value = "Zendesk ticket #1 (url)"
        helpers["_try_create_intercom_conversation"].return_value = "Intercom conversation #c9"

        with (
            patch("src.core.database.get_async_session_factory", return_value=lambda: session),
            patch("src.services.outbound_webhooks.emit_event", new=AsyncMock()) as emit,
        ):
            message = await handoff_to_human("refund", {"_runtime_context": ctx})

        assert conversation.handoff_status == "active"
        assert conversation.handoff_summary == "refund"
        assert conversation.handoff_at is not None
        session.commit.assert_awaited_once()
        emit.assert_not_awaited()  # the agent's tenant could not be resolved
        expected_summary = "\n".join(
            ["User: " + "h" * 300, "Agent: How can I help?", "Operator: ", "Unknown: odd role"]
        )
        for helper in helpers.values():
            helper.assert_awaited_once_with(ctx, "refund", expected_summary)
        assert "Your request has been logged as Zendesk ticket #1 (url) and Intercom conversation #c9." in message
        assert state["handoff_initiated"] == {
            "reason": "refund",
            "conversation_id": str(conversation.id),
            "ticket_refs": ["Zendesk ticket #1 (url)", "Intercom conversation #c9"],
        }

    async def test_missing_conversation_still_hands_off(self, helpers):
        session = _ConversationSession(None, [])
        state = {"conversation_id": "c-1"}
        ctx = _Ctx(shared_state=state)
        with patch("src.core.database.get_async_session_factory", return_value=lambda: session):
            message = await handoff_to_human("refund", {"_runtime_context": ctx})

        session.commit.assert_not_awaited()
        helpers["_try_create_zoho_lead"].assert_awaited_once_with(ctx, "refund", "")
        assert "logged as" not in message
        assert state["handoff_initiated"] == {"reason": "refund", "conversation_id": "c-1", "ticket_refs": []}

    async def test_database_failure_does_not_block_the_handoff(self, helpers):
        session = _ConversationSession(None, [], error=RuntimeError("db down"))
        state = {"conversation_id": "c-1"}
        ctx = _Ctx(shared_state=state)
        with patch("src.core.database.get_async_session_factory", return_value=lambda: session):
            message = await handoff_to_human("refund", {"_runtime_context": ctx})

        assert message.startswith("I've connected you with a support agent.")
        helpers["_try_create_hubspot_ticket"].assert_awaited_once_with(ctx, "refund", "")
        assert state["handoff_initiated"]["ticket_refs"] == []

    async def test_context_without_conversation_id_skips_the_database(self, helpers):
        state = {"other": 1}
        ctx = _Ctx(shared_state=state)
        with patch("src.core.database.get_async_session_factory") as factory:
            await handoff_to_human("refund", {"_runtime_context": ctx})
        factory.assert_not_called()
        assert state["handoff_initiated"] == {"reason": "refund", "conversation_id": None, "ticket_refs": []}


def test_register_handoff_tools_registers_the_tool():
    registry = MagicMock()
    register_handoff_tools(registry)
    registry.register_tool.assert_called_once()
    kwargs = registry.register_tool.call_args.kwargs
    assert kwargs["name"] == "handoff_to_human"
    assert kwargs["function"] is handoff_to_human
    assert kwargs["parameters"]["required"] == ["reason"]
