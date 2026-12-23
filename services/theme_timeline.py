"""题材时间线与生命周期阶段（基于 ``finance.hot_topic_tree`` 的日度快照）。

只读派生层：
- 不调用 Tushare、不调用 LLM；只读本地 Mongo 快照（eod 或 intraday 当日最后一份）。
- 阶段标签是**描述性**的确定性规则（常数在文件顶部），未经回测，不构成交易信号。

两种口径（与 ``services.hot_topic_tree`` 一致）：
- ``eod``：东方财富概念板块（收盘定稿）
- ``intraday``：申万行业口径（取每日最后一份盘中快照，即收盘前最近一份）

P2 持久化（``finance.theme_observations`` / ``finance.theme_registry``）：
- ``theme_observations``：``(mode, trade_date, name)`` 粒度，存每日上榜的题材观测（含 rank/total）。
- ``theme_registry``：``(mode, name)`` 粒度，存首次上榜、上榜天数、当前阶段与阶段历史。
由 ``scheduler.theme_registry_sync_task`` 每日盘后同步；``python -m services.theme_timeline --backfill``
可全量回填。

归属：量化研究 / 题材看板（owner: quantFinance，生产集合，读多写少）。
"""

from __future__ import annotations

import argparse
import logging
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

log = logging.getLogger("quantFinance.theme_timeline")

# ── 参数（描述性规则，改动前先想清楚；未回测）────────────────────────
STAGE_WINDOW_DAYS = 10          # 阶段判断回看的交易日数（按有快照的日期计）
DEFAULT_TIMELINE_DAYS = 60      # 时间线默认回看交易日数
RANK_TOP_MAINLINE = 3           # 主线：当日热度排名 <= 该值
MAINLINE_MIN_SEEN = 3           # 主线：窗口内上榜 >= 该次数
MAINLINE_MIN_LIMIT_UP = 5       # 主线：当日涨停 >= 该家数
CROWDED_MIN_STREAK = 5          # 拥挤：最高连板 >= 该值
CROWDED_TOP_RANK = 2            # 拥挤：当日热度排名 <= 该值
CROWDED_MIN_SEEN = 4            # 拥挤：窗口内上榜 >= 该次数
HEATING_TOP_RANK = 5            # 升温：当日热度排名 <= 该值
HEATING_MIN_SEEN = 2            # 升温：窗口内上榜 >= 该次数
FADING_RATIO = 0.5              # 退潮：今日热度 <= 窗口峰值 * 该比例
FADING_MIN_SEEN = 3             # 退潮：窗口内上榜 >= 该次数

STAGE_LABELS = ("新上榜", "观察", "升温", "主线", "拥挤", "退潮")

CAVEATS = [
    "阶段标签基于题材树上榜记录（热度、涨停家数、连板高度、资金净流入）的确定性规则，未经回测，不构成交易信号。",
    "题材树每日只保留有限叶子（概念包含度去重 + 每分支上限），某题材某日未上榜不等于该题材不存在。",
    "历史起点取决于题材树快照可用范围；早于第一份快照的记录不存在。",
]

OBS_COLLECTION = "theme_observations"
REGISTRY_COLLECTION = "theme_registry"

_PROJECTION = {
    "_id": 0,
    "mode": 1,
    "trade_date": 1,
    "generated_at": 1,
    "stats": 1,
    "branches.name": 1,
    "branches.heat": 1,
    "branches.children.name": 1,
    "branches.children.l1": 1,
    "branches.children.heat": 1,
    "branches.children.limit_up_count": 1,
    "branches.children.max_streak": 1,
    "branches.children.broken_count": 1,
    "branches.children.pct_change": 1,
    "branches.children.net_amount": 1,
    "branches.children.leader": 1,
}


def _num(value: Any, default: float = 0.0) -> float:
    try:
        f = float(value)
        if f != f or f in (float("inf"), float("-inf")):
            return default
        return f
    except (TypeError, ValueError):
        return default


def _int(value: Any, default: int = 0) -> int:
    return int(_num(value, default))


def _tree_collection():
    from services.hot_topic_tree import collection as tree_collection

    return tree_collection()


# ── 从题材树提取日度观测 ────────────────────────────────────────────

def tree_leaves(doc: Dict[str, Any], trade_date: Optional[str] = None) -> List[Dict[str, Any]]:
    """把一份题材树文档拆成带 rank 的叶子观测列表（按 heat 降序排名）。"""
    td = trade_date or str(doc.get("trade_date") or "")
    leaves: List[Dict[str, Any]] = []
    for branch in doc.get("branches") or []:
        branch_name = branch.get("name") or ""
        for child in branch.get("children") or []:
            name = str(child.get("name") or "").strip()
            if not name:
                continue
            leaves.append({
                "name": name,
                "trade_date": td,
                "l1": child.get("l1") or branch_name,
                "heat": round(_num(child.get("heat")), 4),
                "limit_up_count": _int(child.get("limit_up_count")),
                "max_streak": _int(child.get("max_streak")),
                "broken_count": _int(child.get("broken_count")),
                "pct_change": child.get("pct_change"),
                "net_amount": child.get("net_amount"),
                "leader": child.get("leader"),
            })
    leaves.sort(key=lambda x: (-x["heat"], -x["limit_up_count"], x["name"]))
    total = len(leaves)
    for idx, leaf in enumerate(leaves):
        leaf["rank"] = idx + 1
        leaf["total"] = total
    return leaves


def _load_daily_leaves(
    mode: str,
    *,
    on_or_before: Optional[str] = None,
    min_trade_date: Optional[str] = None,
    max_days: Optional[int] = None,
    collection=None,
) -> List[Dict[str, Any]]:
    """读取 ``mode`` 口径下每日的叶子观测（升序）。

    ``eod``：每天一份；``intraday``：每天取最后一份快照（收盘前最近一份）。
    空树（0 个叶子）跳过，不作为「当日无题材」的观测。
    """
    coll = collection if collection is not None else _tree_collection()
    query: Dict[str, Any] = {"mode": mode}
    date_range: Dict[str, str] = {}
    if on_or_before:
        date_range["$lte"] = str(on_or_before)
    if min_trade_date:
        date_range["$gte"] = str(min_trade_date)
    if date_range:
        query["trade_date"] = date_range
    try:
        cursor = coll.find(query, _PROJECTION).sort([("trade_date", 1), ("generated_at", 1)])
    except TypeError:
        # 测试替身可能不支持 projection 位置参数
        cursor = coll.find(query).sort([("trade_date", 1), ("generated_at", 1)])

    latest_by_date: Dict[str, Dict[str, Any]] = {}
    for doc in cursor:
        td = str(doc.get("trade_date") or "")
        if not td:
            continue
        latest_by_date[td] = doc

    daily: List[Dict[str, Any]] = []
    for td in sorted(latest_by_date):
        doc = latest_by_date[td]
        leaves = tree_leaves(doc, td)
        if not leaves:
            continue
        daily.append({
            "trade_date": td,
            "mode": mode,
            "leaves": leaves,
            "stats": doc.get("stats") or {},
            "generated_at": doc.get("generated_at"),
        })

    if max_days is not None and max_days > 0:
        daily = daily[-max_days:]
    return daily


# ── 阶段分类（确定性规则）──────────────────────────────────────────

def classify_stage(
    today: Dict[str, Any],
    history: Sequence[Dict[str, Any]],
    first_seen: Optional[str],
) -> Tuple[str, str]:
    """返回 ``(stage_label, reason)``。

    ``history`` 是窗口内该题材的上榜观测（升序，含今日）；``first_seen`` 是全历史上榜首日。
    规则按优先级：退潮 -> 拥挤 -> 主线 -> 升温 -> 新上榜 -> 观察。
    """
    rank = _int(today.get("rank"), 0)
    total = _int(today.get("total"), 0)
    limit_up = _int(today.get("limit_up_count"))
    streak = _int(today.get("max_streak"))
    heat = _num(today.get("heat"))
    n_seen = len(history)
    peak_heat = max((_num(o.get("heat")) for o in history), default=0.0)
    facts = f"近{STAGE_WINDOW_DAYS}个交易日上榜{n_seen}次 · 今日热度第{rank}/{total} · {limit_up}家涨停 · 最高{streak}板"

    if (
        n_seen >= FADING_MIN_SEEN
        and peak_heat > 0
        and heat <= peak_heat * FADING_RATIO
        and heat < peak_heat
    ):
        return "退潮", f"{facts} · 热度较近{STAGE_WINDOW_DAYS}日峰值{peak_heat:.1f}回落超{int((1 - FADING_RATIO) * 100)}%"

    if streak >= CROWDED_MIN_STREAK and rank <= CROWDED_TOP_RANK and n_seen >= CROWDED_MIN_SEEN:
        return "拥挤", f"{facts} · 连板高度与热度均处高位"

    if rank <= RANK_TOP_MAINLINE and n_seen >= MAINLINE_MIN_SEEN and limit_up >= MAINLINE_MIN_LIMIT_UP:
        return "主线", f"{facts} · 连续上榜且居热度前列"

    if n_seen >= HEATING_MIN_SEEN and rank <= HEATING_TOP_RANK:
        return "升温", f"{facts} · 连续上榜、热度进入前{HEATING_TOP_RANK}"

    if n_seen <= 1:
        if first_seen and str(today.get("trade_date") or "") == str(first_seen):
            return "新上榜", f"{facts} · 首次上榜"
        return "观察", facts

    return "观察", facts


def compute_stages(daily: Sequence[Dict[str, Any]]) -> Dict[str, Dict[str, Dict[str, str]]]:
    """逐日计算每个上榜题材的阶段：``{trade_date: {name: {label, reason}}}``。"""
    dates = [d["trade_date"] for d in daily]
    theme_hist: Dict[str, List[Tuple[str, Dict[str, Any]]]] = defaultdict(list)
    for day in daily:
        for leaf in day["leaves"]:
            theme_hist[leaf["name"]].append((day["trade_date"], leaf))

    out: Dict[str, Dict[str, Dict[str, str]]] = {}
    for idx, day in enumerate(daily):
        td = day["trade_date"]
        window = set(dates[max(0, idx - STAGE_WINDOW_DAYS + 1): idx + 1])
        day_out: Dict[str, Dict[str, str]] = {}
        for leaf in day["leaves"]:
            name = leaf["name"]
            all_hist = theme_hist[name]
            first_seen = all_hist[0][0] if all_hist else None
            hist = [o for dt, o in all_hist if dt in window and dt <= td]
            label, reason = classify_stage(leaf, hist, first_seen)
            day_out[name] = {"label": label, "reason": reason}
        out[td] = day_out
    return out


def _theme_stats(daily: Sequence[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """每个题材的全历史基础信息：first_seen / last_seen / days_seen / l1 / 峰值。"""
    stats: Dict[str, Dict[str, Any]] = {}
    for day in daily:
        td = day["trade_date"]
        for leaf in day["leaves"]:
            name = leaf["name"]
            row = stats.get(name)
            if row is None:
                stats[name] = {
                    "name": name,
                    "l1": leaf.get("l1") or "",
                    "first_seen": td,
                    "last_seen": td,
                    "days_seen": 1,
                    "peak_heat": leaf["heat"],
                    "peak_limit_up_count": leaf["limit_up_count"],
                    "peak_max_streak": leaf["max_streak"],
                }
                continue
            row["last_seen"] = td
            row["days_seen"] += 1
            row["l1"] = leaf.get("l1") or row["l1"]
            row["peak_heat"] = max(row["peak_heat"], leaf["heat"])
            row["peak_limit_up_count"] = max(row["peak_limit_up_count"], leaf["limit_up_count"])
            row["peak_max_streak"] = max(row["peak_max_streak"], leaf["max_streak"])
    return stats


# ── 时间线 ──────────────────────────────────────────────────────────

def _resolve_mode(
    mode: str,
    on_or_before: Optional[str] = None,
    *,
    collection=None,
) -> Tuple[str, List[Dict[str, Any]]]:
    """auto 口径：优先 eod（非空），否则 concept_intraday。

    ``intraday`` 仍保留读取旧的申万行业台账；概念接口在 router 侧把它映射成
    ``concept_intraday``。
    """
    mode = (mode or "auto").lower()
    if mode not in ("auto", "eod", "intraday", "concept_intraday"):
        raise ValueError("mode must be 'auto', 'eod', 'intraday' or 'concept_intraday'")
    if mode in ("eod", "intraday", "concept_intraday"):
        return mode, _load_daily_leaves(mode, on_or_before=on_or_before, collection=collection)
    eod_daily = _load_daily_leaves("eod", on_or_before=on_or_before, collection=collection)
    if eod_daily:
        return "eod", eod_daily
    return "concept_intraday", _load_daily_leaves(
        "concept_intraday", on_or_before=on_or_before, collection=collection
    )


def build_timeline(
    name: str,
    mode: str = "auto",
    days: int = DEFAULT_TIMELINE_DAYS,
    on_or_before: Optional[str] = None,
    *,
    collection=None,
) -> Dict[str, Any]:
    """构造单个题材的跨日时间线 + 当前阶段。不调用 Tushare。"""
    name = (name or "").strip()
    if not name:
        return {"success": False, "error": "题材名称不能为空"}
    try:
        resolved, daily = _resolve_mode(mode, on_or_before, collection=collection)
    except ValueError as exc:
        return {"success": False, "error": str(exc)}
    if not daily:
        return {
            "success": False,
            "error": "暂无题材树快照（收盘口径 16:20 生成；历史数据可能尚未回填）",
            "mode": mode,
        }

    observation_start = daily[0]["trade_date"]
    window_days = daily[-days:] if days and days > 0 else daily
    stages = compute_stages(window_days)
    stats = _theme_stats(daily)

    by_date: Dict[str, Dict[str, Any]] = {}
    for day in window_days:
        for leaf in day["leaves"]:
            if leaf["name"] == name:
                by_date[day["trade_date"]] = leaf
                break

    if not by_date:
        return {
            "success": True,
            "mode": resolved,
            "name": name,
            "trade_date": daily[-1]["trade_date"],
            "observation_start": observation_start,
            "first_seen": None,
            "days_seen": 0,
            "present_in_latest": False,
            "stage": None,
            "series": [
                {"trade_date": day["trade_date"], "in_tree": False}
                for day in window_days
            ],
            "caveats": CAVEATS,
        }

    series: List[Dict[str, Any]] = []
    for day in window_days:
        td = day["trade_date"]
        obs = by_date.get(td)
        if obs is None:
            series.append({"trade_date": td, "in_tree": False})
            continue
        stage = (stages.get(td) or {}).get(name) or {}
        series.append({
            "trade_date": td,
            "in_tree": True,
            "heat": obs["heat"],
            "limit_up_count": obs["limit_up_count"],
            "max_streak": obs["max_streak"],
            "broken_count": obs["broken_count"],
            "pct_change": obs["pct_change"],
            "net_amount": obs["net_amount"],
            "leader": obs["leader"],
            "rank": obs["rank"],
            "total": obs["total"],
            "stage_label": stage.get("label"),
            "stage_reason": stage.get("reason"),
        })

    present_dates = sorted(by_date)
    last_td = present_dates[-1]
    latest_td = daily[-1]["trade_date"]
    last_obs = by_date[last_td]
    last_stage = (stages.get(last_td) or {}).get(name) or {}
    info = stats.get(name) or {}

    return {
        "success": True,
        "mode": resolved,
        "name": name,
        "trade_date": latest_td,
        "stage_trade_date": last_td,
        "observation_start": observation_start,
        "first_seen": info.get("first_seen"),
        "days_seen": info.get("days_seen", len(by_date)),
        "present_in_latest": latest_td in by_date,
        "current": {
            "heat": last_obs["heat"],
            "limit_up_count": last_obs["limit_up_count"],
            "max_streak": last_obs["max_streak"],
            "rank": last_obs["rank"],
            "total": last_obs["total"],
            "leader": last_obs["leader"],
            "pct_change": last_obs["pct_change"],
            "net_amount": last_obs["net_amount"],
        },
        "stage": {
            "label": last_stage.get("label"),
            "reason": last_stage.get("reason"),
        },
        "series": series,
        "caveats": CAVEATS,
    }


def annotate_tree(
    tree: Dict[str, Any],
    mode: str,
    trade_date: str,
    *,
    collection=None,
) -> Dict[str, Any]:
    """给题材树的每个叶子补 ``stage_label`` / ``stage_reason`` / ``first_seen`` / ``days_seen``。

    就地修改 ``tree`` 并返回它；数据不可用时保持原样（不抛错）。
    """
    if not tree:
        return tree
    try:
        try:
            cutoff = (
                datetime.strptime(str(trade_date), "%Y%m%d") - timedelta(days=STAGE_WINDOW_DAYS * 4)
            ).strftime("%Y%m%d")
        except ValueError:
            cutoff = None
        daily = _load_daily_leaves(
            mode, on_or_before=trade_date, min_trade_date=cutoff, collection=collection
        )
        today_leaves = tree_leaves(tree, trade_date)
        if not today_leaves:
            return tree
        # 用当前展示的树覆盖/追加当日观测，保证叶子排名与页面一致
        daily = [d for d in daily if d["trade_date"] != trade_date]
        daily.append({
            "trade_date": trade_date,
            "mode": mode,
            "leaves": today_leaves,
            "stats": tree.get("stats") or {},
        })
        daily.sort(key=lambda d: d["trade_date"])
        stages = compute_stages(daily)
        today_stage = stages.get(trade_date) or {}
        for branch in tree.get("branches") or []:
            for child in branch.get("children") or []:
                name = str(child.get("name") or "").strip()
                stage = today_stage.get(name) or {}
                child["stage_label"] = stage.get("label")
                child["stage_reason"] = stage.get("reason")
        meta = tree.setdefault("meta", {})
        meta["stage_caveat"] = CAVEATS[0]
        return tree
    except Exception as exc:  # noqa: BLE001 - 注解失败不影响题材树本身
        log.warning("[ThemeTimeline] annotate_tree 失败: %s", exc)
        return tree


# ── P2：持久化（finance.theme_observations / finance.theme_registry）──

def _persistence_collections():
    from db import get_db_collections

    colls = get_db_collections()
    return colls[OBS_COLLECTION], colls[REGISTRY_COLLECTION]


def ensure_indexes(obs_col=None, reg_col=None) -> None:
    if obs_col is None or reg_col is None:
        default_obs, default_reg = _persistence_collections()
        obs_col = obs_col if obs_col is not None else default_obs
        reg_col = reg_col if reg_col is not None else default_reg
    try:
        obs_col.create_index(
            [("mode", 1), ("trade_date", 1), ("name", 1)],
            name="theme_obs_unique",
            unique=True,
        )
        obs_col.create_index([("mode", 1), ("name", 1), ("trade_date", 1)], name="theme_obs_name")
        reg_col.create_index(
            [("mode", 1), ("name", 1)], name="theme_registry_unique", unique=True
        )
        reg_col.create_index([("mode", 1), ("last_seen", -1)], name="theme_registry_last_seen")
    except Exception as exc:  # noqa: BLE001
        log.warning("[ThemeTimeline] 索引创建失败: %s", exc)


def _obs_doc(mode: str, leaf: Dict[str, Any], now: datetime) -> Dict[str, Any]:
    return {
        "mode": mode,
        "trade_date": leaf["trade_date"],
        "name": leaf["name"],
        "l1": leaf.get("l1") or "",
        "heat": leaf["heat"],
        "limit_up_count": leaf["limit_up_count"],
        "max_streak": leaf["max_streak"],
        "broken_count": leaf["broken_count"],
        "pct_change": leaf.get("pct_change"),
        "net_amount": leaf.get("net_amount"),
        "leader": leaf.get("leader"),
        "rank": leaf["rank"],
        "total": leaf["total"],
        "updated_at": now,
    }


def sync_observations(
    mode: str,
    *,
    on_or_before: Optional[str] = None,
    max_days: Optional[int] = None,
    rebuild: bool = False,
    collection=None,
    obs_col=None,
) -> Dict[str, Any]:
    """把 ``mode`` 口径的日度叶子写入 ``theme_observations``（按唯一键 upsert）。"""
    if obs_col is None:
        obs_col, _ = _persistence_collections()
    if rebuild:
        obs_col.delete_many({"mode": mode})
    daily = _load_daily_leaves(mode, on_or_before=on_or_before, max_days=max_days, collection=collection)
    now = datetime.now()
    rows = 0
    for day in daily:
        for leaf in day["leaves"]:
            key = {"mode": mode, "trade_date": leaf["trade_date"], "name": leaf["name"]}
            obs_col.update_one(key, {"$set": _obs_doc(mode, leaf, now)}, upsert=True)
            rows += 1
    return {"mode": mode, "days": len(daily), "rows": rows}


def refresh_registry(
    mode: str,
    *,
    obs_col=None,
    reg_col=None,
) -> Dict[str, Any]:
    """从 ``theme_observations`` 重算 ``theme_registry``（首见、天数、当前阶段、阶段历史）。"""
    if obs_col is None or reg_col is None:
        default_obs, default_reg = _persistence_collections()
        obs_col = obs_col if obs_col is not None else default_obs
        reg_col = reg_col if reg_col is not None else default_reg

    docs = list(obs_col.find({"mode": mode}).sort([("trade_date", 1), ("name", 1)]))
    if not docs:
        return {"mode": mode, "themes": 0}

    by_day: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for doc in docs:
        by_day[str(doc["trade_date"])].append(doc)
    daily = [
        {"trade_date": td, "mode": mode, "leaves": by_day[td], "stats": {}}
        for td in sorted(by_day)
    ]
    stages = compute_stages(daily)
    stats = _theme_stats(daily)

    now = datetime.now()
    count = 0
    for name, info in stats.items():
        history = []
        for day in daily:
            stage = (stages.get(day["trade_date"]) or {}).get(name)
            if stage:
                history.append({
                    "trade_date": day["trade_date"],
                    "stage": stage["label"],
                })
        last_stage = history[-1]["stage"] if history else None
        last_date = history[-1]["trade_date"] if history else None
        stage_reason = None
        if last_date:
            stage_reason = ((stages.get(last_date) or {}).get(name) or {}).get("reason")
        doc = {
            "mode": mode,
            "name": name,
            "l1": info.get("l1") or "",
            "first_seen": info.get("first_seen"),
            "last_seen": info.get("last_seen"),
            "days_seen": info.get("days_seen", 0),
            "current_stage": last_stage,
            "current_stage_date": last_date,
            "current_stage_reason": stage_reason,
            "stage_history": history,
            "peak_heat": info.get("peak_heat"),
            "peak_limit_up_count": info.get("peak_limit_up_count"),
            "peak_max_streak": info.get("peak_max_streak"),
            "updated_at": now,
        }
        reg_col.update_one({"mode": mode, "name": name}, {"$set": doc}, upsert=True)
        count += 1
    return {"mode": mode, "themes": count}


def sync_all(
    *,
    on_or_before: Optional[str] = None,
    max_days: Optional[int] = None,
    rebuild: bool = False,
    collection=None,
    obs_col=None,
    reg_col=None,
) -> Dict[str, Any]:
    """同步两种口径的观测并刷新台账。定时任务与 CLI 共用。"""
    if obs_col is None or reg_col is None:
        default_obs, default_reg = _persistence_collections()
        obs_col = obs_col if obs_col is not None else default_obs
        reg_col = reg_col if reg_col is not None else default_reg
    ensure_indexes(obs_col, reg_col)
    result: Dict[str, Any] = {}
    for mode in ("eod", "intraday", "concept_intraday"):
        obs = sync_observations(
            mode,
            on_or_before=on_or_before,
            max_days=max_days,
            rebuild=rebuild,
            collection=collection,
            obs_col=obs_col,
        )
        if rebuild:
            # observations 已按 mode 清空重建，registry 同步清掉旧题材（如已被过滤的噪音叶子）
            reg_col.delete_many({"mode": mode})
        reg = refresh_registry(mode, obs_col=obs_col, reg_col=reg_col)
        result[mode] = {**obs, **reg}
    return result


def _cli(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="题材时间线 / 台账同步")
    parser.add_argument("--sync", action="store_true", help="同步 observations + registry")
    parser.add_argument("--backfill", action="store_true", help="全量回填（等价 --sync 且不限制天数）")
    parser.add_argument("--rebuild", action="store_true", help="先清空所选口径的台账再重建")
    parser.add_argument("--dates", type=int, default=5, help="每日增量同步的回看交易日数（默认 5）")
    parser.add_argument("--date", default=None, help="截止交易日 YYYYMMDD")
    parser.add_argument("--timeline", default=None, help="打印某个题材的时间线（只读）")
    parser.add_argument("--mode", default="auto", choices=["auto", "eod", "intraday", "concept_intraday"])
    parser.add_argument("--days", type=int, default=DEFAULT_TIMELINE_DAYS)
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if args.timeline:
        import json

        payload = build_timeline(
            args.timeline, mode=args.mode, days=args.days, on_or_before=args.date
        )
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        return 0
    if args.sync or args.backfill:
        max_days = None if args.backfill else args.dates
        result = sync_all(on_or_before=args.date, max_days=max_days, rebuild=args.rebuild)
        print(result)
        return 0
    parser.print_help()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_cli())
