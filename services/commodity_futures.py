"""Read-only commodity futures moves for dashboard (Futures K / industry chain).

Mirrors ``quantAnalyzer.services.commodity_futures_reader`` on ``fut_daily``:
keep ``COMMODITY_NAMES`` / ``COMMODITY_SECTORS`` in sync.  Here we also attach
a small manual mapping from futures variety to an industry-chain node
(``COMMODITY_CHAIN_LINKS``) so the IndustryChain page can show futures linkage
without automatic matching.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

COMMODITY_NAMES: Dict[str, str] = {
    "AU.SHF": "黄金",
    "CU.SHF": "沪铜",
    "AL.SHF": "沪铝",
    "RB.SHF": "螺纹钢",
    "I.DCE": "铁矿石",
    "SC.INE": "原油",
    "J.DCE": "焦炭",
    "JM.DCE": "焦煤",
    "M.DCE": "豆粕",
    "CF.ZCE": "棉花",
    "TA.ZCE": "PTA",
    "LC.GFE": "碳酸锂",
    "LI.GFE": "氢氧化锂",
    "SI.GFE": "工业硅",
    "PS.GFE": "多晶硅",
}

COMMODITY_SECTORS: Dict[str, List[str]] = {
    "AU.SHF": ["黄金"],
    "CU.SHF": ["工业金属", "有色"],
    "AL.SHF": ["工业金属", "有色"],
    "RB.SHF": ["钢铁"],
    "I.DCE": ["钢铁", "有色"],
    "SC.INE": ["石油石化"],
    "J.DCE": ["煤炭"],
    "JM.DCE": ["煤炭"],
    "M.DCE": ["农产品", "养殖"],
    "CF.ZCE": ["纺织"],
    "TA.ZCE": ["化工", "聚酯"],
    "LC.GFE": ["锂电材料", "电池"],
    "LI.GFE": ["锂电材料", "电池"],
    "SI.GFE": ["光伏设备", "硅料"],
    "PS.GFE": ["光伏设备", "硅料"],
}

# Manual mapping futures -> (chain, chain node_id, node display name).
# The IndustryChain page matches these keys against quant_data.chain_node.
COMMODITY_CHAIN_LINKS: Dict[str, Dict[str, str]] = {
    "CU.SHF": {
        "chain": "copper",
        "node_id": "mat_cathode_copper",
        "node_name": "电解铜",
    },
    "AL.SHF": {
        "chain": "aluminum",
        "node_id": "mat_primary_al",
        "node_name": "电解铝",
    },
    "RB.SHF": {
        "chain": "steel",
        "node_id": "prod_rebar",
        "node_name": "螺纹钢/线材",
    },
    "I.DCE": {
        "chain": "steel",
        "node_id": "res_iron_ore",
        "node_name": "铁矿石",
    },
    "SC.INE": {
        "chain": "petrochemical",
        "node_id": "res_crude_oil",
        "node_name": "原油",
    },
    "J.DCE": {
        "chain": "steel",
        "node_id": "mat_coke",
        "node_name": "焦炭",
    },
    "JM.DCE": {
        "chain": "steel",
        "node_id": "res_coking_coal",
        "node_name": "焦煤",
    },
    "TA.ZCE": {
        "chain": "petrochemical",
        "node_id": "mat_pta",
        "node_name": "PTA",
    },
    "LC.GFE": {
        "chain": "lithium_battery",
        "node_id": "mat_lithium_carbonate",
        "node_name": "碳酸锂",
    },
    "LI.GFE": {
        "chain": "lithium_battery",
        "node_id": "mat_lithium_hydroxide",
        "node_name": "氢氧化锂",
    },
    "SI.GFE": {
        "chain": "semiconductor",
        "node_id": "res_polysilicon",
        "node_name": "多晶硅",
    },
    "PS.GFE": {
        "chain": "semiconductor",
        "node_id": "res_polysilicon",
        "node_name": "多晶硅",
    },
}

DEFAULT_LOOKBACK_DAYS = 5
DEFAULT_MOVE_THRESHOLD_PCT = 3.0
DEFAULT_TOP_N = 8


def _to_float(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _pct_change(doc: Dict[str, Any], prev_close: Optional[float]) -> Optional[float]:
    pct = _to_float(doc.get("pct_chg"))
    if pct is not None:
        return pct
    close = _to_float(doc.get("close"))
    base = _to_float(doc.get("pre_close")) or prev_close
    if close is None or not base:
        return None
    return (close / base - 1.0) * 100.0


def _normalize_date(value: Optional[str]) -> Optional[str]:
    text = str(value or "").strip()
    if not text:
        return None
    digits = text.replace("-", "")[:8]
    return digits if len(digits) == 8 and digits.isdigit() else None


def _chain_link(code: str) -> Optional[Dict[str, str]]:
    link = COMMODITY_CHAIN_LINKS.get(code)
    return dict(link) if link else None


def collect_commodity_moves(
    fut_daily: Any,
    *,
    as_of: Optional[str] = None,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    move_threshold_pct: float = DEFAULT_MOVE_THRESHOLD_PCT,
) -> List[Dict[str, Any]]:
    """Return commodity futures daily moves beyond threshold in lookback bars."""
    if fut_daily is None:
        return []
    as_of_date = _normalize_date(as_of)
    moves: List[Dict[str, Any]] = []
    for code, name in COMMODITY_NAMES.items():
        query: Dict[str, Any] = {"ts_code": code}
        if as_of_date:
            query["trade_date"] = {"$lte": as_of_date}
        try:
            cursor = (
                fut_daily.find(
                    query,
                    {
                        "ts_code": 1,
                        "trade_date": 1,
                        "close": 1,
                        "pre_close": 1,
                        "pct_chg": 1,
                        "_id": 0,
                    },
                )
                .sort("trade_date", -1)
                .limit(max(1, int(lookback_days)))
            )
            rows = list(cursor)
        except Exception:
            continue
        if not rows:
            continue
        rows.sort(key=lambda d: str(d.get("trade_date") or ""), reverse=True)
        window_cum = None
        last_close = _to_float(rows[0].get("close"))
        oldest_close = _to_float(rows[-1].get("close"))
        if last_close and oldest_close and len(rows) > 1:
            window_cum = (last_close / oldest_close - 1.0) * 100.0
        for idx, doc in enumerate(rows):
            prev_close = _to_float(rows[idx + 1].get("close")) if idx + 1 < len(rows) else None
            pct = _pct_change(doc, prev_close)
            if pct is None or abs(pct) < float(move_threshold_pct):
                continue
            moves.append(
                {
                    "ts_code": code,
                    "name": name,
                    "trade_date": str(doc.get("trade_date") or ""),
                    "pct_chg": pct,
                    "close": _to_float(doc.get("close")),
                    "window_cum_pct": round(window_cum, 2) if window_cum is not None else None,
                    "related_sectors": list(COMMODITY_SECTORS.get(code) or []),
                    "chain_link": _chain_link(code),
                }
            )
    moves.sort(key=lambda m: (m["trade_date"], abs(m["pct_chg"])), reverse=True)
    return moves


def aggregate_commodity_moves(moves: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Collapse multi-day moves to one row per variety (latest anomalous day).

    ``moves`` is sorted by trade_date desc, so the first row for a variety is
    its latest move.  Adds ``move_days`` and ``max_abs_pct_chg``.
    """
    grouped: Dict[str, Dict[str, Any]] = {}
    for move in moves or []:
        code = str(move.get("ts_code") or "").strip()
        if not code:
            continue
        pct = _to_float(move.get("pct_chg"))
        abs_pct = abs(pct) if pct is not None else 0.0
        if code not in grouped:
            entry = dict(move)
            entry["move_days"] = 1
            entry["max_abs_pct_chg"] = round(abs_pct, 2)
            grouped[code] = entry
        else:
            entry = grouped[code]
            entry["move_days"] = int(entry.get("move_days") or 1) + 1
            entry["max_abs_pct_chg"] = round(
                max(float(entry.get("max_abs_pct_chg") or 0.0), abs_pct), 2
            )
    out = list(grouped.values())
    out.sort(key=lambda m: (m.get("trade_date"), abs(m.get("pct_chg") or 0)), reverse=True)
    return out


def recent_commodity_moves(
    fut_daily: Any,
    *,
    as_of: Optional[str] = None,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    move_threshold_pct: float = DEFAULT_MOVE_THRESHOLD_PCT,
    top_n: int = DEFAULT_TOP_N,
) -> List[Dict[str, Any]]:
    moves = collect_commodity_moves(
        fut_daily,
        as_of=as_of,
        lookback_days=lookback_days,
        move_threshold_pct=move_threshold_pct,
    )
    deduped = aggregate_commodity_moves(moves)
    return [
        {**m, "pct_chg": round(m["pct_chg"], 2)}
        for m in deduped[: max(0, int(top_n))]
    ]
