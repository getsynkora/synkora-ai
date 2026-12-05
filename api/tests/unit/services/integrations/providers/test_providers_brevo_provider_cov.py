"""Unit tests for BrevoProvider (HTTP API mocked)."""

from unittest.mock import Mock, patch

import pytest
import requests

from src.services.integrations.providers.brevo_provider import BREVO_API_BASE, BrevoProvider

POST = "src.services.integrations.providers.brevo_provider.requests.post"
GET = "src.services.integrations.providers.brevo_provider.requests.get"


@pytest.fixture
def config():
    return {"api_key": "key-1", "from_email": "noreply@example.com", "from_name": "Sender", "reply_to": "r@example.com"}


def _response(status: int, payload: dict | None = None, text: str = ""):
    resp = Mock()
    resp.status_code = status
    resp.json.return_value = payload or {}
    resp.text = text
    return resp


class TestSendEmail:
    def test_missing_api_key(self):
        result = BrevoProvider({"from_email": "a@b.c"}).send_email("to@x.y", "s", "<p>h</p>")
        assert result == {"success": False, "message": "Brevo API key is not configured"}

    def test_missing_sender(self):
        result = BrevoProvider({"api_key": "k"}).send_email("to@x.y", "s", "<p>h</p>")
        assert result == {"success": False, "message": "Sender email is not configured"}

    def test_success_builds_full_payload(self, config):
        with patch(POST, return_value=_response(201, {"messageId": "m-1"})) as post:
            result = BrevoProvider(config).send_email("to@x.y", "Subj", "<p>h</p>", text_content="plain")

        assert result == {
            "success": True,
            "message": "Email sent successfully",
            "message_id": "m-1",
            "provider": "brevo",
        }
        post.assert_called_once_with(
            f"{BREVO_API_BASE}/smtp/email",
            headers={"api-key": "key-1", "Content-Type": "application/json"},
            json={
                "sender": {"email": "noreply@example.com", "name": "Sender"},
                "to": [{"email": "to@x.y"}],
                "subject": "Subj",
                "htmlContent": "<p>h</p>",
                "textContent": "plain",
                "replyTo": {"email": "r@example.com"},
            },
            timeout=30,
        )

    def test_minimal_payload_without_name_text_or_reply_to(self):
        with patch(POST, return_value=_response(200, {"messageId": "m-2"})) as post:
            result = BrevoProvider({"api_key": "k"}).send_email("to@x.y", "S", "<b/>", from_email="me@x.y")

        assert result["success"] is True
        assert post.call_args.kwargs["json"] == {
            "sender": {"email": "me@x.y"},
            "to": [{"email": "to@x.y"}],
            "subject": "S",
            "htmlContent": "<b/>",
        }

    def test_api_error_uses_body_or_status(self, config):
        with patch(POST, return_value=_response(400, text="bad request")):
            result = BrevoProvider(config).send_email("to@x.y", "s", "h")
        assert result == {"success": False, "message": "Brevo API error: bad request", "provider": "brevo"}

        with patch(POST, return_value=_response(500, text="")):
            result = BrevoProvider(config).send_email("to@x.y", "s", "h")
        assert result["message"] == "Brevo API error: HTTP 500"

    def test_request_exception(self, config):
        with patch(POST, side_effect=requests.exceptions.ConnectionError("down")):
            result = BrevoProvider(config).send_email("to@x.y", "s", "h")
        assert result == {"success": False, "message": "Brevo API request failed: down", "provider": "brevo"}

    def test_unexpected_exception(self, config):
        with patch(POST, side_effect=RuntimeError("weird")):
            result = BrevoProvider(config).send_email("to@x.y", "s", "h")
        assert result == {"success": False, "message": "Failed to send email: weird", "provider": "brevo"}


class TestConnection:
    def test_missing_api_key(self):
        assert BrevoProvider({}).test_connection() == {"success": False, "message": "Brevo API key is required"}

    def test_success(self, config):
        with patch(GET, return_value=_response(200, {"email": "owner@x.y"})) as get:
            result = BrevoProvider(config).test_connection()
        assert result == {"success": True, "message": "Connection successful. Account: owner@x.y"}
        get.assert_called_once_with(f"{BREVO_API_BASE}/account", headers={"api-key": "key-1"}, timeout=10)

    def test_unauthorized(self, config):
        with patch(GET, return_value=_response(401)):
            result = BrevoProvider(config).test_connection()
        assert result["success"] is False
        assert "Authentication failed" in result["message"]

    def test_other_status(self, config):
        with patch(GET, return_value=_response(503, text="")):
            result = BrevoProvider(config).test_connection()
        assert result == {"success": False, "message": "Connection test failed: HTTP 503"}

    def test_request_exception(self, config):
        with patch(GET, side_effect=requests.exceptions.Timeout("slow")):
            result = BrevoProvider(config).test_connection()
        assert result == {"success": False, "message": "Connection test failed: slow"}

    def test_unexpected_exception(self, config):
        with patch(GET, side_effect=RuntimeError("weird")):
            result = BrevoProvider(config).test_connection()
        assert result == {"success": False, "message": "Connection test error: weird"}
