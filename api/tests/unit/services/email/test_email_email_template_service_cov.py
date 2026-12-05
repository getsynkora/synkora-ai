"""Unit tests for EmailTemplateService (branding + wrapper rendering)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.services.email.email_template_service import EmailBranding, EmailTemplateService


def _db_with_settings(settings_row):
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = settings_row
    db.execute.return_value = result
    return db


class TestBrandingForBuiltin:
    def test_micromobility_overrides_branding(self):
        svc = EmailTemplateService()
        original = EmailBranding(platform_name="Acme", logo_url="http://logo", support_email="help@acme.io")

        branded = svc._branding_for_builtin("micromobility", original)

        assert branded.platform_name == "OTORIDE"
        assert branded.logo_url is None
        assert branded.support_email is None
        assert branded.primary_color == "#44b889"
        assert "OTORIDE" in branded.footer_text
        assert original.platform_name == "Acme"  # original untouched

    def test_other_builtins_keep_branding(self):
        svc = EmailTemplateService()
        original = EmailBranding(platform_name="Acme")
        assert svc._branding_for_builtin("editorial", original) is original


class TestGetBranding:
    async def test_defaults_without_db(self):
        branding = await EmailTemplateService().get_branding()
        assert branding == EmailBranding()

    async def test_loads_all_overrides_from_platform_settings(self):
        row = SimpleNamespace(
            platform_name="Acme",
            platform_logo_url="http://logo.png",
            support_email="help@acme.io",
            primary_color="#111111",
            secondary_color="#222222",
        )
        branding = await EmailTemplateService(_db_with_settings(row)).get_branding()

        assert branding.platform_name == "Acme"
        assert branding.logo_url == "http://logo.png"
        assert branding.support_email == "help@acme.io"
        assert branding.primary_color == "#111111"
        assert branding.secondary_color == "#222222"

    async def test_empty_settings_values_keep_defaults(self):
        row = SimpleNamespace(platform_name="", platform_logo_url=None, support_email=None)
        branding = await EmailTemplateService(_db_with_settings(row)).get_branding()
        assert branding == EmailBranding()

    async def test_no_settings_row_keeps_defaults(self):
        branding = await EmailTemplateService(_db_with_settings(None)).get_branding()
        assert branding == EmailBranding()

    async def test_db_error_falls_back_to_defaults(self):
        db = AsyncMock()
        db.execute.side_effect = RuntimeError("db down")
        branding = await EmailTemplateService(db).get_branding()
        assert branding == EmailBranding()


class TestWrapContent:
    async def test_default_branding_renders_text_logo_and_default_footer(self):
        html = await EmailTemplateService().wrap_content("<p>Hello body</p>", subject="Subject")

        assert html.startswith("<!DOCTYPE html>")
        assert "<p>Hello body</p>" in html
        assert "Platform Brief" in html
        assert "Sent by Synkora" in html
        assert "Contact Support" not in html

    async def test_custom_branding_renders_logo_footer_and_support_link(self):
        branding = EmailBranding(
            platform_name="Acme",
            logo_url="http://logo.png",
            support_email="help@acme.io",
            footer_text="Custom footer",
        )
        html = await EmailTemplateService().wrap_content("<p>Body</p>", branding=branding)

        assert '<img src="http://logo.png" alt="Acme"' in html
        assert "Platform Brief" not in html
        assert "Custom footer" in html
        assert "mailto:help@acme.io" in html


class TestWrapContentForBuiltin:
    async def test_renders_named_wrapper(self):
        svc = EmailTemplateService()
        html = await svc.wrap_content_for_builtin("minimal", "<p>Minimal body</p>", subject="Hi there")
        assert "<p>Minimal body</p>" in html

    async def test_unknown_wrapper_falls_back_to_editorial(self):
        svc = EmailTemplateService()
        branding = EmailBranding(platform_name="Acme")
        fallback = await svc.wrap_content_for_builtin("does-not-exist", "<p>X</p>", branding=branding)
        editorial = await svc.wrap_content_for_builtin("editorial", "<p>X</p>", branding=branding)
        assert fallback == editorial
        assert "<p>X</p>" in fallback

    async def test_micromobility_uses_override_branding(self):
        svc = EmailTemplateService()
        svc._wrapper_env = MagicMock()
        template = svc._wrapper_env.get_template.return_value
        template.render.return_value = "rendered"

        result = await svc.wrap_content_for_builtin("micromobility", "<p>X</p>", branding=EmailBranding())

        assert result == "rendered"
        svc._wrapper_env.get_template.assert_called_once_with("micromobility.html")
        kwargs = template.render.call_args.kwargs
        assert kwargs["platform_name"] == "OTORIDE"
        assert kwargs["subject"] == "OTORIDE"
        assert kwargs["logo_url"] == ""
        assert kwargs["support_email"] == ""
        assert kwargs["footer_text"] == "Delivered by OTORIDE shared mobility platform."
        assert kwargs["content"] == "<p>X</p>"


class TestCreateNotificationEmail:
    async def test_with_cta(self):
        html = await EmailTemplateService().create_notification_email(
            "Welcome aboard", "Glad you are here", cta_text="Open app", cta_url="https://app.example.com/go"
        )
        assert "Welcome aboard" in html
        assert "Glad you are here" in html
        assert 'href="https://app.example.com/go"' in html
        assert "Open app" in html

    @pytest.mark.parametrize(("cta_text", "cta_url"), [(None, None), ("Open", None), (None, "https://x.io")])
    async def test_without_complete_cta_has_no_button(self, cta_text, cta_url):
        html = await EmailTemplateService().create_notification_email(
            "Title", "Message", cta_text=cta_text, cta_url=cta_url, branding=EmailBranding(platform_name="Acme")
        )
        assert "Title" in html
        assert "Sent by Acme" in html
        assert 'target="_blank"' not in html
