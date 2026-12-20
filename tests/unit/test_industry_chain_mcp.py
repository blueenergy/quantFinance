"""Unit tests for the industry-chain MCP payload helpers."""

import pytest

from routers.hermes_quant_tools import read_router
from services.industry_chain_mcp import (
    CAVEATS,
    ChainNotFound,
    get_chain_payload,
    list_chains_payload,
    simulate_chain_payload,
)

NODES = [
    {"node_id": "ore", "name": "铜矿", "layer": 0, "layer_name": "原材料", "stage": "miner", "aliases": ["铜精矿"], "io_sector": "有色金属矿采选", "io_sector_code": "009"},
    {"node_id": "anode", "name": "粗铜", "layer": 1, "layer_name": "冶炼", "stage": "smelter"},
    {"node_id": "wire", "name": "铜线", "layer": 2, "layer_name": "加工", "stage": "fabricator"},
]
EDGES = [
    {"from_node": "ore", "to_node": "anode", "weight": 1.0, "confidence": 0.9, "relation": "input_of", "weight_source": "manual_v0", "io_coefficient": 0.42},
    {"from_node": "anode", "to_node": "wire", "weight": 0.5, "confidence": 0.8, "relation": "input_of", "weight_source": "manual_v0", "io_coefficient": None},
]
COMPANIES = [
    {
        "ts_code": "601899.SH",
        "name": "紫金矿业",
        "node_id": "ore",
        "confidence": 0.9,
        "revenue_share": None,
        "revenue_share_period": "20251231",
        "revenue_share_source": "tushare_fina_mainbz",
        "profit_share": 0.43,
        "profit_share_period": "20251231",
        "profit_share_source": "tushare_fina_mainbz",
    },
    {
        "ts_code": "600362.SH",
        "name": "江西铜业",
        "node_id": "anode",
        "confidence": 0.6,
        "revenue_share": 0.2,
        "revenue_share_period": "20251231",
        "revenue_share_source": "tushare_fina_mainbz",
        "profit_share": None,
        "profit_share_period": None,
        "profit_share_source": None,
    },
]
EVENTS = [
    {"event_id": "2023-11-28", "name": "Cobre Panama 停产", "date": "2023-11-28", "shocked_node": "ore", "shock_type": "supply", "shock": 0.0146, "realized_by_stage": {"miner": 4.03}, "realized_n": {"miner": 4}, "realized_source": "reports/copper.md"},
]


class _FakeCollection:
    def __init__(self, docs):
        self.docs = list(docs)

    def find(self, query=None, projection=None):
        return [dict(doc) for doc in self.docs if self._matches(doc, query or {})]

    def find_one(self, query=None, projection=None, sort=None):
        rows = self.find(query, projection)
        if sort:
            field, direction = sort[0]
            rows.sort(key=lambda row: str(row.get(field) or ""), reverse=direction < 0)
        return rows[0] if rows else None

    @staticmethod
    def _matches(doc, query):
        for key, expected in query.items():
            value = doc.get(key)
            if isinstance(expected, dict):
                if "$in" in expected and value not in expected["$in"]:
                    return False
                continue
            if value != expected:
                return False
        return True


class _FakeData:
    def __init__(self):
        self.collections = {
            "chain_node": _FakeCollection(
                [
                    {**node, "chain": "copper", "chain_version": "v0"}
                    for node in NODES
                ]
                + [
                    {"node_id": "hot_metal", "name": "热轧", "layer": 1, "stage": "fabricator", "chain": "steel", "chain_version": "v0"}
                ]
            ),
            "chain_edge": _FakeCollection(
                [
                    {**edge, "chain": "copper", "chain_version": "v0"}
                    for edge in EDGES
                ]
            ),
            "company_product": _FakeCollection(
                [
                    {**company, "chain": "copper", "chain_version": "v0"}
                    for company in COMPANIES
                ]
            ),
            "chain_event": _FakeCollection(
                [{**event, "chain": "copper", "chain_version": "v0"} for event in EVENTS]
            ),
            "stock_info": _FakeCollection([
                {
                    "ts_code": "601899.SH",
                    "sw_l1": "有色金属",
                    "sw_l1_code": "801050.SI",
                    "sw_l2": "工业金属",
                    "sw_l2_code": "801055.SI",
                    "sw_l3": "铜",
                    "sw_l3_code": "850552.SI",
                },
                {
                    "ts_code": "600362.SH",
                    "sw_l1": "有色金属",
                    "sw_l1_code": "801050.SI",
                    "sw_l2": "工业金属",
                    "sw_l2_code": "801055.SI",
                    "sw_l3": "铜",
                    "sw_l3_code": "850552.SI",
                },
            ]),
        }

    def __getitem__(self, name):
        return self.collections[name]

    def get(self, name, default=None):
        return self.collections.get(name, default)


def test_list_chains_reports_counts_and_labels():
    payload = list_chains_payload(_FakeData())
    assert payload["success"] is True
    assert payload["count"] == 2
    rows = {row["chain"]: row for row in payload["data"]["chains"]}
    assert rows["copper"] == {
        "chain": "copper",
        "label": "铜",
        "version": "v0",
        "nodes": 3,
        "edges": 2,
        "companies": 2,
        "events": 1,
    }
    assert rows["steel"]["nodes"] == 1
    assert rows["steel"]["edges"] == 0
    assert payload["notes"] == CAVEATS


def test_get_chain_returns_graph_with_stage_companies_events():
    payload = get_chain_payload(_FakeData(), "copper")
    data = payload["data"]
    assert data["version"] == "v0"
    assert data["summary"] == {
        "nodes": 3,
        "edges": 2,
        "companies": 2,
        "events": 1,
        "empty_nodes": 1,
        "low_confidence": 1,
        "edges_with_io_coefficient": 1,
    }
    nodes = {row["id"]: row for row in data["nodes"]}
    assert nodes["ore"]["stage"] == "miner"
    assert nodes["ore"]["aliases"] == ["铜精矿"]
    assert nodes["ore"]["companies"][0]["ts_code"] == "601899.SH"
    assert nodes["ore"]["companies"][0]["profit_share"] == 0.43
    assert nodes["ore"]["companies"][0]["profit_share_period"] == "20251231"
    assert nodes["ore"]["companies"][0]["profit_share_source"] == "tushare_fina_mainbz"
    assert nodes["anode"]["companies"][0]["revenue_share"] == 0.2
    assert nodes["anode"]["companies"][0]["revenue_share_period"] == "20251231"
    assert nodes["ore"]["covered"] is True
    assert nodes["ore"]["companies"][0]["sw_l2"] == "工业金属"
    assert nodes["ore"]["sw_indices"] == [
        {
            "level": "L3",
            "name": "铜",
            "index_code": "850552.SI",
            "company_count": 1,
        }
    ]
    assert nodes["wire"]["covered"] is False
    assert nodes["wire"]["sw_indices"] == []
    assert data["edges"][0]["io"] == 0.42
    assert data["events"][0]["realized_by_stage"] == {"miner": 4.03}
    assert "模型 v0 未通过" in payload["notes"][3]
    assert "2025 年报主营构成" in payload["notes"][4]
    assert "sw_indices" in payload["notes"][5]


def test_get_chain_can_skip_events():
    payload = get_chain_payload(_FakeData(), "copper", include_events=False)
    assert payload["data"]["events"] == []
    assert payload["data"]["summary"]["events"] == 0


def test_get_chain_unknown_raises_chain_not_found():
    with pytest.raises(ChainNotFound):
        get_chain_payload(_FakeData(), "unknown")
    with pytest.raises(ChainNotFound):
        get_chain_payload(_FakeData(), "copper", "v9")


def test_simulate_supply_keeps_same_stage_positive_and_downstream_negative():
    payload = simulate_chain_payload(
        _FakeData(), "copper", "ore", shock=0.01, shock_type="supply"
    )
    data = payload["data"]
    assert data["event_name"] == "铜矿"
    assert data["nodes_reached"] == 3
    impacts = {row["node_id"]: row["impact"] for row in data["impacts"]}
    assert impacts["ore"] == pytest.approx(0.01)
    assert impacts["anode"] == pytest.approx(-0.006)
    assert impacts["wire"] == pytest.approx(-0.0018)
    assert data["by_stage"]["miner"] > 0
    assert data["by_stage"]["smelter"] < 0
    assert data["by_stage"]["fabricator"] < 0


def test_simulate_rejects_bad_inputs():
    with pytest.raises(ValueError):
        simulate_chain_payload(_FakeData(), "copper", "ore", shock_type="bogus")
    with pytest.raises(ValueError):
        simulate_chain_payload(_FakeData(), "copper", "not_a_node")
    with pytest.raises(ChainNotFound):
        simulate_chain_payload(_FakeData(), "unknown", "ore")


def test_read_router_registers_chain_tools_before_dynamic_path():
    routes = [route for route in read_router.routes if "industry-chain" in getattr(route, "path", "")]
    by_path = {route.path: route for route in routes}
    assert "/hermes-tools/industry-chain/list" in by_path
    assert "/hermes-tools/industry-chain/{chain}" in by_path
    assert "/hermes-tools/industry-chain/{chain}/simulate" in by_path
    assert by_path["/hermes-tools/industry-chain/list"].operation_id == "industry_chain_list"
    assert by_path["/hermes-tools/industry-chain/{chain}"].operation_id == "industry_chain_get"
    assert (
        by_path["/hermes-tools/industry-chain/{chain}/simulate"].operation_id
        == "industry_chain_simulate"
    )
    paths = [route.path for route in read_router.routes]
    assert paths.index("/hermes-tools/industry-chain/list") < paths.index(
        "/hermes-tools/industry-chain/{chain}"
    )
