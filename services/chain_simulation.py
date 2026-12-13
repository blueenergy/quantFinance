"""Industry-chain event simulation (pure functions).

The dashboard sends ``{node_id, shock, shock_type}``; this module propagates
the shock over the edge list stored in ``chain_edge`` and returns per-node
impacts.  It mirrors ``quant-industry-chain/industry_chain/propagate`` and is
kept dependency-free so it can be unit tested without MongoDB.

Sign rules (``shock_type``):

``supply``
    A supply cut at the shocked node raises the price of every product in the
    *shocked stage* (stage field on ``chain_node``), so same-stage nodes keep
    the positive sign and later stages turn negative.
``cost``
    An input-cost shock hits the shocked node and everything downstream with
    a negative sign.
``price``
    Legacy same-sign downstream pass-through.
"""

from __future__ import annotations

from collections import defaultdict, deque
from typing import Any, Dict, Iterable, List, Optional, Sequence

SHOCK_TYPES = ("supply", "cost", "price")
DEFAULT_STAGE_BY_LAYER = {
    0: "upstream",
    1: "smelter",
    2: "fabricator",
    3: "fabricator",
    4: "fabricator",
}


def stage_of(node: Dict[str, Any]) -> str:
    return node.get("stage") or DEFAULT_STAGE_BY_LAYER.get(int(node.get("layer") or 0), "fabricator")


def propagate_impacts(
    nodes: Sequence[Dict[str, Any]],
    edges: Sequence[Dict[str, Any]],
    event_node: str,
    shock: float,
    *,
    shock_type: str = "supply",
    pass_through: float = 0.6,
    max_depth: int = 6,
    floor: float = 1e-4,
) -> Dict[str, Any]:
    """Return ``{event_node, shock, shock_type, impacts: [...], by_stage}``."""
    if shock_type not in SHOCK_TYPES:
        raise ValueError(f"shock_type must be one of {SHOCK_TYPES}")
    by_id = {str(node["node_id"]): node for node in nodes}
    if event_node not in by_id:
        raise ValueError(f"event node not found: {event_node}")
    if shock == 0 or not 0 < abs(shock) <= 2:
        raise ValueError("shock must be in (0, 2]")
    if not 0 < pass_through <= 1:
        raise ValueError("pass_through must be in (0, 1]")
    if not 1 <= max_depth <= 12:
        raise ValueError("max_depth must be in [1, 12]")

    event_stage = stage_of(by_id[event_node])
    if shock_type == "supply":
        event_value = abs(shock)

        def step(value: float, weight: float, target: str) -> float:
            magnitude = abs(value) * weight * pass_through
            return magnitude if stage_of(by_id[target]) == event_stage else -magnitude

    elif shock_type == "cost":
        event_value = -abs(shock)

        def step(value: float, weight: float, target: str) -> float:
            return value * weight * pass_through

    else:  # price
        event_value = shock

        def step(value: float, weight: float, target: str) -> float:
            return value * weight * pass_through

    adjacency: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for edge in edges:
        if edge.get("relation") == "recycle_of":
            continue
        adjacency[str(edge["from_node"])].append(edge)

    impacts: Dict[str, Dict[str, Any]] = {
        event_node: {"value": event_value, "depth": 0, "path": [event_node]}
    }
    queue: deque = deque([(event_node, event_value, 0, (event_node,))])
    while queue:
        node_id, value, depth, path = queue.popleft()
        if depth >= max_depth:
            continue
        for edge in adjacency.get(node_id, ()):
            target = str(edge["to_node"])
            child = step(value, float(edge.get("weight") or 0), target)
            if abs(child) <= floor:
                continue
            current = impacts.get(target)
            if current is not None and abs(current["value"]) >= abs(child):
                continue
            impacts[target] = {
                "value": child,
                "depth": depth + 1,
                "path": list(path) + [target],
            }
            queue.append((target, child, depth + 1, tuple(path) + (target,)))

    rows = []
    by_stage: Dict[str, float] = defaultdict(float)
    for node_id, impact in impacts.items():
        node = by_id[node_id]
        stage = stage_of(node)
        by_stage[stage] += impact["value"]
        rows.append(
            {
                "node_id": node_id,
                "name": node.get("name"),
                "layer": node.get("layer"),
                "stage": stage,
                "impact": round(impact["value"], 6),
                "depth": impact["depth"],
                "path": impact["path"],
            }
        )
    rows.sort(key=lambda row: (-abs(row["impact"]), row["node_id"]))

    return {
        "event_node": event_node,
        "event_name": by_id[event_node].get("name"),
        "shock": shock,
        "shock_type": shock_type,
        "pass_through": pass_through,
        "nodes_reached": len(impacts),
        "impacts": rows,
        "by_stage": {stage: round(value, 6) for stage, value in by_stage.items()},
    }
