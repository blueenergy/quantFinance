"""Read-only SW industry-index K-line view for the wukong-quant-read MCP tools.

Data: quant_data.sw_daily / sw_weekly / sw_monthly (Tushare sw_daily, SW2021)
and sw_index_classify (industry name -> ts_code).  The dashboard keeps its own
``/api/shenwan-index/kline`` route; this module reshapes the same indexed
collections for the tenant MCP surface.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

COLL_DAILY = "sw_daily"
COLL_WEEKLY = "sw_weekly"
COLL_MONTHLY = "sw_monthly"
COLL_CLASSIFY = "sw_index_classify"

TF_COLLECTIONS = {
    "1d": COLL_DAILY,
    "1w": COLL_WEEKLY,
    "1m": COLL_MONTHLY,
}
MAX_CODES = 10
RETURN_BARS = (20, 60, 120)

CAVEATS: List[str] = [
    "申万行业指数为 SW2021 分类口径（sw_daily/sw_weekly/sw_monthly，来源 tushare.sw_daily）；"
    "分类/成分变更会影响历史可比性。",
    "行业指数是宽基行业组合，包含链外公司；只能作方向/强弱交叉验证，不能证明图谱或模型正确。",
    "指数收益为价格指数收益（不含分红），与个股或公司毛利率 DiD 口径不同。",
    "使用前看 meta 的 latest_trade_date 与 requested_codes/missing_codes；不要编造缺失代码的走势。",
]

_PROJ = {
    "_id": 0,
    "ts_code": 1,
    "trade_date": 1,
    "name": 1,
    "close": 1,
    "pct_change": 1,
    "amount": 1,
    "pe": 1,
    "pb": 1,
}


class IndexLookupError(ValueError):
    """Invalid or ambiguous index request (HTTP 400 at the endpoint)."""


def _norm_date(value: Optional[str], field: str) -> Optional[str]:
    if value is None or str(value).strip() == "":
        return None
    cleaned = str(value).strip().replace("-", "").replace("/", "")
    if len(cleaned) != 8 or not cleaned.isdigit():
        raise IndexLookupError(f"{field} 须为 YYYYMMDD 或 YYYY-MM-DD")
    return cleaned


def _parse_codes(value: Optional[str]) -> List[str]:
    codes: List[str] = []
    for raw in str(value or "").split(","):
        code = raw.strip().upper()
        if code and code not in codes:
            codes.append(code)
    return codes


def _classify_rows(data: Any) -> List[Dict[str, Any]]:
    col = data.get(COLL_CLASSIFY) if hasattr(data, "get") else None
    if col is None:
        return []
    rows = list(
        col.find(
            {"src": "SW2021"},
            {"_id": 0, "index_code": 1, "industry_name": 1, "level": 1},
        )
    )
    if not rows:
        rows = list(
            col.find({}, {"_id": 0, "index_code": 1, "industry_name": 1, "level": 1})
        )
    return rows


def _resolve_names(data: Any, names: Optional[str]) -> tuple[List[str], List[Dict[str, Any]]]:
    requested = [part.strip() for part in str(names or "").split(",") if part.strip()]
    if not requested:
        return [], []
    rows = _classify_rows(data)
    if not rows:
        raise IndexLookupError("sw_index_classify 无数据，无法按行业名解析；请改用 ts_codes")
    resolved: List[str] = []
    details: List[Dict[str, Any]] = []
    for name in requested:
        lowered = name.casefold()
        exact = [row for row in rows if str(row.get("industry_name") or "").casefold() == lowered]
        matches = exact or [
            row for row in rows if lowered in str(row.get("industry_name") or "").casefold()
        ]
        unique: Dict[str, Dict[str, Any]] = {}
        for row in matches:
            code = str(row.get("index_code") or "").strip().upper()
            if code and code not in unique:
                unique[code] = row
        if not unique:
            raise IndexLookupError(f"申万行业名未匹配: {name}")
        if len(unique) > 1:
            candidates = [
                {
                    "ts_code": code,
                    "name": row.get("industry_name"),
                    "level": row.get("level"),
                }
                for code, row in sorted(unique.items())
            ]
            raise IndexLookupError(
                f"申万行业名 {name} 命中多个指数，请改用 ts_codes 指定: {candidates}"
            )
        code, row = next(iter(unique.items()))
        if code not in resolved:
            resolved.append(code)
        details.append(
            {
                "requested": name,
                "ts_code": code,
                "name": row.get("industry_name"),
                "level": row.get("level"),
            }
        )
    return resolved, details


def _series_map(rows: Sequence[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    return {str(row.get("trade_date")): row for row in rows if row.get("trade_date")}


def _pct_return(closes: Sequence[Optional[float]], bars: int) -> Optional[float]:
    if len(closes) <= bars:
        return None
    latest = closes[-1]
    base = closes[-1 - bars]
    if latest is None or base in (None, 0):
        return None
    return round((float(latest) / float(base) - 1.0) * 100.0, 2)


def index_kline_payload(
    data: Any,
    *,
    ts_codes: Optional[str] = None,
    names: Optional[str] = None,
    days: int = 60,
    start: Optional[str] = None,
    end: Optional[str] = None,
    tf: str = "1d",
) -> Dict[str, Any]:
    """Return aligned SW industry-index close series plus trailing bar returns."""
    tf_norm = str(tf or "1d").strip().lower()
    tf_norm = {"d": "1d", "w": "1w", "m": "1m"}.get(tf_norm, tf_norm)
    if tf_norm not in TF_COLLECTIONS:
        raise IndexLookupError("tf must be one of 1d/1w/1m")
    if days < 5 or days > 250:
        raise IndexLookupError("days must be in [5, 250]")
    start_s = _norm_date(start, "start")
    end_s = _norm_date(end, "end")
    if start_s and end_s and start_s > end_s:
        raise IndexLookupError("start must be <= end")

    codes = _parse_codes(ts_codes)
    resolved_names, name_details = _resolve_names(data, names)
    for code in resolved_names:
        if code not in codes:
            codes.append(code)
    if not codes:
        raise IndexLookupError("ts_codes 或 names 至少提供一个")
    if len(codes) > MAX_CODES:
        raise IndexLookupError(f"一次最多查询 {MAX_CODES} 个指数")

    collection = data.get(TF_COLLECTIONS[tf_norm]) if hasattr(data, "get") else None
    if collection is None:
        raise IndexLookupError(f"{TF_COLLECTIONS[tf_norm]} collection not available")

    fetch_limit = days + max(RETURN_BARS)
    raw: Dict[str, List[Dict[str, Any]]] = {}
    missing: List[str] = []
    for code in codes:
        query: Dict[str, Any] = {"ts_code": code}
        if end_s:
            query["trade_date"] = {"$lte": end_s}
        rows = list(collection.find(query, _PROJ).sort("trade_date", -1).limit(fetch_limit))
        if not rows:
            missing.append(code)
            continue
        rows.reverse()
        if start_s:
            rows = [row for row in rows if str(row.get("trade_date") or "") >= start_s]
        raw[code] = rows

    all_dates = sorted(
        {str(row.get("trade_date")) for rows in raw.values() for row in rows}
    )
    series: Dict[str, Dict[str, Any]] = {}
    summary: Dict[str, Dict[str, Any]] = {}
    for code, rows in raw.items():
        by_date = _series_map(rows)
        visible = [by_date[day] for day in all_dates if day in by_date][-days:]
        closes_all = [
            float(row["close"]) if row.get("close") is not None else None for row in rows
        ]
        latest = rows[-1] if rows else {}
        latest_close = (
            float(latest["close"]) if latest.get("close") is not None else None
        )
        series[code] = {
            "name": latest.get("name") or (rows[0].get("name") if rows else None),
            "dates": [str(row.get("trade_date")) for row in visible],
            "close": [
                float(row["close"]) if row.get("close") is not None else None
                for row in visible
            ],
            "pct_change": [
                float(row["pct_change"]) if row.get("pct_change") is not None else None
                for row in visible
            ],
            "amount": [
                float(row["amount"]) if row.get("amount") is not None else None
                for row in visible
            ],
            "pe": [
                float(row["pe"]) if row.get("pe") is not None else None
                for row in visible
            ],
            "pb": [
                float(row["pb"]) if row.get("pb") is not None else None
                for row in visible
            ],
        }
        summary[code] = {
            "name": series[code]["name"],
            "latest_trade_date": str(latest.get("trade_date") or "") or None,
            "latest_close": latest_close,
            "latest_pct_change": (
                float(latest["pct_change"])
                if latest.get("pct_change") is not None
                else None
            ),
            "latest_pe": float(latest["pe"]) if latest.get("pe") is not None else None,
            "latest_pb": float(latest["pb"]) if latest.get("pb") is not None else None,
            "bars_available": len(rows),
            "return_20_pct": _pct_return(closes_all, 20),
            "return_60_pct": _pct_return(closes_all, 60),
            "return_120_pct": _pct_return(closes_all, 120),
        }

    return {
        "success": True,
        "tf": tf_norm,
        "dates": all_dates[-days:],
        "series": series,
        "summary": summary,
        "missing": missing,
        "meta": {
            "collection": TF_COLLECTIONS[tf_norm],
            "requested_codes": codes,
            "named_lookup": name_details,
            "missing_codes": missing,
            "days": days,
            "start": start_s,
            "end": end_s,
            "return_bars": list(RETURN_BARS),
            "return_bars_unit": {"1d": "交易日", "1w": "周", "1m": "月"}[tf_norm],
            "latest_trade_date": max(
                (item["latest_trade_date"] for item in summary.values() if item["latest_trade_date"]),
                default=None,
            ),
            "as_of": max(
                (item["latest_trade_date"] for item in summary.values() if item["latest_trade_date"]),
                default=None,
            ),
        },
        "notes": CAVEATS,
    }
