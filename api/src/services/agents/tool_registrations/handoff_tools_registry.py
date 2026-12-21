"""Human Handoff tool registry."""

import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger(__name__)


@asynccontextmanager
async def _isolated_credential_context(runtime_context: Any):
    """Give the caller its own DB session instead of runtime_context's shared one.

    The _try_create_* helpers below all run concurrently via asyncio.gather() in
    handoff_to_human, and each resolves credentials through CredentialResolver,
    which runs queries on runtime_context.db_session. SQLAlchemy's AsyncSession
    isn't safe for concurrent use from multiple coroutines -- sharing the one
    session across these six parallel branches raises "This session is
    provisioning a new connection; concurrent operations are not permitted"
    the moment two configured providers need the DB at the same time.
    """
    factory = getattr(runtime_context, "db_session_factory", None)
    if factory is None:
        from src.core.database import get_async_session_factory

        factory = get_async_session_factory()
    async with factory() as session:
        yield runtime_context.with_db_session(session)


def _get_user_info(runtime_context: Any) -> tuple[str, str | None]:
    """Return (user_name, user_email) from shared_state if available."""
    name = "Support Request"
    email = None
    if runtime_context and runtime_context.shared_state:
        name = runtime_context.shared_state.get("external_user_name") or name
        email = runtime_context.shared_state.get("external_user_email")
    return name, email


async def _try_create_zendesk_ticket(runtime_context: Any, reason: str, conversation_summary: str) -> str | None:
    """
    Create a Zendesk ticket for the handoff.
    Returns a human-readable reference string on success, None on failure/not-configured.
    """
    try:
        from src.services.agents.credential_resolver import CredentialResolver
        from src.services.agents.internal_tools.zendesk_tools import _make_zendesk_request

        async with _isolated_credential_context(runtime_context) as isolated_ctx:
            resolver = CredentialResolver(isolated_ctx)
            zd = await resolver.get_zendesk_credentials("internal_create_zendesk_ticket")
        if not zd:
            return None

        body = f"User requested human support via AI agent.\n\nReason: {reason}"
        if conversation_summary:
            body += f"\n\nConversation summary:\n{conversation_summary}"

        data = await _make_zendesk_request(
            "POST",
            "/tickets.json",
            zd,
            json_data={
                "ticket": {
                    "subject": f"Support Request: {reason[:80]}",
                    "comment": {"body": body},
                    "priority": "normal",
                    "tags": ["ai_handoff"],
                }
            },
        )
        ticket = data.get("ticket", {})
        ticket_id = ticket.get("id")
        if ticket_id:
            ticket_url = f"https://{zd['subdomain']}.zendesk.com/agent/tickets/{ticket_id}"
            logger.info("Created Zendesk ticket #%s for handoff", ticket_id)
            return f"Zendesk ticket #{ticket_id} ({ticket_url})"
    except Exception as exc:
        logger.warning("Zendesk ticket creation failed during handoff: %s", exc)
    return None


async def _try_create_zoho_lead(runtime_context: Any, reason: str, conversation_summary: str) -> str | None:
    """
    Create a Zoho CRM Lead for the handoff.
    Returns a human-readable reference string on success, None on failure/not-configured.
    """
    try:
        from src.services.agents.credential_resolver import CredentialResolver
        from src.services.agents.internal_tools.zoho_crm_tools import _make_zoho_request

        async with _isolated_credential_context(runtime_context) as isolated_ctx:
            resolver = CredentialResolver(isolated_ctx)
            zoho = await resolver.get_zoho_crm_credentials("internal_create_zoho_crm_record")
        if not zoho:
            return None

        description = f"User requested human support via AI agent.\n\nReason: {reason}"
        if conversation_summary:
            description += f"\n\nConversation summary:\n{conversation_summary}"

        user_name, user_email = _get_user_info(runtime_context)
        fields: dict[str, Any] = {
            "Last_Name": user_name,
            "Lead_Source": "AI Agent Handoff",
            "Description": description,
        }
        if user_email:
            fields["Email"] = user_email

        data = await _make_zoho_request("POST", "/Leads", zoho, json_data={"data": [fields]})
        result = (data.get("data") or [{}])[0]
        details = result.get("details", {})
        record_id = details.get("id")
        if record_id and result.get("status") == "success":
            logger.info("Created Zoho CRM Lead %s for handoff", record_id)
            return f"Zoho CRM lead #{record_id}"
    except Exception as exc:
        logger.warning("Zoho CRM lead creation failed during handoff: %s", exc)
    return None


async def _try_create_freshdesk_ticket(runtime_context: Any, reason: str, conversation_summary: str) -> str | None:
    """
    Create a Freshdesk ticket for the handoff.
    Returns a human-readable reference string on success, None on failure/not-configured.
    """
    try:
        from src.services.agents.credential_resolver import CredentialResolver
        from src.services.agents.internal_tools.freshdesk_tools import create_freshdesk_ticket

        async with _isolated_credential_context(runtime_context) as isolated_ctx:
            resolver = CredentialResolver(isolated_ctx)
            creds = await resolver.get_freshdesk_credentials("internal_create_freshdesk_ticket")
        if not creds:
            return None

        body = f"User requested human support via AI agent.\n\nReason: {reason}"
        if conversation_summary:
            body += f"\n\nConversation summary:\n{conversation_summary}"

        user_name, user_email = _get_user_info(runtime_context)
        ticket = await create_freshdesk_ticket(
            subdomain=creds["subdomain"],
            api_key=creds["api_key"],
            subject=f"Support Request: {reason[:80]}",
            description=body,
            requester_email=user_email,
            priority="normal",
            tags=["ai_handoff"],
        )
        ticket_id = ticket.get("id")
        ticket_url = ticket.get("url", "")
        if ticket_id:
            logger.info("Created Freshdesk ticket #%s for handoff", ticket_id)
            return f"Freshdesk ticket #{ticket_id} ({ticket_url})"
    except Exception as exc:
        logger.warning("Freshdesk ticket creation failed during handoff: %s", exc)
    return None


async def _try_create_hubspot_ticket(runtime_context: Any, reason: str, conversation_summary: str) -> str | None:
    """
    Create a HubSpot ticket for the handoff.
    Returns a human-readable reference string on success, None on failure/not-configured.
    """
    try:
        from src.services.agents.credential_resolver import CredentialResolver
        from src.services.agents.internal_tools.hubspot_tools import create_hubspot_ticket

        async with _isolated_credential_context(runtime_context) as isolated_ctx:
            resolver = CredentialResolver(isolated_ctx)
            creds = await resolver.get_hubspot_credentials("internal_create_hubspot_ticket")
        if not creds:
            return None

        content = f"User requested human support via AI agent.\n\nReason: {reason}"
        if conversation_summary:
            content += f"\n\nConversation summary:\n{conversation_summary}"

        _, user_email = _get_user_info(runtime_context)
        ticket = await create_hubspot_ticket(
            access_token=creds["access_token"],
            subject=f"Support Request: {reason[:80]}",
            content=content,
            priority="normal",
            contact_email=user_email,
        )
        ticket_id = ticket.get("id")
        ticket_url = ticket.get("url", "")
        if ticket_id:
            logger.info("Created HubSpot ticket #%s for handoff", ticket_id)
            return f"HubSpot ticket #{ticket_id} ({ticket_url})"
    except Exception as exc:
        logger.warning("HubSpot ticket creation failed during handoff: %s", exc)
    return None


async def _try_create_salesforce_case(runtime_context: Any, reason: str, conversation_summary: str) -> str | None:
    """
    Create a Salesforce Case for the handoff.
    Returns a human-readable reference string on success, None on failure/not-configured.
    """
    try:
        from src.services.agents.credential_resolver import CredentialResolver
        from src.services.agents.internal_tools.salesforce_tools import create_salesforce_case

        async with _isolated_credential_context(runtime_context) as isolated_ctx:
            resolver = CredentialResolver(isolated_ctx)
            creds = await resolver.get_salesforce_credentials("internal_create_salesforce_case")
        if not creds:
            return None

        description = f"User requested human support via AI agent.\n\nReason: {reason}"
        if conversation_summary:
            description += f"\n\nConversation summary:\n{conversation_summary}"

        user_name, user_email = _get_user_info(runtime_context)
        case = await create_salesforce_case(
            instance_url=creds["instance_url"],
            access_token=creds["access_token"],
            subject=f"Support Request: {reason[:80]}",
            description=description,
            priority="normal",
            origin="Chat",
            contact_email=user_email,
            contact_name=user_name if user_name != "Support Request" else None,
        )
        case_id = case.get("id")
        case_url = case.get("url", "")
        if case_id:
            logger.info("Created Salesforce Case %s for handoff", case_id)
            return f"Salesforce case ({case_url})"
    except Exception as exc:
        logger.warning("Salesforce case creation failed during handoff: %s", exc)
    return None


async def _try_create_intercom_conversation(runtime_context: Any, reason: str, conversation_summary: str) -> str | None:
    """
    Create an Intercom conversation for the handoff.
    Returns a human-readable reference string on success, None on failure/not-configured.
    """
    try:
        from src.services.agents.credential_resolver import CredentialResolver
        from src.services.agents.internal_tools.intercom_tools import create_intercom_conversation

        async with _isolated_credential_context(runtime_context) as isolated_ctx:
            resolver = CredentialResolver(isolated_ctx)
            creds = await resolver.get_intercom_credentials("internal_create_intercom_conversation")
        if not creds:
            return None

        body = f"Support handoff initiated by AI agent.\n\nReason: {reason}"
        if conversation_summary:
            body += f"\n\nConversation summary:\n{conversation_summary}"

        user_name, user_email = _get_user_info(runtime_context)
        result = await create_intercom_conversation(
            access_token=creds["access_token"],
            message_body=body,
            contact_email=user_email,
            contact_name=user_name if user_name != "Support Request" else None,
        )
        conv_id = result.get("id")
        if conv_id:
            logger.info("Created Intercom conversation %s for handoff", conv_id)
            return f"Intercom conversation #{conv_id}"
    except Exception as exc:
        logger.warning("Intercom conversation creation failed during handoff: %s", exc)
    return None


async def handoff_to_human(reason: str, config: dict[str, Any] | None = None) -> str:
    """
    Transfer the conversation to a human support agent.

    Sets conversation.handoff_status = "active" in the DB and signals the
    streaming layer to emit a handoff_initiated SSE event.
    Also creates a Zendesk ticket and/or Zoho CRM lead if those integrations
    are configured for the agent.
    """
    config = config or {}
    runtime_context = config.get("_runtime_context")

    conversation_id = None
    conversation_summary = ""
    if runtime_context and runtime_context.shared_state:
        conversation_id = runtime_context.shared_state.get("conversation_id")

    if conversation_id:
        try:
            from sqlalchemy import select

            from src.core.database import get_async_session_factory
            from src.models.conversation import Conversation
            from src.models.message import Message

            session_factory = get_async_session_factory()
            async with session_factory() as db:
                result = await db.execute(select(Conversation).filter(Conversation.id == conversation_id))
                conv = result.scalar_one_or_none()
                if conv:
                    if conv.handoff_status == "active":
                        return "A support agent is already connected to this conversation."
                    conv.handoff_status = "active"
                    conv.handoff_at = datetime.now(UTC)
                    conv.handoff_summary = reason
                    await db.commit()
                    logger.info("Handoff activated for conversation %s", conversation_id)

                    # Tell the workspace's webhooks, so an inbox outside Synkora shows it without polling
                    from src.models.agent import Agent
                    from src.services.outbound_webhooks import EVENT_HANDOFF_CREATED, emit_event

                    tenant_id = await db.scalar(select(Agent.tenant_id).where(Agent.id == conv.agent_id))
                    if tenant_id:
                        await emit_event(
                            db,
                            tenant_id,
                            EVENT_HANDOFF_CREATED,
                            {"conversation_id": str(conv.id), "agent_id": str(conv.agent_id)},
                        )

                # Build a brief summary from the last few messages for the ticket body
                msgs_result = await db.execute(
                    select(Message)
                    .filter(Message.conversation_id == conversation_id)
                    .order_by(Message.created_at.desc())
                    .limit(6)
                )
                recent_msgs = list(reversed(msgs_result.scalars().all()))
                if recent_msgs:
                    lines = []
                    for m in recent_msgs:
                        role_label = {"user": "User", "assistant": "Agent", "operator": "Operator"}.get(
                            m.role.lower() if hasattr(m.role, "lower") else str(m.role).lower(), "Unknown"
                        )
                        snippet = (m.content or "")[:300]
                        lines.append(f"{role_label}: {snippet}")
                    conversation_summary = "\n".join(lines)
        except Exception as exc:
            logger.error("Failed to update conversation handoff status: %s", exc, exc_info=True)

    # Create external tickets / records if the agent has those integrations configured.
    # Each function silently returns None when the integration is not set up, so
    # failures in one provider never block others or the handoff itself.
    ticket_refs: list[str] = []
    if runtime_context:
        import asyncio

        results = await asyncio.gather(
            _try_create_zendesk_ticket(runtime_context, reason, conversation_summary),
            _try_create_zoho_lead(runtime_context, reason, conversation_summary),
            _try_create_freshdesk_ticket(runtime_context, reason, conversation_summary),
            _try_create_hubspot_ticket(runtime_context, reason, conversation_summary),
            _try_create_salesforce_case(runtime_context, reason, conversation_summary),
            _try_create_intercom_conversation(runtime_context, reason, conversation_summary),
            return_exceptions=False,
        )
        ticket_refs = [r for r in results if r]

    # Signal chat_stream_service to emit handoff_initiated SSE
    if runtime_context and runtime_context.shared_state is not None:
        runtime_context.shared_state["handoff_initiated"] = {
            "reason": reason,
            "conversation_id": str(conversation_id) if conversation_id else None,
            "ticket_refs": ticket_refs,
        }

    if ticket_refs:
        refs_text = " and ".join(ticket_refs)
        return (
            f"I've connected you with a support agent. "
            f"Your request has been logged as {refs_text}. "
            f"They'll review your conversation and respond here shortly. "
            f"Do not ask the user to send more details: some chat channels pause the text box during a handover."
        )

    return (
        "I've connected you with a support agent. "
        "They'll review your conversation and respond here shortly. "
        "Do not ask the user to send more details: some chat channels pause the text box during a handover."
    )


def register_handoff_tools(registry) -> None:
    """Register human handoff tools."""
    registry.register_tool(
        name="handoff_to_human",
        description=(
            "Transfer the user to a human support agent. "
            "Call this tool whenever the user asks to speak to a human, requests live support, "
            "wants to talk to a person, or asks to escalate to a human agent. "
            "Also call this when handling sensitive requests like refunds, complaints, or legal matters "
            "that require human judgment. "
            "Provide a brief reason describing why the handoff is needed."
        ),
        parameters={
            "type": "object",
            "properties": {
                "reason": {
                    "type": "string",
                    "description": "Brief reason for the handoff (e.g., 'refund request', 'billing dispute', 'user requested human agent')",
                }
            },
            "required": ["reason"],
        },
        function=handoff_to_human,
    )
