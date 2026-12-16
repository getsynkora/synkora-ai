"""Unit tests for the email template apply helpers."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from src.models.email_template import EmailTemplateType
from src.services.email.email_template_apply_service import (
    apply_template_to_html,
    get_newsletter_template_name,
    resolve_agent_email_template,
)


def _result(value):
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    return res


def _agent_row(template_id, tenant_id=None):
    """Result of the agent lookup: (email_template_id, tenant_id), or no row."""
    res = MagicMock()
    res.first.return_value = None if template_id is None else (template_id, tenant_id or uuid4())
    return res


class TestResolveAgentEmailTemplate:
    async def test_agent_without_template(self):
        db = AsyncMock()
        db.execute.return_value = _agent_row(None)
        assert await resolve_agent_email_template(uuid4(), db) is None
        assert db.execute.await_count == 1

    async def test_template_inactive_or_missing(self):
        db = AsyncMock()
        db.execute.side_effect = [_agent_row(uuid4()), _result(None)]
        assert await resolve_agent_email_template(uuid4(), db) is None

    async def test_returns_lightweight_dict(self):
        template_id = uuid4()
        tmpl = SimpleNamespace(
            id=template_id,
            template_type=EmailTemplateType.BUILTIN,
            builtin_name="minimal",
            html_content=None,
            external_provider=None,
            external_template_id=None,
            external_config=None,
        )
        db = AsyncMock()
        db.execute.side_effect = [_agent_row(template_id), _result(tmpl)]

        resolved = await resolve_agent_email_template(uuid4(), db)

        assert resolved == {
            "id": str(template_id),
            "type": EmailTemplateType.BUILTIN,
            "builtin_name": "minimal",
            "html_content": None,
            "external_provider": None,
            "external_template_id": None,
            "external_config": {},
        }


class TestApplyTemplateToHtml:
    async def test_builtin_renders_via_service(self):
        tenant_id = uuid4()
        with patch("src.services.email.email_template_service.EmailTemplateService") as svc_cls:
            svc_cls.return_value.wrap_content_for_builtin = AsyncMock(return_value="<wrapped/>")
            html, applied = await apply_template_to_html(
                "<p>b</p>", {"type": EmailTemplateType.BUILTIN}, db=None, tenant_id=tenant_id, subject="S"
            )

        assert (html, applied) == ("<wrapped/>", True)
        svc_cls.return_value.wrap_content_for_builtin.assert_awaited_once_with(
            builtin_name="editorial", content="<p>b</p>", subject="S", tenant_id=tenant_id
        )

    async def test_builtin_failure_returns_original(self):
        with patch("src.services.email.email_template_service.EmailTemplateService") as svc_cls:
            svc_cls.return_value.wrap_content_for_builtin = AsyncMock(side_effect=RuntimeError("boom"))
            result = await apply_template_to_html(
                "<p>b</p>", {"type": EmailTemplateType.BUILTIN, "builtin_name": "minimal"}
            )
        assert result == ("<p>b</p>", False)

    async def test_custom_html_renders_body(self):
        template = {"type": EmailTemplateType.CUSTOM_HTML, "html_content": "<div>{{ body }}|{{ content }}</div>"}
        html, applied = await apply_template_to_html("<b>x</b>", template)
        assert applied is True
        assert html == "<div><b>x</b>|<b>x</b></div>"

    async def test_custom_html_without_content_is_noop(self):
        template = {"type": EmailTemplateType.CUSTOM_HTML, "html_content": ""}
        assert await apply_template_to_html("<b>x</b>", template) == ("<b>x</b>", False)

    async def test_custom_html_render_error_returns_original(self):
        template = {"type": EmailTemplateType.CUSTOM_HTML, "html_content": "{% if %}"}
        assert await apply_template_to_html("<b>x</b>", template) == ("<b>x</b>", False)

    async def test_third_party_is_noop(self):
        assert await apply_template_to_html("<b>x</b>", {"type": EmailTemplateType.SENDGRID}) == ("<b>x</b>", False)


class TestGetNewsletterTemplateName:
    def test_none_template(self):
        assert get_newsletter_template_name(None) is None

    def test_builtin_name_or_default(self):
        assert get_newsletter_template_name({"type": EmailTemplateType.BUILTIN, "builtin_name": "minimal"}) == "minimal"
        assert get_newsletter_template_name({"type": EmailTemplateType.BUILTIN}) == "editorial"

    def test_custom_html_signal(self):
        assert get_newsletter_template_name({"type": EmailTemplateType.CUSTOM_HTML}) == "__custom__"

    def test_third_party_returns_none(self):
        assert get_newsletter_template_name({"type": EmailTemplateType.BREVO}) is None
