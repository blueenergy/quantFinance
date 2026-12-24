"""概念跟涨预测（T+1）与事后验证。

预注册规则基线 v1（不做样本外调参）：
- 输入：T 日盘中 ``concept_intraday`` 热度树（15:00 前后最后一份快照）+ T 日收盘
  日线 + T 日东财概念全量成员（Tushare ``dc_member``，失败回退上一交易日）。
- 候选池：叶子概念的全部可交易成员（剔除 ST/退市、T 日停牌/无有效价格），一只股票
  只出现一次；主概念 = 所属叶子中概念强度最高者。
- 预测目标：T+1 开盘买入、T+1 收盘卖出的收益（``t1_open_to_close``），并相对同概念
  成员等权平均与全市场等权平均计算超额。
- 评分（0-100，四项相加）：
  * 概念热度 0-40：涨停数×6（最多4家）+ 最高连板×4（最多4板）
    + 涨幅×0.7（最多6%，仅正涨幅）+ 净流入×0.15（最多20亿，仅正流入），多概念 +1/个（最多+3）
  * 跟涨空间 0-30：15 + (概念成员T日均涨幅 - 个股T日涨幅)×2；涨停记0；
    T日涨幅>7% 每1pct扣2（最多10），<-5% 每1pct扣4（最多16）
  * 流动性 0-20：候选池内 T 日成交额分位 × 20
  * 概念内地位 0-10：所属概念已校验涨停命中 +6、领涨 +4（取各概念最高，封顶10）
- 预测文档在 T 日盘后冻结，不回写；验证文档在 T+1 收盘数据落库后生成。
- 历史验证统计只是规则基线的事后检查，不构成交易信号。
"""
from __future__ import annotations

import logging
import math
from datetime import datetime
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

log = logging.getLogger("quantFinance.concept_follow")

RULE_VERSION = "concept_follow_t1_v1"
HORIZON = "t1_open_to_close"
PREDICTION_COLLECTION = "concept_follow_predictions"
VALIDATION_COLLECTION = "concept_follow_validation"
TOP_KS = (10, 20, 50)
MIN_EOD_PRICE_ROWS = 3000
MAX_PREDICTION_DOCS = 120
ST_PAT = ("ST", "退")

SCORE_RULES = {
    "concept_heat": {
        "max": 40,
        "formula": "6*min(limit_up_count,4) + 4*min(max_streak,4) + 0.7*clip(pct_change,0,6) + 0.15*clip(net_amount,0,20) + min(3, n_concepts-1)",
    },
    "lag": {
        "max": 30,
        "formula": "0 if limit_up else clip(15 + 2*(concept_member_avg_pct - stock_pct),0,30); pct>7 penalty 2/pct max10; pct<-5 penalty 4/pct max16",
    },
    "liquidity": {"max": 20, "formula": "20 * percentile(amount within candidate pool)"},
    "role": {
        "max": 10,
        "formula": "max over concepts(verified hit +6, leader +4)",
    },
}


# ── 基础工具 ──────────────────────────────────────────────────────

def _num(value: Any, default: float = 0.0) -> float:
    try:
        f = float(value)
        if math.isnan(f) or math.isinf(f):
            return default
        return f
    except (TypeError, ValueError):
        return default


def _int(value: Any, default: int = 0) -> int:
    return int(_num(value, default))


def _opt_num(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        f = float(value)
        if math.isnan(f) or math.isinf(f):
            return None
        return f
    except (TypeError, ValueError):
        return None


def _clip(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def _round(value: Any, digits: int = 4) -> Optional[float]:
    v = _opt_num(value)
    return None if v is None else round(v, digits)


def compact_date(value: Any) -> str:
    raw = str(value or "").strip()
    digits = "".join(ch for ch in raw if ch.isdigit())[:8]
    return digits


def _iso(value: Any) -> Optional[str]:
    if isinstance(value, datetime):
        return value.isoformat()
    text = str(value or "").strip()
    return text or None


def _next_sse_open_day(calendar: Any, trade_date: str) -> Optional[str]:
    td = compact_date(trade_date)
    doc = calendar.find_one(
        {
            "exchange": "SSE",
            "is_open": {"$in": [1, "1", "true", "True", True]},
            "trade_date": {"$gt": td},
        },
        projection={"trade_date": 1},
        sort=[("trade_date", 1)],
    )
    return str((doc or {}).get("trade_date") or "") or None


def _previous_sse_open_day(calendar: Any, trade_date: str) -> Optional[str]:
    td = compact_date(trade_date)
    doc = calendar.find_one(
        {
            "exchange": "SSE",
            "is_open": {"$in": [1, "1", "true", "True", True]},
            "trade_date": {"$lt": td},
        },
        projection={"trade_date": 1},
        sort=[("trade_date", -1)],
    )
    return str((doc or {}).get("trade_date") or "") or None


def _latest_sse_open_day(calendar: Any, end_date: str) -> Optional[str]:
    doc = calendar.find_one(
        {
            "exchange": "SSE",
            "is_open": {"$in": [1, "1", "true", "True", True]},
            "trade_date": {"$lte": compact_date(end_date)},
        },
        projection={"trade_date": 1},
        sort=[("trade_date", -1)],
    )
    return str((doc or {}).get("trade_date") or "") or None


def _is_open_day(calendar: Any, trade_date: str) -> bool:
    doc = calendar.find_one({"exchange": "SSE", "trade_date": compact_date(trade_date)})
    if not doc:
        return False
    flag = doc.get("is_open", 1)
    if flag is True:
        return True
    return str(flag).strip().lower() in ("1", "true", "yes", "y", "open")


def _safe_data(data: Mapping[str, Any], name: str) -> Any:
    try:
        return data.get(name)
    except Exception:
        return None


# ── 概念树 / 代码解析 ──────────────────────────────────────────────

def _tree_concepts(tree: Mapping[str, Any]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen: set = set()
    for branch in tree.get("branches") or []:
        for leaf in branch.get("children") or []:
            if not isinstance(leaf, Mapping):
                continue
            name = str(leaf.get("name") or "").strip()
            if not name:
                continue
            code = str(leaf.get("code") or leaf.get("concept_code") or "").strip()
            key = code or name
            if key in seen:
                continue
            seen.add(key)
            out.append({
                "code": code,
                "name": name,
                "l1": branch.get("name") or leaf.get("l1") or "",
                "heat": _num(leaf.get("heat")),
                "limit_up_count": _int(leaf.get("limit_up_count")),
                "max_streak": _int(leaf.get("max_streak")),
                "pct_change": _num(leaf.get("pct_change")),
                "net_amount": _num(leaf.get("net_amount")),
                "leader": leaf.get("leader") if isinstance(leaf.get("leader"), Mapping) else None,
                "hit_symbols": [str(s) for s in (leaf.get("hit_symbols") or []) if s],
                "hit_details": [d for d in (leaf.get("hit_details") or []) if isinstance(d, Mapping)],
            })
    return out


def _resolve_code_maps(data: Mapping[str, Any], trade_date: str) -> Tuple[Dict[str, str], Dict[str, str]]:
    name_to_code: Dict[str, str] = {}
    code_to_name: Dict[str, str] = {}

    snapshot = None
    snaps = _safe_data(data, "concept_board_intraday")
    if snaps is not None:
        try:
            snapshot = snaps.find_one({"date": trade_date}, sort=[("snapshot_at", -1)])
        except Exception:
            snapshot = None
    for board in (snapshot or {}).get("boards") or []:
        code = str(board.get("code") or "").strip()
        name = str(board.get("name") or "").strip()
        if code and name:
            name_to_code[name] = code
            code_to_name[code] = name

    catalog_coll = _safe_data(data, "concept_board_catalog")
    if catalog_coll is not None:
        catalog_doc = None
        try:
            catalog_date = (snapshot or {}).get("catalog_date")
            if catalog_date:
                catalog_doc = catalog_coll.find_one({"catalog_date": catalog_date})
            if not catalog_doc:
                catalog_doc = catalog_coll.find_one({}, sort=[("catalog_date", -1)])
        except Exception:
            catalog_doc = None
        for row in (catalog_doc or {}).get("concepts") or []:
            code = str(row.get("code") or "").strip()
            name = str(row.get("name") or "").strip()
            if code and name:
                name_to_code.setdefault(name, code)
                code_to_name.setdefault(code, name)
    return name_to_code, code_to_name


def _leaf_code(leaf: Mapping[str, Any], name_to_code: Mapping[str, str]) -> str:
    code = str(leaf.get("code") or leaf.get("concept_code") or "").strip()
    if code:
        return code
    return name_to_code.get(str(leaf.get("name") or "").strip(), "")


# ── 数据读取 ──────────────────────────────────────────────────────

def _load_price_map(
    data: Mapping[str, Any],
    trade_date: str,
    *,
    price_rows: Optional[Mapping[str, Mapping[str, Any]] | Sequence[Mapping[str, Any]]] = None,
    source: Optional[str] = None,
) -> Dict[str, Dict[str, Any]]:
    keyed_rows: List[Tuple[Optional[str], Mapping[str, Any]]] = []
    if price_rows is not None:
        if isinstance(price_rows, Mapping):
            keyed_rows = [(str(k), v) for k, v in price_rows.items() if isinstance(v, Mapping)]
        else:
            keyed_rows = [(None, r) for r in price_rows if isinstance(r, Mapping)]
    else:
        coll = _safe_data(data, "volume_price")
        if coll is None:
            return {}
        query: Dict[str, Any] = {"trade_date": trade_date}
        if source:
            query["source"] = source
        keyed_rows = [(None, r) for r in coll.find(
            query,
            {
                "_id": 0, "symbol": 1, "open": 1, "high": 1, "low": 1, "close": 1,
                "pre_close": 1, "pct_chg": 1, "amount": 1, "volume": 1, "source": 1,
            },
        )]

    pref = {"tushare": 3, "": 2, None: 2, "miniqmt": 1}
    out: Dict[str, Dict[str, Any]] = {}
    scores: Dict[str, int] = {}
    for key, row in keyed_rows:
        sym = str(row.get("symbol") or row.get("ts_code") or key or "").strip()
        if not sym:
            continue
        score = pref.get(row.get("source"), 0)
        if sym in out and score < scores.get(sym, -1):
            continue
        scores[sym] = score
        close = _num(row.get("close"))
        open_ = _num(row.get("open"))
        pre_close = _num(row.get("pre_close"))
        pct = _opt_num(row.get("pct_chg"))
        if pct is None:
            if pre_close > 0 and close > 0:
                pct = (close / pre_close - 1.0) * 100.0
            elif open_ > 0 and close > 0:
                pct = 0.0
            else:
                pct = None
        out[sym] = {
            "open": open_,
            "high": _num(row.get("high")),
            "low": _num(row.get("low")),
            "close": close,
            "pre_close": pre_close,
            "pct_chg": pct,
            "amount": _num(row.get("amount")),
            "volume": _num(row.get("volume")),
            "source": row.get("source"),
        }
    return out


def _load_stock_meta(
    data: Mapping[str, Any],
    symbols: Iterable[str],
    *,
    stock_meta: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> Dict[str, Dict[str, Any]]:
    if stock_meta is not None:
        return {str(k): dict(v) for k, v in stock_meta.items() if isinstance(v, Mapping)}
    coll = _safe_data(data, "stock_info")
    if coll is None:
        return {}
    syms = sorted(set(symbols))
    if not syms:
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    try:
        for doc in coll.find(
            {"symbol": {"$in": syms}},
            {"_id": 0, "symbol": 1, "name": 1, "list_date": 1, "sw_l2": 1},
        ):
            sym = str(doc.get("symbol") or "").strip()
            if sym:
                out[sym] = {
                    "name": doc.get("name") or "",
                    "list_date": doc.get("list_date"),
                    "sw_l2": doc.get("sw_l2") or "",
                }
    except Exception as exc:
        log.warning("[ConceptFollow] 读取 stock_info 失败: %s", exc)
    return out


def _load_limit_up_map(data: Mapping[str, Any], trade_date: str) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, int]]:
    names: Dict[str, str] = {}
    streaks: Dict[str, int] = {}
    coll = _safe_data(data, "daily_limit_up")
    if coll is None:
        return names, streaks
    try:
        docs = list(coll.find({"date": trade_date}))
    except Exception as exc:
        log.warning("[ConceptFollow] 读取 daily_limit_up 失败: %s", exc)
        return names, streaks
    for doc in docs:
        sym = str(doc.get("symbol") or "").strip()
        if not sym:
            continue
        name = str(doc.get("name") or "").strip()
        if name:
            names[sym] = name
        status = doc.get("status") or doc.get("limit_up_status") or ""
        if status == "broken":
            continue
        streak = max(_int(doc.get("streak")), 1)
        streaks[sym] = max(streak, streaks.get(sym, 0))
    return names, streaks


def _tushare_concept_code(code: str) -> str:
    """Tushare ``dc_member`` requires the Eastmoney suffix, e.g. BK1100.DC."""
    raw = str(code or "").strip()
    if not raw:
        return ""
    return raw if raw.upper().endswith(".DC") else f"{raw}.DC"


def _load_members_via_tushare(
    concepts: List[Dict[str, Any]],
    trade_date: str,
    calendar: Any,
    *,
    pro: Any = None,
    member_sleep_s: float = 0.5,
    members_by_code: Optional[Mapping[str, Any]] = None,
) -> Tuple[Dict[str, List[str]], Dict[str, Optional[str]], List[str]]:
    """Returns (members_by_code, member_date_by_code, failed_codes)."""
    member_map: Dict[str, List[str]] = {}
    date_map: Dict[str, Optional[str]] = {}
    failed: List[str] = []

    if members_by_code is not None:
        for concept in concepts:
            code = concept.get("code") or ""
            if not code:
                failed.append(code or concept.get("name") or "")
                continue
            raw = members_by_code.get(code)
            if raw is None:
                failed.append(code)
                continue
            if isinstance(raw, Mapping):
                syms = raw.get("symbols") or []
                mdate = raw.get("member_date") or trade_date
            elif isinstance(raw, tuple) and len(raw) == 2:
                syms, mdate = raw
            else:
                syms, mdate = raw, trade_date
            member_map[code] = [str(s).strip() for s in syms if str(s).strip()]
            date_map[code] = str(mdate) if mdate else trade_date
        return member_map, date_map, failed

    if pro is None:
        try:
            from services.hot_topic_tree import _get_pro

            pro = _get_pro()
        except Exception:
            pro = None
    prev_open = _previous_sse_open_day(calendar, trade_date) if calendar is not None else None
    import time as _time

    for idx, concept in enumerate(concepts):
        code = concept.get("code") or ""
        if not code:
            failed.append(concept.get("name") or "")
            continue
        if pro is None:
            failed.append(code)
            continue
        found = False
        last_err = None
        tushare_code = _tushare_concept_code(code)
        for attempt_date in [trade_date, prev_open]:
            if not attempt_date:
                continue
            try:
                df = pro.dc_member(ts_code=tushare_code, trade_date=attempt_date)
                if idx < len(concepts) - 1 and member_sleep_s > 0:
                    _time.sleep(member_sleep_s)
                if df is None or getattr(df, "empty", True):
                    continue
                col = "con_code" if "con_code" in df.columns else None
                if not col:
                    continue
                syms = [str(x).strip() for x in df[col].tolist() if str(x).strip()]
                if syms:
                    member_map[code] = syms
                    date_map[code] = attempt_date
                    found = True
                    break
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                if idx < len(concepts) - 1 and member_sleep_s > 0:
                    _time.sleep(member_sleep_s)
                continue
        if not found:
            failed.append(code)
            if last_err:
                log.warning("[ConceptFollow] dc_member(%s) 失败: %s", code, last_err)
    return member_map, date_map, failed


# ── 评分 ──────────────────────────────────────────────────────────

def concept_heat_component(limit_up_count: int, max_streak: int, pct_change: float, net_amount: float) -> float:
    raw = (
        6.0 * min(max(_int(limit_up_count), 0), 4)
        + 4.0 * min(max(_int(max_streak), 0), 4)
        + 0.7 * _clip(_num(pct_change), 0.0, 6.0)
        + 0.15 * _clip(_num(net_amount), 0.0, 20.0)
    )
    return round(_clip(raw, 0.0, 40.0), 4)


def lag_component(stock_pct: float, concept_member_avg_pct: float, was_limit_up: bool) -> float:
    if was_limit_up:
        return 0.0
    relative = _num(concept_member_avg_pct) - _num(stock_pct)
    base = _clip(15.0 + relative * 2.0, 0.0, 30.0)
    pct = _num(stock_pct)
    if pct > 7.0:
        base -= min(10.0, (pct - 7.0) * 2.0)
    if pct < -5.0:
        base -= min(16.0, (-5.0 - pct) * 4.0)
    return round(_clip(base, 0.0, 30.0), 4)


def _percentile_map(values: Mapping[str, float]) -> Dict[str, float]:
    vals = [_num(v) for v in values.values()]
    n = len(vals)
    if n == 0:
        return {}
    ordered = sorted(vals)
    if n == 1:
        return {k: 0.5 for k in values}
    out: Dict[str, float] = {}
    from bisect import bisect_left, bisect_right

    for key, val in values.items():
        v = _num(val)
        lo = bisect_left(ordered, v)
        hi = bisect_right(ordered, v)
        avg_rank = (lo + hi - 1) / 2.0
        out[key] = round(avg_rank / (n - 1), 4)
    return out


def _is_st_name(name: str) -> bool:
    upper = (name or "").upper()
    return any(pat in upper for pat in ST_PAT)


def _role_component(symbol: str, concepts: Sequence[Mapping[str, Any]]) -> float:
    best = 0.0
    for concept in concepts:
        val = 0.0
        hits = set(concept.get("hit_symbols") or [])
        if symbol in hits:
            val += 6.0
        leader = concept.get("leader") or {}
        if isinstance(leader, Mapping) and str(leader.get("symbol") or "") == symbol:
            val += 4.0
        best = max(best, val)
    return min(10.0, best)


# ── 预测构建 ──────────────────────────────────────────────────────

def build_prediction_doc(
    trade_date: str,
    tree: Mapping[str, Any],
    data: Mapping[str, Any],
    *,
    price_map: Optional[Mapping[str, Mapping[str, Any]]] = None,
    stock_meta: Optional[Mapping[str, Mapping[str, Any]]] = None,
    members_by_code: Optional[Mapping[str, Any]] = None,
    member_dates: Optional[Mapping[str, str]] = None,
    pro: Any = None,
    member_sleep_s: float = 0.5,
    now: Optional[datetime] = None,
) -> Optional[Dict[str, Any]]:
    td = compact_date(trade_date)
    leaves = _tree_concepts(tree)
    if not leaves:
        return None
    name_to_code, code_to_name = _resolve_code_maps(data, td)
    concepts: List[Dict[str, Any]] = []
    seen_codes: set = set()
    for leaf in leaves:
        code = _leaf_code(leaf, name_to_code)
        if not code or code in seen_codes:
            continue
        seen_codes.add(code)
        leaf = dict(leaf)
        leaf["code"] = code
        if not leaf.get("name"):
            leaf["name"] = code_to_name.get(code, code)
        concepts.append(leaf)
    if not concepts:
        return None

    if price_map is None:
        price_map = _load_price_map(data, td)
    else:
        price_map = _load_price_map(data, td, price_rows=price_map)
    limit_names, limit_streaks = _load_limit_up_map(data, td)

    if member_dates is not None:
        member_map = {}
        for concept in concepts:
            code = concept["code"]
            raw = (members_by_code or {}).get(code, [])
            member_map[code] = [str(s).strip() for s in raw if str(s).strip()]
        date_map = {c["code"]: member_dates.get(c["code"], td) for c in concepts}
        failed: List[str] = []
    else:
        member_map, date_map, failed = _load_members_via_tushare(
            concepts,
            td,
            _safe_data(data, "trade_calendar"),
            pro=pro,
            member_sleep_s=member_sleep_s,
            members_by_code=members_by_code,
        )

    # 写入树命中/领涨信息作为当日涨停集合的一部分
    hit_symbols: set = set()
    for concept in concepts:
        for sym in concept.get("hit_symbols") or []:
            hit_symbols.add(sym)
        for hd in concept.get("hit_details") or []:
            sym = str(hd.get("symbol") or "").strip()
            if sym:
                hit_symbols.add(sym)
                if hd.get("name") and sym not in limit_names:
                    limit_names[sym] = str(hd.get("name"))
                streak = max(_int(hd.get("streak")), 1)
                limit_streaks[sym] = max(streak, limit_streaks.get(sym, 0))
        leader = concept.get("leader") or {}
        if isinstance(leader, Mapping):
            sym = str(leader.get("symbol") or "").strip()
            if sym:
                hit_symbols.add(sym)
                if leader.get("name") and sym not in limit_names:
                    limit_names[sym] = str(leader.get("name"))
                streak = max(_int(leader.get("streak")), 1)
                limit_streaks[sym] = max(streak, limit_streaks.get(sym, 0))

    # 提前取名称，ST/退市在概念均值与候选池中一致剔除
    all_raw_syms: set = set()
    for code, syms in member_map.items():
        for sym in syms or []:
            all_raw_syms.add(str(sym).strip())
    all_raw_syms.discard("")
    meta_map = _load_stock_meta(data, all_raw_syms, stock_meta=stock_meta)

    # 每个概念的可交易成员与成员均值
    excluded = {"st": 0, "no_price": 0, "suspended": 0, "no_member": 0}
    concept_overview: List[Dict[str, Any]] = []
    concept_members_eligible: Dict[str, List[str]] = {}
    active_concepts: List[Dict[str, Any]] = []
    for concept in concepts:
        code = concept["code"]
        raw_members = member_map.get(code) or []
        if not raw_members:
            excluded["no_member"] += 1
            continue
        eligible: List[str] = []
        pcts: List[float] = []
        for sym in dict.fromkeys(raw_members):
            meta = meta_map.get(sym) or {}
            name = str(meta.get("name") or limit_names.get(sym) or sym)
            if _is_st_name(name):
                excluded["st"] += 1
                continue
            price = price_map.get(sym)
            if not price or _num(price.get("close")) <= 0 or _num(price.get("open")) <= 0:
                excluded["no_price"] += 1
                continue
            if _num(price.get("volume")) <= 0:
                excluded["suspended"] += 1
                continue
            eligible.append(sym)
            pcts.append(_num(price.get("pct_chg")))
        avg_pct = sum(pcts) / len(pcts) if pcts else 0.0
        concept["_eligible"] = eligible
        concept["_avg_pct"] = avg_pct
        concept["_member_count"] = len(raw_members)
        concept["_component"] = concept_heat_component(
            concept.get("limit_up_count"), concept.get("max_streak"),
            concept.get("pct_change"), concept.get("net_amount"),
        )
        concept["_member_date"] = date_map.get(code)
        concept_members_eligible[code] = eligible
        active_concepts.append(concept)
        concept_overview.append({
            "code": code,
            "name": concept["name"],
            "l1": concept.get("l1") or "",
            "heat": _round(concept.get("heat"), 2),
            "limit_up_count": _int(concept.get("limit_up_count")),
            "max_streak": _int(concept.get("max_streak")),
            "pct_change": _round(concept.get("pct_change"), 2),
            "net_amount": _round(concept.get("net_amount"), 2),
            "member_date": date_map.get(code),
            "member_count": len(raw_members),
            "eligible_count": len(eligible),
            "member_avg_pct_chg": round(avg_pct, 4),
            "concept_component": concept["_component"],
        })
    if not active_concepts:
        return None

    # 候选并集：一只股票只保留一行，记录其所属全部叶子概念
    sym_concepts: Dict[str, List[Dict[str, Any]]] = {}
    for concept in active_concepts:
        for sym in concept.get("_eligible") or []:
            sym_concepts.setdefault(sym, []).append(concept)
    all_syms = set(sym_concepts)
    candidates: List[Dict[str, Any]] = []
    for sym in sorted(all_syms):
        meta = meta_map.get(sym) or {}
        name = str(meta.get("name") or limit_names.get(sym) or sym)
        if _is_st_name(name):
            excluded["st"] += 1
            continue
        price = price_map.get(sym) or {}
        pct = _num(price.get("pct_chg"))
        was_limit_up = sym in hit_symbols or sym in limit_streaks
        streaks = limit_streaks.get(sym, 0)
        concepts_of_stock = sym_concepts[sym]
        primary = max(
            concepts_of_stock,
            key=lambda c: (c["_component"], _num(c.get("heat")), c["code"]),
        )
        multi_bonus = min(3.0, 1.0 * max(0, len(concepts_of_stock) - 1))
        concept_score = min(40.0, float(primary["_component"]) + multi_bonus)
        relative = float(primary["_avg_pct"]) - pct
        lag_score = lag_component(pct, primary["_avg_pct"], was_limit_up)
        role_score = _role_component(sym, concepts_of_stock)
        candidates.append({
            "symbol": sym,
            "name": name,
            "primary_concept": {
                "code": primary["code"],
                "name": primary["name"],
                "l1": primary.get("l1") or "",
            },
            "concepts": [
                {"code": c["code"], "name": c["name"]}
                for c in sorted(concepts_of_stock, key=lambda c: (-_num(c.get("heat")), c["code"]))
            ],
            "features": {
                "t_open": _round(price.get("open"), 4),
                "t_high": _round(price.get("high"), 4),
                "t_low": _round(price.get("low"), 4),
                "t_close": _round(price.get("close"), 4),
                "t_pre_close": _round(price.get("pre_close"), 4),
                "t_pct_chg": _round(pct, 4),
                "t_amount": _round(price.get("amount"), 2),
                "t_volume": _round(price.get("volume"), 2),
                "t_source": price.get("source"),
                "was_limit_up_t": was_limit_up,
                "streak_t": streaks,
                "concept_member_avg_pct_chg": round(float(primary["_avg_pct"]), 4),
                "relative_to_concept_pct": round(relative, 4),
                "concept_limit_up_count": _int(primary.get("limit_up_count")),
                "concept_max_streak": _int(primary.get("max_streak")),
                "concept_heat": _round(primary.get("heat"), 2),
                "concept_member_count": primary["_member_count"],
                "concept_eligible_count": len(primary.get("_eligible") or []),
            },
            "_concept_score": concept_score,
            "_lag_score": lag_score,
            "_role_score": role_score,
            "_amount": _num(price.get("amount")),
            "_pct": pct,
            "_relative": relative,
            "_was_limit_up": was_limit_up,
            "_n_concepts": len(concepts_of_stock),
            "_primary": primary,
        })

    if not candidates:
        return None
    amt_pcts = _percentile_map({c["symbol"]: c["_amount"] for c in candidates})
    for cand in candidates:
        amt_pct = amt_pcts.get(cand["symbol"], 0.0)
        liq_score = 20.0 * amt_pct
        score = round(
            cand["_concept_score"] + cand["_lag_score"] + liq_score + cand["_role_score"], 4
        )
        primary = cand["_primary"]
        pct = cand["_pct"]
        amount = cand["_amount"]
        reasons: List[str] = [
            f"主概念 {primary['name']}：热度 {_num(primary.get('heat')):.1f}，"
            f"{_int(primary.get('limit_up_count'))} 家涨停、最高 {_int(primary.get('max_streak'))} 板"
        ]
        if cand["_was_limit_up"]:
            reasons.append("T日已涨停：跟涨分记 0，避免追高")
        elif cand["_relative"] >= 0:
            reasons.append(
                f"T日 {pct:+.2f}%，低于概念成员均值 {_num(primary['_avg_pct']):+.2f}%"
                f"（滞后 {cand['_relative']:.2f}pct）"
            )
        else:
            reasons.append(
                f"T日 {pct:+.2f}%，高于概念成员均值 {_num(primary['_avg_pct']):+.2f}%"
                f"（已强于概念 {-cand['_relative']:.2f}pct）"
            )
        reasons.append(
            f"T日成交额 {amount / 1e5:.2f} 亿，流动性分位 {amt_pct * 100:.0f}%"
        )
        if pct > 7.0 and not cand["_was_limit_up"]:
            reasons.append("T日涨幅偏高，已扣减追高惩罚")
        if pct < -5.0 and not cand["_was_limit_up"]:
            reasons.append("T日跌幅偏大，已扣减弱势惩罚")
        if cand["_role_score"] > 0:
            reasons.append("概念内已校验涨停/领涨")
        if cand["_n_concepts"] > 1:
            reasons.append(f"同时属于 {cand['_n_concepts']} 个入选概念")
        cand.update({
            "score": score,
            "score_components": {
                "concept_heat": round(cand["_concept_score"], 4),
                "lag": round(cand["_lag_score"], 4),
                "liquidity": round(liq_score, 4),
                "role": round(cand["_role_score"], 4),
            },
            "reasoning": reasons,
            "liquidity_amount_pct": amt_pct,
        })
        for key in list(cand):
            if key.startswith("_"):
                cand.pop(key, None)
        cand["features"]["liquidity_amount_pct"] = amt_pct

    candidates.sort(
        key=lambda c: (
            -_num(c.get("score")),
            -_num((c.get("features") or {}).get("concept_heat")),
            -_num((c.get("features") or {}).get("t_amount")),
            c.get("symbol") or "",
        )
    )
    for idx, cand in enumerate(candidates, start=1):
        cand["rank"] = idx

    tree_meta = tree.get("meta") or {}
    generated_at = now or datetime.now()
    return {
        "pred_date": td,
        "rule_version": RULE_VERSION,
        "horizon": HORIZON,
        "source_mode": tree_meta.get("mode") or "concept_intraday",
        "generated_at": generated_at,
        "tree_generated_at": _iso(tree.get("generated_at")),
        "tree_data_updated_at": _iso(tree_meta.get("data_updated_at")),
        "tree_snapshot_minute": tree.get("snapshot_minute"),
        "quotes_available": bool(tree_meta.get("quotes_available", True)),
        "catalog_date": (snapshot_catalog_date(data, td)),
        "membership_dates": sorted({d for d in date_map.values() if d}),
        "membership_failed_codes": sorted(failed),
        "concepts": concept_overview,
        "candidate_count": len(candidates),
        "excluded": excluded,
        "score_rules": SCORE_RULES,
        "notes": [
            "候选池为叶子概念全部可交易成员（剔除 ST/退市、停牌/无有效T日价格）",
            "T+1 目标 = 下一交易日开盘买入、收盘卖出的收益；预测在T日盘后冻结",
            "规则基线 v1，权重未经回测调参；历史验证不代表未来，不构成交易信号",
        ],
        "candidates": candidates,
    }


def snapshot_catalog_date(data: Mapping[str, Any], trade_date: str) -> Optional[str]:
    snaps = _safe_data(data, "concept_board_intraday")
    if snaps is None:
        return None
    try:
        snap = snaps.find_one({"date": trade_date}, sort=[("snapshot_at", -1)])
    except Exception:
        snap = None
    return (snap or {}).get("catalog_date")


# ── 落库 ──────────────────────────────────────────────────────────

def save_prediction_doc(coll: Any, doc: Mapping[str, Any]) -> None:
    key = {"pred_date": doc["pred_date"], "rule_version": doc["rule_version"]}
    coll.replace_one(key, dict(doc), upsert=True)


def save_validation_doc(coll: Any, doc: Mapping[str, Any]) -> None:
    key = {"pred_date": doc["pred_date"], "rule_version": doc["rule_version"]}
    coll.replace_one(key, dict(doc), upsert=True)


# ── 验证 ──────────────────────────────────────────────────────────

def _metric_block(rows: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    rets = [_num(r.get("t1_open_to_close_pct")) for r in rows if r.get("t1_open_to_close_pct") is not None]
    exs = [_num(r.get("concept_excess_pct")) for r in rows if r.get("concept_excess_pct") is not None]
    mexs = [_num(r.get("market_excess_pct")) for r in rows if r.get("market_excess_pct") is not None]
    n = len(rets)
    if n == 0:
        return {
            "count": len(rows), "valid_count": 0,
            "avg_return_pct": None, "median_return_pct": None, "hit_rate_pct": None,
            "avg_excess_pct": None, "excess_win_rate_pct": None,
            "avg_market_excess_pct": None,
        }
    sorted_rets = sorted(rets)
    mid = n // 2
    median = sorted_rets[mid] if n % 2 else (sorted_rets[mid - 1] + sorted_rets[mid]) / 2.0
    return {
        "count": len(rows),
        "valid_count": n,
        "avg_return_pct": round(sum(rets) / n, 4),
        "median_return_pct": round(median, 4),
        "hit_rate_pct": round(sum(1 for r in rets if r > 0) / n * 100.0, 2),
        "avg_excess_pct": round(sum(exs) / len(exs), 4) if exs else None,
        "excess_win_rate_pct": (
            round(sum(1 for e in exs if e > 0) / len(exs) * 100.0, 2) if exs else None
        ),
        "avg_market_excess_pct": round(sum(mexs) / len(mexs), 4) if mexs else None,
    }


def build_validation_doc(
    prediction: Mapping[str, Any],
    target_date: str,
    price_rows: Mapping[str, Mapping[str, Any]],
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    target = compact_date(target_date)
    price_map = _load_price_map({}, target, price_rows=price_rows)
    candidates = list(prediction.get("candidates") or [])

    # 概念等权收益：候选池就是叶子概念全部可交易成员的并集，按所属概念分别求均值。
    # 全市场基准 = 全部 Tushare EOD 行情（含非候选股）的开盘->收盘等权均值。
    concept_rets: Dict[str, List[float]] = {}
    raw_outcomes: List[Dict[str, Any]] = []
    market_rets: List[float] = []
    for price in price_map.values():
        m_open = _num(price.get("open"))
        m_close = _num(price.get("close"))
        if m_open > 0 and m_close > 0:
            market_rets.append((m_close / m_open - 1.0) * 100.0)
    for cand in candidates:
        sym = str(cand.get("symbol") or "")
        price = price_map.get(sym) or {}
        open_ = _num(price.get("open"))
        close = _num(price.get("close"))
        ret = (close / open_ - 1.0) * 100.0 if open_ > 0 and close > 0 else None
        raw_outcomes.append({
            "rank": _int(cand.get("rank"), 999999),
            "symbol": sym,
            "name": cand.get("name") or sym,
            "score": _round(cand.get("score"), 4),
            "primary_concept": dict(cand.get("primary_concept") or {}),
            "concepts": list(cand.get("concepts") or []),
            "t1_date": target,
            "t1_open": _round(open_, 4) if open_ > 0 else None,
            "t1_close": _round(close, 4) if close > 0 else None,
            "t1_open_to_close_pct": round(ret, 4) if ret is not None else None,
            "_ret": ret,
        })
        if ret is not None:
            for c in cand.get("concepts") or []:
                code = str(c.get("code") or "")
                if code:
                    concept_rets.setdefault(code, []).append(ret)

    market_avg = sum(market_rets) / len(market_rets) if market_rets else None
    concept_avg = {
        code: (sum(vals) / len(vals) if vals else None)
        for code, vals in concept_rets.items()
    }
    outcomes: List[Dict[str, Any]] = []
    for row in raw_outcomes:
        ret = row.pop("_ret", None)
        primary = row.get("primary_concept") or {}
        pcode = str(primary.get("code") or "")
        cavg = concept_avg.get(pcode)
        if ret is not None and cavg is not None:
            excess = ret - cavg
        elif ret is not None and market_avg is not None:
            excess = ret - market_avg
        else:
            excess = None
        market_excess = ret - market_avg if ret is not None and market_avg is not None else None
        row.update({
            "concept_avg_pct": round(cavg, 4) if cavg is not None else None,
            "concept_excess_pct": round(excess, 4) if excess is not None else None,
            "market_avg_pct": round(market_avg, 4) if market_avg is not None else None,
            "market_excess_pct": round(market_excess, 4) if market_excess is not None else None,
            "hit": bool(ret is not None and ret > 0),
            "beat_concept": bool(excess is not None and excess > 0),
        })
        outcomes.append(row)
    outcomes.sort(key=lambda r: (_int(r.get("rank"), 999999), str(r.get("symbol") or "")))

    valid = [r for r in outcomes if r.get("t1_open_to_close_pct") is not None]
    pool = _metric_block(valid)
    topk: Dict[str, Dict[str, Any]] = {}
    for k in TOP_KS:
        rows = valid[:k]
        block = _metric_block(rows)
        if block.get("avg_return_pct") is not None and pool.get("avg_return_pct") is not None:
            block["excess_vs_pool_pct"] = round(
                block["avg_return_pct"] - pool["avg_return_pct"], 4
            )
        else:
            block["excess_vs_pool_pct"] = None
        block["k"] = k
        block["requested_k"] = k
        topk[str(k)] = block

    groups: List[Dict[str, Any]] = []
    if valid:
        group_count = 5
        size = max(1, math.ceil(len(valid) / group_count))
        for i in range(group_count):
            rows = valid[i * size:(i + 1) * size]
            if not rows:
                continue
            block = _metric_block(rows)
            block["label"] = f"score_q{i + 1}"
            block["rank_range"] = [
                _int(rows[0].get("rank")), _int(rows[-1].get("rank"))
            ]
            groups.append(block)

    primary_top_key = "10" if "10" in topk else (str(TOP_KS[0]) if TOP_KS else "10")
    generated_at = now or datetime.now()
    return {
        "pred_date": prediction.get("pred_date"),
        "target_date": target,
        "rule_version": prediction.get("rule_version") or RULE_VERSION,
        "horizon": prediction.get("horizon") or HORIZON,
        "source_mode": prediction.get("source_mode") or "concept_intraday",
        "status": "complete",
        "evaluated_at": generated_at,
        "price_source": "quant_data.volume_price(source=tushare)",
        "price_count": len(price_map),
        "market_avg_pct": round(market_avg, 4) if market_avg is not None else None,
        "aggregate": {
            "total_candidates": len(candidates),
            "valid_count": len(valid),
            "missing_count": len(candidates) - len(valid),
            "pool": pool,
            "topk": topk,
            "score_groups": groups,
            "top10_beat_pool": bool(
                topk.get(primary_top_key, {}).get("excess_vs_pool_pct") is not None
                and topk[primary_top_key]["excess_vs_pool_pct"] > 0
            ),
        },
        "outcomes": outcomes,
    }


# ── 调度任务入口 ──────────────────────────────────────────────────

def run_daily_prediction(
    trade_date: Optional[str] = None,
    *,
    data: Optional[Mapping[str, Any]] = None,
    pro: Any = None,
    now: Optional[datetime] = None,
    members_by_code: Optional[Mapping[str, Any]] = None,
    member_sleep_s: float = 0.5,
) -> Dict[str, Any]:
    if data is None:
        from db import get_data_db

        data = get_data_db()
    calendar = _safe_data(data, "trade_calendar")
    now_dt = now or datetime.now()
    td = compact_date(trade_date or now_dt.strftime("%Y%m%d"))
    if calendar is not None and not _is_open_day(calendar, td):
        return {"skipped": "not_open_day", "trade_date": td}

    coll = _safe_data(data, PREDICTION_COLLECTION)
    if coll is None:
        return {"skipped": "no_collection", "trade_date": td}
    existing = None
    try:
        existing = coll.find_one({"pred_date": td, "rule_version": RULE_VERSION})
    except Exception:
        existing = None
    if existing:
        # 预测在 T 日盘后冻结；重复触发不得用更晚到达的行情覆盖当日预测。
        return {"skipped": "already_exists", "trade_date": td, "pred_date": td}

    from services.hot_topic_tree import build_concept_intraday_tree, load_tree

    tree = load_tree("concept_intraday", td)
    if not tree:
        try:
            tree = build_concept_intraday_tree(td)
        except Exception as exc:  # noqa: BLE001
            log.warning("[ConceptFollow] 构建概念盘中树失败: %s", exc)
            tree = None
    if not tree:
        return {"skipped": "no_tree", "trade_date": td}

    doc = build_prediction_doc(
        td,
        tree,
        data,
        members_by_code=members_by_code,
        pro=pro,
        now=now_dt,
        member_sleep_s=member_sleep_s,
    )
    if not doc:
        return {"skipped": "no_candidates", "trade_date": td}
    save_prediction_doc(coll, doc)
    return {
        "trade_date": td,
        "candidate_count": doc["candidate_count"],
        "concept_count": len(doc["concepts"]),
        "rule_version": doc["rule_version"],
    }


def run_pending_validations(
    *,
    data: Optional[Mapping[str, Any]] = None,
    as_of_date: Optional[str] = None,
    now: Optional[datetime] = None,
    min_price_rows: int = MIN_EOD_PRICE_ROWS,
) -> Dict[str, Any]:
    if data is None:
        from db import get_data_db

        data = get_data_db()
    calendar = _safe_data(data, "trade_calendar")
    pred_coll = _safe_data(data, PREDICTION_COLLECTION)
    val_coll = _safe_data(data, VALIDATION_COLLECTION)
    if pred_coll is None or val_coll is None:
        return {"validated": 0, "pending": 0, "skipped": "no_collection"}
    if calendar is None:
        return {"validated": 0, "pending": 0, "skipped": "no_calendar"}

    now_dt = now or datetime.now()
    as_of = compact_date(as_of_date or now_dt.strftime("%Y%m%d"))
    latest_open = _latest_sse_open_day(calendar, as_of)
    if not latest_open:
        return {"validated": 0, "pending": 0, "skipped": "no_trade_day"}

    try:
        preds = list(pred_coll.find({}, sort=[("pred_date", 1)]))
    except TypeError:
        preds = list(pred_coll.find({}))
    preds.sort(key=lambda d: str(d.get("pred_date") or ""))
    validated = 0
    pending = 0
    skipped = 0
    for pred in preds:
        pred_date = compact_date(pred.get("pred_date"))
        rule_version = pred.get("rule_version") or RULE_VERSION
        if not pred_date:
            continue
        try:
            existing = val_coll.find_one({"pred_date": pred_date, "rule_version": rule_version})
        except Exception:
            existing = None
        if existing and existing.get("status") == "complete":
            continue
        target = _next_sse_open_day(calendar, pred_date)
        if not target:
            skipped += 1
            continue
        if target > latest_open:
            pending += 1
            continue
        prices = _load_price_map(data, target, source="tushare")
        if len(prices) < min_price_rows:
            pending += 1
            log.info(
                "[ConceptFollow] %s -> %s Tushare EOD 行情未就绪（%d 行）",
                pred_date, target, len(prices),
            )
            continue
        doc = build_validation_doc(pred, target, prices, now=now_dt)
        save_validation_doc(val_coll, doc)
        validated += 1
        log.info(
            "[ConceptFollow] 验证完成 %s -> %s valid=%s top10_excess=%s",
            pred_date, target, doc["aggregate"]["valid_count"],
            doc["aggregate"]["topk"].get("10", {}).get("excess_vs_pool_pct"),
        )
    return {
        "as_of_date": as_of,
        "validated": validated,
        "pending": pending,
        "skipped": skipped,
    }


# ── 汇总（API 用）──────────────────────────────────────────────────

def _weighted(values: Sequence[Tuple[Optional[float], int]]) -> Optional[float]:
    pairs = [(v, n) for v, n in values if v is not None and n > 0]
    total = sum(n for _, n in pairs)
    if not pairs or total <= 0:
        return None
    return sum(v * n for v, n in pairs) / total


def _pooled_block(docs: Sequence[Mapping[str, Any]], key: str) -> Dict[str, Any]:
    blocks = []
    for doc in docs:
        agg = doc.get("aggregate") or {}
        block = agg.get("pool") if key == "pool" else (agg.get("topk") or {}).get(key)
        if block:
            blocks.append(block)
    count = sum(_int(b.get("valid_count")) for b in blocks)
    if not blocks or count <= 0:
        return {"valid_count": 0, "avg_return_pct": None, "hit_rate_pct": None,
                "avg_excess_pct": None, "excess_win_rate_pct": None,
                "avg_market_excess_pct": None, "excess_vs_pool_pct": None}
    avg_ret = _weighted([(b.get("avg_return_pct"), _int(b.get("valid_count"))) for b in blocks])
    hit = _weighted([(b.get("hit_rate_pct"), _int(b.get("valid_count"))) for b in blocks])
    avg_ex = _weighted([(b.get("avg_excess_pct"), _int(b.get("valid_count"))) for b in blocks])
    ex_win = _weighted([(b.get("excess_win_rate_pct"), _int(b.get("valid_count"))) for b in blocks])
    avg_mex = _weighted([(b.get("avg_market_excess_pct"), _int(b.get("valid_count"))) for b in blocks])
    out = {
        "valid_count": count,
        "avg_return_pct": _round(avg_ret),
        "hit_rate_pct": _round(hit, 2),
        "avg_excess_pct": _round(avg_ex),
        "excess_win_rate_pct": _round(ex_win, 2),
        "avg_market_excess_pct": _round(avg_mex),
    }
    if key != "pool":
        pool = _pooled_block(docs, "pool")
        if avg_ret is not None and pool.get("avg_return_pct") is not None:
            out["excess_vs_pool_pct"] = _round(avg_ret - pool["avg_return_pct"])
        else:
            out["excess_vs_pool_pct"] = None
    return out


def get_reliability_summary(
    data: Mapping[str, Any],
    *,
    max_days: int = MAX_PREDICTION_DOCS,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    pred_coll = _safe_data(data, PREDICTION_COLLECTION)
    val_coll = _safe_data(data, VALIDATION_COLLECTION)
    preds: List[Mapping[str, Any]] = []
    vals: List[Mapping[str, Any]] = []
    if pred_coll is not None:
        try:
            preds = list(pred_coll.find({}, {"_id": 0, "pred_date": 1}).sort("pred_date", -1).limit(max_days))
        except Exception:
            try:
                preds = list(pred_coll.find({}, {"_id": 0, "pred_date": 1}))
            except Exception:
                preds = []
    if val_coll is not None:
        try:
            vals = list(val_coll.find({"status": "complete"}, {"_id": 0}).sort("pred_date", -1).limit(max_days))
        except Exception:
            try:
                vals = list(val_coll.find({"status": "complete"}, {"_id": 0}))
            except Exception:
                vals = []
    pred_dates = {compact_date(p.get("pred_date")) for p in preds}
    pred_dates.discard("")
    vals = [v for v in vals if compact_date(v.get("pred_date")) in pred_dates] if pred_dates else []
    vals.sort(key=lambda d: str(d.get("pred_date") or ""), reverse=True)
    validated_days = len(vals)

    pool = _pooled_block(vals, "pool")
    topk = {str(k): _pooled_block(vals, str(k)) for k in TOP_KS}
    day_wins = 0
    for v in vals:
        agg = v.get("aggregate") or {}
        t10 = (agg.get("topk") or {}).get("10") or {}
        if _opt_num(t10.get("excess_vs_pool_pct")) is not None and t10["excess_vs_pool_pct"] > 0:
            day_wins += 1
    day_win_rate = round(day_wins / validated_days * 100.0, 2) if validated_days else None

    if validated_days == 0:
        stage, stage_label, signal = "no_data", "尚无验证样本", None
    elif validated_days < 5:
        stage, stage_label, signal = "insufficient", f"样本不足（已验证 {validated_days} 个交易日）", None
    elif validated_days < 20:
        stage, stage_label, signal = "observing", f"观察中（已验证 {validated_days} 个交易日）", None
    else:
        stage = "preliminary"
        stage_label = f"初步评估（已验证 {validated_days} 个交易日）"
        t10 = topk.get("10") or {}
        ex = _opt_num(t10.get("excess_vs_pool_pct"))
        if ex is not None and ex > 0 and (_opt_num(t10.get("excess_win_rate_pct")) or 0) >= 50:
            signal = "positive"
        elif ex is not None and ex < 0:
            signal = "not_supported"
        else:
            signal = "neutral"

    history = []
    for v in vals:
        agg = v.get("aggregate") or {}
        t10 = (agg.get("topk") or {}).get("10") or {}
        history.append({
            "pred_date": v.get("pred_date"),
            "target_date": v.get("target_date"),
            "valid_count": agg.get("valid_count"),
            "market_avg_pct": v.get("market_avg_pct"),
            "pool_avg_return_pct": (agg.get("pool") or {}).get("avg_return_pct"),
            "top10_avg_return_pct": t10.get("avg_return_pct"),
            "top10_hit_rate_pct": t10.get("hit_rate_pct"),
            "top10_avg_excess_pct": t10.get("avg_excess_pct"),
            "top10_excess_vs_pool_pct": t10.get("excess_vs_pool_pct"),
            "top10_excess_win_rate_pct": t10.get("excess_win_rate_pct"),
        })

    return {
        "rule_version": RULE_VERSION,
        "horizon": HORIZON,
        "prediction_days": len(pred_dates),
        "validated_days": validated_days,
        "pending_days": max(0, len(pred_dates) - validated_days),
        "stage": stage,
        "stage_label": stage_label,
        "signal": signal,
        "total_sample_count": pool.get("valid_count") or 0,
        "pool": pool,
        "topk": topk,
        "top10_day_win_rate_pct": day_win_rate,
        "history": history,
        "disclaimer": (
            "规则基线 v1 未做样本外调参；历史验证只说明该规则在已观察交易日是否有优势，"
            "不代表未来收益，不构成交易信号。样本少于 20 个交易日时请只作观察。"
        ),
        "generated_at": (now or datetime.now()),
    }
