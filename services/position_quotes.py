"""Resolve display quotes for trader positions.

``trader_positions.last_price`` is only a live quote while a QMT executor keeps
syncing the account. Manual books (accounts enrolled by hand before QMT is
connected) keep the price from the day they were entered, so the account
workbench used to show a weeks-old price as "current price" and computed today's
P&L against it.

This module resolves a display quote from the market-data collections using the
same freshness order as the position watcher:

    realtime snapshot > today's minute bars > today's daily row >
    latest daily close > stored snapshot price

The result carries ``source``, ``as_of`` and ``is_stale`` so callers can label
where the number came from instead of pretending every price is live.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional

SHANGHAI_TZ = timezone(timedelta(hours=8))

# A position row synced by quantTrader is refreshed about once per minute. If
# the newest sync is older than this, its ``last_price`` is not a live quote.
SNAPSHOT_FRESH_SECONDS = 600

QMT_SOURCE = "qmt"
REALTIME_SOURCE = "realtime"
MINUTE_SOURCE = "minute_bars"
DAILY_SOURCE = "daily_close"
ETF_SOURCE = "etf_daily"
HK_SOURCE = "hk_daily"
US_SOURCE = "us_daily"
SNAPSHOT_SOURCE = "snapshot"

# HK rows in finance.trader_positions are stored in CNY (the QMT adapter
# scales price/cost/value by the broker's HKD->CNY settlement rate), while the
# HK market-data collections quote in HKD.  A stale snapshot re-priced from
# hk_volume_price has to be converted too, otherwise a HKD price is compared
# with a CNY cost.
HK_SYMBOL_SUFFIX = ".HK"
HKD_CNY_TTL_SECONDS = 3600.0
_HKD_CNY_CACHE: Dict[str, Any] = {"rate": None, "expires_at": 0.0}


def hkd_cny_rate(
    data_collections: Dict[str, Any],
    now_ts: Optional[float] = None,
) -> Optional[float]:
    """HKD->CNY from the latest USDCNH / USDHKD daily closes (None if unknown)."""
    now = time.time() if now_ts is None else now_ts
    cached = _HKD_CNY_CACHE.get("rate")
    if cached and now < float(_HKD_CNY_CACHE.get("expires_at") or 0.0):
        return float(cached)
    coll = data_collections.get("global_market_daily")
    if coll is None:
        return None
    closes: Dict[str, float] = {}
    for symbol in ("USDCNH=X", "USDHKD=X"):
        doc = _safe_find_one(coll, {"symbol": symbol}, sort_key="date")
        value = _num((doc or {}).get("close"))
        if value > 0:
            closes[symbol] = value
    usdcnh = closes.get("USDCNH=X") or 0.0
    usdhkd = closes.get("USDHKD=X") or 0.0
    if usdcnh <= 0 or usdhkd <= 0:
        return None
    rate = usdcnh / usdhkd
    _HKD_CNY_CACHE["rate"] = rate
    _HKD_CNY_CACHE["expires_at"] = now + HKD_CNY_TTL_SECONDS
    return rate


def today_key(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(SHANGHAI_TZ)).strftime("%Y%m%d")


def _num(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y%m%d%H%M%S")
    return str(value).strip()


def _date_key(value: Any) -> str:
    """Return ``YYYYMMDD`` from the many date spellings the collections use."""
    text = _text(value)
    if not text:
        return ""
    digits = "".join(ch for ch in text if ch.isdigit())
    if len(digits) >= 8:
        return digits[:8]
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return ""
    return parsed.strftime("%Y%m%d")


def _doc_date(doc: Dict[str, Any]) -> str:
    for field in (
        "trade_date",
        "date",
        "snapshot_time",
        "realtime_snapshot_time",
        "realtime_trade_time",
        "updated_at",
        "created_at",
    ):
        key = _date_key(doc.get(field))
        if key:
            return key
    return ""


def _doc_stamp(doc: Dict[str, Any], date_value: str) -> str:
    """A sortable as-of string; longer timestamp formats win a same-day tie."""
    for field in (
        "snapshot_time",
        "realtime_snapshot_time",
        "realtime_trade_time",
        "trade_date",
        "updated_at",
        "created_at",
    ):
        text = _text(doc.get(field))
        if not text:
            continue
        digits = "".join(ch for ch in text if ch.isdigit())
        if len(digits) >= 8:
            return digits
    return date_value


def _safe_find(collection, query: Dict[str, Any]) -> List[Dict[str, Any]]:
    if collection is None:
        return []
    try:
        return list(collection.find(query))
    except Exception:
        return []


def _safe_find_one(collection, query: Dict[str, Any], sort_key: str = "trade_date"):
    if collection is None:
        return None
    try:
        return collection.find_one(query, sort=[(sort_key, -1)])
    except Exception:
        try:
            return collection.find_one(query)
        except Exception:
            return None


def previous_daily_close(data_collections: Dict[str, Any], symbol: str, today: str) -> Optional[float]:
    """Latest daily close strictly before ``today`` (yesterday's close)."""
    if not symbol:
        return None
    if symbol.endswith(".HK"):
        candidates = ((data_collections.get("hk_volume_price"), "symbol"),)
    elif symbol.endswith(".US"):
        candidates = ((data_collections.get("us_volume_price"), "symbol"),)
    else:
        # ETF symbols live in etf_daily; stocks in volume_price. Try ETF first
        # only when the symbol is not present in volume_price.
        candidates = (
            (data_collections.get("etf_daily"), "ts_code"),
            (data_collections.get("volume_price"), "symbol"),
        )
    for collection, key in candidates:
        doc = _safe_find_one(collection, {key: symbol, "trade_date": {"$lt": today}})
        price = _num((doc or {}).get("close"))
        if price > 0:
            if symbol.upper().endswith(HK_SYMBOL_SUFFIX):
                rate = hkd_cny_rate(data_collections)
                if rate:
                    price *= rate
            return price
    return None


def _candidate(
    *,
    price: float,
    source: str,
    date_value: str,
    stamp: str,
    doc: Dict[str, Any],
    priority: int,
) -> Dict[str, Any]:
    return {
        "price": price,
        "source": source,
        "date": date_value,
        "stamp": stamp,
        "pre_close": _num(doc.get("pre_close") or doc.get("prev_close") or doc.get("previous_close")),
        "priority": priority,
    }


def _prefer(current: Optional[Dict[str, Any]], candidate: Dict[str, Any]) -> Dict[str, Any]:
    if current is None:
        return candidate
    if (candidate["date"], candidate["stamp"], candidate["priority"]) >= (
        current["date"],
        current["stamp"],
        current["priority"],
    ):
        return candidate
    return current


def _fetch_market_candidates(
    data_collections: Dict[str, Any],
    symbols: Iterable[str],
    today: str,
) -> Dict[str, Dict[str, Any]]:
    """Best market candidate per symbol, before stale-fallback resolution."""
    wanted = sorted({symbol for symbol in symbols if symbol})
    if not wanted:
        return {}
    best: Dict[str, Dict[str, Any]] = {}

    realtime_coll = data_collections.get("volume_price_realtime_latest")
    for doc in _safe_find(realtime_coll, {"symbol": {"$in": wanted}}):
        symbol = str(doc.get("symbol") or "")
        price = _num(doc.get("close") or doc.get("price") or doc.get("latest_price"))
        date_value = _doc_date(doc)
        if not symbol or price <= 0 or not date_value:
            continue
        best[symbol] = _prefer(
            best.get(symbol),
            _candidate(
                price=price,
                source=REALTIME_SOURCE,
                date_value=date_value,
                stamp=_doc_stamp(doc, date_value),
                doc=doc,
                priority=5,
            ),
        )

    minute_coll = data_collections.get("minute_bars")
    if minute_coll is not None and wanted:
        pipeline = [
            {
                "$match": {
                    "symbol": {"$in": wanted},
                    "trade_date": {"$gte": today + "0930", "$lte": today + "1600"},
                }
            },
            {"$sort": {"trade_date": -1}},
            {
                "$group": {
                    "_id": "$symbol",
                    "close": {"$first": "$close"},
                    "trade_date": {"$first": "$trade_date"},
                    "pre_close": {"$first": "$pre_close"},
                }
            },
        ]
        try:
            rows = list(minute_coll.aggregate(pipeline))
        except Exception:
            rows = []
        for row in rows:
            symbol = str(row.get("_id") or "")
            price = _num(row.get("close"))
            date_value = _doc_date(row)
            if not symbol or price <= 0 or not date_value:
                continue
            best[symbol] = _prefer(
                best.get(symbol),
                _candidate(
                    price=price,
                    source=MINUTE_SOURCE,
                    date_value=date_value,
                    stamp=_doc_stamp(row, date_value),
                    doc=row,
                    priority=4,
                ),
            )

    price_coll = data_collections.get("volume_price")
    for doc in _safe_find(price_coll, {"symbol": {"$in": wanted}, "trade_date": today}):
        symbol = str(doc.get("symbol") or "")
        price = _num(doc.get("close"))
        date_value = _doc_date(doc)
        if not symbol or price <= 0 or not date_value:
            continue
        best[symbol] = _prefer(
            best.get(symbol),
            _candidate(
                price=price,
                source=DAILY_SOURCE,
                date_value=date_value,
                stamp=_doc_stamp(doc, date_value),
                doc=doc,
                priority=3,
            ),
        )

    for symbol in wanted:
        if symbol.endswith(".HK"):
            daily_sources = ((data_collections.get("hk_volume_price"), "symbol", HK_SOURCE),)
        elif symbol.endswith(".US"):
            daily_sources = ((data_collections.get("us_volume_price"), "symbol", US_SOURCE),)
        else:
            daily_sources = (
                (data_collections.get("etf_daily"), "ts_code", ETF_SOURCE),
                (data_collections.get("volume_price"), "symbol", DAILY_SOURCE),
            )
        for collection, key, source in daily_sources:
            if collection is None:
                continue
            doc = _safe_find_one(collection, {key: symbol})
            if not doc:
                continue
            price = _num(doc.get("close"))
            date_value = _doc_date(doc)
            if price <= 0 or not date_value:
                continue
            best[symbol] = _prefer(
                best.get(symbol),
                _candidate(
                    price=price,
                    source=source,
                    date_value=date_value,
                    stamp=_doc_stamp(doc, date_value),
                    doc=doc,
                    priority=2,
                ),
            )
    if any(symbol.upper().endswith(HK_SYMBOL_SUFFIX) for symbol in best):
        hk_rate = hkd_cny_rate(data_collections)
        if hk_rate:
            for symbol, candidate in best.items():
                if not symbol.upper().endswith(HK_SYMBOL_SUFFIX):
                    continue
                candidate["price"] = candidate["price"] * hk_rate
                pre_close = _num(candidate.get("pre_close"))
                if pre_close > 0:
                    candidate["pre_close"] = pre_close * hk_rate
    return best


def _quote_from_candidate(
    data_collections: Dict[str, Any],
    symbol: str,
    candidate: Dict[str, Any],
    today: str,
) -> Dict[str, Any]:
    date_value = candidate["date"]
    pre_close = candidate["pre_close"]
    if date_value == today and pre_close <= 0:
        pre_close = previous_daily_close(data_collections, symbol, today) or 0.0
    return {
        "symbol": symbol,
        "price": candidate["price"],
        "source": candidate["source"],
        "as_of": candidate["stamp"] or date_value,
        "date": date_value,
        "pre_close": pre_close if date_value == today else None,
        "is_stale": date_value != today,
    }


def _quote_qmt(symbol: str, pos: Dict[str, Any], synced_at: float, today: str) -> Dict[str, Any]:
    stamp = datetime.fromtimestamp(synced_at, SHANGHAI_TZ).strftime("%Y%m%d%H%M%S")
    return {
        "symbol": symbol,
        "price": _num(pos.get("last_price")),
        "source": QMT_SOURCE,
        "as_of": stamp,
        "date": stamp[:8],
        "pre_close": None,
        "is_stale": stamp[:8] != today,
    }


def _quote_snapshot(symbol: str, pos: Dict[str, Any], today: str) -> Dict[str, Any]:
    synced_at = _num(pos.get("synced_at"))
    stamp = (
        datetime.fromtimestamp(synced_at, SHANGHAI_TZ).strftime("%Y%m%d%H%M%S")
        if synced_at
        else today
    )
    return {
        "symbol": symbol,
        "price": _num(pos.get("last_price")),
        "source": SNAPSHOT_SOURCE,
        "as_of": stamp,
        "date": stamp[:8] if synced_at else "",
        "pre_close": None,
        "is_stale": stamp[:8] != today if synced_at else True,
    }


def resolve_position_quotes(
    data_collections: Dict[str, Any],
    positions: Iterable[Dict[str, Any]],
    *,
    today: Optional[str] = None,
    now_ts: Optional[float] = None,
) -> Dict[str, Dict[str, Any]]:
    """Return ``{symbol: quote}`` for every position with a usable symbol."""
    day = today or today_key()
    now = time.time() if now_ts is None else now_ts
    quotes: Dict[str, Dict[str, Any]] = {}
    stale_positions: Dict[str, Dict[str, Any]] = {}

    for pos in positions:
        symbol = str(pos.get("symbol") or "").strip()
        if not symbol:
            continue
        last_price = _num(pos.get("last_price"))
        synced_at = _num(pos.get("synced_at"))
        source = str(pos.get("source") or "")
        age = now - synced_at if synced_at else None
        fresh = (
            last_price > 0
            and age is not None
            and age <= SNAPSHOT_FRESH_SECONDS
            and source != "manual"
        )
        if fresh:
            quotes[symbol] = _quote_qmt(symbol, pos, synced_at, day)
        else:
            stale_positions[symbol] = pos

    if stale_positions:
        candidates = _fetch_market_candidates(
            data_collections, stale_positions.keys(), day
        )
        for symbol, pos in stale_positions.items():
            candidate = candidates.get(symbol)
            if candidate:
                quotes[symbol] = _quote_from_candidate(
                    data_collections, symbol, candidate, day
                )
            else:
                quotes[symbol] = _quote_snapshot(symbol, pos, day)

    # QMT quotes have no pre_close; today's daily ratio still needs it.
    for symbol, quote in quotes.items():
        if quote.get("source") == QMT_SOURCE and quote.get("date") == day:
            quote["pre_close"] = previous_daily_close(data_collections, symbol, day) or 0.0
    return quotes
