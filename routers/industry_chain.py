"""Read-only industry-chain graph API.

The chain graph is owned by ``quant-industry-chain``; this router only reads
the derived collections in ``quant_data`` and reshapes them for the dashboard.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from auth import get_current_active_user
from db import get_data_db
from routers.stock import _json_safe

router = APIRouter()

NODE_COLLECTION = "chain_node"
EDGE_COLLECTION = "chain_edge"
COMPANY_COLLECTION = "company_product"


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

    if not version:
        latest = data[NODE_COLLECTION].find_one(
            {"chain": chain}, sort=[("updated_at", -1)]
        )
        if not latest:
            raise HTTPException(status_code=404, detail=f"chain not found: {chain}")
        version = latest.get("chain_version")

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
