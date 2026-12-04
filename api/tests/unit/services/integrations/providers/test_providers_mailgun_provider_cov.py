"""Extra unit tests for MailgunProvider edge branches."""

from unittest.mock import Mock, patch

from src.services.integrations.providers.mailgun_provider import MailgunProvider

POST = "src.services.integrations.providers.mailgun_provider.requests.post"
GET = "src.services.integrations.providers.mailgun_provider.requests.get"
CONFIG = {"api_key": "k", "domain": "mg.example.com", "from_email": "noreply@example.com"}


def test_send_email_without_sender_name_uses_bare_address():
    response = Mock(status_code=200)
    response.json.return_value = {"id": "m1"}
    with patch(POST, return_value=response) as post:
        result = MailgunProvider(CONFIG).send_email("to@x.y", "S", "<p/>")

    assert result["success"] is True
    assert post.call_args.kwargs["data"]["from"] == "noreply@example.com"
    assert "h:Reply-To" not in post.call_args.kwargs["data"]


def test_send_email_unexpected_exception():
    with patch(POST, side_effect=RuntimeError("weird")):
        result = MailgunProvider(CONFIG).send_email("to@x.y", "S", "<p/>")
    assert result == {"success": False, "message": "Failed to send email: weird", "provider": "mailgun"}


def test_connection_other_status_reports_body_or_status_code():
    with patch(GET, return_value=Mock(status_code=500, text="")):
        result = MailgunProvider(CONFIG).test_connection()
    assert result == {"success": False, "message": "Connection test failed: HTTP 500"}

    with patch(GET, return_value=Mock(status_code=429, text="slow down")):
        result = MailgunProvider(CONFIG).test_connection()
    assert result == {"success": False, "message": "Connection test failed: slow down"}


def test_connection_unexpected_exception():
    with patch(GET, side_effect=RuntimeError("weird")):
        result = MailgunProvider(CONFIG).test_connection()
    assert result == {"success": False, "message": "Connection test error: weird"}
