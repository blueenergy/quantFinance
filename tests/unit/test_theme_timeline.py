"""题材时间线与台账：叶子提取、排名、阶段规则、时间线、注解与持久化。"""
from datetime import datetime, timedelta

import pytest

from services import theme_timeline as tl


# ── 测试替身 ────────────────────────────────────────────────────────

class _Cursor(list):
    def sort(self, keys):
        if isinstance(keys, str):
            keys = [(keys, 1)]
        rows = list(self)
        for field, direction in reversed(keys):
            rows.sort(key=lambda d: (d.get(field) is None, d.get(field)), reverse=direction < 0)
        self[:] = rows
        return self


class _TreeCollection:
    def __init__(self, docs):
        self.docs = list(docs)

    def find(self, query=None, projection=None):
        query = query or {}
        matched = []
        for doc in self.docs:
            ok = True
            for k, v in query.items():
                if isinstance(v, dict):
                    val = str(doc.get(k) or "")
                    if "$lte" in v and val > str(v["$lte"]):
                        ok = False
                    if "$gte" in v and val < str(v["$gte"]):
                        ok = False
                elif doc.get(k) != v:
                    ok = False
            if ok:
                matched.append(doc)
        return _Cursor(matched)


class _WriteCollection:
    """支持 upsert / 去重键 / sort 的内存集合。"""

    def __init__(self, keys_by_query=False, unique_key=None):
        self.docs = {}
        self.unique_key = unique_key
        self.indexes = []

    def _key(self, query):
        if self.unique_key:
            return tuple(query.get(k) for k in self.unique_key)
        return tuple(sorted(query.items()))

    def create_index(self, keys, name=None, unique=False):
        self.indexes.append((keys, name, unique))

    def delete_many(self, query):
        for key in list(self.docs):
            if all(self.docs[key].get(k) == v for k, v in query.items()):
                del self.docs[key]

    def update_one(self, query, update, upsert=False):
        key = self._key(query)
        if key in self.docs:
            self.docs[key].update(update.get("$set") or {})
        elif upsert:
            doc = dict(query)
            doc.update(update.get("$set") or {})
            self.docs[key] = doc

    def find(self, query=None):
        query = query or {}
        rows = [
            doc for doc in self.docs.values()
            if all(doc.get(k) == v for k, v in query.items())
        ]
        return _Cursor(rows)


def _leaf(name, heat=10.0, limit_up=5, streak=1, **extra):
    leaf = {
        "name": name,
        "l1": "电子",
        "heat": heat,
        "limit_up_count": limit_up,
        "max_streak": streak,
        "broken_count": 0,
        "pct_change": 1.2,
        "net_amount": 3.0,
        "leader": {"name": "某股", "symbol": "000001.SZ", "streak": streak},
    }
    leaf.update(extra)
    return leaf


def _tree_doc(trade_date, leaves, mode="eod", generated_at=None):
    return {
        "mode": mode,
        "trade_date": trade_date,
        "generated_at": generated_at or datetime(2026, 12, 1, 8, 20),
        "stats": {"total_limit_up": 30},
        "branches": [{"name": "电子", "heat": 10.0, "children": leaves}],
    }


# ── 叶子提取与排名 ──────────────────────────────────────────────────

@pytest.mark.unit
def test_tree_leaves_ranks_by_heat_and_keeps_l1():
    doc = _tree_doc("20261201", [
        _leaf("低热", heat=3.0, limit_up=1),
        _leaf("高热", heat=12.0, limit_up=8),
        _leaf("中热", heat=6.0, limit_up=3),
    ])
    leaves = tl.tree_leaves(doc)

    assert [l["name"] for l in leaves] == ["高热", "中热", "低热"]
    assert [l["rank"] for l in leaves] == [1, 2, 3]
    assert all(l["total"] == 3 for l in leaves)
    assert all(l["trade_date"] == "20261201" for l in leaves)
    assert leaves[0]["l1"] == "电子"


@pytest.mark.unit
def test_tree_leaves_skips_blank_names_and_empty_tree():
    doc = _tree_doc("20261201", [{"name": " "}, {}])
    assert tl.tree_leaves(doc) == []
    assert tl.tree_leaves({"branches": []}) == []


# ── 阶段规则 ────────────────────────────────────────────────────────

def _obs(trade_date="20261210", heat=10.0, rank=3, total=10, limit_up=5, streak=1):
    return {
        "name": "题材A",
        "trade_date": trade_date,
        "heat": heat,
        "rank": rank,
        "total": total,
        "limit_up_count": limit_up,
        "max_streak": streak,
    }


@pytest.mark.unit
def test_stage_new_listing_requires_first_ever_day():
    today = _obs(heat=8.0, rank=5, limit_up=2)
    label, _ = tl.classify_stage(today, [today], first_seen="20261210")
    assert label == "新上榜"

    label2, _ = tl.classify_stage(today, [today], first_seen="20261120")
    assert label2 == "观察"


@pytest.mark.unit
def test_stage_mainline_needs_rank_days_and_limit_ups():
    history = [
        _obs("20261205", heat=10.0, rank=2, limit_up=6),
        _obs("20261208", heat=11.0, rank=3, limit_up=6),
        _obs("20261210", heat=12.0, rank=2, limit_up=6),
    ]
    label, reason = tl.classify_stage(history[-1], history, first_seen="20261205")
    assert label == "主线"
    assert "今日热度第2/10" in reason

    # 连板不够高、但涨停数不足 -> 升温
    history_low = [
        _obs("20261208", heat=10.0, rank=4, limit_up=2),
        _obs("20261210", heat=11.0, rank=4, limit_up=2),
    ]
    label2, _ = tl.classify_stage(history_low[-1], history_low, first_seen="20261208")
    assert label2 == "升温"


@pytest.mark.unit
def test_stage_crowded_beats_mainline_when_leader_height_high():
    history = [_obs(f"2026120{i}", heat=20.0, rank=1, limit_up=10, streak=6) for i in (2, 5, 8, 10)]
    label, reason = tl.classify_stage(history[-1], history, first_seen="20261202")
    assert label == "拥挤"
    assert "连板高度与热度均处高位" in reason


@pytest.mark.unit
def test_stage_fading_when_heat_halves_from_peak():
    history = [
        _obs("20261205", heat=20.0, rank=2, limit_up=6),
        _obs("20261208", heat=18.0, rank=3, limit_up=5),
        _obs("20261210", heat=8.0, rank=6, limit_up=2),
    ]
    label, reason = tl.classify_stage(history[-1], history, first_seen="20261205")
    assert label == "退潮"
    assert "回落" in reason


@pytest.mark.unit
def test_stage_low_rank_with_persistence_is_observation():
    history = [
        _obs("20261208", heat=5.0, rank=8, limit_up=1),
        _obs("20261210", heat=5.5, rank=9, limit_up=1),
    ]
    label, _ = tl.classify_stage(history[-1], history, first_seen="20261201")
    assert label == "观察"


# ── compute_stages / 时间线 ─────────────────────────────────────────

def _daily_from(rows):
    """rows: [(trade_date, [leaf, ...]), ...] -> daily list（含计算 ranks）"""
    daily = []
    for td, leaves in rows:
        doc = _tree_doc(td, leaves)
        daily.append({"trade_date": td, "mode": "eod", "leaves": tl.tree_leaves(doc, td), "stats": {}})
    return daily


@pytest.mark.unit
def test_compute_stages_tracks_first_day_and_continuation():
    daily = _daily_from([
        ("20261201", [_leaf("题材A", heat=10.0, limit_up=6), _leaf("题材B", heat=5.0, limit_up=1)]),
        ("20261202", [_leaf("题材A", heat=11.0, limit_up=6), _leaf("题材C", heat=5.0, limit_up=1)]),
        ("20261203", [_leaf("题材A", heat=12.0, limit_up=6)]),
    ])
    stages = tl.compute_stages(daily)
    assert stages["20261201"]["题材A"]["label"] == "新上榜"
    assert stages["20261202"]["题材A"]["label"] == "升温"   # 2 日上榜，rank 1
    assert stages["20261203"]["题材A"]["label"] == "主线"   # 3 日上榜，rank 1，>=5 涨停
    assert stages["20261202"]["题材C"]["label"] == "新上榜"


@pytest.mark.unit
def test_build_timeline_series_fills_gap_days_and_reports_stage():
    docs = [
        _tree_doc("20261201", [_leaf("题材A", heat=10.0, limit_up=6), _leaf("题材B", heat=5.0)]),
        _tree_doc("20261202", [_leaf("题材B", heat=5.0)]),
        _tree_doc("20261203", [_leaf("题材A", heat=12.0, limit_up=6), _leaf("题材B", heat=4.0)]),
        _tree_doc("20261204", [_leaf("题材A", heat=13.0, limit_up=6), _leaf("题材B", heat=4.0)]),
    ]
    res = tl.build_timeline("题材A", mode="eod", days=10, collection=_TreeCollection(docs))

    assert res["success"] is True
    assert res["mode"] == "eod"
    assert res["observation_start"] == "20261201"
    assert res["first_seen"] == "20261201"
    assert res["days_seen"] == 3
    assert res["trade_date"] == "20261204"
    assert res["present_in_latest"] is True
    assert res["stage"]["label"] in tl.STAGE_LABELS
    assert res["stage"]["label"] == "主线"
    assert res["caveats"] == tl.CAVEATS

    by_date = {p["trade_date"]: p for p in res["series"]}
    assert by_date["20261202"] == {"trade_date": "20261202", "in_tree": False}
    assert by_date["20261204"]["in_tree"] is True
    assert by_date["20261204"]["rank"] == 1
    assert by_date["20261204"]["stage_label"] == "主线"


@pytest.mark.unit
def test_build_timeline_respects_days_window_but_keeps_global_first_seen():
    docs = [
        _tree_doc("20261201", [_leaf("题材A", heat=10.0)]),
        _tree_doc("20261202", [_leaf("题材A", heat=10.0)]),
        _tree_doc("20261203", [_leaf("题材A", heat=10.0)]),
    ]
    res = tl.build_timeline("题材A", mode="eod", days=2, collection=_TreeCollection(docs))
    assert [p["trade_date"] for p in res["series"]] == ["20261202", "20261203"]
    assert res["first_seen"] == "20261201"
    assert res["days_seen"] == 3
    assert res["observation_start"] == "20261201"


@pytest.mark.unit
def test_build_timeline_auto_falls_back_to_concept_intraday_last_snapshot_per_day():
    docs = [
        _tree_doc("20261201", [], mode="eod"),
        _tree_doc("20261201", [_leaf("概念A", heat=1.0)], mode="concept_intraday",
                  generated_at=datetime(2026, 12, 1, 2, 0)),
        _tree_doc("20261201", [_leaf("概念A", heat=8.0, limit_up=6)], mode="concept_intraday",
                  generated_at=datetime(2026, 12, 1, 7, 0)),
    ]
    res = tl.build_timeline("概念A", mode="auto", days=10, collection=_TreeCollection(docs))
    assert res["success"] is True
    assert res["mode"] == "concept_intraday"
    assert res["series"][0]["heat"] == 8.0  # 取当日最后一份快照


@pytest.mark.unit
def test_build_timeline_unknown_theme_returns_empty_series_not_error():
    docs = [_tree_doc("20261201", [_leaf("题材A")])]
    res = tl.build_timeline("不存在题材", mode="eod", collection=_TreeCollection(docs))
    assert res["success"] is True
    assert res["days_seen"] == 0
    assert res["present_in_latest"] is False
    assert res["stage"] is None
    assert [p["in_tree"] for p in res["series"]] == [False]


@pytest.mark.unit
def test_build_timeline_no_snapshots_returns_error():
    res = tl.build_timeline("题材A", mode="eod", collection=_TreeCollection([]))
    assert res["success"] is False
    assert "暂无题材树快照" in res["error"]


@pytest.mark.unit
def test_build_timeline_rejects_unknown_mode():
    docs = [_tree_doc("20261201", [_leaf("题材A")])]
    res = tl.build_timeline("题材A", mode="bogus", collection=_TreeCollection(docs))
    assert res["success"] is False
    assert "mode must be" in res["error"]


@pytest.mark.unit
def test_build_timeline_never_imports_tushare(monkeypatch):
    """只读派生路径禁止调用 Tushare：把 sys.modules['tushare'] 置 None 仍能工作。"""
    import sys

    monkeypatch.setitem(sys.modules, "tushare", None)
    docs = [_tree_doc("20261201", [_leaf("题材A")])]
    res = tl.build_timeline("题材A", mode="eod", collection=_TreeCollection(docs))
    assert res["success"] is True


# ── annotate_tree ───────────────────────────────────────────────────

@pytest.mark.unit
def test_annotate_tree_adds_stage_fields_and_preserves_tree():
    docs = [
        _tree_doc("20261201", [_leaf("题材A", heat=10.0, limit_up=6)]),
        _tree_doc("20261202", [_leaf("题材A", heat=11.0, limit_up=6)]),
        _tree_doc("20261203", [_leaf("题材A", heat=12.0, limit_up=6)]),
    ]
    today_tree = _tree_doc("20261203", [_leaf("题材A", heat=12.0, limit_up=6)])
    out = tl.annotate_tree(today_tree, "eod", "20261203", collection=_TreeCollection(docs))

    leaf = out["branches"][0]["children"][0]
    assert leaf["name"] == "题材A"
    assert leaf["stage_label"] == "主线"
    assert leaf["stage_reason"]
    assert out["meta"]["stage_caveat"] == tl.CAVEATS[0]


@pytest.mark.unit
def test_annotate_tree_noop_on_empty_tree():
    tree = {"branches": [], "meta": {"mode": "eod"}}
    out = tl.annotate_tree(tree, "eod", "20261203", collection=_TreeCollection([]))
    assert out == {"branches": [], "meta": {"mode": "eod"}}


@pytest.mark.unit
def test_annotate_tree_swallows_collection_errors():
    class _Boom:
        def find(self, *args, **kwargs):
            raise RuntimeError("mongo down")

    tree = _tree_doc("20261203", [_leaf("题材A")])
    assert tl.annotate_tree(tree, "eod", "20261203", collection=_Boom()) is tree


# ── P2 持久化 ──────────────────────────────────────────────────────

@pytest.mark.unit
def test_sync_observations_and_refresh_registry_are_idempotent():
    docs = [
        _tree_doc("20261201", [_leaf("题材A", heat=10.0, limit_up=6)]),
        _tree_doc("20261202", [_leaf("题材A", heat=11.0, limit_up=6)]),
        _tree_doc("20261203", [_leaf("题材A", heat=12.0, limit_up=6)]),
    ]
    obs_col = _WriteCollection(unique_key=("mode", "trade_date", "name"))
    reg_col = _WriteCollection(unique_key=("mode", "name"))

    first = tl.sync_observations("eod", collection=_TreeCollection(docs), obs_col=obs_col)
    assert first == {"mode": "eod", "days": 3, "rows": 3}
    assert len(obs_col.docs) == 3

    # 再跑一次不产生重复
    tl.sync_observations("eod", collection=_TreeCollection(docs), obs_col=obs_col)
    assert len(obs_col.docs) == 3

    reg = tl.refresh_registry("eod", obs_col=obs_col, reg_col=reg_col)
    assert reg == {"mode": "eod", "themes": 1}
    entry = reg_col.docs[("eod", "题材A")]
    assert entry["first_seen"] == "20261201"
    assert entry["last_seen"] == "20261203"
    assert entry["days_seen"] == 3
    assert entry["current_stage"] == "主线"
    assert entry["current_stage_date"] == "20261203"
    assert [h["stage"] for h in entry["stage_history"]] == ["新上榜", "升温", "主线"]
    assert entry["peak_heat"] == 12.0
    assert entry["peak_limit_up_count"] == 6

    # 再次刷新仍是同一条
    tl.refresh_registry("eod", obs_col=obs_col, reg_col=reg_col)
    assert len(reg_col.docs) == 1


@pytest.mark.unit
def test_sync_observations_rebuild_clears_mode_only():
    docs = [_tree_doc("20261201", [_leaf("题材A")])]
    obs_col = _WriteCollection(unique_key=("mode", "trade_date", "name"))
    obs_col.docs[("intraday", "20261130", "旧题材")] = {
        "mode": "intraday", "trade_date": "20261130", "name": "旧题材",
    }
    tl.sync_observations("eod", collection=_TreeCollection(docs), obs_col=obs_col, rebuild=True)
    keys = set(obs_col.docs)
    assert ("eod", "20261201", "题材A") in keys
    assert ("intraday", "20261130", "旧题材") in keys


@pytest.mark.unit
def test_sync_all_syncs_both_modes_and_creates_indexes():
    docs = [
        _tree_doc("20261201", [_leaf("概念A")], mode="eod"),
        _tree_doc("20261201", [_leaf("行业A")], mode="intraday"),
    ]
    obs_col = _WriteCollection(unique_key=("mode", "trade_date", "name"))
    reg_col = _WriteCollection(unique_key=("mode", "name"))
    result = tl.sync_all(collection=_TreeCollection(docs), obs_col=obs_col, reg_col=reg_col)
    assert result["eod"]["rows"] == 1
    assert result["intraday"]["rows"] == 1
    assert result["eod"]["themes"] == 1
    assert result["intraday"]["themes"] == 1
    assert len(obs_col.indexes) >= 1
    assert len(reg_col.indexes) >= 1


@pytest.mark.unit
def test_sync_all_rebuild_drops_stale_registry_entries_for_mode_only():
    docs = [
        _tree_doc("20261201", [_leaf("概念A")], mode="eod"),
        _tree_doc("20261201", [_leaf("行业A")], mode="intraday"),
    ]
    obs_col = _WriteCollection(unique_key=("mode", "trade_date", "name"))
    reg_col = _WriteCollection(unique_key=("mode", "name"))
    reg_col.docs[("eod", "最近多板")] = {"mode": "eod", "name": "最近多板", "current_stage": "主线"}
    reg_col.docs[("intraday", "旧行业")] = {"mode": "intraday", "name": "旧行业"}

    tl.sync_all(
        collection=_TreeCollection(docs), obs_col=obs_col, reg_col=reg_col, rebuild=True
    )

    assert set(reg_col.docs) == {("eod", "概念A"), ("intraday", "行业A")}
