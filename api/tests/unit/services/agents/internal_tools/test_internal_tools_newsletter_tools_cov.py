"""Coverage tests for newsletter_tools.py."""

import base64
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.services.agents.internal_tools import newsletter_tools as mod

TENANT = str(uuid.uuid4())


@pytest.fixture
def env(monkeypatch):
    """Patch every external collaborator of internal_render_newsletter."""
    service = MagicMock()
    service.render.side_effect = lambda data, width=680, **kw: f"<html w={width}>"
    monkeypatch.setattr(
        "src.services.newsletter.render_service.NewsletterRenderService", MagicMock(return_value=service)
    )

    scraper = MagicMock()
    scraper.browser_render_html = AsyncMock(return_value={})
    scraper.browser_pdf = AsyncMock(return_value={"pdf_base64": base64.b64encode(b"PDF").decode()})
    scraper.browser_screenshot = AsyncMock(return_value={"image_base64": base64.b64encode(b"IMG").decode()})
    scraper.browser_close_session = AsyncMock(return_value=None)
    monkeypatch.setattr("src.core.scraper_client.ScraperServiceClient", MagicMock(return_value=scraper))

    s3 = MagicMock()
    s3.download_file.return_value = b"<custom/>"
    monkeypatch.setattr("src.services.storage.s3_storage.get_s3_storage", lambda: s3)

    redis = MagicMock()
    redis.set = AsyncMock(return_value=True)
    monkeypatch.setattr("src.config.redis.get_redis_async", lambda: redis)

    fetch = AsyncMock(return_value=SimpleNamespace(text=""))
    monkeypatch.setattr("src.services.security.public_http.fetch_public_url", fetch)

    resolve = AsyncMock(return_value=None)
    tpl_name = MagicMock(return_value=None)
    monkeypatch.setattr("src.services.email.email_template_apply_service.resolve_agent_email_template", resolve)
    monkeypatch.setattr("src.services.email.email_template_apply_service.get_newsletter_template_name", tpl_name)

    return SimpleNamespace(
        service=service, scraper=scraper, s3=s3, redis=redis, fetch=fetch, resolve=resolve, tpl_name=tpl_name
    )


def _render_kwargs(env, call_index=0):
    return env.service.render.call_args_list[call_index].kwargs


class TestValidation:
    async def test_too_large(self):
        result = await mod.internal_render_newsletter("x" * (mod._MAX_JSON_BYTES + 1))
        assert result == {"success": False, "error": "newsletter_json too large (max 512 KB)"}

    async def test_invalid_json(self):
        result = await mod.internal_render_newsletter("{not json")
        assert result["success"] is False
        assert result["error"].startswith("Invalid JSON:")


class TestRender:
    async def test_happy_path_stores_in_redis(self, env):
        data = {"date": "2025-01-02"}
        result = await mod.internal_render_newsletter(
            json.dumps(data), edition=7, template="minimal", config={"tenant_id": TENANT}
        )
        assert result["success"] is True
        assert result["subject"] == "The Signal — AI & Platform Brief · 2025-01-02"
        assert result["body"].startswith(f"email_body:{TENANT}:")
        file_id = result["body"].rsplit(":", 1)[1]

        assert _render_kwargs(env, 0)["width"] == 1200
        assert _render_kwargs(env, 0)["edition"] == 7
        assert _render_kwargs(env, 0)["template"] == "minimal"
        assert _render_kwargs(env, 1)["width"] == 680
        assert _render_kwargs(env, 1)["pdf_url"] is None

        uploads = env.s3.upload_file.call_args_list
        assert uploads[0].kwargs == {
            "file_content": b"PDF",
            "key": f"newsletters/{TENANT}/2025-01-02/{file_id}.pdf",
            "content_type": "application/pdf",
        }
        assert uploads[1].kwargs["key"] == f"newsletters/{TENANT}/2025-01-02/{file_id}_og.jpg"
        assert uploads[1].kwargs["file_content"] == b"IMG"
        env.scraper.browser_close_session.assert_awaited_once_with(session_id=f"newsletter_{file_id}")

        key, payload = env.redis.set.await_args.args
        assert key == result["body"]
        stored = json.loads(payload)
        assert stored["html"] == "<html w=680>"
        assert stored["pdf_s3_key"].endswith(".pdf")
        assert stored["image_s3_key"].endswith("_og.jpg")
        assert env.redis.set.await_args.kwargs == {"ex": 3600}

    async def test_non_uuid_tenant_returns_inline_html(self, env):
        result = await mod.internal_render_newsletter("{}", template="micromobility")
        assert result["success"] is True
        assert result["html"] == "<html w=680>"
        assert result["subject"] == "City Motion — Micromobility Brief · unknown"
        assert result["pdf_url"].startswith("newsletters/default/unknown/")
        assert result["image_url"].endswith("_og.jpg")
        env.redis.set.assert_not_awaited()

    async def test_redis_failure_returns_inline_html(self, env):
        env.redis.set.side_effect = ConnectionError("redis down")
        result = await mod.internal_render_newsletter("{}", template="minimal", config={"tenant_id": TENANT})
        assert result["success"] is True
        assert result["html"] == "<html w=680>"
        assert "body" not in result

    async def test_runtime_context_tenant_takes_precedence_dict(self, env):
        other = str(uuid.uuid4())
        result = await mod.internal_render_newsletter(
            "{}", template="minimal", config={"tenant_id": TENANT, "_runtime_context": {"tenant_id": other}}
        )
        assert result["body"].startswith(f"email_body:{other}:")

    async def test_scraper_failure_is_silent(self, env):
        env.scraper.browser_render_html.side_effect = RuntimeError("scraper down")
        result = await mod.internal_render_newsletter("{}", template="minimal", config={"tenant_id": TENANT})
        assert result["success"] is True
        env.s3.upload_file.assert_not_called()
        stored = json.loads(env.redis.set.await_args.args[1])
        assert stored["pdf_s3_key"] is None
        assert stored["image_s3_key"] is None

    async def test_no_pdf_or_image_and_close_error_ignored(self, env):
        env.scraper.browser_pdf.return_value = {}
        env.scraper.browser_screenshot.return_value = {}
        env.scraper.browser_close_session.side_effect = RuntimeError("already closed")
        result = await mod.internal_render_newsletter("{}", template="minimal", config={"tenant_id": TENANT})
        assert result["success"] is True
        env.s3.upload_file.assert_not_called()
        env.scraper.browser_close_session.assert_awaited_once()


class TestTemplateResolution:
    def _config(self):
        rc = SimpleNamespace(tenant_id=TENANT, agent_id=uuid.uuid4(), db_session=MagicMock())
        return {"tenant_id": "ignored", "_runtime_context": rc}, rc

    async def test_agent_assigned_builtin_template(self, env):
        config, rc = self._config()
        env.resolve.return_value = {"type": "builtin"}
        env.tpl_name.return_value = "micromobility"
        result = await mod.internal_render_newsletter("{}", config=config)
        assert _render_kwargs(env)["template"] == "micromobility"
        assert result["subject"].startswith("City Motion")
        assert result["body"].startswith(f"email_body:{TENANT}:")
        env.resolve.assert_awaited_once_with(rc.agent_id, rc.db_session)

    async def test_agent_assigned_custom_html(self, env):
        config, _ = self._config()
        env.resolve.return_value = {"html_content": "<mine/>"}
        env.tpl_name.return_value = "__custom__"
        await mod.internal_render_newsletter("{}", config=config)
        assert _render_kwargs(env)["template"] == "editorial"
        assert _render_kwargs(env)["custom_template_html"] == "<mine/>"
        assert env.resolve.await_count == 2

    async def test_custom_marker_without_html_keeps_editorial(self, env):
        config, _ = self._config()
        env.resolve.return_value = {"html_content": ""}
        env.tpl_name.return_value = "__custom__"
        await mod.internal_render_newsletter("{}", config=config)
        assert _render_kwargs(env)["template"] == "editorial"
        assert _render_kwargs(env)["custom_template_html"] is None

    async def test_resolution_error_falls_back_to_editorial(self, env):
        config, _ = self._config()
        env.resolve.side_effect = RuntimeError("db down")
        result = await mod.internal_render_newsletter("{}", config=config)
        assert result["success"] is True
        assert _render_kwargs(env)["template"] == "editorial"

    async def test_explicit_custom_marker_load_failure(self, env):
        config, _ = self._config()
        env.resolve.side_effect = RuntimeError("db down")
        await mod.internal_render_newsletter("{}", template="__custom__", config=config)
        assert _render_kwargs(env)["template"] == "editorial"
        assert _render_kwargs(env)["custom_template_html"] is None

    async def test_explicit_custom_marker_without_context(self, env):
        await mod.internal_render_newsletter("{}", template="__custom__")
        assert _render_kwargs(env)["template"] == "editorial"
        env.resolve.assert_not_awaited()

    async def test_s3_custom_template(self, env):
        await mod.internal_render_newsletter("{}", template="brand.html", config={"tenant_id": TENANT})
        env.s3.download_file.assert_called_once_with(f"newsletter-templates/{TENANT}/brand.html")
        assert _render_kwargs(env)["template"] == "brand.html"
        assert _render_kwargs(env)["custom_template_html"] == "<custom/>"

    async def test_s3_custom_template_by_listed_name(self, env):
        """The template list gives names without .html; the object is stored with it."""
        await mod.internal_render_newsletter("{}", template="brand", config={"tenant_id": TENANT})
        env.s3.download_file.assert_called_once_with(f"newsletter-templates/{TENANT}/brand.html")

    @pytest.mark.parametrize("name", ["../other-tenant/brand", "a/b", "brand.txt", "..", "x" * 65])
    async def test_template_name_cannot_leave_the_tenant_prefix(self, env, name):
        await mod.internal_render_newsletter("{}", template=name, config={"tenant_id": TENANT})
        env.s3.download_file.assert_not_called()
        assert _render_kwargs(env)["template"] == "editorial"

    async def test_s3_custom_template_missing(self, env):
        env.s3.download_file.side_effect = FileNotFoundError("nope")
        await mod.internal_render_newsletter("{}", template="brand.html", config={"tenant_id": TENANT})
        assert _render_kwargs(env)["template"] == "editorial"
        assert _render_kwargs(env)["custom_template_html"] is None


class TestImageEnrichment:
    async def test_og_images_and_youtube_thumbnails(self, env):
        pages = {
            "https://hn/top": '<meta property="og:image" content="https://img/top.png">',
            "https://hn/low": '<meta content="https://img/low.png" name="x" property="og:image">',
            "https://rss/1": "<html>no image</html>",
            "https://ph/1": '<meta property="og:image" content="https://img/ph.png">',
        }

        async def fake_fetch(url, **kwargs):
            if url == "https://ph/2":
                raise RuntimeError("blocked")
            return SimpleNamespace(text=pages[url])

        env.fetch.side_effect = fake_fetch
        data = {
            "date": "2025-02-03",
            "hackernews": [
                {"url": "https://hn/low", "score": 1},
                {"url": "https://hn/top", "score": 99},
                {"url": "https://hn/has", "score": 5, "image_url": "https://img/existing.png"},
            ],
            "rss_news": [{"url": "https://rss/1"}, {"url": "not-a-url"}],
            "producthunt": [{"url": "https://ph/1"}, {"url": "https://ph/2"}, {"name": "no url"}],
            "youtube": [
                {"url": "https://www.youtube.com/watch?v=abcdefghijk"},
                {"url": "https://youtu.be/ABCDEFGHIJK"},
                {"url": "https://example.com/video"},
                {"url": "https://youtu.be/zzzzzzzzzzz", "thumbnail_url": "keep"},
                {},
            ],
        }
        result = await mod.internal_render_newsletter(
            json.dumps(data), template="minimal", config={"tenant_id": TENANT}
        )
        assert result["success"] is True
        rendered = env.service.render.call_args_list[0].args[0]
        assert rendered["lead_image_url"] == "https://img/top.png"
        assert rendered["hackernews"][0]["image_url"] == "https://img/low.png"
        assert rendered["hackernews"][1]["image_url"] == "https://img/top.png"
        assert rendered["hackernews"][2]["image_url"] == "https://img/existing.png"
        assert "image_url" not in rendered["rss_news"][0]
        assert "image_url" not in rendered["rss_news"][1]
        assert rendered["producthunt"][0]["image_url"] == "https://img/ph.png"
        assert "image_url" not in rendered["producthunt"][1]
        yt = rendered["youtube"]
        assert yt[0]["thumbnail_url"] == "https://img.youtube.com/vi/abcdefghijk/mqdefault.jpg"
        assert yt[1]["thumbnail_url"] == "https://img.youtube.com/vi/ABCDEFGHIJK/mqdefault.jpg"
        assert yt[2]["thumbnail_url"] is None
        assert yt[3]["thumbnail_url"] == "keep"
        fetched = [c.args[0] for c in env.fetch.await_args_list]
        assert "https://hn/has" not in fetched
        assert "not-a-url" not in fetched

    async def test_lead_from_rss_and_existing_lead_image(self, env):
        data = {"lead_image_url": "https://img/lead.png", "rss_news": [{"url": "https://rss/1", "image_url": "x"}]}
        await mod.internal_render_newsletter(json.dumps(data), template="minimal", config={"tenant_id": TENANT})
        env.fetch.assert_not_awaited()
        assert env.service.render.call_args_list[0].args[0]["lead_image_url"] == "https://img/lead.png"
