"""热点题材树：树组装、事件去重、申万名还原、事件窗口过滤。"""
from datetime import datetime, timedelta

import pytest

from services import hot_topic_tree as htt


def _node(name, l1="电子", heat=10.0, limit_up=5, **extra):
    node = {
        "name": name,
        "l1": l1,
        "heat": heat,
        "limit_up_count": limit_up,
        "max_streak": 1,
        "broken_count": 0,
        "pct_change": None,
        "net_amount": None,
        "leader": None,
        "facts": [],
    }
    node.update(extra)
    return node


# ── 申万名还原 ────────────────────────────────────────────────────

@pytest.mark.unit
def test_resolve_l1_prefers_exact_over_prefix():
    """「半导体」必须命中申万 L2 半导体，不能落到 L3 半导体材料。"""
    exact = {
        "半导体": "电子",
        "半导体材料": "电子",
        "半导体设备": "电子",
        "光学光电子": "电子",
    }
    full, l1 = htt._resolve_l1("半导体", exact)
    assert full == "半导体"
    assert l1 == "电子"


@pytest.mark.unit
def test_resolve_l1_falls_back_to_prefix_for_truncated_names():
    """涨停天梯的 sector 是 4 字截断的，需要前缀还原。"""
    exact = {"光学光电子": "电子", "计算机设备": "计算机"}
    full, l1 = htt._resolve_l1("光学光电", exact)
    assert full == "光学光电子"
    assert l1 == "电子"

    full2, l12 = htt._resolve_l1("计算机设", exact)
    assert full2 == "计算机设备"
    assert l12 == "计算机"


@pytest.mark.unit
def test_resolve_l1_unknown_returns_empty_l1():
    full, l1 = htt._resolve_l1("不存在的板块", {})
    assert full == "不存在的板块"
    assert l1 == ""


# ── 事件去重 ──────────────────────────────────────────────────────

@pytest.mark.unit
def test_attach_events_is_globally_deduplicated():
    """一条事件只挂给热度最高的叶子，不能在多个叶子上重复出现。"""
    leaves = [
        _node("半导体", heat=30.0),
        _node("汽车零部件", l1="汽车", heat=20.0),
    ]
    events = [{"date": "12-01", "title": "黄仁勋12月1日出席美国国会听证会", "importance": 4}]

    htt._attach_events(leaves, events)

    assert len(leaves[0]["events"]) == 1
    assert leaves[0]["events"][0]["title"].startswith("黄仁勋")
    # 第二个叶子热度低，事件已被第一个叶子占用
    assert leaves[1]["events"] == []


@pytest.mark.unit
def test_attach_events_does_not_fall_back_to_branch_alias():
    """没有叶子别名时**不许**用父层泛关键词兜底。

    实测反例：建筑装饰父层配了「证监会/发改委」，结果把
    《违规转让证券案件行政处罚实施规则》挂到了「装修装饰Ⅱ」上 ——
    装修股和证券监管毫无关系。宁可留空让前端退化成盘面事实。
    """
    leaves = [_node("装修装饰Ⅱ", l1="建筑装饰", heat=10.0)]
    events = [
        {
            "date": "11-30",
            "title": "证监会：《违规转让证券案件行政处罚实施规则》，自2026年12月1日起施行",
            "importance": 3,
        }
    ]

    htt._attach_events(leaves, events)

    assert leaves[0]["events"] == []


@pytest.mark.unit
def test_attach_events_still_matches_leaf_alias():
    """去掉兜底后，叶子级别名仍然生效。"""
    leaves = [_node("商业航天", l1="国防军工", heat=10.0)]
    events = [{"date": "12-07", "title": "第十六届中国航展将于12月7日至13日举办", "importance": 3}]

    htt._attach_events(leaves, events)

    assert len(leaves[0]["events"]) == 1


@pytest.mark.unit
def test_attach_events_respects_max_per_leaf():
    leaves = [_node("半导体", heat=30.0)]
    events = [
        {"date": "12-01", "title": "黄仁勋12月1日出席美国国会听证会", "importance": 4},
        {"date": "12-10", "title": "台积电公布11月销售额", "importance": 3},
        {"date": "12-06", "title": "摩尔线程(688795.SH) 限售解禁", "importance": 4},
    ]

    htt._attach_events(leaves, events, max_events_per_leaf=2)

    assert len(leaves[0]["events"]) == 2


# ── 树组装 ────────────────────────────────────────────────────────

@pytest.mark.unit
def test_assemble_limits_leaves_per_branch_and_branch_count():
    nodes = []
    for i in range(5):
        nodes.append(_node(f"电子概念{i}", l1="电子", heat=50.0 - i))
    for i in range(5):
        nodes.append(_node(f"计算机概念{i}", l1="计算机", heat=40.0 - i))
    for i in range(5):
        nodes.append(_node(f"军工概念{i}", l1="国防军工", heat=30.0 - i))
    # 分支数超过上限时必须被裁掉（这里给 8 个分支 > MAX_BRANCHES）
    for l1, base in (("电力设备", 20.0), ("有色金属", 19.0), ("通信", 18.0), ("汽车", 17.0)):
        for i in range(4):
            nodes.append(_node(f"{l1}概念{i}", l1=l1, heat=base - i))

    tree = htt._assemble(nodes, [], {}, {"mode": "intraday", "trade_date": "20261127"})

    assert len(tree["branches"]) == htt.MAX_BRANCHES
    # 热度最高的分支必须保留
    assert tree["branches"][0]["name"] == "电子"
    for branch in tree["branches"]:
        assert len(branch["children"]) <= htt.MAX_LEAVES_PER_BRANCH


@pytest.mark.unit
def test_assemble_orders_branches_by_heat():
    nodes = [
        _node("冷门", l1="环保", heat=1.0),
        _node("热门", l1="电子", heat=99.0),
    ]
    tree = htt._assemble(nodes, [], {}, {})
    assert tree["branches"][0]["name"] == "电子"


@pytest.mark.unit
def test_assemble_keeps_l1_even_when_missing():
    tree = htt._assemble([_node("未知", l1="", heat=1.0)], [], {}, {})
    assert tree["branches"][0]["name"] == "未分类"


# ── 事件窗口 ──────────────────────────────────────────────────────

@pytest.mark.unit
def test_event_date_str_handles_datetime_and_string():
    assert htt._event_date_str(datetime(2026, 12, 1, 9, 30)) == "12-01"
    assert htt._event_date_str("2026-12-01 16:00:00") == "12-01"
    assert htt._event_date_str("20261201") == "12-01"


@pytest.mark.unit
def test_event_sort_date_handles_both_types():
    assert htt._event_sort_date(datetime(2026, 12, 1)) == "2026-12-01"
    assert htt._event_sort_date("2026-12-01 16:00:00") == "2026-12-01"
    assert htt._event_sort_date("20261201") == "2026-12-01"


# ── 数值健壮性 ────────────────────────────────────────────────────

@pytest.mark.unit
def test_num_handles_nan_and_none():
    assert htt._num(None) == 0.0
    assert htt._num("abc") == 0.0
    assert htt._num(float("nan")) == 0.0
    assert htt._num(float("inf")) == 0.0
    assert htt._num("3.5") == 3.5


@pytest.mark.unit
def test_int_handles_bad_input():
    assert htt._int(None) == 0
    assert htt._int("7") == 7
    assert htt._int(float("nan")) == 0


# ── 技术性概念过滤 ────────────────────────────────────────────────

@pytest.mark.unit
def test_technical_concepts_are_filtered():
    """技术性/统计性板块不是题材，留着会占满热度榜。"""
    for name in ("昨日连板", "历史新高", "破增发价股", "融资融券", "HS300_", "大盘股"):
        assert any(p in name for p in htt.TECH_CONCEPT_PAT), name

    for name in ("半导体概念", "固态电池", "充电桩", "商业航天", "钙钛矿电池"):
        assert not any(p in name for p in htt.TECH_CONCEPT_PAT), name


@pytest.mark.unit
def test_statistical_concepts_leaked_in_20261223_backfill_are_filtered():
    """2026-12-23 回填暴露的统计/风格类概念应被过滤，且不误伤真实题材。"""
    for name in (
        "最近多板", "趋势股", "百日新高", "近期新高", "近期新低",
        "股东户数增加", "股东户数减少", "低市净率", "高市净率", "2026中报扭亏",
        "定增预案", "定向增发", "低市盈率", "高市盈率", "近期强势", "近期弱势",
        "强势股", "弱势股", "微利股", "绩优股", "高送转", "员工持股",
        "昨日连板", "昨日涨停", "昨日炸板", "昨日触板", "两融标的",
    ):
        assert any(p in name for p in htt.TECH_CONCEPT_PAT), name

    for name in ("机器人概念", "华为概念", "低空经济", "固态电池", "商业航天", "新消费"):
        assert not any(p in name for p in htt.TECH_CONCEPT_PAT), name


# ── 收盘口径 limit_list_d 空表时本地兜底 ─────────────────────────────

class _LocalLimitUpCollection:
    def __init__(self, docs):
        self.docs = docs

    def find(self, query=None, projection=None):
        rows = [
            d for d in self.docs
            if d.get("date") == (query or {}).get("date")
            and d.get("status") != "broken"
        ]
        return rows


@pytest.mark.unit
def test_limit_up_from_local_maps_daily_limit_up_fields(monkeypatch):
    import db as db_module

    rows = [
        {
            "date": "20261222", "symbol": "000001.SZ", "name": "某股", "status": "limit_up",
            "limit_reason": "农化制品", "seal_amount": 31374613, "open_count": 0,
            "streak": 2, "limit_up_time": 111130,
        },
        {
            "date": "20261222", "symbol": "000002.SZ", "name": "炸板股", "status": "broken",
            "streak": 1, "seal_amount": 0,
        },
    ]
    monkeypatch.setattr(db_module, "get_data_db", lambda: {"daily_limit_up": _LocalLimitUpCollection(rows)})

    out = htt._limit_up_from_local("20261222")
    assert set(out) == {"000001.SZ"}
    assert out["000001.SZ"]["name"] == "某股"
    assert out["000001.SZ"]["industry"] == "农化制品"
    assert out["000001.SZ"]["fd_amount"] == pytest.approx(0.31374613)
    assert out["000001.SZ"]["limit_times"] == 2
    assert out["000001.SZ"]["first_time"] == "111130"


class _FakePro:
    def __init__(self, limit_list_rows=None):
        import pandas as pd

        self._pd = pd
        self._limit_rows = limit_list_rows

    def dc_index(self, trade_date=None, idx_type=None):
        pd = self._pd
        return pd.DataFrame([
            {"ts_code": "BK0001", "name": "华为昇腾", "pct_change": 3.0, "up_num": 20, "down_num": 5},
        ])

    def moneyflow_ind_dc(self, trade_date=None):
        pd = self._pd
        return pd.DataFrame([
            {"ts_code": "BK0001", "net_amount": 1e9, "net_amount_rate": 5.0, "content_type": "概念"},
        ])

    def limit_list_d(self, trade_date=None):
        pd = self._pd
        if self._limit_rows:
            return pd.DataFrame(self._limit_rows)
        return pd.DataFrame(columns=["ts_code", "name", "industry"])

    def index_member_all(self):
        pd = self._pd
        return pd.DataFrame([{"ts_code": "000001.SZ", "l1_name": "电子"}])

    def dc_member(self, ts_code=None, trade_date=None):
        pd = self._pd
        return pd.DataFrame([{"con_code": "000001.SZ"}])


@pytest.mark.unit
def test_build_eod_tree_falls_back_to_local_limit_up_when_tushare_empty(monkeypatch):
    monkeypatch.setattr(htt, "_get_pro", lambda: _FakePro())
    monkeypatch.setattr(htt._RateLimiter, "wait", lambda self: None)
    monkeypatch.setattr(htt, "load_events", lambda td: [])
    monkeypatch.setattr(htt, "_load_limit_up_drivers", lambda td: {})
    monkeypatch.setattr(htt, "_limit_up_from_local", lambda td: {
        "000001.SZ": {
            "name": "某股", "industry": "", "fd_amount": 1.0, "open_times": 0,
            "limit_times": 2, "first_time": "093000", "last_time": "", "turnover_ratio": 0.0,
        }
    })

    tree = htt.build_eod_tree("20261222")
    assert tree is not None
    assert tree["stats"]["total_limit_up"] == 1
    leaves = [c for b in tree["branches"] for c in b["children"]]
    assert len(leaves) == 1
    assert leaves[0]["name"] == "华为昇腾"
    assert leaves[0]["limit_up_count"] == 1
    assert leaves[0]["max_streak"] == 2


@pytest.mark.unit
def test_build_eod_tree_returns_none_when_no_limit_up_anywhere(monkeypatch):
    monkeypatch.setattr(htt, "_get_pro", lambda: _FakePro())
    monkeypatch.setattr(htt._RateLimiter, "wait", lambda self: None)
    monkeypatch.setattr(htt, "load_events", lambda td: [])
    monkeypatch.setattr(htt, "_load_limit_up_drivers", lambda td: {})
    monkeypatch.setattr(htt, "_limit_up_from_local", lambda td: {})

    assert htt.build_eod_tree("20261222") is None


# ── 涨停归因校验（2026-12-23）─────────────────────────────────────

@pytest.mark.unit
def test_concept_terms_strip_suffix_and_alias():
    terms = htt._concept_terms("水产概念")
    assert "水产" in terms
    assert "渔业" in terms
    assert "体外诊断" in htt._concept_terms("体外诊断概念")
    assert "IT服务" in htt._concept_terms("IT服务Ⅱ")


@pytest.mark.unit
def test_select_eod_candidates_recalls_driver_matched_concepts():
    concepts = [
        {"code": f"BK{i:04d}", "name": f"历史概念{i}", "heat_pre": 100 - i * 2}
        for i in range(htt.MAX_EOD_CANDIDATES + 1)
    ]
    concepts.append({"code": "BK_HW", "name": "华为概念", "heat_pre": -100})
    drivers = {
        "002197.SZ": {
            "tag": "华为算力异动+资金回封",
            "text": "华为算力异动+资金回封 华为算力概念局部异动",
        }
    }

    selected = htt._select_eod_candidates(concepts, drivers)
    names = [c["name"] for c in selected]
    assert "华为概念" in names
    assert len(selected) <= htt.MAX_EOD_CANDIDATES + htt.MAX_DRIVER_CANDIDATES


@pytest.mark.unit
def test_select_eod_candidates_prefers_tag_specific_concept():
    concepts = [
        {"code": "BK_HSL", "name": "算力概念", "heat_pre": -15.97},
        {"code": "BK_HW", "name": "华为概念", "heat_pre": -36.48},
    ]
    drivers = {
        "002197.SZ": {
            "tag": "华为算力异动+资金回封",
            "text": "华为算力异动+资金回封 华为算力概念局部异动 华为算力题材辨识度",
        }
    }

    selected = htt._select_eod_candidates(concepts, drivers)
    names = [c["name"] for c in selected]
    assert names.index("华为概念") < names.index("算力概念")


@pytest.mark.unit
def test_load_limit_up_drivers_maps_reasoning_text_and_skips_non_limit_up(monkeypatch):
    import db as db_module

    docs = [
        {
            "date": "20261223", "symbol": "002197.SZ", "stock_status": "limit_up",
            "reasoning": {
                "tag": "华为算力异动+资金回封",
                "reason": "华为算力概念局部异动带动资金集中进攻",
                "core_reason": "华为算力题材辨识度",
            },
            "result_quality": "ok",
        },
        {
            "date": "20261223", "symbol": "002242.SZ", "stock_status": "broken",
            "reasoning": {"tag": "炸板"},
        },
        {
            "date": "20261223", "symbol": "000818.SZ", "stock_status": "limit_up",
            "reasoning": {"tag": "ERROR", "reason": "分析失败"},
        },
    ]

    class _FakeCollection:
        def find(self, query, projection=None):
            return [
                doc for doc in docs
                if doc.get("date") == query.get("date")
                and doc.get("stock_status") == query.get("stock_status")
            ]

    monkeypatch.setattr(
        db_module, "get_analyzer_db", lambda: {"limit_up_analysis": _FakeCollection()}
    )

    out = htt._load_limit_up_drivers("20261223")
    assert set(out) == {"002197.SZ"}
    assert out["002197.SZ"]["tag"] == "华为算力异动+资金回封"
    assert "华为算力题材辨识度" in out["002197.SZ"]["text"]
    assert out["002197.SZ"]["quality"] == "ok"


class _DriverAwarePro:
    def __init__(self, concepts, members, limit_rows, member_l1):
        self._concepts = concepts
        self._members = members
        self._limit_rows = limit_rows
        self._member_l1 = member_l1

    def dc_index(self, trade_date=None, idx_type=None):
        import pandas as pd

        return pd.DataFrame(self._concepts)

    def moneyflow_ind_dc(self, trade_date=None):
        import pandas as pd

        return pd.DataFrame(columns=["ts_code", "net_amount", "net_amount_rate", "content_type"])

    def limit_list_d(self, trade_date=None):
        import pandas as pd

        return pd.DataFrame(self._limit_rows)

    def index_member_all(self):
        import pandas as pd

        return pd.DataFrame([
            {"ts_code": symbol, "l1_name": l1}
            for symbol, l1 in self._member_l1.items()
        ])

    def dc_member(self, ts_code=None, trade_date=None):
        import pandas as pd

        return pd.DataFrame([{"con_code": s} for s in self._members.get(ts_code, [])])


@pytest.mark.unit
def test_build_eod_tree_validates_hits_with_limit_up_drivers(monkeypatch):
    concepts = [
        {"ts_code": "BK001", "name": "彩票概念", "pct_change": 0.5, "up_num": 5, "down_num": 5},
        {"ts_code": "BK002", "name": "净水概念", "pct_change": -1.2, "up_num": 8, "down_num": 13},
        {"ts_code": "BK003", "name": "体外诊断概念", "pct_change": -1.6, "up_num": 8, "down_num": 61},
        {"ts_code": "BK004", "name": "水产概念", "pct_change": -0.02, "up_num": 5, "down_num": 12},
        {"ts_code": "BK005", "name": "华为概念", "pct_change": -3.0, "up_num": 57, "down_num": 615},
    ]
    members = {
        "BK001": ["002197.SZ"],
        "BK002": ["002242.SZ"],
        "BK003": ["002086.SZ"],
        "BK004": ["002086.SZ", "002696.SZ", "600467.SH"],
        "BK005": ["002197.SZ"],
    }
    limit_rows = [
        {"ts_code": "002197.SZ", "name": "证通电子", "industry": "IT服务Ⅱ", "fd_amount": 17000000, "open_times": 8, "limit_times": 1, "first_time": "09:38:00", "limit": "U"},
        {"ts_code": "002242.SZ", "name": "九阳股份", "industry": "小家电", "fd_amount": 524000000, "open_times": 4, "limit_times": 1, "first_time": "13:22:00", "limit": "U"},
        {"ts_code": "002086.SZ", "name": "东方海洋", "industry": "农产品加", "fd_amount": 323000000, "open_times": 1, "limit_times": 1, "first_time": "09:32:00", "limit": "U"},
        {"ts_code": "002696.SZ", "name": "百洋股份", "industry": "饲料", "fd_amount": 100000000, "open_times": 0, "limit_times": 2, "first_time": "09:35:00", "limit": "U"},
        {"ts_code": "600467.SH", "name": "好当家", "industry": "渔业", "fd_amount": 80000000, "open_times": 0, "limit_times": 1, "first_time": "09:40:00", "limit": "U"},
        {"ts_code": "000001.SZ", "name": "跌停股", "industry": "银行", "fd_amount": 0, "open_times": 0, "limit_times": 0, "first_time": "", "limit": "D"},
        {"ts_code": "000002.SZ", "name": "炸板股", "industry": "银行", "fd_amount": 0, "open_times": 2, "limit_times": 0, "first_time": "", "limit": "Z"},
    ]
    member_l1 = {
        "002197.SZ": "计算机",
        "002242.SZ": "家用电器",
        "002086.SZ": "农林牧渔",
        "002696.SZ": "农林牧渔",
        "600467.SH": "农林牧渔",
    }
    drivers = {
        "002197.SZ": {"tag": "华为算力异动+资金回封", "text": "华为算力异动+资金回封 华为算力概念局部异动"},
        "002242.SZ": {"tag": "放量异动涨停", "text": "放量异动涨停 更偏个股资金推动 未发现明确的家电行业催化"},
        "002086.SZ": {"tag": "水产养殖+秘鲁渔业事件催化", "text": "水产养殖+秘鲁渔业事件催化 海洋渔业及水产题材辨识度"},
        "002696.SZ": {"tag": "水产养殖概念逆市涨停", "text": "水产养殖概念逆市涨停 布局水产养殖"},
    }

    monkeypatch.setattr(htt, "_get_pro", lambda: _DriverAwarePro(concepts, members, limit_rows, member_l1))
    monkeypatch.setattr(htt._RateLimiter, "wait", lambda self: None)
    monkeypatch.setattr(htt, "load_events", lambda td: [])
    monkeypatch.setattr(htt, "_load_limit_up_drivers", lambda td: drivers)

    tree = htt.build_eod_tree("20261223")
    assert tree is not None
    assert tree["meta"]["driver_validation"]["enabled"] is True
    assert "002242.SZ" in tree["meta"]["driver_validation"]["standalone_symbols"]
    assert "600467.SH" in tree["meta"]["driver_validation"]["fallback_symbols"]
    assert tree["stats"]["total_limit_up"] == 5
    leaves = [c for b in tree["branches"] for c in b["children"]]
    by_name = {leaf["name"]: leaf for leaf in leaves}
    assert set(by_name) == {"水产概念", "华为概念"}

    water = by_name["水产概念"]
    assert water["limit_up_count"] == 3
    assert set(water["hit_symbols"]) == {"002086.SZ", "002696.SZ", "600467.SH"}
    assert water["leader"]["symbol"] == "002696.SZ"
    fallback_row = next(h for h in water["hit_details"] if h["symbol"] == "600467.SH")
    assert fallback_row["verified"] is False

    huawei = by_name["华为概念"]
    assert huawei["limit_up_count"] == 1
    assert huawei["leader"]["symbol"] == "002197.SZ"
    assert "华为算力异动" in huawei["leader"]["driver_tag"]
    assert huawei["hit_details"][0]["driver_tag"] == "华为算力异动+资金回封"
    assert any("涨停归因：" in f for f in huawei["facts"])

    for name in ("彩票概念", "净水概念", "体外诊断概念"):
        assert name not in by_name


@pytest.mark.unit
def test_standalone_driver_pattern():
    assert htt._is_standalone_driver("放量异动涨停 更偏个股资金推动")
    assert not htt._is_standalone_driver("华为算力异动+资金回封")


# ── 盘中树时间点 ──────────────────────────────────────────────────

class _IntradayLadderCollection:
    def __init__(self, doc):
        self.doc = doc

    def find_one(self, query):
        return self.doc


class _IntradayLimitCollection:
    def __init__(self, rows):
        self.rows = rows

    def find(self, query):
        return self.rows


@pytest.mark.unit
def test_build_intraday_tree_exposes_data_updated_and_computed_at(monkeypatch):
    import db as db_module

    ladder = {
        "date": "20261223",
        "created_at": datetime(2026, 12, 23, 14, 30, 5),
        "indicators": {"total_limit_up": 1, "max_streak": 1, "sentiment_score": 60},
        "sector_ranking": [{"sector": "半导体", "count": 1}],
    }
    rows = [{
        "date": "20261223", "symbol": "000001.SZ", "name": "某股",
        "status": "limit_up", "limit_reason": "半导体", "primary_sector": "半导体",
        "streak": 1, "seal_amount": 100000000, "limit_up_time": "093000",
    }]
    monkeypatch.setattr(
        db_module,
        "get_data_db",
        lambda: {
            "limit_up_ladder": _IntradayLadderCollection(ladder),
            "daily_limit_up": _IntradayLimitCollection(rows),
        },
    )
    monkeypatch.setattr(htt, "_sw_sector_to_l1", lambda: {"半导体": "电子"})
    monkeypatch.setattr(htt, "load_events", lambda td: [])

    tree = htt.build_intraday_tree("20261223")
    meta = tree["meta"]
    assert meta["data_updated_at"] == "2026-12-23T14:30:05"
    assert meta["computed_at"]
    freshness = htt.tree_freshness(tree)
    assert freshness["as_of"] == "2026-12-23T14:30:05"
    assert freshness["data_updated_at"] == "2026-12-23T14:30:05"
    assert freshness["computed_at"] == meta["computed_at"]
    assert freshness["snapshot_minute"] == meta["computed_at"][11:13] + meta["computed_at"][14:16]


@pytest.mark.unit
def test_tree_freshness_handles_snapshot_and_eod():
    snapshot = {
        "mode": "intraday",
        "generated_at": "2026-12-23T10:15:00.123456",
        "snapshot_minute": "1015",
        "meta": {"mode": "intraday"},
    }
    f = htt.tree_freshness(snapshot)
    assert f["as_of"] == "2026-12-23T10:15:00.123456"
    assert f["computed_at"] == "2026-12-23T10:15:00.123456"
    assert f["snapshot_minute"] == "1015"

    eod = {
        "mode": "eod",
        "generated_at": "2026-12-23T16:20:00",
        "meta": {"mode": "eod"},
    }
    fe = htt.tree_freshness(eod)
    assert fe["as_of"] == "2026-12-23T16:20:00"
    assert fe["snapshot_minute"] is None

    live = {
        "meta": {
            "mode": "intraday",
            "data_updated_at": "2026-12-23T14:30:05",
            "computed_at": "2026-12-23T14:31:10",
        }
    }
    fl = htt.tree_freshness(live)
    assert fl["as_of"] == "2026-12-23T14:30:05"
    assert fl["computed_at"] == "2026-12-23T14:31:10"
    assert fl["snapshot_minute"] == "1431"
