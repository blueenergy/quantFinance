"""东财概念盘中/收盘统一口径 + 申万行业独立口径。"""
from datetime import datetime
from typing import Any, Dict, List

import pytest

from services import hot_topic_tree as htt


class _Coll:
    def __init__(self, docs: List[Dict[str, Any]] | None = None):
        self.docs = list(docs or [])

    def find_one(self, query=None, projection=None, sort=None):  # noqa: ANN001
        for doc in self.docs:
            if not query or all(doc.get(k) == v for k, v in query.items()):
                return doc
        return None

    def find(self, query=None, projection=None):  # noqa: ANN001
        out = []
        for doc in self.docs:
            if not query or all(doc.get(k) == v for k, v in query.items()):
                out.append(doc)
        return out


class _DB(dict):
    def __getitem__(self, key: str):
        return self.setdefault(key, _Coll())


def _snapshot_payload():
    return {
        "date": "20261224",
        "snapshot_at": datetime(2026, 12, 24, 10, 30, 0),
        "industry_boards": [
            {"code": "BK0433", "name": "农林牧渔"},
            {"code": "BK0473", "name": "计算机设备"},
        ],
        "boards": [
            {"code": "BK004", "name": "水产概念", "pct_change": 2.0, "net_amount": 1.5, "up_num": 5, "down_num": 2},
            {"code": "BK001", "name": "彩票概念", "pct_change": 0.5, "net_amount": 0.1, "up_num": 5, "down_num": 5},
            {"code": "BK002", "name": "体外诊断概念", "pct_change": 1.0, "net_amount": 0.2, "up_num": 3, "down_num": 4},
            {"code": "BK005", "name": "华为概念", "pct_change": 3.0, "net_amount": 5.0, "up_num": 10, "down_num": 1},
        ],
    }


def _concept_db():
    db = _DB()
    db["concept_board_intraday"] = _Coll([_snapshot_payload()])
    db["daily_limit_up"] = _Coll([
        {
            "date": "20261224", "symbol": "002086.SZ", "name": "东方海洋",
            "status": "limit_up", "industry": "农林牧渔", "streak": 1,
            "seal_amount": 323000000, "limit_up_time": "093200",
        },
        {
            "date": "20261224", "symbol": "002696.SZ", "name": "百洋股份",
            "status": "limit_up", "industry": "农林牧渔", "streak": 2,
            "seal_amount": 100000000, "limit_up_time": "093500",
        },
        {
            "date": "20261224", "symbol": "600467.SH", "name": "好当家",
            "status": "limit_up", "industry": "农林牧渔", "streak": 1,
            "seal_amount": 80000000, "limit_up_time": "094000",
        },
        {
            "date": "20261224", "symbol": "002197.SZ", "name": "证通电子",
            "status": "limit_up", "industry": "计算机设备", "streak": 1,
            "seal_amount": 17000000, "limit_up_time": "093800",
        },
        {
            "date": "20261224", "symbol": "000001.SZ", "name": "新涨停",
            "status": "limit_up", "industry": "计算机设备", "streak": 1,
            "seal_amount": 10000000, "limit_up_time": "103000",
        },
    ])
    db["concept_stock_map"] = _Coll([
        {"date": "20261224", "symbol": "002086.SZ", "concepts": [
            {"code": "BK004", "name": "水产概念"}, {"code": "BK002", "name": "体外诊断概念"},
        ]},
        {"date": "20261224", "symbol": "002696.SZ", "concepts": [{"code": "BK004", "name": "水产概念"}]},
        {"date": "20261224", "symbol": "600467.SH", "concepts": [{"code": "BK004", "name": "水产概念"}]},
        {"date": "20261224", "symbol": "002197.SZ", "concepts": [
            {"code": "BK005", "name": "华为概念"}, {"code": "BK001", "name": "彩票概念"},
        ]},
        {"date": "20261224", "symbol": "000001.SZ", "concepts": [{"code": "BK001", "name": "彩票概念"}]},
    ])
    db["limit_up_ladder"] = _Coll([
        {"date": "20261224", "indicators": {"sentiment_score": 62}, "created_at": datetime(2026, 12, 24, 10, 29, 0)},
    ])
    return db


def _drivers():
    return {
        "002086.SZ": {"tag": "水产养殖+秘鲁渔业事件催化", "text": "水产养殖 海洋渔业及水产题材辨识度"},
        "002696.SZ": {"tag": "水产养殖概念逆市涨停", "text": "水产养殖概念逆市涨停 布局水产养殖"},
        "002197.SZ": {"tag": "华为算力异动+资金回封", "text": "华为算力异动 华为算力概念局部异动"},
    }


@pytest.mark.unit
def test_resolve_industry_name_restores_truncated_hybk():
    names = htt._industry_names([
        {"name": "汽车零部件"}, {"name": "计算机设备"}, {"name": "农林牧渔"},
        {"name": "非金属材料Ⅲ"}, {"name": "非金属材料Ⅱ"}, {"name": "银行Ⅲ"}, {"name": "银行Ⅱ"},
    ])
    assert htt._resolve_industry_name("汽车零部", names) == "汽车零部件"
    assert htt._resolve_industry_name("计算机设备", names) == "计算机设备"
    assert htt._resolve_industry_name("未知行业", names) == "未知行业"
    # 截断名同时匹配Ⅱ/Ⅲ时取最短（Ⅱ）匹配，与涨停池行业口径一致
    assert htt._resolve_industry_name("非金属材", names) == "非金属材料Ⅱ"
    assert htt._resolve_industry_name("银行", names) == "银行Ⅱ"


@pytest.mark.unit
def test_concept_intraday_tree_strict_validation_and_parent(monkeypatch):
    import db as db_module

    monkeypatch.setattr(db_module, "get_data_db", _concept_db)
    monkeypatch.setattr(htt, "_load_limit_up_drivers", lambda td: _drivers())
    monkeypatch.setattr(htt, "_load_analysis_freshness", lambda td: {
        "analysis_updated_at": "2026-12-24T10:32:00",
        "analysis_bucket": "202612241033",
    })
    monkeypatch.setattr(htt, "load_events", lambda td: [])

    tree = htt.build_concept_intraday_tree("20261224")
    assert tree is not None
    assert tree["meta"]["mode"] == "concept_intraday"
    assert tree["meta"]["data_updated_at"] == "2026-12-24T10:30:00"
    assert tree["meta"]["driver_validation"]["strict"] is True
    assert tree["meta"]["driver_validation"]["analysis_bucket"] == "202612241033"
    assert tree["meta"]["driver_validation"]["analysis_updated_at"] == "2026-12-24T10:32:00"
    # 600467 与 000001 尚无归因：严格口径下不展示其命中。
    assert set(tree["meta"]["driver_validation"]["pending_symbols"]) == {"600467.SH", "000001.SZ"}

    branches = {b["name"]: b for b in tree["branches"]}
    assert set(branches) == {"农林牧渔", "计算机设备"}
    leaves = {c["name"]: c for b in tree["branches"] for c in b["children"]}
    assert set(leaves) == {"水产概念", "华为概念"}

    water = leaves["水产概念"]
    assert water["limit_up_count"] == 2
    assert set(water["hit_symbols"]) == {"002086.SZ", "002696.SZ"}
    assert water["leader"]["symbol"] == "002696.SZ"
    assert water["max_streak"] == 2
    assert all(h["verified"] is True for h in water["hit_details"])

    huawei = leaves["华为概念"]
    assert huawei["limit_up_count"] == 1
    assert huawei["leader"]["driver_tag"] == "华为算力异动+资金回封"
    assert "彩票概念" not in leaves
    assert "体外诊断概念" not in leaves


@pytest.mark.unit
def test_concept_intraday_returns_none_without_snapshot(monkeypatch):
    import db as db_module

    empty = _DB()
    empty["concept_board_intraday"] = _Coll([])
    monkeypatch.setattr(db_module, "get_data_db", lambda: empty)
    assert htt.build_concept_intraday_tree("20261224") is None


@pytest.mark.unit
def test_load_analysis_freshness_reads_analysis_tasks_not_limit_up_analysis(monkeypatch):
    import db as db_module

    seen = {}

    class _Tasks:
        def find_one(self, query, projection=None, sort=None):  # noqa: ANN001
            seen["query"] = query
            return {
                "completed_at": datetime(2026, 12, 24, 10, 32, 10),
                "params": {"bucket": "202612241033"},
            }

    monkeypatch.setattr(
        db_module,
        "get_db_collections",
        lambda: {"analysis_tasks": _Tasks()},
    )
    out = htt._load_analysis_freshness("20261224")
    assert out == {
        "analysis_updated_at": "2026-12-24T10:32:10",
        "analysis_bucket": "202612241033",
    }
    assert seen["query"]["type"] == "limit_up_sector_batch"
    assert seen["query"]["params.date"] == "20261224"


@pytest.mark.unit
@pytest.mark.parametrize("eod,expected_mode", [(False, "intraday"), (True, "sw_eod")])
def test_sw_tree_uses_true_membership_and_isolated_modes(monkeypatch, eod, expected_mode):
    import db as db_module

    db = _DB()
    db["daily_limit_up"] = _Coll([
        {"date": "20261224", "symbol": "002101.SZ", "name": "广东鸿图", "status": "limit_up",
         "streak": 2, "seal_amount": 200000000, "limit_up_time": "093000"},
        {"date": "20261224", "symbol": "600467.SH", "name": "好当家", "status": "limit_up",
         "streak": 1, "seal_amount": 80000000, "limit_up_time": "094000"},
        {"date": "20261224", "symbol": "002242.SZ", "name": "九阳股份", "status": "broken",
         "streak": 1, "seal_amount": 0, "limit_up_time": "100000"},
    ])
    db["sw_index_member"] = _Coll([
        {"con_code": "002101.SZ", "l1_name": "汽车", "l2_name": "汽车零部件", "out_date": None},
        {"con_code": "600467.SH", "l1_name": "农林牧渔", "l2_name": "渔业", "out_date": None},
        {"con_code": "002242.SZ", "l1_name": "家用电器", "l2_name": "小家电", "out_date": None},
        {"con_code": "002101.SZ", "l1_name": "旧行业", "l2_name": "旧", "out_date": "20200101"},
    ])
    db["limit_up_ladder"] = _Coll([])
    monkeypatch.setattr(db_module, "get_data_db", lambda: db)
    monkeypatch.setattr(htt, "load_events", lambda td: [])
    monkeypatch.setitem(htt._SW_MEMBERSHIP_CACHE, "at", 0.0)
    monkeypatch.setitem(htt._SW_MEMBERSHIP_CACHE, "map", {})

    tree = htt.build_sw_tree("20261224", eod=eod)
    assert tree is not None
    assert tree["meta"]["mode"] == expected_mode
    assert tree["meta"]["taxonomy"] == "shenwan"
    branches = {b["name"]: b for b in tree["branches"]}
    assert set(branches) == {"汽车", "农林牧渔"}
    leaves = {c["name"]: c for b in tree["branches"] for c in b["children"]}
    assert set(leaves) == {"汽车零部件", "渔业"}
    assert leaves["汽车零部件"]["limit_up_count"] == 1
    assert leaves["汽车零部件"]["max_streak"] == 2
    assert "旧" not in leaves


class _ReplaceColl:
    def __init__(self):
        self.calls = []

    def replace_one(self, key, doc, upsert=False):  # noqa: ANN001
        self.calls.append((key, doc))


@pytest.mark.unit
def test_save_tree_isolates_modes_and_snapshot_minute(monkeypatch):
    coll = _ReplaceColl()
    monkeypatch.setattr(htt, "collection", lambda: coll)
    htt.save_tree({
        "branches": [], "stats": {}, "meta": {"mode": "concept_intraday", "trade_date": "20261224"},
    })
    htt.save_tree({
        "branches": [], "stats": {}, "meta": {"mode": "sw_eod", "trade_date": "20261224"},
    })
    key1, doc1 = coll.calls[0]
    assert key1["mode"] == "concept_intraday"
    assert "snapshot_minute" in key1 and doc1["snapshot_minute"] == key1["snapshot_minute"]
    key2, doc2 = coll.calls[1]
    assert key2 == {"mode": "sw_eod", "trade_date": "20261224"}
    assert "snapshot_minute" not in doc2
