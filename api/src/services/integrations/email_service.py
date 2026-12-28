"""Email service with support for multiple providers (SMTP, SendGrid)."""

import asyncio
import logging
import os
import smtplib
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html import escape as html_escape
from typing import Any
from uuid import UUID

# Configurable branding/contact info — set these env vars when self-hosting
_APP_BASE_URL = os.getenv("APP_BASE_URL", "https://synkora.ai")
# No made-up default: the contact line is left out of a mail when no support address is configured
_SUPPORT_EMAIL = os.getenv("SUPPORT_EMAIL", "")
_DOCS_URL = os.getenv("DOCS_URL", "")

try:
    from sendgrid import SendGridAPIClient
    from sendgrid.helpers.mail import Content, Email, Mail, To

    SENDGRID_AVAILABLE = True
except ImportError:
    SENDGRID_AVAILABLE = False

try:
    import requests

    REQUESTS_AVAILABLE = True
except ImportError:
    REQUESTS_AVAILABLE = False

from sqlalchemy.ext.asyncio import AsyncSession

from . import email_layout
from .integration_config_service import IntegrationConfigService

logger = logging.getLogger(__name__)


def _plain_text(*lines: str) -> str:
    """The text alternative of a mail: the given lines, then the support address when one is configured."""
    closing = ["", f"Need help? Contact us at {_SUPPORT_EMAIL}"] if _SUPPORT_EMAIL else []
    return "\n".join([*lines, *closing])


class EmailService:
    """Service for sending emails using configured providers."""

    def __init__(self, db: AsyncSession):
        self.db = db
        self.config_service = IntegrationConfigService(db)

    async def send_email(
        self,
        to_email: str,
        subject: str,
        html_content: str,
        text_content: str | None = None,
        from_email: str | None = None,
        from_name: str | None = None,
        tenant_id: UUID | None = None,
        provider: str | None = None,
        attachments: list[dict] | None = None,
        platform_only: bool = False,
    ) -> dict[str, Any]:
        """
        Send an email using the configured provider.

        Args:
            to_email: Recipient email address
            subject: Email subject
            html_content: HTML content of the email
            text_content: Plain text content (optional, will be generated from HTML if not provided)
            from_email: Sender email (optional, uses config default if not provided)
            from_name: Sender name (optional)
            tenant_id: Tenant ID (None for platform-wide config)
            provider: Specific provider to use (optional, uses active config if not provided)
            platform_only: Send through the platform's own e-mail configuration and never the tenant's.
                With no platform configuration nothing is sent.

        Returns:
            Dict with success status and message
        """
        try:
            # A tenant can point its own e-mail integration at a mail server it runs and read whatever is sent
            # through it. Mail that proves the recipient owns the address (a confirmation link) must not take
            # that route, so platform_only looks the configuration up as the platform, with no tenant row.
            config_tenant_id = None if platform_only else tenant_id

            # Get email configuration
            config_data = await self.config_service.get_active_config_data(
                tenant_id=config_tenant_id, integration_type="email", provider=provider
            )

            # config_data is decrypted (SMTP password, provider API keys): never log it.

            if not config_data:
                logger.error("No email configuration found")
                return {
                    "success": False,
                    "message": "No email configuration found. Please configure an email provider.",
                }

            provider_name = config_data.get("provider", "smtp")
            logger.info(f"Using email provider: {provider_name}")

            # Extract from_email and from_name from settings if not provided
            settings = config_data.get("settings", {})
            default_from_email = config_data.get("from_email") or settings.get("from_email")
            default_from_name = config_data.get("from_name") or settings.get("from_name")

            # All provider methods are sync (they use requests.post / smtplib).
            # Wrap with asyncio.to_thread so they don't block the event loop.
            _from = from_email or default_from_email
            _name = from_name or default_from_name

            if provider_name == "sendgrid":
                return await asyncio.to_thread(
                    self._send_via_sendgrid,
                    to_email=to_email,
                    subject=subject,
                    html_content=html_content,
                    text_content=text_content,
                    from_email=_from,
                    from_name=_name,
                    config=config_data,
                )
            elif provider_name == "mailgun":
                return await asyncio.to_thread(
                    self._send_via_mailgun,
                    to_email=to_email,
                    subject=subject,
                    html_content=html_content,
                    text_content=text_content,
                    from_email=_from,
                    from_name=_name,
                    config=config_data,
                )
            elif provider_name == "brevo":
                return await asyncio.to_thread(
                    self._send_via_brevo,
                    to_email=to_email,
                    subject=subject,
                    html_content=html_content,
                    text_content=text_content,
                    from_email=_from,
                    from_name=_name,
                    config=config_data,
                )
            elif provider_name == "resend":
                return await asyncio.to_thread(
                    self._send_via_resend,
                    to_email=to_email,
                    subject=subject,
                    html_content=html_content,
                    text_content=text_content,
                    from_email=_from,
                    from_name=_name,
                    config=config_data,
                )
            elif provider_name == "mailtrap":
                return await asyncio.to_thread(
                    self._send_via_mailtrap,
                    to_email=to_email,
                    subject=subject,
                    html_content=html_content,
                    text_content=text_content,
                    from_email=_from,
                    from_name=_name,
                    config=config_data,
                )
            else:  # smtp
                if await self._smtp_target_error(config_data, config_tenant_id, provider):
                    logger.warning("SMTP send refused: the configured server address is not allowed")
                    return {"success": False, "message": "SMTP server address is not allowed", "provider": "smtp"}
                return await asyncio.to_thread(
                    self._send_via_smtp,
                    to_email=to_email,
                    subject=subject,
                    html_content=html_content,
                    text_content=text_content,
                    from_email=_from,
                    from_name=_name,
                    config=config_data,
                    attachments=attachments,
                )
        except Exception as e:
            logger.error(f"Failed to send email: {str(e)}")
            return {"success": False, "message": f"Failed to send email: {str(e)}"}

    async def _smtp_target_error(
        self,
        config_data: dict[str, Any],
        tenant_id: UUID | None,
        provider: str | None = None,
        config_id: str | None = None,
    ) -> str | None:
        """Why this SMTP host/port must not be dialled, or None.

        A tenant chooses its own SMTP host and port, so without this check "send" and "test connection"
        open TCP connections to internal services and cloud metadata on the tenant's behalf. The
        platform's own config is operator-managed (it may be an internal relay) and is not restricted.
        """
        try:
            if config_id:
                row = await self.config_service.get_config(config_id)
            else:
                row = await self.config_service.get_active_config(tenant_id, "email", provider)
            operator_managed = row is not None and (row.is_platform_config is True or row.tenant_id is None)
        except Exception:
            operator_managed = False
        if operator_managed:
            return None
        settings = config_data.get("settings") or {}
        host = config_data.get("smtp_host") or settings.get("host")
        port = config_data.get("smtp_port") or settings.get("port", 587)
        if not host:
            return None  # reported as an incomplete configuration by the caller
        try:
            port = int(port)
        except (TypeError, ValueError):
            return "Invalid SMTP port"
        from src.services.security.url_validator import check_network_target, is_valid_hostname

        if not is_valid_hostname(str(host)):
            return "Invalid SMTP host"
        return await asyncio.to_thread(check_network_target, str(host), port)

    def _send_via_smtp(
        self,
        to_email: str,
        subject: str,
        html_content: str,
        text_content: str | None,
        from_email: str,
        from_name: str | None,
        config: dict[str, Any],
        attachments: list[dict] | None = None,
    ) -> dict[str, Any]:
        """Send email via SMTP."""
        from email.mime.application import MIMEApplication
        from email.mime.image import MIMEImage

        try:
            # Use "mixed" when attachments are present, "alternative" otherwise
            if attachments:
                msg = MIMEMultipart("mixed")
                alt = MIMEMultipart("alternative")
                if text_content:
                    alt.attach(MIMEText(text_content, "plain"))
                alt.attach(MIMEText(html_content, "html"))
                msg.attach(alt)
                for a in attachments:
                    content = a.get("content", b"")
                    filename = a.get("filename", "attachment")
                    ctype = a.get("content_type", "application/octet-stream")
                    if ctype.startswith("image/"):
                        part = MIMEImage(content, name=filename)
                    else:
                        part = MIMEApplication(content, Name=filename)
                    part["Content-Disposition"] = f'attachment; filename="{filename}"'
                    msg.attach(part)
            else:
                msg = MIMEMultipart("alternative")
                if text_content:
                    msg.attach(MIMEText(text_content, "plain"))
                msg.attach(MIMEText(html_content, "html"))

            msg["Subject"] = subject
            msg["From"] = f"{from_name} <{from_email}>" if from_name else from_email
            msg["To"] = to_email

            # Connect to SMTP server
            # Support both flat and nested config structures
            settings = config.get("settings", {})
            credentials = config.get("credentials", {})

            smtp_host = config.get("smtp_host") or settings.get("host")
            smtp_port = config.get("smtp_port") or settings.get("port", 587)
            smtp_username = config.get("smtp_username") or credentials.get("username")
            smtp_password = config.get("smtp_password") or credentials.get("password")

            use_tls = config.get("use_tls")
            if use_tls is None:
                use_tls = settings.get("use_tls", True)

            logger.info(
                f"SMTP config - host: {smtp_host}, port: {smtp_port}, username: {smtp_username}, has_password: {bool(smtp_password)}, use_tls: {use_tls}"
            )

            require_auth = settings.get("require_auth", True)
            if not smtp_host:
                return {"success": False, "message": "SMTP configuration is incomplete"}
            if require_auth and (not smtp_username or not smtp_password):
                logger.error(
                    f"SMTP configuration is incomplete - host: {smtp_host}, username: {smtp_username}, has_password: {bool(smtp_password)}"
                )
                return {"success": False, "message": "SMTP configuration is incomplete"}

            # Create SMTP connection with timeout to prevent hanging
            # Default timeout: 30 seconds (connection + operations)
            # Increased timeout for Kubernetes network latency
            smtp_timeout = config.get("smtp_timeout") or settings.get("timeout", 60)
            server = None

            logger.info(
                f"Attempting SMTP connection to {smtp_host}:{smtp_port} (timeout={smtp_timeout}s, TLS={use_tls})"
            )

            try:
                # Port 465 implies implicit SSL even when use_tls is False
                use_ssl = settings.get("use_ssl", False) or (not use_tls and smtp_port == 465)
                if use_tls:
                    logger.debug("Creating SMTP connection (will use STARTTLS)...")
                    server = smtplib.SMTP(smtp_host, smtp_port, timeout=smtp_timeout)
                    logger.debug("SMTP connection established, starting TLS...")
                    server.starttls()
                    logger.debug("TLS negotiation complete")
                elif use_ssl:
                    logger.debug("Creating SMTP_SSL connection...")
                    server = smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=smtp_timeout)
                    logger.debug("SMTP_SSL connection established")
                else:
                    logger.debug("Creating plain SMTP connection (no TLS)...")
                    server = smtplib.SMTP(smtp_host, smtp_port, timeout=smtp_timeout)
                    logger.debug("Plain SMTP connection established")

                if require_auth and smtp_username and smtp_password:
                    logger.debug("Authenticating with SMTP server...")
                    server.login(smtp_username, smtp_password)
                    logger.debug("SMTP authentication successful")
                else:
                    logger.debug("Skipping SMTP auth (require_auth=False or no credentials)")

                logger.debug(f"Sending email to {to_email}...")
                server.sendmail(from_email, to_email, msg.as_string())
                logger.debug("Email sent successfully")
                server.quit()
            except (smtplib.SMTPConnectError, OSError, TimeoutError) as smtp_error:
                error_type = type(smtp_error).__name__
                logger.error(
                    f"SMTP connection failed ({error_type}): {str(smtp_error)}. "
                    f"Host: {smtp_host}:{smtp_port}, Timeout: {smtp_timeout}s. "
                    f"This often indicates a network connectivity issue in Kubernetes. "
                    f"Check: 1) Network policies blocking outbound SMTP, 2) Firewall rules, "
                    f"3) DNS resolution for {smtp_host}, 4) SMTP server allowing connections from cluster IPs"
                )
                # Ensure connection is closed even on error
                if server:
                    try:
                        server.quit()
                    except Exception:
                        pass  # Ignore errors during cleanup
                raise smtp_error
            except Exception as smtp_error:
                error_type = type(smtp_error).__name__
                logger.error(
                    f"SMTP operation failed ({error_type}): {str(smtp_error)}. "
                    f"Host: {smtp_host}:{smtp_port}, Timeout: {smtp_timeout}s"
                )
                # Ensure connection is closed even on error
                if server:
                    try:
                        server.quit()
                    except Exception:
                        pass  # Ignore errors during cleanup
                raise smtp_error

            logger.info(f"Email sent successfully via SMTP to {to_email}")
            return {"success": True, "message": "Email sent successfully via SMTP", "provider": "smtp"}

        except Exception as e:
            logger.error(f"SMTP send failed: {str(e)}")
            return {"success": False, "message": f"SMTP send failed: {str(e)}", "provider": "smtp"}

    def _send_via_sendgrid(
        self,
        to_email: str,
        subject: str,
        html_content: str,
        text_content: str | None,
        from_email: str,
        from_name: str | None,
        config: dict[str, Any],
    ) -> dict[str, Any]:
        """Send email via SendGrid."""
        if not SENDGRID_AVAILABLE:
            return {
                "success": False,
                "message": "SendGrid library is not installed. Install with: pip install sendgrid",
                "provider": "sendgrid",
            }

        try:
            # SendGrid API key is stored in credentials.api_key (as per integration config structure)
            credentials = config.get("credentials", {})
            api_key = credentials.get("api_key")

            if not api_key:
                logger.error(
                    f"SendGrid API key not found in config.credentials.api_key. Config keys: {list(config.keys())}, Credentials keys: {list(credentials.keys()) if credentials else 'None'}"
                )
                return {
                    "success": False,
                    "message": "SendGrid API key is not configured in credentials.api_key",
                    "provider": "sendgrid",
                }

            # Create SendGrid message
            from_email_obj = Email(from_email, from_name)
            to_email_obj = To(to_email)

            # Use text content if provided, otherwise use HTML
            content = Content("text/html", html_content)
            if text_content:
                mail = Mail(from_email_obj, to_email_obj, subject, content)
                mail.add_content(Content("text/plain", text_content))
            else:
                mail = Mail(from_email_obj, to_email_obj, subject, content)

            # Send email
            sg = SendGridAPIClient(api_key)
            response = sg.send(mail)

            logger.info(f"Email sent successfully via SendGrid to {to_email}")
            return {
                "success": True,
                "message": "Email sent successfully via SendGrid",
                "provider": "sendgrid",
                "status_code": response.status_code,
            }

        except Exception as e:
            logger.error(f"SendGrid send failed: {str(e)}")
            return {"success": False, "message": f"SendGrid send failed: {str(e)}", "provider": "sendgrid"}

    def _send_via_mailgun(
        self,
        to_email: str,
        subject: str,
        html_content: str,
        text_content: str | None,
        from_email: str,
        from_name: str | None,
        config: dict[str, Any],
    ) -> dict[str, Any]:
        """Send email via Mailgun REST API."""
        if not REQUESTS_AVAILABLE:
            return {
                "success": False,
                "message": "requests library is not installed. Install with: pip install requests",
                "provider": "mailgun",
            }

        try:
            # Mailgun API key and domain are stored in credentials (as per integration config structure)
            credentials = config.get("credentials", {})
            settings = config.get("settings", {})

            api_key = credentials.get("api_key")
            domain = credentials.get("domain") or settings.get("domain")

            if not api_key:
                logger.error(
                    f"Mailgun API key not found in config.credentials.api_key. Config keys: {list(config.keys())}, Credentials keys: {list(credentials.keys()) if credentials else 'None'}"
                )
                return {
                    "success": False,
                    "message": "Mailgun API key is not configured in credentials.api_key",
                    "provider": "mailgun",
                }

            if not domain:
                logger.error("Mailgun domain not found in config")
                return {
                    "success": False,
                    "message": "Mailgun domain is not configured. Set it in credentials.domain or settings.domain",
                    "provider": "mailgun",
                }

            # Format from address with optional name
            if from_name:
                from_formatted = f"{from_name} <{from_email}>"
            else:
                from_formatted = from_email

            # Prepare Mailgun API request
            api_url = f"https://api.mailgun.net/v3/{domain}/messages"

            data = {
                "from": from_formatted,
                "to": to_email,
                "subject": subject,
                "html": html_content,
            }

            # Add text content if provided
            if text_content:
                data["text"] = text_content

            # Add reply-to if configured
            reply_to = settings.get("reply_to")
            if reply_to:
                data["h:Reply-To"] = reply_to

            # Send request to Mailgun API
            response = requests.post(api_url, auth=("api", api_key), data=data, timeout=30)

            if response.status_code in [200, 201]:
                response_data = response.json()
                message_id = response_data.get("id")
                logger.info(f"Email sent successfully via Mailgun to {to_email}. Message ID: {message_id}")
                return {
                    "success": True,
                    "message": "Email sent successfully via Mailgun",
                    "message_id": message_id,
                    "provider": "mailgun",
                    "status_code": response.status_code,
                }
            else:
                error_msg = response.text or f"HTTP {response.status_code}"
                logger.warning(f"Mailgun API returned status {response.status_code}: {error_msg}")
                return {
                    "success": False,
                    "message": f"Mailgun API error: {error_msg}",
                    "status_code": response.status_code,
                    "provider": "mailgun",
                }

        except requests.exceptions.RequestException as e:
            logger.warning(f"Mailgun API request failed: {str(e)}")
            return {"success": False, "message": f"Mailgun API request failed: {str(e)}", "provider": "mailgun"}
        except Exception as e:
            logger.error(f"Mailgun send failed: {str(e)}")
            return {"success": False, "message": f"Mailgun send failed: {str(e)}", "provider": "mailgun"}

    def _send_via_brevo(
        self,
        to_email: str,
        subject: str,
        html_content: str,
        text_content: str | None,
        from_email: str,
        from_name: str | None,
        config: dict,
    ) -> dict[str, Any]:
        """Send email via Brevo Transactional Email API (HTTPS, no SMTP required)."""
        try:
            if not REQUESTS_AVAILABLE:
                return {"success": False, "message": "requests library is not installed", "provider": "brevo"}

            credentials = config.get("credentials", {})
            settings = config.get("settings", {})
            api_key = credentials.get("api_key")

            if not api_key:
                logger.warning("Brevo API key not found in config.credentials.api_key")
                return {"success": False, "message": "Brevo API key is not configured", "provider": "brevo"}

            sender_email = from_email or settings.get("from_email")
            sender_name = from_name or settings.get("from_name")

            if not sender_email:
                return {"success": False, "message": "Sender email is not configured", "provider": "brevo"}

            payload: dict[str, Any] = {
                "sender": {"email": sender_email, "name": sender_name} if sender_name else {"email": sender_email},
                "to": [{"email": to_email}],
                "subject": subject,
                "htmlContent": html_content,
            }

            if text_content:
                payload["textContent"] = text_content

            reply_to = settings.get("reply_to")
            if reply_to:
                payload["replyTo"] = {"email": reply_to}

            response = requests.post(
                "https://api.brevo.com/v3/smtp/email",
                headers={"api-key": api_key, "Content-Type": "application/json"},
                json=payload,
                timeout=30,
            )

            if response.status_code in [200, 201]:
                message_id = response.json().get("messageId")
                logger.info(f"Email sent successfully to {to_email} via Brevo. Message ID: {message_id}")
                return {
                    "success": True,
                    "message": "Email sent successfully",
                    "message_id": message_id,
                    "provider": "brevo",
                }

            error_msg = response.text or f"HTTP {response.status_code}"
            logger.warning(f"Brevo API returned status {response.status_code}: {error_msg}")
            return {"success": False, "message": f"Brevo API error: {error_msg}", "provider": "brevo"}

        except requests.exceptions.RequestException as e:
            logger.warning(f"Brevo API request failed: {str(e)}")
            return {"success": False, "message": f"Brevo API request failed: {str(e)}", "provider": "brevo"}
        except Exception as e:
            logger.error(f"Brevo send failed: {str(e)}")
            return {"success": False, "message": f"Brevo send failed: {str(e)}", "provider": "brevo"}

    def _send_via_resend(
        self,
        to_email: str,
        subject: str,
        html_content: str,
        text_content: str | None,
        from_email: str,
        from_name: str | None,
        config: dict[str, Any],
    ) -> dict[str, Any]:
        """Send email via Resend API (https://resend.com)."""
        try:
            api_key = config.get("api_key") or config.get("credentials", {}).get("api_key")
            if not api_key:
                return {"success": False, "message": "Resend api_key is required", "provider": "resend"}

            sender = f"{from_name} <{from_email}>" if from_name else from_email
            payload: dict[str, Any] = {
                "from": sender,
                "to": [to_email],
                "subject": subject,
                "html": html_content,
            }
            if text_content:
                payload["text"] = text_content

            response = requests.post(
                "https://api.resend.com/emails",
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json=payload,
                timeout=30,
            )

            if response.status_code in [200, 201]:
                logger.info(f"Email sent to {to_email} via Resend")
                return {
                    "success": True,
                    "message": "Email sent successfully",
                    "provider": "resend",
                    "message_id": response.json().get("id"),
                }

            error_msg = response.text or f"HTTP {response.status_code}"
            logger.warning(f"Resend API returned {response.status_code}: {error_msg}")
            return {"success": False, "message": f"Resend API error: {error_msg}", "provider": "resend"}

        except Exception as e:
            logger.error(f"Resend send failed: {e}")
            return {"success": False, "message": f"Resend send failed: {str(e)}", "provider": "resend"}

    def _send_via_mailtrap(
        self,
        to_email: str,
        subject: str,
        html_content: str,
        text_content: str | None,
        from_email: str,
        from_name: str | None,
        config: dict[str, Any],
    ) -> dict[str, Any]:
        """Send email via Mailtrap sending API (https://send.api.mailtrap.io)."""
        try:
            api_token = config.get("api_token") or config.get("credentials", {}).get("api_token")
            if not api_token:
                return {"success": False, "message": "Mailtrap api_token is required", "provider": "mailtrap"}

            sender_email = from_email or "hello@demomailtrap.co"
            payload = {
                "from": {"email": sender_email, "name": from_name or "Newsletter Agent"},
                "to": [{"email": to_email}],
                "subject": subject,
                "html": html_content,
            }
            if text_content:
                payload["text"] = text_content

            response = requests.post(
                "https://send.api.mailtrap.io/api/send",
                headers={"Authorization": f"Bearer {api_token}", "Content-Type": "application/json"},
                json=payload,
                timeout=30,
            )

            if response.status_code in [200, 201]:
                logger.info(f"Email sent to {to_email} via Mailtrap")
                return {"success": True, "message": "Email sent successfully", "provider": "mailtrap"}

            error_msg = response.text or f"HTTP {response.status_code}"
            logger.warning(f"Mailtrap API returned {response.status_code}: {error_msg}")
            return {"success": False, "message": f"Mailtrap API error: {error_msg}", "provider": "mailtrap"}

        except Exception as e:
            logger.error(f"Mailtrap send failed: {e}")
            return {"success": False, "message": f"Mailtrap send failed: {str(e)}", "provider": "mailtrap"}

    async def send_verification_email(
        self,
        to_email: str,
        verification_token: str,
        tenant_id: UUID | None = None,
        base_url: str = "https://synkora.ai",
    ) -> dict[str, Any]:
        """Send email verification email."""
        verification_url = f"{base_url}/verify-email?token={verification_token}"
        intro = "Welcome to Synkora. Confirm this address to activate your account and start building agents."
        expiry = "This link expires in 72 hours."
        footer_note = "If you didn't create a Synkora account, you can safely ignore this email."

        html_content = email_layout.render_email(
            title="Verify your email",
            heading="Verify your email address",
            body=(
                email_layout.paragraph(intro)
                + email_layout.button("Verify my email", verification_url)
                + email_layout.link_box(verification_url)
                + email_layout.notice(expiry)
            ),
            footer_note=footer_note,
            support_email=_SUPPORT_EMAIL,
        )
        text_content = _plain_text(
            "Verify your email address", "", intro, "", verification_url, "", expiry, "", footer_note
        )

        return await self.send_email(
            to_email=to_email,
            subject="Verify Your Email - Synkora AI",
            html_content=html_content,
            text_content=text_content,
            tenant_id=tenant_id,
        )

    async def send_welcome_email(
        self,
        to_email: str,
        user_name: str | None = None,
        tenant_id: UUID | None = None,
        base_url: str = "https://synkora.ai",
    ) -> dict[str, Any]:
        """Send welcome email after email verification with core features."""
        dashboard_url = f"{base_url}/dashboard"
        docs_url = _DOCS_URL or f"{base_url}/docs"

        display_name = user_name.split()[0] if user_name and user_name.strip() else "there"
        intro = "Your email is verified and you're ready to build AI agents that work around the clock for your team."
        features = [
            (
                "AI Product Manager",
                "Backlog prioritization, sprint planning and status reports, kept on track for you.",
            ),
            (
                "AI Software Engineer",
                "Code review, bug triage, documentation and CI/CD monitoring on every pull request.",
            ),
            ("AI Marketing Lead", "Content creation, campaign analysis, SEO and social media management."),
        ]
        tips = [
            "Create your first agent in under 5 minutes",
            "Connect your knowledge base for smarter responses",
            "Deploy to Slack, Discord, or embed on your website",
            "Use pre-built templates to get started fast",
        ]

        html_content = email_layout.render_email(
            title="Welcome to Synkora",
            heading=f"Welcome, {display_name}",
            body=(
                email_layout.paragraph(intro)
                + email_layout.subheading("What you can build")
                + "".join(email_layout.item(name, text) for name, text in features)
                + email_layout.button("Go to dashboard", dashboard_url)
                + email_layout.text_link("Read the documentation", docs_url)
                + email_layout.subheading("Quick start tips")
                + email_layout.bullets(tips)
            ),
            support_email=_SUPPORT_EMAIL,
        )
        text_content = _plain_text(
            f"Welcome, {display_name}",
            "",
            intro,
            "",
            "What you can build:",
            *[f"- {name}: {text}" for name, text in features],
            "",
            "Quick start tips:",
            *[f"- {tip}" for tip in tips],
            "",
            f"Go to dashboard: {dashboard_url}",
            f"Documentation: {docs_url}",
        )

        return await self.send_email(
            to_email=to_email,
            subject="Welcome to Synkora AI - Let's Build Your First Agent!",
            html_content=html_content,
            text_content=text_content,
            tenant_id=tenant_id,
        )

    async def send_team_invitation_email(
        self,
        to_email: str,
        invitation_token: str,
        inviter_name: str,
        team_name: str,
        role: str,
        tenant_id: UUID | None = None,
        base_url: str = "https://synkora.ai",
    ) -> dict[str, Any]:
        """Send team invitation email."""
        invitation_url = f"{base_url}/accept-invite?token={invitation_token}"
        # The inviter's name and the team name are free text chosen by whoever registered the workspace.
        # Escaped so they cannot add links or markup to a mail that goes out from the platform's sender.
        safe_inviter_name = html_escape(str(inviter_name))
        safe_team_name = html_escape(str(team_name))
        role_label = str(role).capitalize()
        expiry = "This invitation expires in 7 days."
        footer_note = "If you don't want to join this team, you can safely ignore this email."

        html_content = email_layout.render_email(
            title="Team invitation",
            heading="You're invited",
            body=(
                email_layout.paragraph(
                    f"<strong>{safe_inviter_name}</strong> has invited you to join "
                    f"<strong>{safe_team_name}</strong> on Synkora."
                )
                # details() escapes its values itself
                + email_layout.details(
                    [("Team", str(team_name)), ("Role", role_label), ("Invited by", str(inviter_name))]
                )
                + email_layout.button("Accept invitation", invitation_url)
                + email_layout.link_box(invitation_url)
                + email_layout.notice(expiry)
            ),
            footer_note=footer_note,
            support_email=_SUPPORT_EMAIL,
        )
        text_content = _plain_text(
            f"{inviter_name} has invited you to join {team_name} on Synkora.",
            "",
            f"Team: {team_name}",
            f"Role: {role_label}",
            f"Invited by: {inviter_name}",
            "",
            "Accept the invitation:",
            invitation_url,
            "",
            expiry,
            "",
            footer_note,
        )

        return await self.send_email(
            to_email=to_email,
            subject=f"You're invited to join {team_name} on Synkora",
            html_content=html_content,
            text_content=text_content,
            tenant_id=tenant_id,
        )

    async def send_password_reset_email(
        self, to_email: str, reset_token: str, tenant_id: UUID | None = None, base_url: str = "https://synkora.ai"
    ) -> dict[str, Any]:
        """Send password reset email."""
        reset_url = f"{base_url}/reset-password?token={reset_token}"
        intro = "We received a request to reset your password. Use the button below to choose a new one."
        expiry = "This link expires in 1 hour."
        footer_note = (
            "If you didn't request a password reset, you can safely ignore this email. "
            "Your password will not be changed."
        )

        html_content = email_layout.render_email(
            title="Reset your password",
            heading="Reset your password",
            body=(
                email_layout.paragraph(intro)
                + email_layout.button("Reset password", reset_url)
                + email_layout.link_box(reset_url)
                + email_layout.notice(expiry)
            ),
            footer_note=footer_note,
            support_email=_SUPPORT_EMAIL,
        )
        text_content = _plain_text("Reset your password", "", intro, "", reset_url, "", expiry, "", footer_note)

        return await self.send_email(
            to_email=to_email,
            subject="Reset Your Password",
            html_content=html_content,
            text_content=text_content,
            tenant_id=tenant_id,
        )

    async def test_connection(
        self,
        tenant_id: UUID | None = None,
        provider: str | None = None,
        config_id: str | None = None,
        test_email: str | None = None,
    ) -> dict[str, Any]:
        """Test email configuration by attempting to connect."""
        # If config_id is provided, use that specific config
        if config_id:
            config_data = await self.config_service.get_config_data(config_id)
            if not config_data:
                return {"success": False, "message": "Configuration not found"}
        else:
            # Otherwise use active config
            config_data = await self.config_service.get_active_config_data(
                tenant_id=tenant_id, integration_type="email", provider=provider
            )

            if not config_data:
                return {"success": False, "message": "No email configuration found"}

        provider_name = config_data.get("provider", "smtp")

        try:
            if provider_name == "sendgrid":
                # For SendGrid, just check if API key is present
                credentials = config_data.get("credentials", {})
                if credentials.get("api_key"):
                    return {"success": True, "message": "SendGrid configuration is valid", "provider": "sendgrid"}
                else:
                    return {"success": False, "message": "SendGrid API key is missing", "provider": "sendgrid"}
            elif provider_name == "brevo":
                credentials = config_data.get("credentials", {})
                api_key = credentials.get("api_key")

                if not api_key:
                    return {"success": False, "message": "Brevo API key is missing", "provider": "brevo"}

                if not REQUESTS_AVAILABLE:
                    return {"success": False, "message": "requests library is not installed", "provider": "brevo"}

                try:
                    response = requests.get(
                        "https://api.brevo.com/v3/account",
                        headers={"api-key": api_key},
                        timeout=10,
                    )
                    if response.status_code == 200:
                        email = response.json().get("email", "")
                        return {
                            "success": True,
                            "message": f"Brevo connection successful. Account: {email}",
                            "provider": "brevo",
                        }
                    elif response.status_code == 401:
                        return {
                            "success": False,
                            "message": "Brevo authentication failed — check your API key",
                            "provider": "brevo",
                        }
                    else:
                        return {
                            "success": False,
                            "message": f"Brevo connection test failed: HTTP {response.status_code}",
                            "provider": "brevo",
                        }
                except requests.exceptions.RequestException as e:
                    return {"success": False, "message": f"Brevo connection test failed: {str(e)}", "provider": "brevo"}

            elif provider_name == "mailgun":
                # For Mailgun, check API key and domain
                credentials = config_data.get("credentials", {})
                settings = config_data.get("settings", {})
                api_key = credentials.get("api_key")
                domain = credentials.get("domain") or settings.get("domain")

                if not api_key:
                    return {"success": False, "message": "Mailgun API key is missing", "provider": "mailgun"}

                if not domain:
                    return {"success": False, "message": "Mailgun domain is missing", "provider": "mailgun"}

                # Test connection by making a lightweight API call
                if not REQUESTS_AVAILABLE:
                    return {"success": False, "message": "requests library is not installed", "provider": "mailgun"}

                try:
                    api_url = f"https://api.mailgun.net/v3/domains/{domain}"
                    response = requests.get(api_url, auth=("api", api_key), timeout=10)

                    if response.status_code == 200:
                        return {"success": True, "message": "Mailgun configuration is valid", "provider": "mailgun"}
                    elif response.status_code == 401:
                        return {
                            "success": False,
                            "message": "Mailgun authentication failed - check your API key",
                            "provider": "mailgun",
                        }
                    elif response.status_code == 404:
                        return {
                            "success": False,
                            "message": f"Mailgun domain not found: {domain}",
                            "provider": "mailgun",
                        }
                    else:
                        return {
                            "success": False,
                            "message": f"Mailgun connection test failed: HTTP {response.status_code}",
                            "provider": "mailgun",
                        }
                except requests.exceptions.RequestException as e:
                    return {
                        "success": False,
                        "message": f"Mailgun connection test failed: {str(e)}",
                        "provider": "mailgun",
                    }
                except Exception as e:
                    return {
                        "success": False,
                        "message": f"Mailgun connection test error: {str(e)}",
                        "provider": "mailgun",
                    }
            else:  # smtp
                # Test SMTP connection
                # Support both flat and nested config structures
                settings = config_data.get("settings", {})
                credentials = config_data.get("credentials", {})

                smtp_host = config_data.get("smtp_host") or settings.get("host")
                smtp_port = config_data.get("smtp_port") or settings.get("port", 587)
                smtp_username = config_data.get("smtp_username") or credentials.get("username")
                smtp_password = config_data.get("smtp_password") or credentials.get("password")

                use_tls = config_data.get("use_tls")
                if use_tls is None:
                    use_tls = settings.get("use_tls", True)

                logger.info(
                    f"Testing SMTP config - host: {smtp_host}, port: {smtp_port}, username: {smtp_username}, has_password: {bool(smtp_password)}"
                )

                if not smtp_host or not smtp_username or not smtp_password:
                    logger.error(
                        f"SMTP test configuration is incomplete - host: {smtp_host}, username: {smtp_username}, has_password: {bool(smtp_password)}"
                    )
                    return {"success": False, "message": "SMTP configuration is incomplete", "provider": "smtp"}

                if await self._smtp_target_error(config_data, tenant_id, provider, config_id):
                    logger.warning("SMTP connection test refused: the server address is not allowed")
                    return {"success": False, "message": "SMTP server address is not allowed", "provider": "smtp"}

                def _connect() -> None:
                    # Try to connect — port 465 implies implicit SSL
                    use_ssl = not use_tls and smtp_port == 465
                    if use_tls:
                        server = smtplib.SMTP(smtp_host, smtp_port, timeout=10)
                        server.starttls()
                    elif use_ssl:
                        server = smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=10)
                    else:
                        server = smtplib.SMTP(smtp_host, smtp_port, timeout=10)

                    server.login(smtp_username, smtp_password)
                    server.quit()

                await asyncio.to_thread(_connect)

                return {"success": True, "message": "SMTP connection successful", "provider": "smtp"}

        except Exception as e:
            # The peer's reply (banner, error text) is not returned: it would let the caller read
            # whatever answers on the host and port it chose.
            logger.error(f"Email connection test failed ({provider_name}): {type(e).__name__}")
            return {
                "success": False,
                "message": "Connection test failed. Check the server address, port and credentials.",
                "provider": provider_name,
            }
