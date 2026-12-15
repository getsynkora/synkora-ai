"""Extra unit tests for EmailService: provider dispatch, HTTP providers, SMTP edge cases, templates."""

from email import message_from_string
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
import requests

from src.services.integrations import email_service as es
from src.services.integrations.email_service import EmailService

POST = "src.services.integrations.email_service.requests.post"
GET = "src.services.integrations.email_service.requests.get"
SMTP = "src.services.integrations.email_service.smtplib.SMTP"
SMTP_SSL = "src.services.integrations.email_service.smtplib.SMTP_SSL"


@pytest.fixture(autouse=True)
def _smtp_target_allowed():
    """SMTP hosts here are placeholders: skip the DNS-based network-target check (covered by its own tests)."""
    with patch("src.services.security.url_validator.check_network_target", return_value=None):
        yield


ARGS = {
    "to_email": "to@example.com",
    "subject": "Subject",
    "html_content": "<p>Hi</p>",
    "text_content": "Hi",
    "from_email": "from@example.com",
    "from_name": "Sender",
}


def _response(status: int, payload: dict | None = None, text: str = ""):
    resp = Mock()
    resp.status_code = status
    resp.json.return_value = payload or {}
    resp.text = text
    return resp


@pytest.fixture
def config_service():
    service = MagicMock()
    service.get_active_config_data = AsyncMock()
    service.get_config_data = AsyncMock()
    return service


@pytest.fixture
def service(config_service):
    with patch("src.services.integrations.email_service.IntegrationConfigService", return_value=config_service):
        return EmailService(MagicMock())


class TestProviderDispatch:
    @pytest.mark.parametrize("provider", ["mailgun", "brevo", "resend", "mailtrap"])
    async def test_send_email_routes_to_provider_with_config_defaults(self, service, config_service, provider):
        config = {"provider": provider, "settings": {"from_email": "cfg@example.com", "from_name": "Cfg"}}
        config_service.get_active_config_data.return_value = config
        sender = Mock(return_value={"success": True, "provider": provider})
        setattr(service, f"_send_via_{provider}", sender)

        result = await service.send_email("to@example.com", "S", "<p/>", text_content="t", tenant_id=None)

        assert result == {"success": True, "provider": provider}
        sender.assert_called_once_with(
            to_email="to@example.com",
            subject="S",
            html_content="<p/>",
            text_content="t",
            from_email="cfg@example.com",
            from_name="Cfg",
            config=config,
        )
        config_service.get_active_config_data.assert_awaited_once_with(
            tenant_id=None, integration_type="email", provider=None
        )

    async def test_explicit_sender_overrides_config_and_attachments_go_to_smtp(self, service, config_service):
        config = {"from_email": "cfg@example.com", "from_name": "Cfg"}
        config_service.get_active_config_data.return_value = config
        service._send_via_smtp = Mock(return_value={"success": True})
        attachments = [{"filename": "a.txt", "content": b"x"}]

        await service.send_email(
            "to@example.com", "S", "<p/>", from_email="me@example.com", from_name="Me", attachments=attachments
        )

        kwargs = service._send_via_smtp.call_args.kwargs
        assert (kwargs["from_email"], kwargs["from_name"]) == ("me@example.com", "Me")
        assert kwargs["attachments"] is attachments


class TestMailgun:
    CONFIG = {"credentials": {"api_key": "key"}, "settings": {"domain": "mg.example.com", "reply_to": "r@example.com"}}

    def test_requests_unavailable(self, service, monkeypatch):
        monkeypatch.setattr(es, "REQUESTS_AVAILABLE", False)
        result = service._send_via_mailgun(**ARGS, config=self.CONFIG)
        assert result["success"] is False
        assert "requests library is not installed" in result["message"]

    def test_missing_api_key(self, service):
        result = service._send_via_mailgun(**ARGS, config={})
        assert result == {
            "success": False,
            "message": "Mailgun API key is not configured in credentials.api_key",
            "provider": "mailgun",
        }

    def test_missing_domain(self, service):
        result = service._send_via_mailgun(**ARGS, config={"credentials": {"api_key": "k"}})
        assert result["success"] is False
        assert "Mailgun domain is not configured" in result["message"]

    def test_success(self, service):
        with patch(POST, return_value=_response(200, {"id": "m1"})) as post:
            result = service._send_via_mailgun(**ARGS, config=self.CONFIG)

        assert result == {
            "success": True,
            "message": "Email sent successfully via Mailgun",
            "message_id": "m1",
            "provider": "mailgun",
            "status_code": 200,
        }
        post.assert_called_once_with(
            "https://api.mailgun.net/v3/mg.example.com/messages",
            auth=("api", "key"),
            data={
                "from": "Sender <from@example.com>",
                "to": "to@example.com",
                "subject": "Subject",
                "html": "<p>Hi</p>",
                "text": "Hi",
                "h:Reply-To": "r@example.com",
            },
            timeout=30,
        )

    def test_minimal_payload(self, service):
        args = {**ARGS, "text_content": None, "from_name": None}
        with patch(POST, return_value=_response(201, {"id": "m2"})) as post:
            service._send_via_mailgun(**args, config={"credentials": {"api_key": "k", "domain": "d.example.com"}})
        assert post.call_args.kwargs["data"] == {
            "from": "from@example.com",
            "to": "to@example.com",
            "subject": "Subject",
            "html": "<p>Hi</p>",
        }

    def test_api_error(self, service):
        with patch(POST, return_value=_response(403, text="")):
            result = service._send_via_mailgun(**ARGS, config=self.CONFIG)
        assert result == {
            "success": False,
            "message": "Mailgun API error: HTTP 403",
            "status_code": 403,
            "provider": "mailgun",
        }

    def test_request_exception_and_unexpected_exception(self, service):
        with patch(POST, side_effect=requests.exceptions.ConnectionError("down")):
            result = service._send_via_mailgun(**ARGS, config=self.CONFIG)
        assert result["message"] == "Mailgun API request failed: down"

        with patch(POST, side_effect=RuntimeError("weird")):
            result = service._send_via_mailgun(**ARGS, config=self.CONFIG)
        assert result["message"] == "Mailgun send failed: weird"


class TestBrevo:
    CONFIG = {"credentials": {"api_key": "key"}, "settings": {"reply_to": "r@example.com"}}

    def test_requests_unavailable(self, service, monkeypatch):
        monkeypatch.setattr(es, "REQUESTS_AVAILABLE", False)
        result = service._send_via_brevo(**ARGS, config=self.CONFIG)
        assert result == {"success": False, "message": "requests library is not installed", "provider": "brevo"}

    def test_missing_api_key_and_sender(self, service):
        assert service._send_via_brevo(**ARGS, config={})["message"] == "Brevo API key is not configured"
        args = {**ARGS, "from_email": None}
        assert service._send_via_brevo(**args, config=self.CONFIG)["message"] == "Sender email is not configured"

    def test_success(self, service):
        with patch(POST, return_value=_response(201, {"messageId": "b1"})) as post:
            result = service._send_via_brevo(**ARGS, config=self.CONFIG)

        assert result == {
            "success": True,
            "message": "Email sent successfully",
            "message_id": "b1",
            "provider": "brevo",
        }
        assert post.call_args.kwargs["headers"]["api-key"] == "key"
        assert post.call_args.kwargs["json"] == {
            "sender": {"email": "from@example.com", "name": "Sender"},
            "to": [{"email": "to@example.com"}],
            "subject": "Subject",
            "htmlContent": "<p>Hi</p>",
            "textContent": "Hi",
            "replyTo": {"email": "r@example.com"},
        }

    def test_sender_falls_back_to_settings_without_name(self, service):
        args = {**ARGS, "from_email": None, "from_name": None, "text_content": None}
        config = {"credentials": {"api_key": "key"}, "settings": {"from_email": "cfg@example.com"}}
        with patch(POST, return_value=_response(200, {"messageId": "b2"})) as post:
            service._send_via_brevo(**args, config=config)
        assert post.call_args.kwargs["json"] == {
            "sender": {"email": "cfg@example.com"},
            "to": [{"email": "to@example.com"}],
            "subject": "Subject",
            "htmlContent": "<p>Hi</p>",
        }

    def test_errors(self, service):
        with patch(POST, return_value=_response(400, text="bad")):
            assert service._send_via_brevo(**ARGS, config=self.CONFIG)["message"] == "Brevo API error: bad"
        with patch(POST, side_effect=requests.exceptions.Timeout("slow")):
            assert service._send_via_brevo(**ARGS, config=self.CONFIG)["message"] == "Brevo API request failed: slow"
        with patch(POST, side_effect=RuntimeError("weird")):
            assert service._send_via_brevo(**ARGS, config=self.CONFIG)["message"] == "Brevo send failed: weird"


class TestResend:
    def test_missing_api_key(self, service):
        result = service._send_via_resend(**ARGS, config={})
        assert result == {"success": False, "message": "Resend api_key is required", "provider": "resend"}

    def test_success_with_nested_credentials(self, service):
        with patch(POST, return_value=_response(200, {"id": "r1"})) as post:
            result = service._send_via_resend(**ARGS, config={"credentials": {"api_key": "rk"}})

        assert result == {
            "success": True,
            "message": "Email sent successfully",
            "provider": "resend",
            "message_id": "r1",
        }
        assert post.call_args.args == ("https://api.resend.com/emails",)
        assert post.call_args.kwargs["headers"]["Authorization"] == "Bearer rk"
        assert post.call_args.kwargs["json"] == {
            "from": "Sender <from@example.com>",
            "to": ["to@example.com"],
            "subject": "Subject",
            "html": "<p>Hi</p>",
            "text": "Hi",
        }

    def test_no_name_no_text(self, service):
        args = {**ARGS, "from_name": None, "text_content": None}
        with patch(POST, return_value=_response(201, {"id": "r2"})) as post:
            service._send_via_resend(**args, config={"api_key": "rk"})
        assert post.call_args.kwargs["json"]["from"] == "from@example.com"
        assert "text" not in post.call_args.kwargs["json"]

    def test_errors(self, service):
        with patch(POST, return_value=_response(422, text="")):
            assert service._send_via_resend(**ARGS, config={"api_key": "k"})["message"] == (
                "Resend API error: HTTP 422"
            )
        with patch(POST, side_effect=RuntimeError("weird")):
            assert service._send_via_resend(**ARGS, config={"api_key": "k"})["message"] == ("Resend send failed: weird")


class TestMailtrap:
    def test_missing_token(self, service):
        result = service._send_via_mailtrap(**ARGS, config={})
        assert result == {"success": False, "message": "Mailtrap api_token is required", "provider": "mailtrap"}

    def test_success(self, service):
        with patch(POST, return_value=_response(200)) as post:
            result = service._send_via_mailtrap(**ARGS, config={"credentials": {"api_token": "mt"}})

        assert result == {"success": True, "message": "Email sent successfully", "provider": "mailtrap"}
        assert post.call_args.kwargs["headers"]["Authorization"] == "Bearer mt"
        assert post.call_args.kwargs["json"] == {
            "from": {"email": "from@example.com", "name": "Sender"},
            "to": [{"email": "to@example.com"}],
            "subject": "Subject",
            "html": "<p>Hi</p>",
            "text": "Hi",
        }

    def test_default_sender(self, service):
        args = {**ARGS, "from_email": None, "from_name": None, "text_content": None}
        with patch(POST, return_value=_response(200)) as post:
            service._send_via_mailtrap(**args, config={"api_token": "mt"})
        assert post.call_args.kwargs["json"]["from"] == {"email": "hello@demomailtrap.co", "name": "Newsletter Agent"}

    def test_errors(self, service):
        with patch(POST, return_value=_response(500, text="oops")):
            assert service._send_via_mailtrap(**ARGS, config={"api_token": "mt"})["message"] == (
                "Mailtrap API error: oops"
            )
        with patch(POST, side_effect=RuntimeError("weird")):
            assert service._send_via_mailtrap(**ARGS, config={"api_token": "mt"})["message"] == (
                "Mailtrap send failed: weird"
            )


class TestSmtp:
    CONFIG = {"smtp_host": "smtp.example.com", "smtp_port": 587, "smtp_username": "u", "smtp_password": "p"}

    def test_attachments_build_mixed_message(self, service):
        attachments = [
            {"filename": "pic.png", "content": b"\x89PNG\r\n\x1a\n", "content_type": "image/png"},
            {"filename": "doc.pdf", "content": b"%PDF", "content_type": "application/pdf"},
            {"content": b"raw"},
        ]
        with patch(SMTP) as smtp:
            result = service._send_via_smtp(**ARGS, config=self.CONFIG, attachments=attachments)

        assert result == {"success": True, "message": "Email sent successfully via SMTP", "provider": "smtp"}
        server = smtp.return_value
        server.starttls.assert_called_once()
        server.login.assert_called_once_with("u", "p")
        from_addr, to_addr, raw = server.sendmail.call_args.args
        assert (from_addr, to_addr) == ("from@example.com", "to@example.com")
        message = message_from_string(raw)
        assert message.get_content_type() == "multipart/mixed"
        assert message["From"] == "Sender <from@example.com>"
        parts = message.get_payload()
        assert parts[0].get_content_type() == "multipart/alternative"
        assert [p.get_content_type() for p in parts[0].get_payload()] == ["text/plain", "text/html"]
        assert [p.get_filename() for p in parts[1:]] == ["pic.png", "doc.pdf", "attachment"]
        assert [p.get_content_type() for p in parts[1:]] == ["image/png", "application/octet-stream"] * 1 + [
            "application/octet-stream"
        ]
        server.quit.assert_called_once()

    def test_attachments_without_text_part(self, service):
        args = {**ARGS, "text_content": None}
        with patch(SMTP) as smtp:
            service._send_via_smtp(**args, config=self.CONFIG, attachments=[{"content": b"x"}])
        message = message_from_string(smtp.return_value.sendmail.call_args.args[2])
        assert [p.get_content_type() for p in message.get_payload()[0].get_payload()] == ["text/html"]

    def test_missing_host(self, service):
        result = service._send_via_smtp(**ARGS, config={"smtp_username": "u", "smtp_password": "p"})
        assert result == {"success": False, "message": "SMTP configuration is incomplete"}

    def test_plain_connection_without_auth(self, service):
        config = {"settings": {"host": "relay.local", "port": 25, "use_tls": False, "require_auth": False}}
        with patch(SMTP) as smtp, patch(SMTP_SSL) as smtp_ssl:
            result = service._send_via_smtp(**ARGS, config=config)

        assert result["success"] is True
        smtp.assert_called_once_with("relay.local", 25, timeout=60)
        smtp_ssl.assert_not_called()
        server = smtp.return_value
        server.starttls.assert_not_called()
        server.login.assert_not_called()
        server.sendmail.assert_called_once()

    def test_connection_error_closes_server_and_reports_failure(self, service):
        with patch(SMTP) as smtp:
            server = smtp.return_value
            server.starttls.side_effect = OSError("network unreachable")
            server.quit.side_effect = RuntimeError("already closed")
            result = service._send_via_smtp(**ARGS, config=self.CONFIG)

        assert result == {"success": False, "message": "SMTP send failed: network unreachable", "provider": "smtp"}
        server.quit.assert_called_once()
        server.sendmail.assert_not_called()

    def test_unexpected_send_error_closes_server_and_reports_failure(self, service):
        with patch(SMTP) as smtp:
            server = smtp.return_value
            server.sendmail.side_effect = ValueError("bad message")
            server.quit.side_effect = RuntimeError("already closed")
            result = service._send_via_smtp(**ARGS, config=self.CONFIG)

        assert result == {"success": False, "message": "SMTP send failed: bad message", "provider": "smtp"}
        server.login.assert_called_once_with("u", "p")
        server.quit.assert_called_once()


class TestTemplateEmails:
    async def test_welcome_email(self, service):
        service.send_email = AsyncMock(return_value={"success": True})

        result = await service.send_welcome_email("to@example.com", user_name="Ada Lovelace", base_url="https://app.x")

        assert result == {"success": True}
        kwargs = service.send_email.await_args.kwargs
        assert kwargs["to_email"] == "to@example.com"
        assert kwargs["subject"].startswith("Welcome to Synkora AI")
        assert "https://app.x/dashboard" in kwargs["html_content"]
        assert "WELCOME, ADA!" in kwargs["text_content"]
        assert kwargs["tenant_id"] is None

    async def test_welcome_email_without_name(self, service):
        service.send_email = AsyncMock(return_value={"success": True})
        await service.send_welcome_email("to@example.com")
        assert "WELCOME, THERE!" in service.send_email.await_args.kwargs["text_content"]

    async def test_team_invitation_email(self, service):
        service.send_email = AsyncMock(return_value={"success": True})

        await service.send_team_invitation_email(
            "to@example.com",
            "tok123",
            inviter_name="Grace",
            team_name="Compilers",
            role="admin",
            base_url="https://a.x",
        )

        kwargs = service.send_email.await_args.kwargs
        assert kwargs["subject"] == "You're invited to join Compilers on Synkora"
        assert "https://a.x/accept-invite?token=tok123" in kwargs["html_content"]
        assert "Role: Admin" in kwargs["text_content"]
        assert "Invited by: Grace" in kwargs["text_content"]


class TestConnectionChecks:
    async def _run(self, service, config_service, config):
        config_service.get_active_config_data.return_value = config
        return await service.test_connection()

    async def test_brevo_missing_key(self, service, config_service):
        result = await self._run(service, config_service, {"provider": "brevo"})
        assert result == {"success": False, "message": "Brevo API key is missing", "provider": "brevo"}

    async def test_brevo_requests_unavailable(self, service, config_service, monkeypatch):
        monkeypatch.setattr(es, "REQUESTS_AVAILABLE", False)
        result = await self._run(service, config_service, {"provider": "brevo", "credentials": {"api_key": "k"}})
        assert result == {"success": False, "message": "requests library is not installed", "provider": "brevo"}

    @pytest.mark.parametrize(
        ("status", "success", "message"),
        [
            (200, True, "Brevo connection successful. Account: owner@example.com"),
            (401, False, "Brevo authentication failed — check your API key"),
            (500, False, "Brevo connection test failed: HTTP 500"),
        ],
    )
    async def test_brevo_statuses(self, service, config_service, status, success, message):
        config = {"provider": "brevo", "credentials": {"api_key": "k"}}
        with patch(GET, return_value=_response(status, {"email": "owner@example.com"})) as get:
            result = await self._run(service, config_service, config)
        assert result == {"success": success, "message": message, "provider": "brevo"}
        get.assert_called_once_with("https://api.brevo.com/v3/account", headers={"api-key": "k"}, timeout=10)

    async def test_brevo_request_exception(self, service, config_service):
        config = {"provider": "brevo", "credentials": {"api_key": "k"}}
        with patch(GET, side_effect=requests.exceptions.ConnectionError("down")):
            result = await self._run(service, config_service, config)
        assert result == {"success": False, "message": "Brevo connection test failed: down", "provider": "brevo"}

    async def test_mailgun_missing_key_and_domain(self, service, config_service):
        result = await self._run(service, config_service, {"provider": "mailgun"})
        assert result["message"] == "Mailgun API key is missing"
        result = await self._run(service, config_service, {"provider": "mailgun", "credentials": {"api_key": "k"}})
        assert result["message"] == "Mailgun domain is missing"

    async def test_mailgun_requests_unavailable(self, service, config_service, monkeypatch):
        monkeypatch.setattr(es, "REQUESTS_AVAILABLE", False)
        config = {"provider": "mailgun", "credentials": {"api_key": "k", "domain": "d.example.com"}}
        result = await self._run(service, config_service, config)
        assert result == {"success": False, "message": "requests library is not installed", "provider": "mailgun"}

    @pytest.mark.parametrize(
        ("status", "success", "message"),
        [
            (200, True, "Mailgun configuration is valid"),
            (401, False, "Mailgun authentication failed - check your API key"),
            (404, False, "Mailgun domain not found: d.example.com"),
            (503, False, "Mailgun connection test failed: HTTP 503"),
        ],
    )
    async def test_mailgun_statuses(self, service, config_service, status, success, message):
        config = {"provider": "mailgun", "credentials": {"api_key": "k"}, "settings": {"domain": "d.example.com"}}
        with patch(GET, return_value=_response(status)) as get:
            result = await self._run(service, config_service, config)
        assert result == {"success": success, "message": message, "provider": "mailgun"}
        get.assert_called_once_with("https://api.mailgun.net/v3/domains/d.example.com", auth=("api", "k"), timeout=10)

    async def test_mailgun_exceptions(self, service, config_service):
        config = {"provider": "mailgun", "credentials": {"api_key": "k", "domain": "d.example.com"}}
        with patch(GET, side_effect=requests.exceptions.Timeout("slow")):
            result = await self._run(service, config_service, config)
        assert result["message"] == "Mailgun connection test failed: slow"
        with patch(GET, side_effect=RuntimeError("weird")):
            result = await self._run(service, config_service, config)
        assert result["message"] == "Mailgun connection test error: weird"

    async def test_smtp_plain_connection(self, service, config_service):
        config = {
            "provider": "smtp",
            "settings": {"host": "relay.local", "port": 25, "use_tls": False},
            "credentials": {"username": "u", "password": "p"},
        }
        with patch(SMTP) as smtp, patch(SMTP_SSL) as smtp_ssl:
            result = await self._run(service, config_service, config)

        assert result == {"success": True, "message": "SMTP connection successful", "provider": "smtp"}
        smtp.assert_called_once_with("relay.local", 25, timeout=10)
        smtp_ssl.assert_not_called()
        smtp.return_value.starttls.assert_not_called()
        smtp.return_value.login.assert_called_once_with("u", "p")
        smtp.return_value.quit.assert_called_once()
