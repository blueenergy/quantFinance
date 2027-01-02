"""1-5 day swing decision card for a single stock.

The card answers one question from two different starting points:

* empty position: chase / wait for pullback / avoid
* holding: hold / trim / sell

It is deliberately rule-based and transparent. Every score component is
returned so the reader can see why the label was chosen. It does not place
orders.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from bson import ObjectId

from db import get_data_db, get_db_collections
from services.market_insight_expectancy import expectancy_for_event
from services.stock_rise_expectancy import feature_key_parts, get_stock_rise_edge
from utils.symbol_utils import normalize_symbol

HORIZON = "1-5d"
ACTION_LABELS = {
    "chase": "追入",
    "wait": "等回踩",
    "avoid": "不追",
    "hold": "持有",
    "trim": "减仓",
    "sell": "卖出",
}
ROLE_LABELS = {"leader": "龙头", "mid": "中位", "laggard": "跟风", "unknown": "未知"}


def _num(value: Any, default: Optional[float] = None) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(number):
        return default
    return number


def _mean(values: Sequence[float]) -> Optional[float]:
    return sum(values) / len(values) if values else None


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _pct(value: Optional[float]) -> Optional[float]:
    return None if value is None else value / 100.0


def _user_id_candidates(user_id: Any) -> List[Any]:
    if user_id is None:
        return []
    candidates: List[Any] = [str(user_id)]
    try:
        candidates.append(ObjectId(str(user_id)))
    except Exception:
        pass
    return candidates


def _symbol_candidates(symbol: str) -> List[str]:
    normalized = normalize_symbol(symbol)
    return list(dict.fromkeys([normalized, str(symbol).strip().upper(), str(symbol).strip()]))


def _snapshot_minus(snapshot_time: str, minutes: int) -> str:
    try:
        start = datetime.strptime(str(snapshot_time), "%Y%m%d%H%M")
    except ValueError:
        return str(snapshot_time)
    return (start - timedelta(minutes=minutes)).strftime("%Y%m%d%H%M")


def _session_progress(snapshot_time: str) -> float:
    """Fraction of the 240-minute session elapsed; used to scale intraday volume."""
    try:
        current = datetime.strptime(str(snapshot_time), "%Y%m%d%H%M")
    except ValueError:
        return 1.0
    minutes = current.hour * 60 + current.minute
    morning_start = 9 * 60 + 30
    morning_end = 11 * 60 + 30
    afternoon_start = 13 * 60
    afternoon_end = 15 * 60
    if minutes <= morning_start:
        elapsed = 0
    elif minutes <= morning_end:
        elapsed = minutes - morning_start
    elif minutes <= afternoon_start:
        elapsed = 120
    elif minutes <= afternoon_end:
        elapsed = 120 + (minutes - afternoon_start)
    else:
        elapsed = 240
    return _clamp(elapsed / 240.0, 0.05, 1.0)


def _amount_yuan(row: Dict[str, Any]) -> Optional[float]:
    value = _num(row.get("realtime_amount_yuan"))
    if value is not None:
        return value
    value = _num(row.get("amount_yuan"))
    if value is not None:
        return value
    raw = _num(row.get("amount"))
    if raw is None:
        return None
    # quant_data.volume_price stores amount in thousand yuan.
    return raw * 1000.0 if raw < 1e7 else raw


def _load_quote(candidates: Sequence[str]) -> Optional[Dict[str, Any]]:
    data_db = get_data_db()
    realtime = data_db.get("volume_price_realtime_latest")
    row = None
    if realtime is not None:
        row = realtime.find_one(
            {"symbol": {"$in": list(candidates)}},
            {"_id": 0},
            sort=[("snapshot_time", -1)],
        )
    if not row:
        daily = data_db.get("volume_price")
        if daily is not None:
            row = daily.find_one(
                {"symbol": {"$in": list(candidates)}},
                {"_id": 0},
                sort=[("trade_date", -1)],
            )
    if not row:
        return None
    close = _num(row.get("close"))
    if close is None:
        return None
    return {
        "symbol": row.get("symbol"),
        "trade_date": str(row.get("trade_date") or ""),
        "snapshot_time": str(row.get("snapshot_time") or row.get("realtime_snapshot_time") or ""),
        "close": close,
        "pct_chg": _num(row.get("pct_chg"), 0.0) or 0.0,
        "pre_close": _num(row.get("pre_close")),
        "open": _num(row.get("open")),
        "high": _num(row.get("high")),
        "low": _num(row.get("low")),
        "volume": _num(row.get("volume"), 0.0) or 0.0,
        "amount_yuan": _amount_yuan(row),
        "source": row.get("data_source") or row.get("source") or "",
    }


def _load_bars(candidates: Sequence[str], limit: int = 80) -> List[Dict[str, Any]]:
    daily = get_data_db().get("volume_price")
    if daily is None:
        return []
    rows = list(
        daily.find(
            {"symbol": {"$in": list(candidates)}},
            {
                "_id": 0,
                "trade_date": 1,
                "open": 1,
                "high": 1,
                "low": 1,
                "close": 1,
                "volume": 1,
                "realtime_amount_yuan": 1,
                "amount": 1,
                "pct_chg": 1,
            },
            sort=[("trade_date", -1)],
            limit=limit,
        )
    )
    rows = [row for row in rows if _num(row.get("close")) is not None]
    rows.sort(key=lambda row: str(row.get("trade_date") or ""))
    return rows


def _load_member(candidates: Sequence[str]) -> Optional[Dict[str, Any]]:
    members = get_data_db().get("sw_index_member")
    if members is None:
        return None
    return members.find_one(
        {
            "is_new": "Y",
            "$or": [
                {"ts_code": {"$in": list(candidates)}},
                {"con_code": {"$in": list(candidates)}},
            ],
        },
        {"_id": 0},
        sort=[("in_date", -1)],
    )


def _load_sector_strength(sector_code: str, level: str, trade_date: str) -> Optional[Dict[str, Any]]:
    coll = get_data_db().get("realtime_sector_strength")
    if coll is None or not sector_code:
        return None
    rows = list(
        coll.find(
            {
                "trade_date": trade_date,
                "level": level,
                "sector_code": sector_code,
                "ma_period": 5,
            },
            {
                "_id": 0,
                "snapshot_time": 1,
                "positive_ratio": 1,
                "relative_positive_ratio": 1,
                "avg_pct_chg": 1,
                "stock_count": 1,
                "market_positive_ratio": 1,
                "total_amount_yuan": 1,
            },
        )
        .sort("snapshot_time", -1)
        .limit(40)
    )
    if not rows:
        return None
    latest = rows[0]
    target = _snapshot_minus(str(latest.get("snapshot_time") or ""), 15)
    previous = next(
        (row for row in rows if str(row.get("snapshot_time") or "") <= target),
        rows[-1],
    )
    latest_ratio = _num(latest.get("positive_ratio"))
    previous_ratio = _num(previous.get("positive_ratio"))
    return {
        "sector_code": sector_code,
        "level": level,
        "snapshot_time": latest.get("snapshot_time"),
        "positive_ratio": latest_ratio,
        "delta_15m": (
            latest_ratio - previous_ratio
            if latest_ratio is not None and previous_ratio is not None
            else None
        ),
        "relative_positive_ratio": _num(latest.get("relative_positive_ratio")),
        "avg_pct_chg": _num(latest.get("avg_pct_chg")),
        "stock_count": int(_num(latest.get("stock_count"), 0) or 0),
        "market_positive_ratio": _num(latest.get("market_positive_ratio")),
    }


def _load_market(trade_date: str) -> Optional[Dict[str, Any]]:
    coll = get_data_db().get("market_spectrum_realtime_daily")
    if coll is None:
        return None
    query = {
        "snapshot_trade_date": trade_date,
        "ma_period": 5,
        "granularity": "daily_realtime",
    }
    rows = list(
        coll.find(query, {"_id": 0, "snapshot_time": 1, "yang_spectrum": 1, "total_stocks": 1})
        .sort("snapshot_time", -1)
        .limit(40)
    )
    if not rows:
        latest_doc = coll.find_one({}, {"_id": 0, "snapshot_trade_date": 1}, sort=[("snapshot_trade_date", -1)])
        fallback_date = str((latest_doc or {}).get("snapshot_trade_date") or "")
        if fallback_date and fallback_date != trade_date:
            query["snapshot_trade_date"] = fallback_date
            rows = list(
                coll.find(query, {"_id": 0, "snapshot_time": 1, "yang_spectrum": 1, "total_stocks": 1})
                .sort("snapshot_time", -1)
                .limit(40)
            )
    if not rows:
        return None
    latest = rows[0]
    target = _snapshot_minus(str(latest.get("snapshot_time") or ""), 15)
    previous = next(
        (row for row in rows if str(row.get("snapshot_time") or "") <= target),
        rows[-1],
    )
    yang = _num(latest.get("yang_spectrum"))
    prev_yang = _num(previous.get("yang_spectrum"))
    return {
        "snapshot_time": latest.get("snapshot_time"),
        "yang_spectrum": yang,
        "delta_15m": yang - prev_yang if yang is not None and prev_yang is not None else None,
        "total_stocks": latest.get("total_stocks"),
    }


def _load_position(user_id: Any, candidates: Sequence[str]) -> Optional[Dict[str, Any]]:
    collections = get_db_collections()
    positions = collections.get("trader_positions")
    if positions is None:
        return None
    user_ids = _user_id_candidates(user_id)
    row = positions.find_one(
        {
            "user_id": {"$in": user_ids},
            "symbol": {"$in": list(candidates)},
            "qty": {"$gt": 0},
        },
        {"_id": 0},
        sort=[("updated_at", -1)],
    )
    if not row:
        return None
    qty = _num(row.get("qty"), 0.0) or 0.0
    avg_price = _num(row.get("avg_price"))
    last_price = _num(row.get("last_price"))
    pnl_pct = _num(row.get("unrealized_pnl_pct"))
    if pnl_pct is None and avg_price and last_price:
        pnl_pct = (last_price / avg_price - 1.0) * 100.0
    return {
        "holding": qty > 0,
        "qty": qty,
        "avg_price": avg_price,
        "last_price": last_price,
        "pnl_pct": pnl_pct,
        "market_value": _num(row.get("market_value")),
        "can_use_volume": _num(row.get("can_use_volume")),
    }


def _load_scores(candidates: Sequence[str]) -> Optional[Dict[str, Any]]:
    scores = get_db_collections().get("stock_scores")
    if scores is None:
        return None
    row = scores.find_one(
        {"symbol": {"$in": list(candidates)}},
        {
            "_id": 0,
            "score_date": 1,
            "composite_score": 1,
            "technical_score": 1,
            "money_flow_score": 1,
            "cycle_score": 1,
        },
        sort=[("score_date", -1)],
    )
    if not row:
        return None
    return {
        "score_date": row.get("score_date"),
        "composite": _num(row.get("composite_score")),
        "technical": _num(row.get("technical_score")),
        "money_flow": _num(row.get("money_flow_score")),
        "cycle": _num(row.get("cycle_score")),
    }


def _load_sector_event(sector_code: str, level: str, trade_date: str) -> Optional[Dict[str, Any]]:
    events = get_db_collections().get("market_insight_events")
    if events is None or not sector_code:
        return None
    row = events.find_one(
        {
            "trade_date": trade_date,
            "subject_type": "sector",
            "subject_code": sector_code,
            "level": level,
        },
        {"_id": 0, "event_type": 1, "severity": 1, "confidence": 1, "snapshot_time": 1},
        sort=[("snapshot_time", -1)],
    )
    if not row:
        return None
    expectancy_collection = get_db_collections().get("market_insight_expectancy")
    context = {}
    if expectancy_collection is not None:
        context = {
            str(doc.get("dimension_key")): doc
            for doc in expectancy_collection.find({})
            if doc.get("dimension_key")
        }
    return {
        "event_type": row.get("event_type"),
        "severity": row.get("severity"),
        "confidence": _num(row.get("confidence")),
        "snapshot_time": row.get("snapshot_time"),
        "expectancy": expectancy_for_event(row, context),
    }


def _member_symbols(member: Dict[str, Any], level: str) -> List[str]:
    code = str(member.get("l3_code") if level == "L3" else member.get("l2_code") or "")
    if not code:
        return []
    members = get_data_db().get("sw_index_member")
    if members is None:
        return []
    field = "l3_code" if level == "L3" else "l2_code"
    rows = members.find(
        {"is_new": "Y", field: code},
        {"_id": 0, "con_code": 1, "ts_code": 1},
    )
    symbols = []
    for row in rows:
        symbol = str(row.get("con_code") or row.get("ts_code") or "")
        if symbol:
            symbols.append(symbol)
    return list(dict.fromkeys(symbols))


def _load_role(symbol: str, member: Dict[str, Any], level: str) -> Dict[str, Any]:
    symbols = _member_symbols(member, level)
    if len(symbols) < 3:
        return {"role": "unknown", "pct_rank": None, "amount_rank": None, "member_count": len(symbols)}
    realtime = get_data_db().get("volume_price_realtime_latest")
    if realtime is None:
        return {"role": "unknown", "pct_rank": None, "amount_rank": None, "member_count": len(symbols)}
    rows = list(
        realtime.find(
            {"symbol": {"$in": symbols}},
            {"_id": 0, "symbol": 1, "pct_chg": 1, "realtime_amount_yuan": 1, "amount": 1},
        )
    )
    rows = [row for row in rows if _num(row.get("pct_chg")) is not None]
    if len(rows) < 3:
        return {"role": "unknown", "pct_rank": None, "amount_rank": None, "member_count": len(symbols)}
    current = next((row for row in rows if str(row.get("symbol")) == symbol), None)
    if current is None:
        return {"role": "unknown", "pct_rank": None, "amount_rank": None, "member_count": len(rows)}
    current_pct = _num(current.get("pct_chg"), 0.0) or 0.0
    current_amount = _amount_yuan(current) or 0.0
    pct_better = sum(1 for row in rows if (_num(row.get("pct_chg"), 0.0) or 0.0) > current_pct)
    amount_better = sum(1 for row in rows if (_amount_yuan(row) or 0.0) > current_amount)
    pct_rank = 1.0 - pct_better / len(rows)
    amount_rank = 1.0 - amount_better / len(rows)
    if pct_rank >= 0.8 and amount_rank >= 0.6:
        role = "leader"
    elif pct_rank <= 0.2:
        role = "laggard"
    else:
        role = "mid"
    return {
        "role": role,
        "pct_rank": round(pct_rank, 3),
        "amount_rank": round(amount_rank, 3),
        "member_count": len(rows),
    }


def _trend_metrics(quote: Dict[str, Any], bars: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    closes = [_num(row.get("close")) for row in bars]
    closes = [value for value in closes if value is not None]
    highs = [_num(row.get("high")) for row in bars]
    lows = [_num(row.get("low")) for row in bars]
    close = quote["close"]
    ma5 = _mean(closes[-5:]) if len(closes) >= 5 else None
    ma10 = _mean(closes[-10:]) if len(closes) >= 10 else None
    ma20 = _mean(closes[-20:]) if len(closes) >= 20 else None
    ma20_prev = _mean(closes[-25:-5]) if len(closes) >= 25 else None
    ma20_slope = (ma20 / ma20_prev - 1.0) if ma20 and ma20_prev else None
    ret5 = (close / closes[-6] - 1.0) if len(closes) >= 6 else None
    ret20 = (close / closes[-21] - 1.0) if len(closes) >= 21 else None
    true_ranges = []
    for index in range(1, len(bars)):
        high = highs[index]
        low = lows[index]
        prev_close = closes[index - 1]
        if high is None or low is None or prev_close is None:
            continue
        true_ranges.append(max(high - low, abs(high - prev_close), abs(low - prev_close)))
    atr14 = _mean(true_ranges[-14:]) if true_ranges else None
    return {
        "ma5": ma5,
        "ma10": ma10,
        "ma20": ma20,
        "ma20_slope": ma20_slope,
        "ret5": ret5,
        "ret20": ret20,
        "atr14": atr14,
        "dist_ma5": (close / ma5 - 1.0) if ma5 else None,
        "dist_ma20": (close / ma20 - 1.0) if ma20 else None,
        "high20": max([value for value in highs[-20:] if value is not None], default=None),
        "bar_count": len(closes),
    }


def _volume_metrics(quote: Dict[str, Any], bars: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    volumes = [_num(row.get("volume"), 0.0) or 0.0 for row in bars]
    amounts = [_amount_yuan(row) or 0.0 for row in bars]
    avg5_volume = _mean(volumes[-6:-1]) if len(volumes) >= 6 else None
    avg5_amount = _mean(amounts[-6:-1]) if len(amounts) >= 6 else None
    progress = _session_progress(quote.get("snapshot_time") or "")
    expected_volume = avg5_volume * progress if avg5_volume else None
    volume_ratio = (
        quote["volume"] / expected_volume
        if expected_volume and quote.get("volume") is not None
        else None
    )
    amount_ratio = (
        (quote.get("amount_yuan") or 0.0) / avg5_amount
        if avg5_amount and quote.get("amount_yuan") is not None
        else None
    )
    return {
        "volume": quote.get("volume"),
        "amount_yuan": quote.get("amount_yuan"),
        "session_progress": round(progress, 3),
        "volume_ratio": volume_ratio,
        "amount_ratio": amount_ratio,
    }


def _market_regime(yang: Optional[float]) -> str:
    if yang is None:
        return "unknown"
    if yang >= 0.55:
        return "strong"
    if yang <= 0.35:
        return "weak"
    return "mixed"


def _sector_component(sector: Optional[Dict[str, Any]], role: Dict[str, Any], event: Optional[Dict[str, Any]]) -> float:
    if not sector:
        return 0.0
    score = 0.0
    ratio = sector.get("positive_ratio")
    if ratio is not None:
        if ratio >= 0.55:
            score += 8
        elif ratio >= 0.45:
            score += 5
        elif ratio >= 0.35:
            score += 2
    delta = sector.get("delta_15m")
    if delta is not None:
        if delta >= 0.05:
            score += 6
        elif delta >= 0:
            score += 4
        elif delta >= -0.05:
            score += 2
    relative = sector.get("relative_positive_ratio")
    if relative is not None:
        if relative >= 0.08:
            score += 5
        elif relative >= 0:
            score += 3
    expectancy = (event or {}).get("expectancy") or {}
    direction = expectancy.get("direction")
    if direction == "opportunity":
        score += 4
    elif direction == "risk":
        score -= 6
    role_name = role.get("role")
    if role_name == "leader":
        score += 6
    elif role_name == "laggard":
        score -= 6
    elif role_name == "mid":
        score += 2
    if (sector.get("stock_count") or 0) < 5:
        score -= 4
    return _clamp(score, 0.0, 25.0)


def _decide(context: Dict[str, Any]) -> Dict[str, Any]:
    quote = context["quote"]
    trend = context["trend"]
    volume = context["volume"]
    sector = context.get("sector")
    role = context.get("role") or {}
    market = context.get("market")
    position = context.get("position") or {"holding": False}
    event = context.get("event")
    scores = context.get("scores")
    edge = context.get("edge")
    edge_metrics = (edge or {}).get("metrics") or {}
    edge_1d = edge_metrics.get("1") or {}
    edge_net_1d = edge_1d.get("net_median_abs")
    if edge_net_1d is None:
        edge_net_1d = edge_1d.get("net_median")
    if edge_net_1d is None:
        edge_net_1d = edge_1d.get("net_rel")
    edge_positive = bool(
        edge
        and edge_net_1d is not None
        and edge_net_1d > 0.001
        and int(edge.get("n") or 0) >= 100
    )
    edge_negative = bool(
        edge
        and edge_net_1d is not None
        and edge_net_1d < -0.001
        and int(edge.get("n") or 0) >= 100
    )
    close = quote["close"]
    pct_chg = quote.get("pct_chg") or 0.0

    trend_score = 0.0
    if trend.get("ma5") is not None and close > trend["ma5"]:
        trend_score += 6
    if trend.get("ma5") and trend.get("ma10") and trend["ma5"] > trend["ma10"]:
        trend_score += 6
    if trend.get("ma10") and trend.get("ma20") and trend["ma10"] > trend["ma20"]:
        trend_score += 6
    if (trend.get("ma20_slope") or 0) > 0:
        trend_score += 6
    if (trend.get("ret5") or 0) > 0:
        trend_score += 3
    if (trend.get("ret20") or 0) > 0:
        trend_score += 3
    trend_score = _clamp(trend_score, 0.0, 30.0)

    volume_score = 0.0
    volume_ratio = volume.get("volume_ratio")
    if volume_ratio is not None:
        if volume_ratio >= 1.5:
            volume_score += 10
        elif volume_ratio >= 1.0:
            volume_score += 8
        elif volume_ratio >= 0.8:
            volume_score += 5
        else:
            volume_score += 2
    amount_ratio = volume.get("amount_ratio")
    if amount_ratio is not None:
        if amount_ratio >= 1.2:
            volume_score += 7
        elif amount_ratio >= 1.0:
            volume_score += 5
        else:
            volume_score += 3
    if pct_chg > 0 and volume_ratio is not None and volume_ratio >= 1.0:
        volume_score += 8
    elif pct_chg > 0 and volume_ratio is not None and volume_ratio < 0.8:
        volume_score += 3
    elif pct_chg <= 0 and volume_ratio is not None and volume_ratio >= 1.5:
        volume_score += 2
    else:
        volume_score += 5
    volume_score = _clamp(volume_score, 0.0, 25.0)

    sector_score = _sector_component(sector, role, event)
    market_score = 0.0
    if market:
        yang = market.get("yang_spectrum")
        if yang is not None:
            if yang >= 0.55:
                market_score += 10
            elif yang >= 0.45:
                market_score += 7
            elif yang >= 0.35:
                market_score += 4
            else:
                market_score += 1
        delta = market.get("delta_15m")
        if delta is not None:
            if delta >= 0.03:
                market_score += 5
            elif delta >= 0:
                market_score += 3
            elif delta >= -0.03:
                market_score += 1
        regime = market.get("regime")
        if regime == "strong":
            market_score += 5
        elif regime == "mixed":
            market_score += 2
    market_score = _clamp(market_score, 0.0, 20.0)

    overheat_penalty = 0.0
    if pct_chg >= 9.8:
        overheat_penalty += 12
    elif pct_chg >= 7:
        overheat_penalty += 8
    elif pct_chg >= 5:
        overheat_penalty += 4
    if (trend.get("ret5") or 0) >= 0.20:
        overheat_penalty += 8
    elif (trend.get("ret5") or 0) >= 0.15:
        overheat_penalty += 5
    if (trend.get("dist_ma5") or 0) >= 0.10:
        overheat_penalty += 6
    elif (trend.get("dist_ma5") or 0) >= 0.07:
        overheat_penalty += 3
    if (trend.get("dist_ma20") or 0) >= 0.25:
        overheat_penalty += 4

    data_penalty = 0.0
    if trend.get("bar_count", 0) < 20:
        data_penalty += 10
    if not sector:
        data_penalty += 5
    if not market:
        data_penalty += 5

    total_score = _clamp(trend_score + volume_score + sector_score + market_score - overheat_penalty - data_penalty, 0.0, 100.0)
    overheated = overheat_penalty >= 8
    expectancy = (event or {}).get("expectancy") or {}
    sector_risk = bool(
        expectancy.get("direction") == "risk"
        or (sector and (sector.get("positive_ratio") or 0) < 0.35)
    )
    trend_ok = bool(close and trend.get("ma10") and close > trend["ma10"])
    role_name = role.get("role", "unknown")

    if position.get("holding"):
        avg_price = position.get("avg_price")
        stop_loss = max(
            [value for value in (trend.get("ma10"), (avg_price * 0.90 if avg_price else None)) if value],
            default=None,
        )
        if (
            total_score < 40
            or (stop_loss and close < stop_loss)
            or (sector_risk and not trend_ok)
            or (edge_negative and (sector_risk or not trend_ok))
        ):
            action = "sell"
        elif total_score < 55 or sector_risk or edge_negative or (overheated and (volume_ratio or 1.0) < 1.0):
            action = "trim"
        else:
            action = "hold"
        entry_zone = None
        trim_ratio = 0.5 if action == "trim" else (1.0 if action == "sell" else 0.0)
    else:
        if (
            total_score >= 70
            and role_name == "leader"
            and not sector_risk
            and not overheated
            and trend_ok
            and (volume_ratio or 0) >= 1.0
            and edge_positive
        ):
            action = "chase"
        elif (role_name == "laggard" and sector_risk) or (edge_negative and role_name == "laggard"):
            action = "avoid"
        elif total_score >= 50 or (role_name == "leader" and overheated):
            action = "wait"
        else:
            action = "avoid"
        atr = trend.get("atr14")
        entry_zone = None
        stop_loss = None
        if action == "chase":
            entry_low = close - 0.5 * atr if atr else close
            stop_candidates = [value for value in (trend.get("ma10"), close - 1.5 * atr if atr else None) if value]
            stop_loss = min(stop_candidates) if stop_candidates else entry_low * 0.97
            entry_zone = [round(entry_low, 2), round(close, 2)]
        elif action == "wait":
            ma5 = trend.get("ma5")
            ma10 = trend.get("ma10")
            if ma5 and ma10:
                entry_low, entry_high = sorted([ma5, ma10])
            else:
                entry_low = entry_high = ma10 or ma5 or close
            stop_candidates = [entry_low * 0.97]
            if atr:
                stop_candidates.append(entry_low - atr)
            stop_loss = min(stop_candidates)
            entry_zone = [round(entry_low, 2), round(entry_high, 2)]
        trim_ratio = 0.0

    target = None
    if action not in ("sell", "avoid") and trend.get("high20") and close:
        target = round(max(trend["high20"], close + (2.0 * trend["atr14"] if trend.get("atr14") else 0.0)), 2)
    if stop_loss is not None:
        stop_loss = round(stop_loss, 2)

    reasons: List[str] = []
    risks: List[str] = []
    if trend.get("ma5") and trend.get("ma10") and trend.get("ma20"):
        if close > trend["ma5"] > trend["ma10"] > trend["ma20"]:
            reasons.append("均线多头排列，趋势仍在")
        elif close < trend["ma10"]:
            risks.append(f"收盘跌破 MA10（{trend['ma10']:.2f}）")
    if sector:
        ratio = sector.get("positive_ratio")
        delta = sector.get("delta_15m")
        if ratio is not None and delta is not None:
            if ratio >= 0.55 and delta >= 0:
                reasons.append(f"板块上涨家数 {ratio:.0%}，15 分钟 {delta:+.0%}")
            elif ratio < 0.45 or delta < -0.05:
                risks.append(f"板块广度转弱：上涨家数 {ratio:.0%}，15 分钟 {delta:+.0%}")
        relative = sector.get("relative_positive_ratio")
        if relative is not None and relative < 0:
            risks.append(f"板块相对强度 {relative:+.1%}，弱于全市场")
    if role_name == "leader":
        reasons.append(f"板块内涨幅排名前 {max(1, round((1 - (role.get('pct_rank') or 0)) * 100))}%，属于龙头")
    elif role_name == "laggard":
        risks.append("板块内涨幅靠后，属于跟风股")
    elif role_name == "mid":
        risks.append("板块内涨幅中位，不是龙头")
    if edge:
        net_1d = edge_1d.get("net_median_abs")
        if net_1d is None:
            net_1d = edge_1d.get("net_median")
        if net_1d is None:
            net_1d = edge_1d.get("net_rel")
        if net_1d is not None:
            text = f"历史同类次日净收益中位 {net_1d:+.2%}（n={edge.get('n')}）"
            if net_1d > 0:
                reasons.insert(0, text)
            else:
                risks.insert(0, text)
    else:
        risks.append("历史同类样本不足，edge 未参与")
    if volume_ratio is not None:
        if volume_ratio >= 1.2:
            reasons.append(f"量比 {volume_ratio:.2f}，放量")
        elif volume_ratio < 0.8:
            risks.append(f"量比 {volume_ratio:.2f}，缩量")
    if market:
        yang = market.get("yang_spectrum")
        if yang is not None:
            if yang >= 0.55:
                reasons.append(f"全市场阳谱 {yang:.0%}，环境偏强")
            elif yang <= 0.35:
                risks.append(f"全市场阳谱 {yang:.0%}，环境偏弱")
    if overheated:
        risks.insert(0, f"短线过热：日内 {pct_chg:+.1f}%，距 MA5 {(trend.get('dist_ma5') or 0):+.1%}")
    if sector_risk:
        risks.append("板块事件或广度显示为风险状态")
    if not reasons:
        reasons.append("信号不完整，暂以观望为主")
    if action == "wait" and not risks:
        risks.append("位置或量能未确认，暂不追")

    invalidation = []
    if trend.get("ma10"):
        invalidation.append(f"收盘跌破 MA10（{trend['ma10']:.2f}）")
    if sector and sector.get("positive_ratio") is not None:
        invalidation.append("板块上涨家数回落至 50% 以下")
    if market and market.get("yang_spectrum") is not None:
        invalidation.append("全市场阳谱跌破 35%")
    watch_conditions = []
    if action == "wait":
        if trend.get("ma5"):
            watch_conditions.append(f"回踩 MA5（{trend['ma5']:.2f}）缩量止跌")
        watch_conditions.append("放量突破今日高点后再看")
        watch_conditions.append("板块上涨家数维持 55% 以上")
    if action == "avoid":
        watch_conditions.append("板块广度修复、个股回到板块前 20% 后再评估")
    if action == "chase":
        watch_conditions.append("跌破止损位或板块广度转弱则退出")

    max_position_pct = 0
    if action == "chase":
        max_position_pct = 20 if total_score >= 80 else 15
    elif action == "hold":
        max_position_pct = None

    plan = {
        "entry_zone": entry_zone,
        "stop_loss": stop_loss,
        "stop_triggered": bool(stop_loss is not None and close < stop_loss and position.get("holding")),
        "target": target,
        "max_position_pct": max_position_pct,
        "trim_ratio": trim_ratio,
    }

    confidence = "low"
    if trend.get("bar_count", 0) >= 20 and sector and market:
        confidence = "high" if total_score >= 70 or total_score <= 40 else "medium"

    summary = {
        "chase": f"{ACTION_LABELS['chase']}：趋势、板块和量能同时确认，控制仓位。",
        "wait": f"{ACTION_LABELS['wait']}：方向不差但位置/量能未确认，等回踩或放量突破。",
        "avoid": f"{ACTION_LABELS['avoid']}：当前不满足波段入场条件，避免追高。",
        "hold": f"{ACTION_LABELS['hold']}：趋势和板块仍在，持有并上移止损。",
        "trim": f"{ACTION_LABELS['trim']}：趋势或板块出现松动，先减仓锁定利润。",
        "sell": f"{ACTION_LABELS['sell']}：跌破止损或板块风险兑现，退出。",
    }[action]

    return {
        "action": action,
        "action_label": ACTION_LABELS[action],
        "horizon": HORIZON,
        "confidence": confidence,
        "score": round(total_score, 1),
        "summary": summary,
        "reasons": reasons[:4],
        "risks": risks[:3],
        "invalidation": invalidation[:3],
        "watch_conditions": watch_conditions,
        "plan": plan,
        "score_breakdown": {
            "trend": round(trend_score, 1),
            "volume": round(volume_score, 1),
            "sector": round(sector_score, 1),
            "market": round(market_score, 1),
            "overheat_penalty": round(overheat_penalty, 1),
            "data_penalty": round(data_penalty, 1),
        },
        "metrics": {
            "quote": quote,
            "trend": trend,
            "volume": volume,
            "sector": sector,
            "role": role,
            "market": market,
            "position": position,
            "event": event,
            "scores": scores,
        },
    }


def build_swing_decision(symbol: str, user_id: Any = None) -> Dict[str, Any]:
    candidates = _symbol_candidates(symbol)
    quote = _load_quote(candidates)
    if not quote:
        return {
            "success": False,
            "symbol": normalize_symbol(symbol),
            "error": "未找到该股票的实时或最新日线行情",
        }
    bars = _load_bars(candidates)
    member = _load_member(candidates)
    sector_level = "L3"
    sector_code = str((member or {}).get("l3_code") or "")
    if not sector_code:
        sector_level = "L2"
        sector_code = str((member or {}).get("l2_code") or "")
    trade_date = quote.get("trade_date") or ""
    sector = _load_sector_strength(sector_code, sector_level, trade_date)
    if sector is None and sector_level == "L3" and member:
        sector_level = "L2"
        sector_code = str(member.get("l2_code") or "")
        sector = _load_sector_strength(sector_code, sector_level, trade_date)
    market = _load_market(trade_date)
    if market:
        market["regime"] = _market_regime(market.get("yang_spectrum"))
    event = _load_sector_event(sector_code, sector_level, trade_date)
    role = _load_role(quote.get("symbol") or candidates[0], member or {}, sector_level) if member else {
        "role": "unknown",
        "pct_rank": None,
        "amount_rank": None,
        "member_count": 0,
    }
    position = _load_position(user_id, candidates) or {"holding": False}
    scores = _load_scores(candidates)
    trend = _trend_metrics(quote, bars)
    volume = _volume_metrics(quote, bars)
    setup = feature_key_parts(
        pct_chg=quote.get("pct_chg"),
        role=role.get("role"),
        sector_positive_ratio=(sector or {}).get("positive_ratio"),
        market_yang=(market or {}).get("yang_spectrum"),
        close=quote.get("close"),
        ma20=trend.get("ma20"),
    )
    edge = get_stock_rise_edge(setup)
    context = {
        "quote": quote,
        "trend": trend,
        "volume": volume,
        "sector": ({**sector, "name": (member or {}).get(f"{sector_level.lower()}_name")} if sector else None),
        "role": role,
        "market": market,
        "position": position,
        "event": event,
        "scores": scores,
        "edge": edge,
        "setup": setup,
    }
    decision = _decide(context)
    warnings = []
    if trend.get("bar_count", 0) < 20:
        warnings.append("日线历史不足 20 根，均线信号不可靠")
    if not sector:
        warnings.append("未找到板块广度数据")
    if not market:
        warnings.append("未找到全市场广度数据")
    if not event:
        warnings.append("当日没有该板块的火眼金睛事件，expectancy 未参与")
    if not edge:
        warnings.append("历史同类条件样本不足，edge 未参与决策")
    decision.update(
        {
            "success": True,
            "symbol": quote.get("symbol") or normalize_symbol(symbol),
            "name": (member or {}).get("name"),
            "mode": "holding" if position.get("holding") else "empty",
            "trade_date": trade_date,
            "snapshot_time": quote.get("snapshot_time"),
            "edge": edge,
            "setup": setup,
            "data_status": {
                "quote_source": quote.get("source"),
                "quote_time": quote.get("snapshot_time"),
                "bar_count": trend.get("bar_count", 0),
                "sector_found": bool(sector),
                "market_found": bool(market),
                "event_found": bool(event),
                "edge_found": bool(edge),
                "warnings": warnings,
            },
            "sector": {
                "code": sector_code,
                "level": sector_level,
                "name": (member or {}).get(f"{sector_level.lower()}_name"),
                "l1_name": (member or {}).get("l1_name"),
                "l2_name": (member or {}).get("l2_name"),
                "l3_name": (member or {}).get("l3_name"),
            }
            if member
            else None,
        }
    )
    return decision
