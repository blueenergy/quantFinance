"""HK whole-market valuation screen over ``quant_data.hk_daily_basic``."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

try:
    from bson.decimal128 import Decimal128
except Exception:  # pragma: no cover - bson is always present in the API image
    Decimal128 = None  # type: ignore

HK_VALUATION_COLLECTION = "hk_daily_basic"
SORT_FIELDS = ("pe_ttm", "pe", "pb", "total_mv", "circ_mv", "close", "pct_chg", "ts_code")
DEFAULT_LIMIT = 100
MAX_LIMIT = 500

_PROJECTION = {
    "_id": 0,
    "trade_date": 1,
    "ts_code": 1,
    "name": 1,
    "close": 1,
    "pct_chg": 1,
    "pe": 1,
    "pe_ttm": 1,
    "pe_ttm_source": 1,
    "pe_ttm_valid": 1,
    "pb": 1,
    "total_mv": 1,
    "circ_mv": 1,
    "total_mv_currency": 1,
    "source": 1,
    "fetched_at": 1,
}


def _to_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    if Decimal128 is not None and isinstance(value, Decimal128):
        value = float(str(value))
    if hasattr(value, "item"):
        try:
            value = value.item()
        except Exception:
            pass
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:  # NaN
        return None
    return number


def _iso(value: Any) -> Optional[str]:
    if not isinstance(value, datetime):
        return None
    moment = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    return moment.isoformat().replace("+00:00", "Z")


def _serialize(doc: Dict[str, Any]) -> Dict[str, Any]:
    row = dict(doc)
    for key in ("close", "pct_chg", "pe", "pe_ttm", "pb", "total_mv", "circ_mv"):
        if key in row:
            row[key] = _to_float(row[key])
    if "fetched_at" in row:
        row["fetched_at"] = _iso(row["fetched_at"])
    return row


def latest_trade_date(collection: Any) -> Optional[str]:
    if collection is None:
        return None
    doc = collection.find_one({}, {"trade_date": 1}, sort=[("trade_date", -1)])
    if not doc or not doc.get("trade_date"):
        return None
    return str(doc["trade_date"])


def build_query(
    trade_date: str,
    *,
    pe_ttm_max: Optional[float] = None,
    pe_ttm_min: Optional[float] = None,
    pb_max: Optional[float] = None,
    min_market_cap: Optional[float] = None,
    exclude_loss: bool = True,
) -> Dict[str, Any]:
    query: Dict[str, Any] = {"trade_date": str(trade_date)}
    pe_conditions: Dict[str, float] = {}
    if exclude_loss:
        pe_conditions["$gt"] = 0.0
    if pe_ttm_min is not None:
        pe_conditions["$gte"] = float(pe_ttm_min)
    if pe_ttm_max is not None:
        pe_conditions["$lte"] = float(pe_ttm_max)
    if pe_conditions:
        query["pe_ttm"] = pe_conditions
    if pb_max is not None:
        query["pb"] = {"$lte": float(pb_max)}
    if min_market_cap is not None:
        query["total_mv"] = {"$gte": float(min_market_cap)}
    return query


def latest_payload(collection: Any) -> Dict[str, Any]:
    trade_date = latest_trade_date(collection)
    if collection is None or not trade_date:
        return {
            "trade_date": None,
            "documents": 0,
            "pe_positive": 0,
            "pe_non_positive": 0,
            "pe_missing": 0,
            "source": None,
            "fetched_at": None,
            "data_status": {
                "found": False,
                "as_of": None,
                "source": "quant_data.hk_daily_basic",
                "expected_freshness": "港股收盘后 18:30",
            },
        }
    base = {"trade_date": trade_date}
    documents = int(collection.count_documents(base))
    pe_positive = int(collection.count_documents({**base, "pe_ttm": {"$gt": 0}}))
    pe_non_positive = int(collection.count_documents({**base, "pe_ttm": {"$lte": 0}}))
    pe_missing = int(collection.count_documents({**base, "pe_ttm": None}))
    latest_doc = collection.find_one(
        {**base, "fetched_at": {"$ne": None}},
        {"fetched_at": 1, "source": 1},
        sort=[("fetched_at", -1)],
    ) or collection.find_one(base, {"fetched_at": 1, "source": 1})
    return {
        "trade_date": trade_date,
        "documents": documents,
        "pe_positive": pe_positive,
        "pe_non_positive": pe_non_positive,
        "pe_missing": pe_missing,
        "source": (latest_doc or {}).get("source"),
        "fetched_at": _iso((latest_doc or {}).get("fetched_at")),
        "data_status": {
            "found": documents > 0,
            "as_of": trade_date,
            "source": "quant_data.hk_daily_basic",
            "expected_freshness": "港股收盘后 18:30",
        },
    }


def screen_hk(
    collection: Any,
    *,
    trade_date: Optional[str] = None,
    pe_ttm_max: Optional[float] = None,
    pe_ttm_min: Optional[float] = None,
    pb_max: Optional[float] = None,
    min_market_cap: Optional[float] = None,
    exclude_loss: bool = True,
    sort: str = "pe_ttm",
    order: str = "asc",
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
) -> Dict[str, Any]:
    if collection is None:
        return _empty_payload(trade_date, limit, offset)
    sort = (sort or "pe_ttm").strip().lower()
    if sort not in SORT_FIELDS:
        raise ValueError(f"unsupported sort: {sort}")
    order = (order or "asc").strip().lower()
    if order not in {"asc", "desc"}:
        raise ValueError(f"unsupported order: {order}")
    limit = max(1, min(int(limit), MAX_LIMIT))
    offset = max(0, int(offset))

    resolved_date = trade_date or latest_trade_date(collection)
    if not resolved_date:
        return _empty_payload(trade_date, limit, offset)

    query = build_query(
        resolved_date,
        pe_ttm_max=pe_ttm_max,
        pe_ttm_min=pe_ttm_min,
        pb_max=pb_max,
        min_market_cap=min_market_cap,
        exclude_loss=exclude_loss,
    )
    total = int(collection.count_documents(query))
    sort_spec = [(sort, 1 if order == "asc" else -1)]
    if sort != "ts_code":
        sort_spec.append(("ts_code", 1))
    rows = [
        _serialize(doc)
        for doc in collection.find(query, _PROJECTION).sort(sort_spec).skip(offset).limit(limit)
    ]
    return {
        "trade_date": resolved_date,
        "total": total,
        "offset": offset,
        "limit": limit,
        "sort": sort,
        "order": order,
        "filters": {
            "pe_ttm_max": pe_ttm_max,
            "pe_ttm_min": pe_ttm_min,
            "pb_max": pb_max,
            "min_market_cap": min_market_cap,
            "exclude_loss": exclude_loss,
        },
        "rows": rows,
        "data_status": {
            "found": bool(rows),
            "as_of": resolved_date,
            "source": "quant_data.hk_daily_basic",
            "expected_freshness": "港股收盘后 18:30",
        },
    }


def _empty_payload(trade_date: Optional[str], limit: int, offset: int) -> Dict[str, Any]:
    return {
        "trade_date": trade_date,
        "total": 0,
        "offset": offset,
        "limit": limit,
        "sort": "pe_ttm",
        "order": "asc",
        "filters": {},
        "rows": [],
        "data_status": {
            "found": False,
            "as_of": trade_date,
            "source": "quant_data.hk_daily_basic",
            "expected_freshness": "港股收盘后 18:30",
        },
    }


__all__ = [
    "HK_VALUATION_COLLECTION",
    "MAX_LIMIT",
    "SORT_FIELDS",
    "build_query",
    "latest_payload",
    "latest_trade_date",
    "screen_hk",
]
