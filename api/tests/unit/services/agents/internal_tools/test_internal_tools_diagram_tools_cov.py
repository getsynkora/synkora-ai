"""Coverage tests for src/services/agents/internal_tools/diagram_tools.py."""

import json
import sys
import types
from unittest.mock import AsyncMock, patch

from src.services.agents.internal_tools import diagram_tools
from src.services.agents.internal_tools.diagram_tools import (
    internal_generate_diagram,
    internal_generate_quick_diagram,
)

UPLOAD = "src.services.agents.internal_tools.storage_tools.internal_s3_upload_file"

SPEC = {
    "nodes": [
        {"id": "a", "label": "Agent", "kind": "hexagon"},
        {"id": "b", "label": "DB", "kind": "cylinder"},
    ],
    "arrows": [{"source": "a", "target": "b", "label": "writes", "flow": "write"}],
}


class TestGenerateDiagramValidation:
    async def test_spec_too_large(self):
        result = await internal_generate_diagram("x" * (100 * 1024 + 1))
        assert result == {"success": False, "error": "Spec too large (max 100KB)"}

    async def test_invalid_json(self):
        result = await internal_generate_diagram("{not json")
        assert result["success"] is False
        assert result["error"].startswith("Invalid JSON:")

    async def test_spec_must_be_object(self):
        result = await internal_generate_diagram("[1, 2]")
        assert result == {"success": False, "error": "Spec must be a JSON object"}


class TestGenerateDiagramRender:
    async def test_renders_svg_and_uses_uploaded_url(self):
        upload = AsyncMock(return_value={"success": True, "url": "https://cdn/x.svg"})
        with patch(UPLOAD, upload):
            result = await internal_generate_diagram(
                json.dumps(SPEC), title="My Arch", style=2, config={"tenant_id": "t1"}
            )

        assert result["success"] is True
        diagram = result["diagram"]
        assert diagram["title"] == "My Arch"
        assert diagram["style"] == 2
        assert diagram["diagram_type"] == "architecture"
        assert diagram["svg_url"] == "https://cdn/x.svg"
        assert diagram["png_url"] is None
        assert "<svg" in diagram["svg_content"]
        kwargs = upload.await_args.kwargs
        assert kwargs["content_type"] == "image/svg+xml"
        assert kwargs["file_path"].startswith("diagrams/t1/")
        assert kwargs["file_path"].endswith(".svg")

    async def test_falls_back_to_presigned_url_and_keeps_spec_title(self):
        spec = {**SPEC, "title": "From Spec", "diagram_type": "flowchart"}
        upload = AsyncMock(return_value={"success": True, "presigned_url": "https://signed/x.svg"})
        with patch(UPLOAD, upload):
            result = await internal_generate_diagram(json.dumps(spec), title="Ignored")

        assert result["diagram"]["title"] == "From Spec"
        assert result["diagram"]["diagram_type"] == "flowchart"
        assert result["diagram"]["svg_url"] == "https://signed/x.svg"
        # No config -> tenant falls back to "default"
        assert upload.await_args.kwargs["file_path"].startswith("diagrams/default/")

    async def test_upload_failure_is_non_fatal(self):
        with patch(UPLOAD, AsyncMock(side_effect=RuntimeError("no s3"))):
            result = await internal_generate_diagram(json.dumps(SPEC))

        assert result["success"] is True
        assert result["diagram"]["svg_url"] is None
        assert result["diagram"]["svg_content"]

    async def test_unsuccessful_upload_leaves_url_none(self):
        with patch(UPLOAD, AsyncMock(return_value={"success": False, "error": "denied"})):
            result = await internal_generate_diagram(json.dumps(SPEC))

        assert result["success"] is True
        assert result["diagram"]["svg_url"] is None

    async def test_large_svg_content_is_omitted(self):
        with (
            patch(UPLOAD, AsyncMock(return_value={"success": True, "url": "u"})),
            patch("src.services.diagrams.svg_renderer.DiagramRenderer") as renderer_cls,
        ):
            renderer_cls.return_value.render.return_value = "<svg>" + "x" * 60000 + "</svg>"
            result = await internal_generate_diagram(json.dumps(SPEC))

        assert result["success"] is True
        assert result["diagram"]["svg_content"] is None
        assert result["diagram"]["svg_url"] == "u"

    async def test_png_export_skipped_when_cairosvg_missing(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "cairosvg", None)  # forces ImportError
        with patch(UPLOAD, AsyncMock(return_value={"success": True, "url": "u"})):
            result = await internal_generate_diagram(json.dumps(SPEC), output_format="png", config={"tenant_id": "t"})

        assert result["success"] is True
        assert result["diagram"]["png_url"] is None

    async def test_png_export_uploads_png(self, monkeypatch):
        fake = types.ModuleType("cairosvg")
        fake.svg2png = lambda bytestring, output_width: b"PNGDATA"
        monkeypatch.setitem(sys.modules, "cairosvg", fake)
        upload = AsyncMock(side_effect=[{"success": True, "url": "u.svg"}, {"success": True, "url": "u.png"}])
        with patch(UPLOAD, upload):
            result = await internal_generate_diagram(json.dumps(SPEC), output_format="both", config={"tenant_id": "t"})

        assert result["diagram"]["svg_url"] == "u.svg"
        assert result["diagram"]["png_url"] == "u.png"
        png_kwargs = upload.await_args_list[1].kwargs
        assert png_kwargs["file_content"] == b"PNGDATA"
        assert png_kwargs["content_type"] == "image/png"
        assert png_kwargs["file_path"].endswith(".png")

    async def test_png_conversion_error_is_non_fatal(self, monkeypatch):
        fake = types.ModuleType("cairosvg")

        def _boom(bytestring, output_width):
            raise RuntimeError("cairo exploded")

        fake.svg2png = _boom
        monkeypatch.setitem(sys.modules, "cairosvg", fake)
        with patch(UPLOAD, AsyncMock(return_value={"success": True, "url": "u.svg"})):
            result = await internal_generate_diagram(json.dumps(SPEC), output_format="png", config={"tenant_id": "t"})

        assert result["success"] is True
        assert result["diagram"]["png_url"] is None

    async def test_value_error_reported_as_validation_error(self):
        with patch("src.services.diagrams.styles.get_style", side_effect=ValueError("bad style")):
            result = await internal_generate_diagram(json.dumps(SPEC), style=99)
        assert result == {"success": False, "error": "Validation error: bad style"}

    async def test_unexpected_error_reported_as_generation_failure(self):
        with patch("src.services.diagrams.layout.auto_layout", side_effect=RuntimeError("layout broke")):
            result = await internal_generate_diagram(json.dumps(SPEC))
        assert result == {"success": False, "error": "Generation failed: layout broke"}


class TestQuickDiagram:
    async def test_invalid_nodes_json(self):
        result = await internal_generate_quick_diagram("{bad", "[]")
        assert result["success"] is False
        assert result["error"].startswith("Invalid nodes JSON:")

    async def test_invalid_edges_json(self):
        result = await internal_generate_quick_diagram("[]", "{bad")
        assert result["success"] is False
        assert result["error"].startswith("Invalid edges JSON:")

    async def test_nodes_must_be_array(self):
        result = await internal_generate_quick_diagram("{}", "[]")
        assert result == {"success": False, "error": "Nodes must be a JSON array"}

    async def test_edges_must_be_array(self):
        result = await internal_generate_quick_diagram("[]", "{}")
        assert result == {"success": False, "error": "Edges must be a JSON array"}

    async def test_builds_spec_and_delegates(self):
        nodes = [{"id": "a", "label": "A", "kind": "hexagon", "group": "g"}, {"label": "no id"}, "skip-me"]
        edges = [{"from": "a", "to": "b", "label": "calls", "flow": "control"}, {"source": "b", "target": "a"}, 7]
        inner = AsyncMock(return_value={"success": True, "diagram": {}})
        with patch.object(diagram_tools, "internal_generate_diagram", inner):
            result = await internal_generate_quick_diagram(
                json.dumps(nodes), json.dumps(edges), title="T", diagram_type="sequence", style=3, config={"k": 1}
            )

        assert result == {"success": True, "diagram": {}}
        kwargs = inner.await_args.kwargs
        assert kwargs["title"] == "T"
        assert kwargs["style"] == 3
        assert kwargs["config"] == {"k": 1}
        spec = json.loads(kwargs["diagram_spec"])
        assert spec["template_type"] == "sequence"
        assert spec["nodes"] == [
            {"id": "a", "label": "A", "kind": "hexagon", "icon": "", "group": "g"},
            {"id": "node_1", "label": "no id", "kind": "rounded_rect", "icon": "", "group": None},
        ]
        assert spec["arrows"] == [
            {"source": "a", "target": "b", "label": "calls", "flow": "control"},
            {"source": "b", "target": "a", "label": "", "flow": "data"},
        ]

    async def test_unexpected_error(self):
        with patch.object(diagram_tools, "internal_generate_diagram", AsyncMock(side_effect=RuntimeError("down"))):
            result = await internal_generate_quick_diagram("[]", "[]")
        assert result == {"success": False, "error": "Generation failed: down"}
