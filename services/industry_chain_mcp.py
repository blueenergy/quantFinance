"""Read-only MCP views over the industry-chain graph.

The graph is owned by ``quant-industry-chain`` (taxonomy -> quant_data
``chain_node`` / ``chain_edge`` / ``company_product`` / ``chain_event``).  This
module only reshapes those documents for the ``wukong-quant-read`` MCP tools;
it never writes.  ``routers/industry_chain.py`` keeps serving the dashboard
with its user-JWT endpoints.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from .chain_simulation import SHOCK_TYPES, propagate_impacts

NODE_COLLECTION = "chain_node"
EDGE_COLLECTION = "chain_edge"
COMPANY_COLLECTION = "company_product"
EVENT_COLLECTION = "chain_event"

CHAIN_LABELS: Dict[str, str] = {
    "lithium_battery": "锂电池",
    "steel": "钢铁",
    "aluminum": "铝",
    "copper": "铜",
    "semiconductor": "半导体",
    "petrochemical": "石油化工",
}

CAVEATS: List[str] = [
    "节点、边权重与公司映射为人工 v0（weight_source=manual_v0，公司 source=manual_v0），不是自动抽取；"
    "每条边/公司映射带 confidence，引用时请保留。",
    "io_coefficient 来自 2020 年 153 部门投入产出表（sector 级先验），只有部分边有；无该字段的边只有人工权重。",
    "节点标签层（layer）与环节角色（stage）来自 taxonomy；设备类投入按 capex 输入建模。",
    "事件传导模型 v0 未通过事件级验证（15 个历史事件节点 IC≈0）：simulate 结果只表示链路上的方向与"
    "相对量级（impact=上游冲击 × edge.weight × pass_through 逐跳衰减），不是收益预测，也不构成交易信号。",
    "公司映射只是候选暴露：revenue_share / profit_share 多数为空（当前仅铜链部分公司回填了 2025 年报主营构成），且行业相关性不能替代公司基本面核验。",
    "nodes[].sw_indices 是把节点映射公司的 stock_info 申万行业（SW2021）按最深层级归并得到的多数行业指数，"
    "只是近似映射（覆盖公司数见 company_count），不是图谱自带归属；行业指数还包含链外公司。",
]


class ChainNotFound(LookupError):
    """Requested chain or chain version is not in quant_data."""


def _docs(collection: Any, query: Dict[str, Any]) -> List[Dict[str, Any]]:
    return list(collection.find(query, {"_id": 0}))


def _stock_sw_map(data: Any, codes: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    collection = data.get("stock_info") if hasattr(data, "get") else None
    wanted = sorted({code for code in codes if code})
    if collection is None or not wanted:
        return {}
    rows = collection.find(
        {"ts_code": {"$in": wanted}},
        {
            "_id": 0,
            "ts_code": 1,
            "sw_l1": 1,
            "sw_l2": 1,
            "sw_l3": 1,
            "sw_l1_code": 1,
            "sw_l2_code": 1,
            "sw_l3_code": 1,
        },
    )
    return {str(row.get("ts_code")): row for row in rows if row.get("ts_code")}


def _deepest_sw(info: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not info:
        return None
    for level in ("L3", "L2", "L1"):
        code = info.get(f"sw_{level.lower()}_code")
        name = info.get(f"sw_{level.lower()}")
        if code and name:
            return {"level": level, "name": name, "index_code": code}
    return None


def _resolve_version(data: Any, chain: str, version: Optional[str]) -> str:
    if version:
        return version
    latest = data[NODE_COLLECTION].find_one(
        {"chain": chain}, {"_id": 0, "chain_version": 1}, sort=[("updated_at", -1)]
    )
    if not latest or not latest.get("chain_version"):
        raise ChainNotFound(f"chain not found: {chain}")
    return str(latest["chain_version"])


def _load_nodes_edges(data: Any, chain: str, version: str) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    nodes = _docs(data[NODE_COLLECTION], {"chain": chain, "chain_version": version})
    if not nodes:
        raise ChainNotFound(f"chain version not found: {chain} {version}")
    edges = _docs(data[EDGE_COLLECTION], {"chain": chain, "chain_version": version})
    return nodes, edges


def list_chains_payload(data: Any) -> Dict[str, Any]:
    """List every (chain, version) with node/edge/company/event counts."""
    nodes = _docs(data[NODE_COLLECTION], {})
    edges = _docs(data[EDGE_COLLECTION], {})
    companies = _docs(data[COMPANY_COLLECTION], {})
    events = _docs(data[EVENT_COLLECTION], {})

    keys = sorted(
        {
            (doc.get("chain"), doc.get("chain_version"))
            for doc in nodes
            if doc.get("chain") and doc.get("chain_version")
        }
    )

    def _count(docs: Sequence[Dict[str, Any]], key: tuple) -> int:
        return sum(
            1
            for doc in docs
            if (doc.get("chain"), doc.get("chain_version")) == key
        )

    rows = []
    for chain, version in keys:
        company_codes = {
            doc.get("ts_code")
            for doc in companies
            if (doc.get("chain"), doc.get("chain_version")) == (chain, version)
            and doc.get("ts_code")
        }
        rows.append(
            {
                "chain": chain,
                "label": CHAIN_LABELS.get(chain, chain),
                "version": version,
                "nodes": _count(nodes, (chain, version)),
                "edges": _count(edges, (chain, version)),
                "companies": len(company_codes),
                "events": _count(events, (chain, version)),
            }
        )
    return {
        "success": True,
        "count": len(rows),
        "data": {"chains": rows},
        "notes": CAVEATS,
    }


def get_chain_payload(
    data: Any,
    chain: str,
    version: Optional[str] = None,
    *,
    include_events: bool = True,
) -> Dict[str, Any]:
    """Return nodes (with company mappings), edges, events and data caveats."""
    resolved = _resolve_version(data, chain, version)
    nodes, edges = _load_nodes_edges(data, chain, resolved)
    companies = _docs(
        data[COMPANY_COLLECTION], {"chain": chain, "chain_version": resolved}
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
    sw_by_code = _stock_sw_map(
        data, [str(company.get("ts_code")) for company in companies if company.get("ts_code")]
    )

    node_rows = []
    for node in sorted(nodes, key=lambda item: (item.get("layer", 0), item.get("node_id", ""))):
        node_companies = sorted(
            companies_by_node.get(node["node_id"], []),
            key=lambda item: -(item.get("confidence") or 0),
        )
        sw_votes: Dict[tuple, int] = {}
        for company in node_companies:
            info = sw_by_code.get(str(company.get("ts_code")))
            if info:
                company["sw_l1"] = info.get("sw_l1")
                company["sw_l2"] = info.get("sw_l2")
                company["sw_l3"] = info.get("sw_l3")
                company["sw_l3_code"] = info.get("sw_l3_code")
                company["sw_l2_code"] = info.get("sw_l2_code")
                company["sw_l1_code"] = info.get("sw_l1_code")
            deepest = _deepest_sw(info)
            if deepest:
                key = (deepest["level"], deepest["name"], deepest["index_code"])
                sw_votes[key] = sw_votes.get(key, 0) + 1
        sw_indices = [
            {
                "level": level,
                "name": name,
                "index_code": code,
                "company_count": count,
            }
            for (level, name, code), count in sorted(
                sw_votes.items(), key=lambda item: (-item[1], item[0])
            )
        ]
        node_rows.append(
            {
                "id": node["node_id"],
                "name": node.get("name"),
                "layer": node.get("layer"),
                "layer_name": node.get("layer_name"),
                "stage": node.get("stage"),
                "io_sector": node.get("io_sector"),
                "io_sector_code": node.get("io_sector_code"),
                "aliases": list(node.get("aliases") or []),
                "companies": node_companies,
                "sw_indices": sw_indices,
                "covered": bool(node_companies),
            }
        )

    edge_rows = [
        {
            "from": edge.get("from_node"),
            "to": edge.get("to_node"),
            "relation": edge.get("relation"),
            "weight": edge.get("weight"),
            "confidence": edge.get("confidence"),
            "weight_source": edge.get("weight_source"),
            "io": edge.get("io_coefficient"),
        }
        for edge in edges
    ]

    event_rows: List[Dict[str, Any]] = []
    if include_events:
        raw_events = _docs(
            data[EVENT_COLLECTION], {"chain": chain, "chain_version": resolved}
        )
        raw_events.sort(key=lambda row: str(row.get("date") or ""))
        event_rows = [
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
            for row in raw_events
        ]

    summary = {
        "nodes": len(node_rows),
        "edges": len(edge_rows),
        "companies": len({row.get("ts_code") for row in companies if row.get("ts_code")}),
        "events": len(event_rows),
        "empty_nodes": sum(1 for node in node_rows if not node["covered"]),
        "low_confidence": sum(
            1 for company in companies if (company.get("confidence") or 1) <= 0.7
        ),
        "edges_with_io_coefficient": sum(
            1 for edge in edge_rows if edge.get("io") is not None
        ),
    }

    return {
        "success": True,
        "data": {
            "chain": chain,
            "label": CHAIN_LABELS.get(chain, chain),
            "version": resolved,
            "summary": summary,
            "nodes": node_rows,
            "edges": edge_rows,
            "events": event_rows,
        },
        "notes": CAVEATS,
    }


def simulate_chain_payload(
    data: Any,
    chain: str,
    node_id: str,
    *,
    shock: float = 0.05,
    shock_type: str = "supply",
    pass_through: float = 0.6,
    max_depth: int = 6,
    version: Optional[str] = None,
) -> Dict[str, Any]:
    """Propagate one shock through the stored graph (pure calculation, no writes)."""
    if shock_type not in SHOCK_TYPES:
        raise ValueError(f"shock_type must be one of {SHOCK_TYPES}")
    resolved = _resolve_version(data, chain, version)
    nodes, edges = _load_nodes_edges(data, chain, resolved)
    result = propagate_impacts(
        nodes,
        edges,
        node_id,
        shock,
        shock_type=shock_type,
        pass_through=pass_through,
        max_depth=max_depth,
    )
    return {
        "success": True,
        "data": {
            "chain": chain,
            "label": CHAIN_LABELS.get(chain, chain),
            "version": resolved,
            **result,
        },
        "notes": CAVEATS,
    }
