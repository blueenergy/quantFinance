"""Read-only industry-chain graph API.

The chain graph is owned by ``quant-industry-chain``; this router only reads
the derived collections in ``quant_data`` and reshapes them for the dashboard.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from auth import get_current_active_user
from db import get_data_db, get_db_collections
from routers.stock import _json_safe
from services.analysis_tasks import build_task_doc
from services.chain_simulation import SHOCK_TYPES, propagate_impacts

router = APIRouter()

NODE_COLLECTION = "chain_node"
EDGE_COLLECTION = "chain_edge"
COMPANY_COLLECTION = "company_product"
EVENT_COLLECTION = "chain_event"


class SimulateRequest(BaseModel):
    node_id: str = Field(..., min_length=1, description="冲击节点 id")
    shock: float = Field(0.05, gt=0, le=2, description="冲击幅度，0.05 = 5%")
    shock_type: str = Field("supply", description="supply / cost / price")
    pass_through: float = Field(0.6, gt=0, le=1)
    max_depth: int = Field(6, ge=1, le=12)


class InterpretRequest(SimulateRequest):
    event_id: Optional[str] = Field(
        None, description="可选：chain_event 预设 id，用于对照历史实测 DiD"
    )


def _load_graph(data: Any, chain: str, version: str) -> tuple[list, list]:
    nodes = list(
        data[NODE_COLLECTION].find(
            {"chain": chain, "chain_version": version},
            {"_id": 0, "node_id": 1, "name": 1, "layer": 1, "stage": 1},
        )
    )
    if not nodes:
        raise HTTPException(
            status_code=404, detail=f"chain version not found: {chain} {version}"
        )
    edges = list(
        data[EDGE_COLLECTION].find(
            {"chain": chain, "chain_version": version},
            {"_id": 0, "from_node": 1, "to_node": 1, "weight": 1, "relation": 1},
        )
    )
    return nodes, edges


def _resolve_version(data: Any, chain: str, version: Optional[str]) -> str:
    if version:
        return version
    latest = data[NODE_COLLECTION].find_one(
        {"chain": chain}, sort=[("updated_at", -1)]
    )
    if not latest:
        raise HTTPException(status_code=404, detail=f"chain not found: {chain}")
    return latest.get("chain_version")


@router.get("/chains")
def list_chains(
    current_user: Dict[str, Any] = Depends(get_current_active_user),
):
    """List available chain/version pairs."""
    data = get_data_db()
    rows = list(
        data[NODE_COLLECTION].aggregate(
            [
                {
                    "$group": {
                        "_id": {"chain": "$chain", "version": "$chain_version"},
                        "nodes": {"$sum": 1},
                        "updated_at": {"$max": "$updated_at"},
                    }
                },
                {"$sort": {"updated_at": -1}},
            ]
        )
    )
    return {
        "success": True,
        "data": _json_safe(
            [
                {
                    "chain": row["_id"]["chain"],
                    "version": row["_id"]["version"],
                    "nodes": row["nodes"],
                }
                for row in rows
            ]
        ),
    }


@router.get("/{chain}")
def get_chain(
    chain: str,
    version: Optional[str] = Query(None, description="默认取该链最新版本"),
    current_user: Dict[str, Any] = Depends(get_current_active_user),
):
    """Return nodes, edges and company mappings for one chain version."""
    data = get_data_db()
    version = _resolve_version(data, chain, version)

    nodes = list(
        data[NODE_COLLECTION].find(
            {"chain": chain, "chain_version": version}, {"_id": 0}
        )
    )
    if not nodes:
        raise HTTPException(
            status_code=404, detail=f"chain version not found: {chain} {version}"
        )
    edges = list(
        data[EDGE_COLLECTION].find(
            {"chain": chain, "chain_version": version}, {"_id": 0}
        )
    )
    companies = list(
        data[COMPANY_COLLECTION].find(
            {"chain": chain, "chain_version": version}, {"_id": 0}
        )
    )

    companies_by_node: Dict[str, List[Dict[str, Any]]] = {}
    for company in companies:
        companies_by_node.setdefault(company["node_id"], []).append(
            {
                "ts_code": company.get("ts_code"),
                "name": company.get("name"),
                "confidence": company.get("confidence"),
                "revenue_share": company.get("revenue_share"),
                "revenue_share_period": company.get("revenue_share_period"),
                "revenue_share_source": company.get("revenue_share_source"),
                "profit_share": company.get("profit_share"),
                "profit_share_period": company.get("profit_share_period"),
                "profit_share_source": company.get("profit_share_source"),
            }
        )

    node_payload = []
    for node in nodes:
        node_companies = sorted(
            companies_by_node.get(node["node_id"], []),
            key=lambda item: -(item.get("confidence") or 0),
        )
        node_payload.append(
            {
                "id": node["node_id"],
                "name": node.get("name"),
                "layer": node.get("layer"),
                "layer_name": node.get("layer_name"),
                "io_sector": node.get("io_sector"),
                "io_sector_code": node.get("io_sector_code"),
                "companies": node_companies,
                "covered": bool(node_companies),
            }
        )

    edge_payload = [
        {
            "from": edge.get("from_node"),
            "to": edge.get("to_node"),
            "weight": edge.get("weight"),
            "confidence": edge.get("confidence"),
            "relation": edge.get("relation"),
            "io": edge.get("io_coefficient"),
        }
        for edge in edges
    ]

    summary = {
        "nodes": len(node_payload),
        "edges": len(edge_payload),
        "companies": len({company.get("ts_code") for company in companies}),
        "empty_nodes": sum(1 for node in node_payload if not node["covered"]),
        "low_confidence": sum(
            1 for company in companies if (company.get("confidence") or 1) <= 0.7
        ),
    }

    return {
        "success": True,
        "data": _json_safe(
            {
                "chain": chain,
                "version": version,
                "nodes": node_payload,
                "edges": edge_payload,
                "summary": summary,
            }
        ),
    }


@router.post("/{chain}/simulate")
def simulate_chain(
    chain: str,
    body: SimulateRequest,
    version: Optional[str] = Query(None, description="默认取该链最新版本"),
    current_user: Dict[str, Any] = Depends(get_current_active_user),
):
    """Propagate an event from a shocked node and return per-node impacts."""
    if body.shock_type not in SHOCK_TYPES:
        raise HTTPException(
            status_code=400, detail=f"shock_type must be one of {SHOCK_TYPES}"
        )
    data = get_data_db()
    version = _resolve_version(data, chain, version)
    nodes, edges = _load_graph(data, chain, version)
    try:
        result = propagate_impacts(
            nodes,
            edges,
            body.node_id,
            body.shock,
            shock_type=body.shock_type,
            pass_through=body.pass_through,
            max_depth=body.max_depth,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "success": True,
        "data": _json_safe({"chain": chain, "version": version, **result}),
    }


@router.post("/{chain}/interpret")
def interpret_simulation(
    chain: str,
    body: InterpretRequest,
    version: Optional[str] = Query(None, description="默认取该链最新版本"),
    current_user: Dict[str, Any] = Depends(get_current_active_user),
):
    """Queue a plain-language interpretation task for quant-analyzer.

    quant-api does not call the LLM itself: like every other analysis feature it
    writes an ``analysis_tasks`` document, and the analyzer worker claims it,
    resolves the task owner's credentials, and calls the model.
    """
    if body.shock_type not in SHOCK_TYPES:
        raise HTTPException(
            status_code=400, detail=f"shock_type must be one of {SHOCK_TYPES}"
        )
    data = get_data_db()
    version = _resolve_version(data, chain, version)
    nodes, edges = _load_graph(data, chain, version)
    try:
        result = propagate_impacts(
            nodes,
            edges,
            body.node_id,
            body.shock,
            shock_type=body.shock_type,
            pass_through=body.pass_through,
            max_depth=body.max_depth,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    event: Optional[Dict[str, Any]] = None
    if body.event_id:
        event = data[EVENT_COLLECTION].find_one(
            {
                "chain": chain,
                "chain_version": version,
                "event_id": body.event_id,
            },
            {
                "_id": 0,
                "event_id": 1,
                "name": 1,
                "date": 1,
                "shocked_node": 1,
                "shock_type": 1,
                "shock": 1,
                "realized_by_stage": 1,
                "realized_n": 1,
                "realized_source": 1,
            },
        )
        if not event:
            raise HTTPException(
                status_code=404, detail=f"event not found: {body.event_id}"
            )

    simulation_payload = {
        "event_node": result["event_node"],
        "event_name": result["event_name"],
        "shock": result["shock"],
        "shock_type": result["shock_type"],
        "pass_through": result["pass_through"],
        "nodes_reached": result["nodes_reached"],
        "by_stage": result["by_stage"],
        "top_impacts": [
            {
                "node_id": row.get("node_id"),
                "name": row.get("name"),
                "stage": row.get("stage"),
                "impact": row.get("impact"),
            }
            for row in result["impacts"][:10]
        ],
    }
    task_doc = build_task_doc(
        current_user=current_user,
        task_type="chain_interpret",
        priority=20,
        params={
            "chain": chain,
            "version": version,
            "simulation": simulation_payload,
            "event": event,
        },
        source="industry_chain_simulator",
    )
    inserted = get_db_collections()["analysis_tasks"].insert_one(task_doc)
    return {
        "success": True,
        "data": {
            "task_id": str(inserted.inserted_id),
            "status": "pending",
            "task_type": "chain_interpret",
        },
    }


@router.get("/{chain}/events")
def list_chain_events(
    chain: str,
    version: Optional[str] = Query(None, description="默认取该链最新版本"),
    current_user: Dict[str, Any] = Depends(get_current_active_user),
):
    """Historical event presets with realized DiD results (for the simulator)."""
    data = get_data_db()
    version = _resolve_version(data, chain, version)
    rows = list(
        data[EVENT_COLLECTION].find(
            {"chain": chain, "chain_version": version},
            {"_id": 0, "updated_at": 0},
        ).sort("date", 1)
    )
    return {
        "success": True,
        "data": _json_safe(
            {
                "chain": chain,
                "version": version,
                "events": [
                    {
                        "event_id": row.get("event_id"),
                        "name": row.get("name"),
                        "date": row.get("date"),
                        "shocked_node": row.get("shocked_node"),
                        "shock_type": row.get("shock_type"),
                        "shock": row.get("shock"),
                        "realized_by_stage": row.get("realized_by_stage") or {},
                        "realized_n": row.get("realized_n") or {},
                        "realized_source": row.get("realized_source"),
                    }
                    for row in rows
                ],
            }
        ),
    }
