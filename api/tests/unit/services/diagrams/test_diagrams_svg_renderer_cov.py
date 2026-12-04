"""Unit tests for the deterministic SVG diagram renderer."""

import xml.etree.ElementTree as ET

import pytest

from src.services.diagrams.styles import DEFAULT_STYLE_ID, STYLES, get_style
from src.services.diagrams.svg_renderer import (
    MAX_ARROWS,
    MAX_CONTAINERS,
    MAX_NODES,
    DiagramRenderer,
    Point,
    Rect,
    _hex_to_rgb,
    _svg_line,
    _svg_path,
    _svg_rect,
    _svg_text,
    validate_spec,
)

SVG_NS = "{http://www.w3.org/2000/svg}"


def _parse(svg: str) -> ET.Element:
    """Parse the SVG and make sure it is a well-formed <svg> document."""
    root = ET.fromstring(svg)
    assert root.tag == f"{SVG_NS}svg"
    return root


def _texts(root: ET.Element) -> list[str]:
    return [el.text or "" for el in root.iter(f"{SVG_NS}text")]


# ---------------------------------------------------------------------------
# Geometry helpers
# ---------------------------------------------------------------------------


class TestRect:
    def test_center(self):
        r = Rect(10, 20, 100, 40)
        assert r.cx == 60
        assert r.cy == 40

    @pytest.mark.parametrize(
        ("side", "expected"),
        [
            ("top", Point(65, 20)),
            ("bottom", Point(65, 60)),
            ("left", Point(10, 45)),
            ("right", Point(110, 45)),
            ("unknown", Point(60, 40)),
        ],
    )
    def test_port(self, side, expected):
        assert Rect(10, 20, 100, 40).port(side, offset=5) == expected


# ---------------------------------------------------------------------------
# validate_spec
# ---------------------------------------------------------------------------


class TestValidateSpec:
    def test_non_dict(self):
        assert validate_spec([]) == ["Spec must be a dictionary"]

    def test_empty_architecture_spec_is_valid(self):
        assert validate_spec({}) == []

    def test_sequence_type_errors(self):
        errors = validate_spec({"template_type": "sequence", "participants": "x", "messages": "y"})
        assert errors == ["'participants' must be a list", "'messages' must be a list"]

    def test_sequence_limits(self):
        spec = {
            "template_type": "sequence",
            "participants": [{"id": str(i)} for i in range(21)],
            "messages": [{} for _ in range(101)],
        }
        assert validate_spec(spec) == ["Too many participants: 21 (max 20)", "Too many messages: 101 (max 100)"]

    def test_sequence_valid(self):
        assert validate_spec({"template_type": "sequence", "participants": [], "messages": []}) == []

    def test_comparison(self):
        assert validate_spec({"template_type": "comparison", "columns": 1, "rows": 2}) == [
            "'columns' must be a list",
            "'rows' must be a list",
        ]
        assert validate_spec({"template_type": "comparison"}) == []

    @pytest.mark.parametrize(
        ("template_type", "field"),
        [
            ("timeline", "tracks"),
            ("mind-map", "branches"),
            ("mind_map", "branches"),
            ("er-diagram", "entities"),
            ("er_diagram", "entities"),
            ("class-diagram", "classes"),
            ("class_diagram", "classes"),
            ("class", "classes"),
            ("use-case", "use_cases"),
            ("use_case", "use_cases"),
        ],
    )
    def test_dedicated_types(self, template_type, field):
        assert validate_spec({"template_type": template_type, field: "nope"}) == [f"'{field}' must be a list"]
        assert validate_spec({"template_type": template_type, field: []}) == []

    def test_non_list_collections(self):
        errors = validate_spec({"nodes": "a", "arrows": "b", "containers": "c"})
        assert errors == ["'nodes' must be a list", "'arrows' must be a list", "'containers' must be a list"]

    def test_too_many_items(self):
        spec = {
            "nodes": [{"id": f"n{i}"} for i in range(MAX_NODES + 1)],
            "arrows": [{} for _ in range(MAX_ARROWS + 1)],
            "containers": [{} for _ in range(MAX_CONTAINERS + 1)],
        }
        assert validate_spec(spec) == [
            f"Too many nodes: {MAX_NODES + 1} (max {MAX_NODES})",
            f"Too many arrows: {MAX_ARROWS + 1} (max {MAX_ARROWS})",
            f"Too many containers: {MAX_CONTAINERS + 1} (max {MAX_CONTAINERS})",
        ]

    def test_node_structure_errors(self):
        errors = validate_spec({"nodes": ["str", {}, {"id": "a"}, {"id": "a"}]})
        assert errors == ["Node 0 must be a dictionary", "Node 1 missing 'id'", "Duplicate node id: a"]

    def test_arrow_reference_errors(self):
        spec = {
            "nodes": [{"id": "a"}],
            "arrows": ["bad", {"source": "x", "target": "a"}, {"from": "a", "to": "y"}, {"from": "a", "to": "a"}],
        }
        assert validate_spec(spec) == [
            "Arrow 0 must be a dictionary",
            "Arrow 1 references unknown source: x",
            "Arrow 2 references unknown target: y",
        ]


# ---------------------------------------------------------------------------
# SVG primitive helpers
# ---------------------------------------------------------------------------


class TestSvgHelpers:
    def test_rect_minimal(self):
        assert _svg_rect(1, 2, 3, 4) == (
            '<rect x="1" y="2" width="3" height="4" fill="white" stroke="#e5e7eb" stroke-width="1.5"/>'
        )

    def test_rect_all_options(self):
        out = _svg_rect(1, 2, 3, 4, rx=5, fill="red", stroke="blue", opacity=0.5, filter_id="shadow", css_class="n")
        assert ' rx="5"' in out
        assert ' opacity="0.5"' in out
        assert ' filter="url(#shadow)"' in out
        assert ' class="n"' in out
        assert out.endswith("/>")

    def test_text_escapes_content(self):
        out = _svg_text(5, 6, "a < b & c", font_size=10, anchor="start")
        assert ">a &lt; b &amp; c</text>" in out
        assert 'text-anchor="start"' in out
        assert 'x="5" y="6" font-size="10"' in out

    def test_line(self):
        assert _svg_line(0, 1, 2, 3) == '<line x1="0" y1="1" x2="2" y2="3" stroke="#9ca3af" stroke-width="1.5"/>'
        out = _svg_line(0, 1, 2, 3, marker_end="m", dash="4,2")
        assert ' marker-end="url(#m)"' in out
        assert ' stroke-dasharray="4,2"' in out

    def test_path(self):
        assert _svg_path("M0,0") == '<path d="M0,0" stroke="#9ca3af" stroke-width="1.5" fill="none"/>'
        out = _svg_path("M0,0", marker_end="m", dash="4,2")
        assert ' marker-end="url(#m)"' in out
        assert ' stroke-dasharray="4,2"' in out

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("#FF0080", (255, 0, 128)),
            ("0a0b0c", (10, 11, 12)),
            ("#fff", (255, 255, 255)),
            ("#zzzzzz", (128, 128, 128)),
            (None, (128, 128, 128)),
        ],
    )
    def test_hex_to_rgb(self, value, expected):
        assert _hex_to_rgb(value) == expected


# ---------------------------------------------------------------------------
# Routing / wrapping helpers
# ---------------------------------------------------------------------------


class TestRendererHelpers:
    def setup_method(self):
        self.r = DiagramRenderer()

    def test_default_style_and_palette_fallback(self):
        assert self.r.style == {}
        assert self.r._kind_palette("hexagon")[2] == "#C4B5FD"
        assert self.r._kind_palette("nope") == self.r._KIND_PALETTE["rounded_rect"]

    @pytest.mark.parametrize(
        ("tgt", "expected"),
        [
            (Rect(0, 200, 100, 50), ("bottom", "top")),
            (Rect(0, -200, 100, 50), ("top", "bottom")),
            (Rect(300, 0, 100, 50), ("right", "left")),
            (Rect(-300, 0, 100, 50), ("left", "right")),
            (Rect(10, 30, 100, 50), ("bottom", "top")),
            (Rect(0, 0, 100, 50), ("top", "bottom")),
        ],
    )
    def test_auto_ports(self, tgt, expected):
        assert self.r._auto_ports(Rect(0, 0, 100, 50), tgt) == expected

    def test_route_edge_vertical_and_horizontal(self):
        p1, p2 = Point(0, 0), Point(10, 20)
        assert self.r._route_edge(p1, p2, "bottom", "top") == "M0,0 L0,10.0 L10,10.0 L10,20"
        assert self.r._route_edge(p1, p2, "right", "left") == "M0,0 L5.0,0 L5.0,20 L10,20"

    @pytest.mark.parametrize(
        ("src_port", "tgt_port", "expected"),
        [
            ("bottom", "top", "M0.0,0.0 C0.0,60.0 100.0,40.0 100.0,100.0"),
            ("top", "bottom", "M0.0,0.0 C0.0,-60.0 100.0,160.0 100.0,100.0"),
            ("right", "left", "M0.0,0.0 C60.0,0.0 40.0,100.0 100.0,100.0"),
            ("left", "right", "M0.0,0.0 C-60.0,0.0 160.0,100.0 100.0,100.0"),
        ],
    )
    def test_route_bezier(self, src_port, tgt_port, expected):
        assert self.r._route_bezier(Point(0, 0), Point(100, 100), src_port, tgt_port) == expected

    def test_route_bezier_tension_scales_with_distance(self):
        out = self.r._route_bezier(Point(0, 0), Point(200, 200), "bottom", "top")
        assert out == "M0.0,0.0 C0.0,120.0 200.0,80.0 200.0,200.0"

    def test_wrap_label(self):
        assert DiagramRenderer._wrap_label("short") == ["short"]
        assert DiagramRenderer._wrap_label("alpha beta gamma delta", 11) == ["alpha beta", "gamma delta"]
        # A whitespace-only label longer than the limit has no words: fall back to the label
        assert DiagramRenderer._wrap_label("   ", 2) == ["   "]

    def test_legend_empty(self):
        assert self.r._render_legend([], "bottom-right", 100, 100, {}, "f", "#000") == ""

    def test_legend_bottom_right_and_top_left(self):
        legend = [{"flow": "data", "label": "Data"}, {"flow": "mystery"}]
        colors = {"data": "#111111", "default": "#222222"}
        out = self.r._render_legend(legend, "bottom-right", 1000, 800, colors, "f", "#000")
        # legend_h = 2*20 + 24 + 20 = 84 -> x = 1000-180-20, y = 800-84-20
        assert '<rect x="800" y="696" width="180" height="84"' in out
        assert 'stroke="#111111"' in out
        assert 'stroke="#222222"' in out
        assert ">Data</text>" in out
        assert ">mystery</text>" in out
        assert ">Legend</text>" in out

        out2 = self.r._render_legend(legend, "top-left", 1000, 800, colors, "f", "#000")
        assert '<rect x="20" y="20" width="180" height="84"' in out2


class TestNodeShapes:
    RECT = Rect(10, 20, 200, 80)

    def _shape(self, kind, has_shadow=True):
        return DiagramRenderer()._render_node_shape(kind, self.RECT, "F", "S", 2.0, 8, has_shadow)

    def test_rect_has_no_radius(self):
        out = self._shape("rect")
        assert 'rx="0"' in out
        assert 'filter="url(#shadow)"' in out

    def test_rounded_rect_without_shadow(self):
        out = self._shape("rounded_rect", has_shadow=False)
        assert 'rx="12"' in out
        assert "filter" not in out

    def test_double_rect_has_inner_inset_rect(self):
        outer, inner = self._shape("double_rect").split("\n")
        assert 'x="10" y="20" width="200" height="80"' in outer
        assert 'x="15" y="25" width="190" height="70" rx="9" fill="none"' in inner

    def test_hexagon(self):
        out = self._shape("hexagon")
        assert out.startswith("<polygon")
        assert 'points="46.0,20 174.0,20 210,60.0 174.0,100 46.0,100 10,60.0"' in out

    def test_cylinder(self):
        out = self._shape("cylinder")
        assert out.count("<ellipse") == 2
        assert out.count("<line") == 2
        assert out.count("<rect") == 3
        assert 'ry="12"' in out

    def test_diamond(self):
        out = self._shape("diamond")
        assert out.startswith('<polygon points="110.0,16.0 220.0,60.0 110.0,104.0 ')

    def test_circle(self):
        assert '<circle cx="110.0" cy="60.0" r="40.0"' in self._shape("circle")

    def test_gear_has_sixteen_vertices(self):
        out = self._shape("gear")
        d = out.split('d="')[1].split('"')[0]
        assert d.startswith("M110.0,22.0")
        assert d.count("L") == 15
        assert d.endswith("Z")

    @pytest.mark.parametrize("kind", ["document", "folder", "speech", "parallelogram"])
    def test_path_based_shapes(self, kind):
        out = self._shape(kind)
        assert out.startswith('<path d="M')
        assert 'fill="F" stroke="S" stroke-width="2.0" filter="url(#shadow)"/>' in out
        ET.fromstring(out)

    def test_terminal_is_pill(self):
        assert 'rx="40.0"' in self._shape("terminal")

    def test_unknown_kind_falls_back_to_corner_radius(self):
        assert 'rx="8"' in self._shape("something-else")


# ---------------------------------------------------------------------------
# Architecture renderer
# ---------------------------------------------------------------------------


def _arch_spec():
    return {
        "title": "My <System>",
        "subtitle": "Overview",
        "width": 1000,
        "height": 600,
        "nodes": [
            {"id": "a", "label": "Gateway", "x": 100, "y": 100, "icon": "openai", "type_label": "edge"},
            {"id": "b", "label": "Database", "x": 500, "y": 100, "kind": "cylinder", "type_label": "store"},
            {"id": "c", "x": 100, "y": 400, "kind": "hexagon", "icon": "no-such-icon"},
            {
                "id": "d",
                "label": "A very long label that must be wrapped onto several lines",
                "x": 500,
                "y": 400,
                "width": 120,
                "fill": "#123456",
                "stroke": "#654321",
            },
        ],
        "arrows": [
            {"source": "a", "target": "b", "flow": "data", "label": "writes"},
            {"from": "a", "to": "c", "flow": "async", "bidirectional": True},
            {"source": "b", "target": "d", "source_port": "bottom", "target_port": "top", "flow": "weird"},
            {"source": "a"},
        ],
        "containers": [
            {"id": "g1", "label": "Tier One", "subtitle": "front", "x": 50, "y": 50, "width": 700, "height": 200},
            {"id": "g2", "subtitle": "only subtitle"},
            {"id": "g3"},
        ],
        "legend": [{"flow": "data", "label": "Data flow"}],
        "legend_position": "top-left",
    }


class TestRenderArchitecture:
    def test_invalid_spec_raises(self):
        with pytest.raises(ValueError, match="Invalid diagram spec: 'nodes' must be a list"):
            DiagramRenderer().render({"nodes": "x"})

    def test_full_architecture_diagram(self):
        renderer = DiagramRenderer()
        svg = renderer.render(_arch_spec())
        root = _parse(svg)
        assert root.attrib["viewBox"] == "0 0 1000 600"
        assert root.attrib["width"] == "1000"

        texts = _texts(root)
        for expected in ("My <System>", "Overview", "Tier One", "front", "only subtitle", "writes", "Gateway"):
            assert expected in texts
        # type labels are upper-cased; node without label falls back to its id
        assert "EDGE" in texts
        assert "STORE" in texts
        assert "c" in texts
        assert "Data flow" in texts
        assert "Legend" in texts
        # Long label is wrapped (never emitted as one text element)
        assert "A very long label that must be wrapped onto several lines" not in texts
        assert "A very long" in texts

        # node rects recorded
        assert renderer._node_rects["a"] == Rect(100, 100, 200, 80)
        assert renderer._node_rects["d"].width == 120

        # arrows: data flow has ghost line, async is dashed, bidirectional has marker-start
        assert 'opacity="0.15"' in svg
        assert 'stroke-dasharray="8,5"' in svg
        assert 'marker-start="url(#arrow-async)" marker-end="url(#arrow-async)"' in svg
        # unknown flow uses default colour but keeps its own marker name
        assert 'stroke="#9ca3af" stroke-width="2.0" fill="none" marker-end="url(#arrow-weird)"' in svg
        # explicit ports honoured: b.bottom (600,180) -> d.top (560,400)
        assert 'd="M600.0,180 L600.0,290.0 L560.0,290.0 L560.0,400"' in svg
        # node overrides
        assert 'fill="#123456" stroke="#654321"' in svg
        # known icon embedded as a nested svg, unknown icon skipped
        nested = [el for el in root.iter(f"{SVG_NS}svg") if el is not root]
        assert len(nested) == 1
        # per-kind gradients and markers defined
        assert 'id="grad-cylinder"' in svg
        assert 'id="arrow-control"' in svg

    def test_minimal_spec_has_no_title_or_legend(self):
        svg = DiagramRenderer().render({"nodes": [{"id": "only"}]})
        root = _parse(svg)
        assert root.attrib["viewBox"] == "0 0 1400 900"
        assert _texts(root) == ["only"]

    def test_style_overrides(self):
        style = {
            "background_color": "#000001",
            "text_color": "#000002",
            "node_fill": "#000003",
            "node_stroke": "#000004",
            "use_node_gradients": False,
            "container_stroke_dash": "4,4",
            "container_label_uppercase": True,
            "flow_colors": {"control": "#000005", "default": "#000006"},
            "title_size": 31,
        }
        spec = {
            "title": "T",
            "nodes": [{"id": "a", "x": 0, "y": 0}, {"id": "b", "x": 0, "y": 300}],
            "arrows": [{"source": "a", "target": "b", "flow": "control"}],
            "containers": [{"id": "g", "label": "tier"}],
        }
        svg = DiagramRenderer(style).render(spec)
        root = _parse(svg)
        assert 'fill="#000001" stroke="none"' in svg
        assert 'fill="#000003" stroke="#000004"' in svg
        assert 'stroke-dasharray="4,4"' in svg
        assert "TIER" in _texts(root)
        assert 'font-size="31" fill="#000002"' in svg
        assert 'stroke="#000005"' in svg
        assert "url(#grad-rounded_rect)" not in svg

    @pytest.mark.parametrize("template_type", ["flowchart", "state-machine"])
    def test_other_types_use_architecture_renderer(self, template_type):
        svg = DiagramRenderer().render({"template_type": template_type, "nodes": [{"id": "s", "kind": "diamond"}]})
        assert "<polygon" in svg
        assert _texts(_parse(svg)) == ["s"]


# ---------------------------------------------------------------------------
# Dedicated renderers
# ---------------------------------------------------------------------------


class TestRenderComparison:
    def test_feature_matrix(self):
        spec = {
            "template_type": "comparison",
            "title": "Plans",
            "subtitle": "Feature matrix",
            "columns": ["Free", {"label": "Pro", "color": "#ABCDEF"}, {"color": "#111111"}],
            "rows": [
                {"label": "SSO", "values": ["No", "Yes", "✓", "ignored-extra"]},
                {"label": "Seats", "values": [1, 10, "-"]},
                "Plain row",
            ],
        }
        svg = DiagramRenderer().render(spec)
        texts = _texts(_parse(svg))
        for expected in ("Plans", "Feature matrix", "Free", "Pro", "2", "SSO", "Seats", "Plain row", "1", "10"):
            assert expected in texts
        assert "ignored-extra" not in texts
        assert texts.count("✓") == 2
        assert texts.count("✗") == 2
        assert "#ABCDEF" in svg
        assert 'fill="#10B981"' in svg
        assert 'fill="#EF4444"' in svg

    def test_empty_comparison_still_renders(self):
        root = _parse(DiagramRenderer().render({"template_type": "comparison"}))
        assert _texts(root) == [] or all(t == "" for t in _texts(root))


class TestRenderTimeline:
    def test_tracks_and_milestones(self):
        spec = {
            "template_type": "timeline",
            "title": "Roadmap",
            "subtitle": "2026",
            "periods": ["Q1", "Q2", "Q3", "Q4"],
            "tracks": [
                {"label": "Build", "start": 0, "end": 3, "color": "#000000"},
                {"label": "Launch", "start": 3, "end": 3.1, "color": "#FFFFFF"},
                {"start": 1, "end": 4},
            ],
            "milestones": [{"label": "GA", "at": 2.5, "color": "#00FF00"}, {"at": 1}],
        }
        svg = DiagramRenderer().render(spec)
        texts = _texts(_parse(svg))
        for expected in ("Roadmap", "2026", "Q1", "Q4", "Build", "Launch", "Task 3", "GA"):
            assert expected in texts
        assert 'fill="#000000" filter="url(#tl-shadow)"' in svg
        assert "#00FF00" in svg
        # milestone without a colour uses the red default
        assert "#EF4444" in svg

    def test_empty_timeline(self):
        _parse(DiagramRenderer().render({"template_type": "timeline"}))


class TestRenderMindMap:
    @pytest.mark.parametrize("template_type", ["mind-map", "mind_map"])
    def test_branches_and_leaves(self, template_type):
        spec = {
            "template_type": template_type,
            "title": "Ideas",
            "center": "Product Strategy Overview",
            "branches": [
                {"label": "Growth", "color": "#AA00AA", "children": ["SEO", {"label": "Ads"}, {"x": 1}]},
                {"label": "Retention", "children": ["Email"]},
                {"label": "Empty"},
            ],
        }
        svg = DiagramRenderer().render(spec)
        texts = _texts(_parse(svg))
        for expected in ("Ideas", "Growth", "Retention", "Empty", "SEO", "Ads", "Email", "{'x': 1}"):
            assert expected in texts
        assert "#AA00AA" in svg

    def test_defaults(self):
        root = _parse(DiagramRenderer().render({"template_type": "mind-map"}))
        assert "Topic" in _texts(root)


class TestRenderErDiagram:
    def _spec(self):
        return {
            "template_type": "er-diagram",
            "title": "Schema",
            "entities": [
                {
                    "id": "users",
                    "label": "Users",
                    "color": "#101010",
                    "attributes": [
                        {"name": "id", "type": "uuid", "pk": True},
                        {"name": "org_id", "type": "uuid", "fk": True},
                        {"name": "email", "type": "text"},
                        "plain_attr",
                    ],
                },
                {"id": "orgs", "attributes": []},
                {"id": "a"},
                {"id": "b"},
            ],
            "relationships": [
                {"from": "users", "to": "orgs", "label": "belongs to", "from_card": "N", "to_card": "1"},
                {"from": "users", "to": "a"},
                {"from": "users", "to": "missing"},
            ],
        }

    def test_auto_layout_and_content(self):
        spec = self._spec()
        svg = DiagramRenderer().render(spec)
        texts = _texts(_parse(svg))
        for expected in ("Schema", "Users", "orgs", "belongs to", "plain_attr"):
            assert expected in texts
        assert "PK  id: uuid" in texts
        assert "FK  org_id: uuid" in texts
        assert "email: text" in texts
        assert "#101010" in svg
        # auto-layout wrote positions back: 3 columns, 4th entity wraps to second row
        ents = {e["id"]: e for e in spec["entities"]}
        assert ents["users"]["x"] < ents["orgs"]["x"] < ents["a"]["x"]
        assert ents["users"]["y"] == ents["orgs"]["y"] == ents["a"]["y"]
        assert ents["b"]["x"] == ents["users"]["x"]
        assert ents["b"]["y"] > ents["users"]["y"]

    def test_explicit_positions_are_kept(self):
        spec = {
            "template_type": "er_diagram",
            "entities": [{"id": "t", "x": 500, "y": 300, "attributes": ["c"]}],
        }
        svg = DiagramRenderer().render(spec)
        _parse(svg)
        assert spec["entities"][0]["x"] == 500
        assert spec["entities"][0]["y"] == 300
        assert 'x="500" y="300"' in svg

    def test_empty(self):
        _parse(DiagramRenderer().render({"template_type": "er-diagram"}))


class TestRenderClassDiagram:
    def test_classes_and_relationships(self):
        spec = {
            "template_type": "class-diagram",
            "title": "Domain",
            "classes": [
                {"id": "Shape", "name": "Shape", "abstract": True, "attributes": ["+ area: float"], "methods": []},
                {"id": "Drawable", "interface": True, "methods": ["+ draw()"]},
                {"id": "Circle", "attributes": ["- r: float"], "methods": ["+ area()", "+ draw()"]},
                {"id": "Other"},
            ],
            "relationships": [
                {"from": "Circle", "to": "Shape", "type": "inheritance", "label": "extends"},
                {"from": "Circle", "to": "Drawable", "type": "implementation"},
                {"from": "Circle", "to": "Other", "type": "unknown-type"},
                {"from": "Circle", "to": "Other"},
                {"from": "Circle", "to": "Nope"},
            ],
        }
        svg = DiagramRenderer().render(spec)
        texts = _texts(_parse(svg))
        for expected in (
            "Domain",
            "Shape",
            "Circle",
            "Other",
            "«abstract»",
            "«interface»",
            "+ area: float",
            "- r: float",
            "+ draw()",
            "extends",
        ):
            assert expected in texts
        # auto layout wrote coordinates back
        assert all("x" in c and "y" in c for c in spec["classes"])

    @pytest.mark.parametrize("template_type", ["class_diagram", "class"])
    def test_aliases_and_explicit_positions(self, template_type):
        spec = {"template_type": template_type, "classes": [{"id": "A", "x": 320, "y": 210}]}
        svg = DiagramRenderer().render(spec)
        assert "A" in _texts(_parse(svg))
        assert 'x="320" y="210"' in svg

    def test_empty(self):
        _parse(DiagramRenderer().render({"template_type": "class"}))


class TestRenderUseCase:
    def test_actors_use_cases_and_relationships(self):
        spec = {
            "template_type": "use-case",
            "title": "Checkout",
            "system": "Shop",
            "actors": [
                {"id": "cust", "label": "Customer", "side": "left"},
                {"id": "bank", "side": "right"},
                {"id": "floating-actor", "side": "top"},
            ],
            "use_cases": [
                {"id": "pay", "label": "Pay for the order with a card"},
                {"id": "auth", "label": "Authorize"},
                {"id": "browse"},
            ],
            "relationships": [
                {"actor": "cust", "use_case": "pay"},
                {"actor": "bank", "use_case": "auth"},
                {"actor": "ghost", "use_case": "pay"},
                {"from": "pay", "to": "auth", "type": "include"},
                {"from": "browse", "to": "pay"},
                {"from": "pay", "to": "ghost"},
                {"other": 1},
            ],
        }
        svg = DiagramRenderer().render(spec)
        root = _parse(svg)
        texts = _texts(root)
        for expected in ("Checkout", "Shop", "Customer", "bank", "Authorize", "browse"):
            assert expected in texts
        # an actor on an unsupported side has no position and is not drawn
        assert "floating-actor" not in texts
        assert texts.count("«include»") == 2
        assert len(list(root.iter(f"{SVG_NS}ellipse"))) >= 3
        # two actor associations (solid) + two dashed include arrows
        assert svg.count('marker-end="url(#uc-arrow)"') == 2

    def test_defaults(self):
        root = _parse(DiagramRenderer().render({"template_type": "use_case"}))
        assert "System" in _texts(root)


class TestRenderSequence:
    def _spec(self, n_messages=3):
        messages = [
            {"from": "u", "to": "api", "label": "POST /login with credentials payload", "note": "validates input"},
            {"from": "api", "to": "api", "label": "hash password"},
            {"from": "api", "to": "u", "label": "200 OK", "type": "reply"},
            {"from": "api", "to": "db", "type": "async", "label": "audit"},
            {"from": "api", "to": "db", "type": "create"},
            {"from": "nobody", "to": "db", "label": "skipped-message"},
            {"from": "db", "to": "db"},
            {"from": "db", "to": "api", "label": "row"},
        ]
        return {
            "template_type": "sequence",
            "title": "Login",
            "subtitle": "Happy path",
            "participants": [
                {"id": "u", "label": "User", "color": "#0A0B0C"},
                {"id": "api", "label": "API"},
                {"id": "db"},
            ],
            "messages": messages[:n_messages],
        }

    def test_full_sequence_repeats_participants_at_bottom(self):
        svg = DiagramRenderer().render(self._spec(8))
        root = _parse(svg)
        texts = _texts(root)
        assert "Login" in texts
        assert "Happy path" in texts
        # 8+ messages -> participant boxes are drawn at the top and the bottom
        assert texts.count("User") == 2
        assert texts.count("db") == 2
        assert "200 OK" in texts
        assert "audit" in texts
        assert "hash password" in texts
        assert "skipped-message" not in texts
        assert any("validates" in t for t in texts)
        assert "#0A0B0C" in svg
        assert 'marker-end="url(#seq-reply)"' in svg
        assert 'marker-end="url(#seq-async)"' in svg
        assert 'marker-end="url(#seq-sync)"' in svg
        assert 'stroke-dasharray="8,5"' in svg
        assert 'stroke-dasharray="6,4"' in svg

    def test_short_sequence_draws_participants_once(self):
        spec = self._spec(3)
        for m in spec["messages"]:
            m.pop("note", None)
        root = _parse(DiagramRenderer().render(spec))
        texts = _texts(root)
        assert texts.count("User") == 1
        assert texts.count("API") == 1

    def test_notes_widen_canvas(self):
        with_notes = _parse(DiagramRenderer().render(self._spec(1)))
        spec = self._spec(1)
        spec["messages"][0].pop("note")
        without_notes = _parse(DiagramRenderer().render(spec))
        assert float(with_notes.attrib["width"]) - float(without_notes.attrib["width"]) == 180

    def test_single_participant_centered(self):
        spec = {"template_type": "sequence", "participants": [{"id": "solo"}], "messages": []}
        root = _parse(DiagramRenderer().render(spec))
        assert _texts(root) == ["solo"]

    def test_invalid_sequence_raises(self):
        with pytest.raises(ValueError, match="'messages' must be a list"):
            DiagramRenderer().render({"template_type": "sequence", "messages": "x"})


# ---------------------------------------------------------------------------
# Styles
# ---------------------------------------------------------------------------


class TestStyles:
    def test_known_style_ids(self):
        assert sorted(STYLES) == [1, 2, 3, 4, 5, 6, 7]
        for style_id in STYLES:
            assert get_style(style_id) is STYLES[style_id]

    def test_unknown_style_falls_back_to_default(self):
        assert DEFAULT_STYLE_ID == 4
        assert get_style(999) is STYLES[DEFAULT_STYLE_ID]

    @pytest.mark.parametrize("style_id", sorted(STYLES))
    def test_every_style_renders_a_diagram(self, style_id):
        style = get_style(style_id)
        assert {"background_color", "node_fill", "text_color", "flow_colors"} <= set(style)
        spec = {
            "title": "Styled",
            "nodes": [{"id": "a", "x": 10, "y": 10}, {"id": "b", "x": 400, "y": 10}],
            "arrows": [{"source": "a", "target": "b", "flow": "control", "label": "go"}],
            "legend": [{"flow": "control"}],
        }
        svg = DiagramRenderer(style).render(spec)
        root = _parse(svg)
        assert f'fill="{style["background_color"]}" stroke="none"' in svg
        assert "Styled" in _texts(root)
