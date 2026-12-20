"""Unit tests for the read-only industry-chain REST router."""

from fastapi.testclient import TestClient

NODES = [
    {"node_id": "ore", "name": "铜矿", "layer": 0, "layer_name": "原材料", "stage": "miner"},
    {"node_id": "cable", "name": "电缆", "layer": 2, "layer_name": "加工", "stage": "fabricator"},
]
EDGES = [
    {"from_node": "ore", "to_node": "cable", "weight": 0.5, "confidence": 0.8, "relation": "input_of", "io_coefficient": None},
]
COMPANIES = [
    {
        "ts_code": "603606.SH",
        "name": "东方电缆",
        "node_id": "cable",
        "confidence": 0.9,
        "revenue_share": 0.9307,
        "revenue_share_period": "20251231",
        "revenue_share_source": "tushare_fina_mainbz",
        "profit_share": 0.9169,
        "profit_share_period": "20251231",
        "profit_share_source": "tushare_fina_mainbz",
    },
    {
        "ts_code": "600522.SH",
        "name": "中天科技",
        "node_id": "cable",
        "confidence": 0.9,
        "revenue_share": None,
        "revenue_share_period": "20251231",
        "revenue_share_source": "tushare_fina_mainbz",
        "profit_share": None,
        "profit_share_period": None,
        "profit_share_source": None,
    },
]


class _FakeCollection:
    def __init__(self, docs):
        self.docs = docs

    def find(self, query=None, projection=None):
        return [
            dict(doc)
            for doc in self.docs
            if all(doc.get(key) == value for key, value in (query or {}).items())
        ]

    def find_one(self, query=None, projection=None, sort=None):
        rows = self.find(query, projection)
        return rows[0] if rows else None


class _FakeData:
    def __init__(self):
        self.collections = {
            "chain_node": _FakeCollection(
                [{**node, "chain": "copper", "chain_version": "v0"} for node in NODES]
            ),
            "chain_edge": _FakeCollection(
                [{**edge, "chain": "copper", "chain_version": "v0"} for edge in EDGES]
            ),
            "company_product": _FakeCollection(
                [{**company, "chain": "copper", "chain_version": "v0"} for company in COMPANIES]
            ),
        }

    def __getitem__(self, name):
        return self.collections[name]


def test_get_chain_returns_share_fields_and_periods(monkeypatch):
    from auth import get_current_active_user
    from main import app
    from routers import industry_chain as mod

    monkeypatch.setattr(mod, "get_data_db", lambda: _FakeData())
    app.dependency_overrides[get_current_active_user] = lambda: {
        "id": "000000000000000000000001",
        "username": "tester",
    }
    client = TestClient(app)
    try:
        response = client.get("/api/chain/copper?version=v0")
    finally:
        app.dependency_overrides.pop(get_current_active_user, None)

    assert response.status_code == 200
    nodes = {row["id"]: row for row in response.json()["data"]["nodes"]}
    companies = {row["ts_code"]: row for row in nodes["cable"]["companies"]}
    east = companies["603606.SH"]
    assert east["revenue_share"] == 0.9307
    assert east["revenue_share_period"] == "20251231"
    assert east["revenue_share_source"] == "tushare_fina_mainbz"
    assert east["profit_share"] == 0.9169
    assert east["profit_share_period"] == "20251231"
    assert east["profit_share_source"] == "tushare_fina_mainbz"
    zhongtian = companies["600522.SH"]
    assert zhongtian["profit_share"] is None
    assert zhongtian["profit_share_period"] is None
