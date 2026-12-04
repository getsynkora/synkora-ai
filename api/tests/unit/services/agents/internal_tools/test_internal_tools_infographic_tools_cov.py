"""Coverage tests for infographic internal tools."""

from __future__ import annotations

import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from src.services.agents.internal_tools import infographic_tools as it

MOD = "src.services.agents.internal_tools.infographic_tools"
RENDER = "src.services.diagrams.infographic_renderer.render_infographic"
S3 = "src.services.storage.s3_storage.get_s3_storage"


def _s3():
    s3 = MagicMock()
    s3.generate_presigned_url.side_effect = lambda key, expiration: f"https://s3/{key}"
    return s3


class TestNormalizeTheme:
    def test_default_and_aliases(self):
        assert it._normalize_infographic_theme(None) == "midnight"
        assert it._normalize_infographic_theme(" Dark ") == "midnight"
        assert it._normalize_infographic_theme("glass") == "aurora"
        assert it._normalize_infographic_theme("custom") == "custom"


class TestGenerateInfographic:
    async def test_spec_too_large(self):
        result = await it.internal_generate_infographic("x" * (it._MAX_SPEC_BYTES + 1))
        assert result == {"success": False, "error": "Spec too large (max 256 KB)"}

    async def test_invalid_json(self):
        result = await it.internal_generate_infographic("{not json")
        assert result["success"] is False
        assert result["error"].startswith("Invalid JSON spec")

    async def test_not_an_object(self):
        result = await it.internal_generate_infographic("[1, 2]")
        assert result == {"success": False, "error": "Spec must be a JSON object"}

    async def test_missing_title(self):
        result = await it.internal_generate_infographic('{"sections": []}')
        assert result == {"success": False, "error": "Spec must include a 'title' field"}

    async def test_render_failure(self):
        with patch(RENDER, side_effect=ValueError("bad section")):
            result = await it.internal_generate_infographic('{"title": "T"}')
        assert result == {"success": False, "error": "Render failed: bad section"}

    async def test_svg_success_with_upload(self):
        s3 = _s3()
        with patch(RENDER, return_value="<svg/>") as render, patch(S3, return_value=s3):
            result = await it.internal_generate_infographic(
                json.dumps({"title": "T", "theme": "daylight", "sections": []}), config={"tenant_id": "ten"}
            )
        render.assert_called_once()
        assert result["success"] is True
        assert result["title"] == "T"
        assert result["theme"] == "daylight"
        assert result["svg_content"] == "<svg/>"
        assert result["png_url"] is None
        assert result["svg_url"].startswith("https://s3/infographics/ten/")
        assert result["svg_url"].endswith(".svg")
        assert s3.upload_file.call_args.kwargs["content_type"] == "image/svg+xml"

    async def test_scorecard_sets_default_width(self):
        spec = {"title": "T", "sections": [{"type": "assessment_scorecard"}]}
        with patch(RENDER, return_value="<svg/>") as render, patch(S3, side_effect=RuntimeError("no s3")):
            result = await it.internal_generate_infographic(json.dumps(spec))
        assert render.call_args.args[0]["width"] == 820
        assert result["success"] is True
        assert result["svg_url"] is None
        assert result["theme"] == "midnight"

    async def test_classic_scorecard_keeps_width_unset(self):
        spec = {"title": "T", "sections": [{"type": "assessment_scorecard", "layout": "classic"}]}
        with patch(RENDER, return_value="<svg/>") as render, patch(S3, side_effect=RuntimeError("no s3")):
            await it.internal_generate_infographic(json.dumps(spec))
        assert "width" not in render.call_args.args[0]

    async def test_large_svg_not_inlined(self):
        with patch(RENDER, return_value="x" * 160_000), patch(S3, side_effect=RuntimeError("no s3")):
            result = await it.internal_generate_infographic('{"title": "T"}')
        assert result["svg_content"] is None

    async def test_png_export(self, monkeypatch):
        cairosvg = SimpleNamespace(svg2png=MagicMock(return_value=b"PNG"))
        monkeypatch.setitem(sys.modules, "cairosvg", cairosvg)
        s3 = _s3()
        with patch(RENDER, return_value="<svg/>"), patch(S3, return_value=s3):
            result = await it.internal_generate_infographic('{"title": "T", "width": 500}', output_format="png")
        cairosvg.svg2png.assert_called_once_with(bytestring=b"<svg/>", output_width=1000)
        assert result["png_url"].endswith(".png")
        assert result["png_url"] == result["svg_url"].replace(".svg", ".png")
        assert s3.upload_file.call_count == 2

    async def test_png_skipped_when_cairosvg_missing(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "cairosvg", None)
        with patch(RENDER, return_value="<svg/>"), patch(S3, return_value=_s3()):
            result = await it.internal_generate_infographic('{"title": "T"}', output_format="both")
        assert result["success"] is True
        assert result["png_url"] is None
        assert result["svg_url"] is not None

    async def test_png_conversion_error(self, monkeypatch):
        cairosvg = SimpleNamespace(svg2png=MagicMock(side_effect=RuntimeError("cairo")))
        monkeypatch.setitem(sys.modules, "cairosvg", cairosvg)
        with patch(RENDER, return_value="<svg/>"), patch(S3, return_value=_s3()):
            result = await it.internal_generate_infographic('{"title": "T"}', output_format="png")
        assert result["success"] is True
        assert result["png_url"] is None


class TestSlackInfographic:
    async def test_invalid_json_param(self):
        result = await it.internal_generate_slack_infographic("T", "today", "[", "Chart", "[]", "[]")
        assert result["success"] is False
        assert result["error"].startswith("Invalid JSON parameter")

    async def test_builds_spec_with_heatmap(self):
        inner = AsyncMock(return_value={"success": True})
        with patch(f"{MOD}.internal_generate_infographic", inner):
            result = await it.internal_generate_slack_infographic(
                "T",
                "Apr 16",
                '[{"label": "a", "value": 1}]',
                "Chart",
                '[{"label": "#eng", "value": 2}]',
                '[{"headline": "h"}]',
                theme="light",
                heatmap_data="[[1, 2]]",
                config={"tenant_id": "ten"},
            )
        assert result == {"success": True}
        kwargs = inner.await_args.kwargs
        assert kwargs["output_format"] == "both"
        assert kwargs["config"] == {"tenant_id": "ten"}
        spec = json.loads(kwargs["spec"])
        assert spec["theme"] == "daylight"
        assert [s["type"] for s in spec["sections"]] == [
            "kpi_row",
            "divider",
            "bar_chart",
            "divider",
            "stories",
            "divider",
            "heatmap",
        ]
        assert spec["sections"][-1]["data"] == [[1, 2]]
        assert spec["sections"][2]["title"] == "Chart"

    async def test_invalid_heatmap_is_skipped(self):
        inner = AsyncMock(return_value={"success": True})
        with patch(f"{MOD}.internal_generate_infographic", inner):
            await it.internal_generate_slack_infographic("T", "d", "[]", "C", "[]", "[]", heatmap_data="{bad")
        spec = json.loads(inner.await_args.kwargs["spec"])
        assert len(spec["sections"]) == 5
        assert spec["theme"] == "midnight"
