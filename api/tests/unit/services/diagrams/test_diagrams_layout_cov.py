"""Unit tests for the diagram auto-layout engine."""

from src.services.diagrams import layout
from src.services.diagrams.layout import (
    _apply_group_containers,
    _assign_coordinates,
    _assign_layers,
    _auto_size,
    _barycenter_sort,
    _build_graph,
    _edge_endpoints,
    _ensure_node_defaults,
    _layout_group_within_bounds,
    _node_width_for_label,
    _order_layers,
    _topological_sort_kahn,
    auto_layout,
)


class TestHelpers:
    def test_node_width_clamped(self):
        assert _node_width_for_label("x") == 180
        assert _node_width_for_label("x" * 25) == 25 * 8 + 32
        assert _node_width_for_label("x" * 500) == 340

    def test_edge_endpoints_both_formats(self):
        assert _edge_endpoints({"source": "a", "target": "b"}) == ("a", "b")
        assert _edge_endpoints({"from": "a", "to": "b"}) == ("a", "b")
        assert _edge_endpoints({}) == (None, None)

    def test_ensure_node_defaults(self):
        node = {"id": "n", "label": "x" * 30}
        _ensure_node_defaults(node)
        assert node["width"] == 272
        assert node["height"] == 80

        explicit = {"id": "n", "width": 10, "height": 20}
        _ensure_node_defaults(explicit)
        assert (explicit["width"], explicit["height"]) == (10, 20)

        anonymous = {}
        _ensure_node_defaults(anonymous)
        assert anonymous == {"width": 200, "height": 80}


class TestGraph:
    def test_build_graph_ignores_unknown_endpoints(self):
        arrows = [
            {"source": "a", "target": "b"},
            {"from": "a", "to": "c"},
            {"source": "a", "target": "zzz"},
            {"source": "a"},
        ]
        adj, in_deg = _build_graph({"a", "b", "c"}, arrows)
        assert dict(adj) == {"a": ["b", "c"]}
        assert in_deg == {"a": 0, "b": 1, "c": 1}

    def test_topological_sort_dag(self):
        ids = {"a", "b", "c"}
        adj, in_deg = _build_graph(ids, [{"source": "a", "target": "b"}, {"source": "b", "target": "c"}])
        assert _topological_sort_kahn(ids, adj, in_deg) == ["a", "b", "c"]
        # the caller's in-degree map is not mutated
        assert in_deg == {"a": 0, "b": 1, "c": 1}

    def test_topological_sort_cycle_appends_remaining_sorted(self):
        ids = {"a", "b", "c"}
        arrows = [{"source": "a", "target": "b"}, {"source": "b", "target": "c"}, {"source": "c", "target": "b"}]
        adj, in_deg = _build_graph(ids, arrows)
        assert _topological_sort_kahn(ids, adj, in_deg) == ["a", "b", "c"]

    def test_assign_layers_longest_path(self):
        ids = {"a", "b", "c", "d"}
        arrows = [
            {"source": "a", "target": "b"},
            {"source": "b", "target": "c"},
            {"source": "a", "target": "c"},
            {"source": "c", "target": "a"},  # back-edge is ignored
        ]
        adj, _ = _build_graph(ids, arrows)
        layers = _assign_layers(["a", "b", "c", "d"], adj, ids)
        assert layers == {"a": 0, "b": 1, "c": 2, "d": 0}

    def test_barycenter_sort(self):
        nodes = ["x", "y", "z"]
        _barycenter_sort(nodes, {"x": ["p2"], "y": ["p0"], "z": ["missing"]}, {"p0": 0, "p2": 2, "z": 1})
        assert nodes == ["y", "z", "x"]

    def test_order_layers_reduces_crossings(self):
        # a->d and b->c cross when the second layer is ordered [c, d]
        layers = {0: ["a", "b"], 1: ["c", "d"]}
        adj = {"a": ["d"], "b": ["c"]}
        rev = {"d": ["a"], "c": ["b"]}
        assert _order_layers(layers, adj, rev, passes=1)[1] == ["d", "c"]


class TestCoordinates:
    def test_assign_coordinates_empty(self):
        node_map = {"a": {}}
        _assign_coordinates({}, node_map)
        assert node_map == {"a": {}}

    def test_assign_coordinates_centers_narrow_layers(self):
        node_map = {"a": {"width": 200}, "b": {"width": 200}, "c": {}}
        _assign_coordinates({0: ["a"], 1: ["b", "c"]}, node_map)
        # widest layer = 200 + 200 + 260 = 660 -> single node centred with offset 230
        assert (node_map["a"]["x"], node_map["a"]["y"]) == (80 + 230, 80)
        assert (node_map["b"]["x"], node_map["b"]["y"]) == (80, 240)
        assert (node_map["c"]["x"], node_map["c"]["y"]) == (80 + 200 + 260, 240)

    def test_auto_size_includes_containers(self):
        spec = {"containers": [{"x": 900, "y": 10, "width": 100, "height": 50}, {}]}
        node_map = {"a": {"x": 10, "y": 500, "width": 100, "height": 40}, "unplaced": {"width": 5000}}
        _auto_size(spec, node_map)
        assert spec["width"] == 1000 + 80
        assert spec["height"] == 540 + 80


class TestGroupContainers:
    def test_no_groups_leaves_spec_untouched(self):
        spec = {}
        _apply_group_containers(spec, {"a": {"x": 0, "y": 0}})
        assert spec == {}

    def test_creates_container_around_members(self):
        spec = {}
        node_map = {
            "a": {"group": "g", "x": 100, "y": 100, "width": 200, "height": 80},
            "b": {"group": "g", "x": 500, "y": 300},
            "c": {"x": 0, "y": 0},
        }
        _apply_group_containers(spec, node_map)
        assert spec["containers"] == [{"id": "g", "label": "g", "x": 60, "y": 60, "width": 680, "height": 360}]

    def test_skips_existing_and_unpositioned_groups(self):
        spec = {"containers": [{"id": "g"}]}
        node_map = {"a": {"group": "g", "x": 1, "y": 1}, "b": {"group": "floating"}}
        _apply_group_containers(spec, node_map)
        assert spec["containers"] == [{"id": "g"}]


class TestLayoutWithinBounds:
    def test_empty_group_is_noop(self):
        node_map = {"a": {}}
        _layout_group_within_bounds(set(), [], node_map, 0, 0, 100, 100)
        assert node_map == {"a": {}}

    def test_nodes_are_placed_left_to_right_inside_bounds(self):
        node_map = {nid: {"id": nid, "width": 100, "height": 60} for nid in ("a", "b", "c")}
        arrows = [{"source": "a", "target": "b"}, {"source": "b", "target": "c"}]
        _layout_group_within_bounds({"a", "b", "c"}, arrows, node_map, 100, 200, 800, 300)
        assert node_map["a"]["x"] < node_map["b"]["x"] < node_map["c"]["x"]
        for node in node_map.values():
            assert node["x"] >= 100 + 40
            assert node["x"] + node["width"] <= 100 + 800 - 40
            # vertically centred in the area below the label: 236 + (224 - 60) / 2
            assert node["y"] == 318

    def test_tiny_bounds_do_not_produce_negative_offsets(self):
        node_map = {"a": {"width": 200, "height": 80}}
        _layout_group_within_bounds({"a"}, [], node_map, 0, 0, 10, 10)
        # inner size clamps to 1px; node is placed around the inner origin
        assert node_map["a"]["x"] == 40
        assert node_map["a"]["y"] == 36


class TestAutoLayout:
    def test_no_nodes_returns_spec_unchanged(self):
        spec = {"arrows": []}
        assert auto_layout(spec) is spec
        assert spec == {"arrows": []}

    def test_all_positioned_only_sizes_and_groups(self):
        spec = {
            "nodes": [
                {"id": "a", "x": 100, "y": 100, "group": "g"},
                {"id": "b", "x": 500, "y": 100, "group": "g"},
            ]
        }
        result = auto_layout(spec)
        assert result is spec
        assert (spec["nodes"][0]["x"], spec["nodes"][0]["y"]) == (100, 100)
        assert [c["id"] for c in spec["containers"]] == ["g"]
        container = spec["containers"][0]
        assert spec["width"] == container["x"] + container["width"] + 80
        assert spec["height"] == container["y"] + container["height"] + 80

    def test_global_layered_layout(self):
        spec = {
            "nodes": [{"id": "a"}, {"id": "b"}, {"id": "c"}, {"id": "d"}],
            "arrows": [
                {"source": "a", "target": "b"},
                {"from": "a", "to": "c"},
                {"source": "b", "target": "d"},
                {"source": "c", "target": "d"},
            ],
        }
        auto_layout(spec)
        nodes = {n["id"]: n for n in spec["nodes"]}
        assert nodes["a"]["y"] == 80
        assert nodes["b"]["y"] == nodes["c"]["y"] == 80 + 160
        assert nodes["d"]["y"] == 80 + 320
        assert nodes["b"]["x"] != nodes["c"]["x"]
        # single-node layers are centred relative to the widest layer
        assert nodes["a"]["x"] == nodes["d"]["x"]
        assert spec["width"] == max(n["x"] + n["width"] for n in nodes.values()) + 80
        assert spec["height"] == nodes["d"]["y"] + 80 + 80

    def test_cycle_is_laid_out(self):
        spec = {
            "nodes": [{"id": "a"}, {"id": "b"}],
            "arrows": [{"source": "a", "target": "b"}, {"source": "b", "target": "a"}],
        }
        auto_layout(spec)
        assert all("x" in n and "y" in n for n in spec["nodes"])
        assert spec["nodes"][0]["y"] < spec["nodes"][1]["y"]

    def test_container_aware_layout(self):
        spec = {
            "containers": [
                {"id": "tier", "x": 100, "y": 100, "width": 900, "height": 240},
                {"id": "unbounded"},
            ],
            "nodes": [
                {"id": "a", "container": "tier"},
                {"id": "b", "container": "tier"},
                {"id": "c", "container": "unbounded"},
            ],
            "arrows": [{"source": "a", "target": "b"}],
        }
        auto_layout(spec)
        nodes = {n["id"]: n for n in spec["nodes"]}
        for nid in ("a", "b"):
            assert 100 <= nodes[nid]["x"] <= 1000 - nodes[nid]["width"]
            assert 100 <= nodes[nid]["y"] <= 340 - nodes[nid]["height"]
        assert nodes["a"]["x"] < nodes["b"]["x"]
        # node whose container has no bounds goes through the global layout, pushed
        # below the already-positioned content (bottom 256 + spacing 160 + padding 80)
        assert nodes["c"]["y"] == nodes["a"]["y"] + 80 + 160 + 80
        assert spec["height"] == nodes["c"]["y"] + 80 + 80

    def test_mixed_positioned_and_unpositioned_nodes(self):
        spec = {
            "nodes": [{"id": "fixed", "x": 50, "y": 400, "height": 100}, {"id": "free"}],
            "arrows": [],
        }
        auto_layout(spec)
        nodes = {n["id"]: n for n in spec["nodes"]}
        assert (nodes["fixed"]["x"], nodes["fixed"]["y"]) == (50, 400)
        # 80 padding + (400 + 100 existing bottom) + 160 spacing
        assert nodes["free"]["y"] == 80 + 500 + 160

    def test_group_property_creates_container_after_layout(self):
        spec = {"nodes": [{"id": "a", "group": "team"}, {"id": "b", "group": "team"}]}
        auto_layout(spec)
        assert [c["id"] for c in spec["containers"]] == ["team"]
        c = spec["containers"][0]
        for n in spec["nodes"]:
            assert c["x"] < n["x"]
            assert n["x"] + n["width"] < c["x"] + c["width"]

    def test_module_constants(self):
        assert layout._PADDING == 80
        assert layout._GROUP_PADDING == 40
