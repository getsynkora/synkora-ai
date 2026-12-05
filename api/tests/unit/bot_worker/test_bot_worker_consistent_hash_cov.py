"""Coverage tests for src/bot_worker/consistent_hash.py."""

import pytest

from src.bot_worker.consistent_hash import ConsistentHash


def test_init_with_nodes_populates_ring():
    ring = ConsistentHash(nodes=["w1", "w2"], replicas=10)

    assert len(ring) == 2
    assert ring.get_node_count() == 2
    assert sorted(ring.get_all_nodes()) == ["w1", "w2"]
    assert len(ring.ring) == 20
    assert ring.ring == sorted(ring.ring)
    assert "w1" in ring
    assert "w3" not in ring


def test_add_node_is_idempotent():
    ring = ConsistentHash(replicas=5)
    ring.add_node("w1")
    ring.add_node("w1")

    assert len(ring.ring) == 5
    assert ring.get_node_count() == 1


def test_remove_node_removes_all_virtual_nodes():
    ring = ConsistentHash(nodes=["w1", "w2"], replicas=8)

    ring.remove_node("w1")

    assert "w1" not in ring
    assert len(ring.ring) == 8
    assert set(ring.node_map.values()) == {"w2"}


def test_remove_unknown_node_is_noop():
    ring = ConsistentHash(nodes=["w1"], replicas=4)

    ring.remove_node("nope")

    assert len(ring.ring) == 4
    assert len(ring) == 1


def test_get_node_raises_when_empty():
    with pytest.raises(ValueError, match="No workers available"):
        ConsistentHash().get_node("bot-1")


def test_get_node_is_deterministic_and_single_node_gets_everything():
    ring = ConsistentHash(nodes=["only"], replicas=3)

    assert all(ring.get_node(f"bot-{i}") == "only" for i in range(50))

    multi = ConsistentHash(nodes=["a", "b", "c"], replicas=50)
    assert multi.get_node("bot-x") == multi.get_node("bot-x")
    assert multi.get_node("bot-x") in {"a", "b", "c"}


def test_get_node_wraps_around_past_ring_end():
    ring = ConsistentHash(nodes=["a"], replicas=2)
    # Force the lookup hash to be larger than every ring entry
    ring._hash = lambda key: max(ring.ring) + 1  # type: ignore[method-assign]

    assert ring.get_node("anything") == ring.node_map[ring.ring[0]]


def test_get_keys_for_node():
    assert ConsistentHash().get_keys_for_node("a", ["k1"]) == []

    ring = ConsistentHash(nodes=["a", "b"], replicas=50)
    keys = [f"bot-{i}" for i in range(100)]
    a_keys = ring.get_keys_for_node("a", keys)
    b_keys = ring.get_keys_for_node("b", keys)

    assert sorted(a_keys + b_keys) == sorted(keys)
    assert all(ring.get_node(k) == "a" for k in a_keys)


def test_removal_only_reassigns_removed_nodes_keys():
    ring = ConsistentHash(nodes=["a", "b", "c"], replicas=50)
    keys = [f"bot-{i}" for i in range(100)]
    before = {k: ring.get_node(k) for k in keys}

    ring.remove_node("c")

    for k in keys:
        if before[k] != "c":
            assert ring.get_node(k) == before[k]
        else:
            assert ring.get_node(k) in {"a", "b"}
