"""Build the detail payload for the global-market K-line dialog.

The endpoint stays thin; this module owns the part worth testing:

* joining the shared symbol metadata (``stock_data_access.global_symbols``)
* computing 1/5/20-day, YTD, 52-week range, drawdown and 20-day volatility
  from the daily bars already stored in ``global_market_daily``
* attaching the live quote from ``global_market_quotes``

Yield symbols (``^TNX`` / ``^TYX``) report changes in percentage points, not
percent, so the chart cannot label a 5bp move as "+5%".  The payload carries
``change_basis`` and the frontend formats accordingly.
"""
from __future__ import annotations

import math
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

_FALLBACK_META: Dict[str, Any] = {
    "symbol": "",
    "name_cn": "",
    "name_en": "",
    "category": "other",
    "category_label": "其他",
    "exchange": "",
    "currency": "",
    "session": "",
    "description": "暂无该品种的详细介绍。",
    "a_share_link": "",
    "direction_note": "",
    "related": [],
    "value_kind": "price",
    "unit": "",
    "data_source": "",
}

# A-share benchmarks for the 60-day return correlation.  These live in
# ``index_prices`` (ts_code) rather than ``global_market_daily``.
BENCHMARKS: Tuple[Dict[str, str], ...] = (
    {"symbol": "000001.SH", "name_cn": "上证指数"},
    {"symbol": "399006.SZ", "name_cn": "创业板指"},
)


def _num(value: Any) -> Optional[float]:
    """Coerce to a finite float, or ``None``."""
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _change(current: Optional[float], reference: Optional[float], basis: str) -> Optional[float]:
    if current is None or reference in (None, 0):
        return None
    if basis == "pp":
        return current - reference
    return (current - reference) / reference


def _annualised_vol(closes: List[float]) -> Optional[float]:
    """20-trading-day close-to-close volatility, annualised."""
    if len(closes) < 21:
        return None
    window = closes[-21:]
    returns = [
        window[i] / window[i - 1] - 1.0
        for i in range(1, len(window))
        if window[i - 1]
    ]
    if len(returns) < 2:
        return None
    mean = sum(returns) / len(returns)
    variance = sum((r - mean) ** 2 for r in returns) / (len(returns) - 1)
    return math.sqrt(variance) * math.sqrt(252)


def _close_series(
    docs: List[Dict[str, Any]], date_key: str
) -> Dict[str, float]:
    """Map YYYYMMDD -> close, dropping invalid or duplicate rows."""
    out: Dict[str, float] = {}
    for doc in docs or []:
        date = str(doc.get(date_key) or "")
        close = _num(doc.get("close"))
        if len(date) == 8 and date.isdigit() and close is not None:
            out[date] = close
    return out


def _pearson(xs: List[float], ys: List[float]) -> Optional[float]:
    n = len(xs)
    if n < 2:
        return None
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    cov = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
    var_x = sum((x - mean_x) ** 2 for x in xs)
    var_y = sum((y - mean_y) ** 2 for y in ys)
    if var_x <= 0 or var_y <= 0:
        return None
    return cov / math.sqrt(var_x * var_y)


def compute_correlations(
    symbol_docs: List[Dict[str, Any]],
    benchmark_docs: Dict[str, List[Dict[str, Any]]],
    window: int = 60,
) -> Dict[str, Any]:
    """60-trading-day return correlation vs the A-share benchmarks.

    Dates are intersected first, so US holidays and A-share holidays do not
    shift the series; each return then spans the same pair of common dates
    for both legs.  Fewer than 21 common returns is reported as ``None``
    rather than a noisy coefficient.
    """
    symbol_closes = _close_series(symbol_docs, "date")
    benchmarks: List[Dict[str, Any]] = []
    for bench in BENCHMARKS:
        bench_closes = _close_series(
            benchmark_docs.get(bench["symbol"]) or [], "trade_date"
        )
        common = sorted(set(symbol_closes) & set(bench_closes))
        common = common[-(window + 1):]
        rets_symbol: List[float] = []
        rets_bench: List[float] = []
        for prev, cur in zip(common, common[1:]):
            s0, s1 = symbol_closes.get(prev), symbol_closes.get(cur)
            b0, b1 = bench_closes.get(prev), bench_closes.get(cur)
            if s0 and s1 and b0 and b1:
                rets_symbol.append(s1 / s0 - 1.0)
                rets_bench.append(b1 / b0 - 1.0)
        corr = _pearson(rets_symbol, rets_bench) if len(rets_symbol) >= 21 else None
        benchmarks.append({
            "symbol": bench["symbol"],
            "name_cn": bench["name_cn"],
            "corr": round(corr, 4) if corr is not None else None,
            "samples": len(rets_symbol),
        })
    return {"window": window, "benchmarks": benchmarks}


def compute_stats(docs: List[Dict[str, Any]], value_kind: str = "price") -> Dict[str, Any]:
    """Compute the stats block from newest-first daily bars."""
    bars: List[Dict[str, Any]] = []
    seen = set()
    for doc in docs or []:
        date = str(doc.get("date") or "")
        close = _num(doc.get("close"))
        if len(date) != 8 or not date.isdigit() or close is None or date in seen:
            continue
        seen.add(date)
        bars.append({
            "date": date,
            "close": close,
            "high": _num(doc.get("high")),
            "low": _num(doc.get("low")),
        })
    bars.sort(key=lambda item: item["date"], reverse=True)

    basis = "pp" if value_kind == "yield" else "pct"
    if not bars:
        return {
            "last_close": None,
            "last_date": None,
            "change_basis": basis,
            "chg_1d": None,
            "chg_5d": None,
            "chg_20d": None,
            "ytd": None,
            "high_52w": None,
            "low_52w": None,
            "drawdown_from_high": None,
            "vol_20d_ann": None,
            "bars": 0,
        }

    last = bars[0]
    prev = bars[1] if len(bars) > 1 else None
    prior_year = [b for b in bars if b["date"][:4] < last["date"][:4]]
    highs = [b["high"] for b in bars if b["high"] is not None]
    lows = [b["low"] for b in bars if b["low"] is not None]
    high_52w = max(highs) if highs else max(b["close"] for b in bars)
    low_52w = min(lows) if lows else min(b["close"] for b in bars)
    closes_ascending = [b["close"] for b in reversed(bars)]

    vol = None
    if value_kind not in ("yield", "volatility"):
        vol = _annualised_vol(closes_ascending)

    return {
        "last_close": last["close"],
        "last_date": last["date"],
        "change_basis": basis,
        "chg_1d": _change(last["close"], prev["close"], basis) if prev else None,
        "chg_5d": _change(last["close"], bars[5]["close"], basis) if len(bars) > 5 else None,
        "chg_20d": _change(last["close"], bars[20]["close"], basis) if len(bars) > 20 else None,
        "ytd": _change(last["close"], prior_year[0]["close"], basis) if prior_year else None,
        "high_52w": high_52w,
        "low_52w": low_52w,
        "drawdown_from_high": _change(last["close"], high_52w, "pct"),
        "vol_20d_ann": vol,
        "bars": len(bars),
    }


def _load_meta(symbol: str) -> Tuple[Dict[str, Any], List[Dict[str, str]]]:
    """Read the shared metadata; fall back to a minimal block if unavailable.

    The fallback keeps the chart working on an image whose bundled
    ``data-access-lib`` predates this module.  It is deliberately not silent
    at the API level: the description says the detail is unavailable.
    """
    try:
        from stock_data_access.global_symbols import get_related_meta, get_symbol_meta

        return get_symbol_meta(symbol), get_related_meta(symbol)
    except Exception:
        meta = dict(_FALLBACK_META)
        meta["symbol"] = symbol
        meta["name_cn"] = symbol
        meta["name_en"] = symbol
        return meta, []


def build_symbol_info(
    symbol: str,
    daily_docs: List[Dict[str, Any]],
    quote_doc: Optional[Dict[str, Any]] = None,
    meta: Optional[Dict[str, Any]] = None,
    related: Optional[List[Dict[str, str]]] = None,
    benchmark_docs: Optional[Dict[str, List[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """Build the ``{success, data}`` payload for ``GET /global-market/{symbol}/info``."""
    if meta is None:
        meta, related = _load_meta(symbol)
    if related is None:
        related = []

    stats = compute_stats(daily_docs, meta.get("value_kind", "price"))
    correlations = compute_correlations(daily_docs, benchmark_docs or {}, 60)
    last_updated = None
    for doc in daily_docs or []:
        if str(doc.get("date") or "") == stats.get("last_date"):
            last_updated = _iso(doc.get("updated_at"))
            break

    quote: Dict[str, Any] = {}
    if quote_doc:
        forming = quote_doc.get("forming")
        quote = {
            "price": _num(quote_doc.get("price")),
            "prev_close": _num(quote_doc.get("prev_close")),
            "change_pct": _num(quote_doc.get("change_pct")),
            "timestamp": str(quote_doc.get("timestamp") or ""),
            "forming_trade_date": (
                str(forming.get("date") or "") if isinstance(forming, dict) else None
            ),
        }

    data = {k: v for k, v in meta.items() if k != "related"}
    data.update({
        "symbol": symbol,
        "related": related,
        "stats": stats,
        "correlations": correlations,
        "quote": quote,
        "last_daily_date": stats.get("last_date"),
        "last_daily_updated_at": last_updated,
    })
    return {"success": True, "data": data}


def fetch_symbol_info(symbol: str, data_db: Any) -> Dict[str, Any]:
    """Query MongoDB and build the info payload; never raises on DB errors."""
    daily: List[Dict[str, Any]] = []
    quote = None
    try:
        daily = list(
            data_db["global_market_daily"]
            .find({"symbol": symbol}, {"_id": 0})
            .sort("date", -1)
            .limit(260)
        )
    except Exception:
        daily = []
    try:
        quote = data_db["global_market_quotes"].find_one({"symbol": symbol}, {"_id": 0})
    except Exception:
        quote = None
    benchmark_docs: Dict[str, List[Dict[str, Any]]] = {}
    for bench in BENCHMARKS:
        try:
            benchmark_docs[bench["symbol"]] = list(
                data_db["index_prices"]
                .find(
                    {"ts_code": bench["symbol"]},
                    {"_id": 0, "trade_date": 1, "close": 1},
                )
                .sort("trade_date", -1)
                .limit(120)
            )
        except Exception:
            benchmark_docs[bench["symbol"]] = []
    return build_symbol_info(
        symbol, daily, quote, benchmark_docs=benchmark_docs
    )
