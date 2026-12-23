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
    monkeypatch.setattr(htt, "_limit_up_from_local", lambda td: {})

    assert htt.build_eod_tree("20261222") is None
