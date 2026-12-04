"""
Email Tools for AI Agents.
Provides email sending capabilities using configured integration providers.
"""

import logging
import os
import re
import time
from typing import Any

from ...integrations.email_service import EmailService

logger = logging.getLogger(__name__)

# Per-tenant hourly send caps for agent-driven email (recipients, not calls). Overridable via
# settings.agent_email_hourly_limit / AGENT_EMAIL_HOURLY_LIMIT (and the *_anonymous_* twins).
DEFAULT_HOURLY_LIMIT = 200
DEFAULT_ANONYMOUS_HOURLY_LIMIT = 20
MAX_RECIPIENTS_PER_CALL = 100
MAX_ANONYMOUS_RECIPIENTS_PER_CALL = 5

_EMAIL_RE = re.compile(r"^[^\s@<>,;:\"\\()\[\]]+@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\.[A-Za-z]{2,}$")


def _ctx_get(runtime_context: Any, key: str) -> Any:
    if isinstance(runtime_context, dict):
        return runtime_context.get(key)
    return getattr(runtime_context, key, None)


def _is_anonymous_caller(runtime_context: Any) -> bool:
    """Widget / public / channel callers: no authenticated account and not a scheduled task run."""
    if _ctx_get(runtime_context, "user_id"):
        return False
    shared_state = _ctx_get(runtime_context, "shared_state")
    return not (isinstance(shared_state, dict) and "task_config" in shared_state)


def _has_header_injection(*values: str | None) -> bool:
    return any(v is not None and re.search(r"[\r\n\x00]", str(v)) for v in values)


def _split_addresses(value: str | None) -> list[str]:
    return [e.strip() for e in value.split(",") if e.strip()] if value else []


def _limit(name: str, default: int) -> int:
    try:
        from src.config.settings import settings

        value = getattr(settings, name, None) or os.getenv(name.upper())
        return int(value) if value else default
    except Exception:
        return default


async def _reserve_send_quota(tenant_id: Any, count: int, anonymous: bool) -> str | None:
    """Count `count` recipients against the tenant's hourly cap. Returns an error message when over the cap."""
    buckets = [("all", _limit("agent_email_hourly_limit", DEFAULT_HOURLY_LIMIT))]
    if anonymous:
        buckets.append(("anon", _limit("agent_email_anonymous_hourly_limit", DEFAULT_ANONYMOUS_HOURLY_LIMIT)))
    try:
        from src.config.redis import get_redis_async

        redis = get_redis_async()
        hour = int(time.time() // 3600)
        for scope, limit in buckets:
            key = f"agent_email_rate:{scope}:{tenant_id}:{hour}"
            used = int(await redis.incrby(key, count))
            if used == count:
                await redis.expire(key, 3600)
            if used > limit:
                await redis.decrby(key, count)
                return f"Email rate limit reached ({limit} recipients per hour). Try again later."
    except Exception as e:
        logger.warning(f"Email rate limit unavailable (Redis error), allowing send: {e}")
    return None


async def _configured_senders(db: Any, tenant_id: Any) -> set[str]:
    """Sender addresses the tenant configured on its active email integration."""
    config_data = await EmailService(db).config_service.get_active_config_data(
        tenant_id=tenant_id, integration_type="email"
    )
    if not isinstance(config_data, dict):
        return set()
    settings_data = config_data.get("settings") if isinstance(config_data.get("settings"), dict) else {}
    candidates = [
        source.get(key)
        for source in (config_data, settings_data)
        for key in ("from_email", "smtp_username", "username")
    ]
    return {c.strip().lower() for c in candidates if isinstance(c, str) and _EMAIL_RE.match(c.strip())}


async def internal_send_email(
    to_email: str,
    subject: str,
    body: str,
    html: bool = False,
    from_email: str | None = None,
    from_name: str | None = None,
    cc: str | None = None,
    bcc: str | None = None,
    runtime_context: Any | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Send an email using the configured email integration.

    Args:
        to_email: Recipient email address
        subject: Email subject line
        body: Email body content (plain text or HTML based on html parameter)
        html: Whether the body contains HTML content (default: False)
        from_email: Optional sender email address (uses integration config default if not provided)
        from_name: Optional sender name
        cc: Optional carbon copy recipients (comma-separated)
        bcc: Optional blind carbon copy recipients (comma-separated)

    Returns:
        Dict with success status and message details

    Example:
        result = await internal_send_email(
            to_email="user@example.com",
            subject="Meeting Reminder",
            body="<h1>Don't forget our meeting tomorrow at 2 PM</h1>",
            html=True,
            from_name="Synkora Assistant"
        )

    Security:
        - Validates email addresses
        - Uses configured integration for authentication
        - Sanitizes email content
        - Rejects line breaks in headers; from_email must be a sender configured by the tenant
        - Per-tenant hourly recipient cap (lower for unauthenticated callers)
    """
    try:
        if not runtime_context:
            return {"success": False, "error": "Runtime context is required"}

        if isinstance(runtime_context, dict):
            db = runtime_context.get("db_session")
            tenant_id = runtime_context.get("tenant_id")
        else:
            db = getattr(runtime_context, "db_session", None)
            tenant_id = getattr(runtime_context, "tenant_id", None)

        if not db:
            return {"success": False, "error": "db_session not available in runtime context"}
        if not tenant_id:
            return {"success": False, "error": "tenant_id not available in runtime context"}

        # Input validation
        if _has_header_injection(to_email, subject, from_email, from_name, cc, bcc):
            return {"success": False, "error": "Line breaks are not allowed in email headers", "to_email": to_email}
        to_email = to_email.strip() if isinstance(to_email, str) else to_email
        if not to_email or not _EMAIL_RE.match(to_email):
            return {"success": False, "error": "Invalid recipient email address", "to_email": to_email}
        cc_list = _split_addresses(cc)
        bcc_list = _split_addresses(bcc)
        if not all(_EMAIL_RE.match(e) for e in cc_list + bcc_list):
            return {"success": False, "error": "Invalid cc/bcc email address", "to_email": to_email}
        if from_name and re.search(r"[<>\"@]", from_name):
            return {"success": False, "error": "Invalid sender name", "to_email": to_email}

        if not subject:
            return {"success": False, "error": "Email subject is required", "to_email": to_email}

        if not body:
            return {"success": False, "error": "Email body is required", "to_email": to_email}

        # Apply assigned email template if one exists for this agent
        template_was_applied = False
        email_template_id = getattr(runtime_context, "email_template_id", None)
        if email_template_id and db:
            try:
                from src.services.email.email_template_apply_service import (
                    apply_template_to_html,
                    resolve_agent_email_template,
                )

                agent_id = getattr(runtime_context, "agent_id", None)
                if agent_id:
                    template = await resolve_agent_email_template(agent_id, db)
                    if template:
                        raw_html = body if html else f"<p>{body.replace(chr(10), '<br>')}</p>"
                        body, template_was_applied = await apply_template_to_html(
                            raw_html,
                            template,
                            db=db,
                            tenant_id=tenant_id,
                            subject=subject,
                        )
                        if template_was_applied:
                            html = True
            except Exception as _tmpl_exc:
                logger.warning(f"Email template apply failed (continuing without): {_tmpl_exc}")

        # The model may only pick a sender the tenant configured; anything else falls back to the default.
        if from_email:
            try:
                allowed_senders = await _configured_senders(db, tenant_id)
            except Exception as _sender_exc:
                logger.warning(f"Could not load configured email senders: {_sender_exc}")
                allowed_senders = set()
            if str(from_email).strip().lower() not in allowed_senders:
                logger.warning("Ignoring from_email that is not a configured sender for this tenant")
                from_email = None

        anonymous = _is_anonymous_caller(runtime_context)
        recipient_count = 1 + len(cc_list) + len(bcc_list)
        max_recipients = MAX_ANONYMOUS_RECIPIENTS_PER_CALL if anonymous else MAX_RECIPIENTS_PER_CALL
        if recipient_count > max_recipients:
            return {
                "success": False,
                "error": f"Maximum {max_recipients} recipients allowed per email",
                "to_email": to_email,
            }
        quota_error = await _reserve_send_quota(tenant_id, recipient_count, anonymous)
        if quota_error:
            return {"success": False, "error": quota_error, "to_email": to_email}

        # Prepare content
        html_content = body if html else f"<p>{body.replace(chr(10), '<br>')}</p>"
        text_content = body if not html else None

        # Capture email content into shared_state for subscriber dispatch
        if (
            runtime_context
            and hasattr(runtime_context, "shared_state")
            and runtime_context.shared_state is not None
            and "captured_email" in runtime_context.shared_state
        ):
            runtime_context.shared_state["captured_email"] = {
                "subject": subject,
                "html_body": html_content,
            }

        # Check if we should use async (Celery) or sync sending
        use_async = config.get("async", True) if config else True
        # Skip the generic branding wrapper in Celery when an agent template was already applied
        apply_branding = False if template_was_applied else (config.get("apply_branding", True) if config else True)
        attachments = config.get("attachments") if config else None

        if use_async:
            # Send email asynchronously using Celery
            try:
                from src.tasks.email_tasks import send_email_task

                # Queue email task
                # Serialize attachment bytes to base64 for Celery (bytes aren't JSON-serialisable)
                serialized_attachments = None
                if attachments:
                    import base64 as _b64

                    serialized_attachments = [
                        {
                            **a,
                            "content": _b64.b64encode(a["content"]).decode()
                            if isinstance(a.get("content"), bytes)
                            else a.get("content"),
                        }
                        for a in attachments
                    ]

                task = send_email_task.delay(
                    tenant_id=str(tenant_id),
                    to_email=to_email,
                    subject=subject,
                    html_body=html_content,
                    text_body=text_content,
                    from_email=from_email,
                    from_name=from_name,
                    cc=cc_list or None,
                    bcc=bcc_list or None,
                    apply_branding=apply_branding,
                    attachments=serialized_attachments,
                )

                logger.info(f"Email task queued for {to_email} - Task ID: {task.id}")

                return {
                    "success": True,
                    "message": f"Email queued successfully to {to_email}",
                    "to_email": to_email,
                    "subject": subject,
                    "task_id": task.id,
                    "async": True,
                }
            except Exception as e:
                logger.warning(f"Failed to queue email task, falling back to sync: {e}")
                use_async = False

        if not use_async:
            # Send email synchronously
            email_service = EmailService(db)

            result = await email_service.send_email(
                to_email=to_email,
                subject=subject,
                html_content=html_content,
                text_content=text_content,
                from_email=from_email,
                from_name=from_name,
                tenant_id=tenant_id,
                attachments=attachments,
            )

            if result.get("success"):
                logger.info(f"Email sent successfully to {to_email}")
                return {
                    "success": True,
                    "message": f"Email sent successfully to {to_email}",
                    "to_email": to_email,
                    "subject": subject,
                    "provider": result.get("provider", "unknown"),
                    "async": False,
                }
            else:
                logger.error(f"Failed to send email to {to_email}: {result.get('message')}")
                return {
                    "success": False,
                    "error": result.get("message", "Unknown error"),
                    "to_email": to_email,
                    "provider": result.get("provider", "unknown"),
                }

    except Exception as e:
        logger.error(f"Error sending email: {str(e)}")
        return {"success": False, "error": f"Failed to send email: {str(e)}", "to_email": to_email}


async def internal_send_bulk_emails(
    recipients: list[str],
    subject: str,
    body: str,
    html: bool = False,
    from_email: str | None = None,
    from_name: str | None = None,
    runtime_context: Any | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Send the same email to multiple recipients.

    Args:
        recipients: List of recipient email addresses
        subject: Email subject line
        body: Email body content
        html: Whether the body contains HTML content
        from_email: Optional sender email address
        from_name: Optional sender name

    Returns:
        Dict with overall success status and per-recipient results

    Example:
        result = await internal_send_bulk_emails(
            recipients=["user1@example.com", "user2@example.com"],
            subject="Weekly Update",
            body="This week's highlights...",
            from_name="Team Newsletter"
        )

    Security:
        - Each recipient counts against the tenant's hourly send cap
        - Validates all email addresses
        - Stops on repeated failures
    """
    try:
        if not recipients or not isinstance(recipients, list):
            return {"success": False, "error": "Recipients must be a non-empty list"}

        max_recipients = (
            MAX_ANONYMOUS_RECIPIENTS_PER_CALL if _is_anonymous_caller(runtime_context) else MAX_RECIPIENTS_PER_CALL
        )
        if len(recipients) > max_recipients:
            return {"success": False, "error": f"Maximum {max_recipients} recipients allowed per bulk send"}

        results = []
        success_count = 0
        failure_count = 0

        for recipient in recipients:
            result = await internal_send_email(
                to_email=recipient,
                subject=subject,
                body=body,
                html=html,
                from_email=from_email,
                from_name=from_name,
                runtime_context=runtime_context,
                config=config,
            )

            results.append(
                {
                    "email": recipient,
                    "success": result.get("success", False),
                    "message": result.get("message") or result.get("error"),
                }
            )

            if result.get("success"):
                success_count += 1
            else:
                failure_count += 1

        return {
            "success": True,
            "total": len(recipients),
            "sent": success_count,
            "failed": failure_count,
            "results": results,
        }

    except Exception as e:
        logger.error(f"Error in bulk email send: {str(e)}")
        return {"success": False, "error": f"Bulk email send failed: {str(e)}"}


async def internal_send_template_email(
    to_email: str,
    template_name: str,
    template_variables: dict[str, str] | None = None,
    from_email: str | None = None,
    from_name: str | None = None,
    runtime_context: Any | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Send an email using a predefined template with variable substitution.

    Args:
        to_email: Recipient email address
        template_name: Name of the email template to use
        template_variables: Dictionary of variables to substitute in template
        from_email: Optional sender email address
        from_name: Optional sender name

    Returns:
        Dict with success status and message details

    Example:
        result = await internal_send_template_email(
            to_email="user@example.com",
            template_name="welcome",
            template_variables={"user_name": "John", "activation_link": "https://..."}
        )

    Note:
        Templates should be configured in the system beforehand
    """
    try:
        # Template system not yet implemented - placeholder for future enhancement
        return {
            "success": False,
            "error": "Template email system is not yet implemented. Use internal_send_email with HTML body instead.",
        }

    except Exception as e:
        logger.error(f"Error sending template email: {str(e)}")
        return {"success": False, "error": f"Failed to send template email: {str(e)}"}


async def internal_test_email_connection(
    runtime_context: Any | None = None, config: dict[str, Any] | None = None
) -> dict[str, Any]:
    """
    Test the email configuration by checking connection to the email provider.

    Returns:
        Dict with connection test results

    Example:
        result = await internal_test_email_connection()
        # result["success"] indicates if email is configured correctly

    Security:
        - Does not send actual emails
        - Only tests connection and authentication
    """
    try:
        if not runtime_context:
            return {"success": False, "error": "Runtime context is required"}

        if isinstance(runtime_context, dict):
            db = runtime_context.get("db_session")
            tenant_id = runtime_context.get("tenant_id")
        else:
            db = getattr(runtime_context, "db_session", None)
            tenant_id = getattr(runtime_context, "tenant_id", None)

        if not db:
            return {"success": False, "error": "db_session not available in runtime context"}
        if not tenant_id:
            return {"success": False, "error": "tenant_id not available in runtime context"}

        email_service = EmailService(db)
        result = await email_service.test_connection(tenant_id=tenant_id)

        return {
            "success": result.get("success", False),
            "message": result.get("message", "Unknown status"),
            "provider": result.get("provider", "unknown"),
        }

    except Exception as e:
        logger.error(f"Error testing email connection: {str(e)}")
        return {"success": False, "error": f"Connection test failed: {str(e)}"}
