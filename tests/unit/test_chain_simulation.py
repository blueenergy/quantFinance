"""Unit tests for chain event simulation."""

from services.chain_simulation import propagate_impacts, stage_of

NODES = [
    {"node_id": "ore", "name": "铜矿", "layer": 0, "stage": "miner"},
    {"node_id": "concentrate", "name": "铜精矿", "layer": 1, "stage": "miner"},
    {"node_id": "anode", "name": "粗铜", "layer": 1, "stage": "smelter"},
    {"node_id": "cathode", "name": "电解铜", "layer": 1, "stage": "smelter"},
    {"node_id": "wire", "name": "铜线", "layer": 2, "stage": "fabricator"},
]
EDGES = [
    {"from_node": "ore", "to_node": "concentrate", "weight": 1.0},
    {"from_node": "concentrate", "to_node": "anode", "weight": 1.0},
    {"from_node": "anode", "to_node": "cathode", "weight": 1.0},
    {"from_node": "cathode", "to_node": "wire", "weight": 0.5},
    {"from_node": "wire", "to_node": "ore", "weight": 0.3, "relation": "recycle_of"},
]


def test_stage_defaults_by_layer_when_missing():
    assert stage_of({"layer": 0}) == "upstream"
    assert stage_of({"layer": 1}) == "smelter"
    assert stage_of({"layer": 3}) == "fabricator"
    assert stage_of({"layer": 1, "stage": "miner"}) == "miner"


def test_supply_shock_keeps_same_stage_positive():
    result = propagate_impacts(NODES, EDGES, "ore", 0.02, shock_type="supply")
    impacts = {row["node_id"]: row["impact"] for row in result["impacts"]}
    assert impacts["ore"] > 0
    assert impacts["concentrate"] > 0  # miner stage moves with the shock
    assert impacts["anode"] < 0  # smelter pays more
    assert impacts["cathode"] < 0
    assert impacts["wire"] < 0
    assert result["by_stage"]["miner"] > 0
    assert result["by_stage"]["smelter"] < 0


def test_cost_shock_is_negative_downstream():
    result = propagate_impacts(NODES, EDGES, "anode", 0.05, shock_type="cost")
    impacts = {row["node_id"]: row["impact"] for row in result["impacts"]}
    assert impacts["anode"] < 0
    assert impacts["cathode"] < 0
    assert impacts["wire"] < 0


def test_recycle_edges_are_ignored():
    result = propagate_impacts(NODES, EDGES, "wire", 0.1, shock_type="price")
    assert "ore" not in {row["node_id"] for row in result["impacts"]}


def test_invalid_inputs_raise():
    for kwargs in (
        {"shock": 0},
        {"shock_type": "nope"},
        {"pass_through": 0},
        {"max_depth": 0},
    ):
        params = {"shock": 0.01, **kwargs}
        try:
            propagate_impacts(NODES, EDGES, "ore", **params)
        except ValueError:
            continue
        raise AssertionError(f"expected ValueError for {kwargs}")


def test_unknown_event_node_raises():
    try:
        propagate_impacts(NODES, EDGES, "missing", 0.01)
    except ValueError as exc:
        assert "event node not found" in str(exc)
    else:
        raise AssertionError("expected ValueError")
