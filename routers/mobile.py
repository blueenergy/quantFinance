"""Mobile aggregate endpoints for the market briefing pages.

One request builds the "今日速览" payload from existing cached/read-only results.
Each section is only materialised when the user's effective module set allows
it; no LLM generation is triggered here.
"""
from __future__ import annotations

import copy
import logging
import time
from datetime import datetime, time as dt_time, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query

from auth import get_current_active_user
from db import get_analyzer_db, get_data_db
from routers import market as market_router
from routers import market_events as market_events_router
from routers import market_intraday as market_intraday_router
from routers import market_stats as market_stats_router
from services import market_insight_engine as insight_engine
from services.ladder_daily import build_daily_ladder_payload
from services.module_registry import require_module, effective_module_keys
from services.trading_calendar import (
    OPEN_FLAG_VALUES,
    is_sse_open_day,
    latest_sse_open_day,
)

log = logging.getLogger(__name__)
router = APIRouter(prefix="/mobile", tags=["mobile"])

_SH_TZ = ZoneInfo("Asia/Shanghai")
BRIEF_CACHE_TTL_SECONDS = 30.0
_BRIEF_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}

_SECTION_ORDER = ("pulse", "global", "insights", "ladder", "calendar", "stats")
_GLOBAL_INDEX_SYMBOLS = ("^IXIC", "^GSPC", "^HSI", "HSTECH.HK", "^VIX")
_DIST_UP_KEYS = ("limit_up", "gt_7", "p5_7", "p2_5", "p0_2")
_DIST_DOWN_KEYS = ("m2_0", "m5_2", "m7_5", "lt_m7", "limit_down")


def _num(value: Any) -> Optional[float]:
    try:
        if value is None or value == "":
            return None
        out = float(value)
    except (TypeError, ValueError):
        return None
    if out != out:  # NaN
        return None
    return out


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _clip(value: Any, max_len: int) -> str:
    text = str(value or "").strip()
    return text if len(text) <= max_len else f"{text[: max_len - 1]}…"


def _error_text(exc: Exception) -> str:
    return "暂时无法加载数据，请稍后重试"


def _safe_call(loader: Callable[[], Any], label: str) -> Tuple[Any, Optional[str]]:
    try:
        return loader(), None
    except Exception as exc:  # noqa: BLE001 - one broken source should not blank the page
        log.exception("mobile market data loader failed: %s", label)
        return None, _error_text(exc)


# ---------------------------------------------------------------------------
# Trading session
# ---------------------------------------------------------------------------


def _calendar_collection():
    try:
        return get_data_db().get("trade_calendar")
    except Exception:  # noqa: BLE001
        return None


def _next_open_day(calendar: Any, today: str) -> Optional[str]:
    if calendar is None:
        return None
    try:
        doc = calendar.find_one(
            {
                "exchange": "SSE",
                "is_open": {"$in": list(OPEN_FLAG_VALUES)},
                "trade_date": {"$gt": today},
            },
            projection={"trade_date": 1},
            sort=[("trade_date", 1)],
        )
        value = str((doc or {}).get("trade_date") or "")[:8]
        return value or None
    except Exception as exc:  # noqa: BLE001
        log.warning("trade_calendar next-day lookup failed: %s", exc)
        return None


def _previous_open_day(calendar: Any, today: str) -> Optional[str]:
    if calendar is None:
        return None
    try:
        doc = calendar.find_one(
            {
                "exchange": "SSE",
                "is_open": {"$in": list(OPEN_FLAG_VALUES)},
                "trade_date": {"$lt": today},
            },
            projection={"trade_date": 1},
            sort=[("trade_date", -1)],
        )
        value = str((doc or {}).get("trade_date") or "")[:8]
        return value or None
    except Exception:  # noqa: BLE001
        return None


def _fallback_weekday(date_str: str, step: int) -> str:
    d = datetime.strptime(date_str, "%Y%m%d").date()
    while d.weekday() >= 5:
        d += timedelta(days=step)
    return d.strftime("%Y%m%d")


def build_session_snapshot(now: Optional[datetime] = None) -> Dict[str, Any]:
    now = now or datetime.now(_SH_TZ)
    now = now.astimezone(_SH_TZ)
    today = now.strftime("%Y%m%d")
    calendar = _calendar_collection()

    is_open: bool
    if calendar is not None:
        try:
            is_open = is_sse_open_day(calendar, today)
        except Exception:  # noqa: BLE001
            is_open = now.weekday() < 5
    else:
        is_open = now.weekday() < 5

    trade_date = None
    if calendar is not None:
        try:
            if is_open and now.time() < dt_time(9, 15):
                trade_date = _previous_open_day(calendar, today) or latest_sse_open_day(
                    calendar, today
                )
            else:
                trade_date = latest_sse_open_day(calendar, today)
        except Exception:  # noqa: BLE001
            trade_date = None
    if not trade_date:
        if is_open:
            trade_date = today
        else:
            prev_day = (now.date() - timedelta(days=1)).strftime("%Y%m%d")
            trade_date = _fallback_weekday(prev_day, -1)

    next_trade_date = _next_open_day(calendar, today)
    if not next_trade_date:
        next_day = (now.date() + timedelta(days=1)).strftime("%Y%m%d")
        next_trade_date = _fallback_weekday(next_day, 1)

    current_time = now.time()
    if not is_open:
        phase, note = "non_trading_day", "非交易日"
    elif current_time < dt_time(9, 15):
        phase, note = "pre_open", "盘前 · 等待开盘"
    elif current_time < dt_time(9, 30):
        phase, note = "auction", "集合竞价"
    elif current_time < dt_time(11, 30):
        phase, note = "trading", "盘中 · 约2分钟更新"
    elif current_time < dt_time(13, 0):
        phase, note = "lunch", "午间休市"
    elif current_time < dt_time(15, 0):
        phase, note = "trading", "盘中 · 约2分钟更新"
    elif current_time <= dt_time(15, 5):
        phase, note = "closing", "收盘快照更新中"
    else:
        phase, note = "closed", "已收盘 · 收盘快照"

    return {
        "today": today,
        "now": now.isoformat(timespec="seconds"),
        "trade_date": trade_date,
        "next_trade_date": next_trade_date,
        "is_trading_day": bool(is_open),
        "phase": phase,
        "note": note,
        "is_live": bool(
            is_open and dt_time(9, 15) <= current_time <= dt_time(15, 5)
        ),
    }


# ---------------------------------------------------------------------------
# Loaders
# ---------------------------------------------------------------------------


def _distribution_counts(distribution: Any) -> Dict[str, int]:
    if not isinstance(distribution, dict):
        return {"up": 0, "down": 0, "flat": 0, "limit_up": 0, "limit_down": 0}
    up = sum(_int(distribution.get(key)) for key in _DIST_UP_KEYS)
    down = sum(_int(distribution.get(key)) for key in _DIST_DOWN_KEYS)
    flat = _int(distribution.get("flat"))
    return {
        "up": up,
        "down": down,
        "flat": flat,
        "limit_up": _int(distribution.get("limit_up")),
        "limit_down": _int(distribution.get("limit_down")),
    }


def _spectrum_state(yang: Optional[float]) -> str:
    if yang is None:
        return "unknown"
    if yang >= 0.55:
        return "修复/强势"
    if yang <= 0.35:
        return "退潮/弱势"
    return "分化/震荡"


def _normalize_spectrum_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    by_date: Dict[str, Dict[str, Any]] = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        td = str(row.get("trade_date") or "").replace("-", "")[:8]
        yang = _num(row.get("yang_spectrum"))
        if len(td) != 8 or yang is None:
            continue
        by_date[td] = {
            "trade_date": td,
            "yang": yang,
            "above": _num(row.get("above_ma_count")),
            "below": _num(row.get("below_ma_count")),
            "total": _num(row.get("total_stocks")),
            "distribution": row.get("distribution") if isinstance(row.get("distribution"), dict) else {},
        }
    return [by_date[key] for key in sorted(by_date)]


def _load_spectrum_data() -> Optional[Dict[str, Any]]:
    data = get_data_db()
    collection = data.get("market_spectrum")
    if collection is None:
        return None
    latest_doc = collection.find_one(
        {"ma_period": 5, "granularity": "daily"},
        {"_id": 0, "trade_date": 1},
        sort=[("trade_date", -1)],
    )
    if not latest_doc:
        return None
    latest_date = str(latest_doc.get("trade_date") or "").replace("-", "")[:8]
    if len(latest_date) != 8:
        return None
    start = (
        datetime.strptime(latest_date, "%Y%m%d") - timedelta(days=140)
    ).strftime("%Y%m%d")

    rows5 = _normalize_spectrum_rows(
        market_router.fetch_spectrum_rows(
            start, latest_date, 5, include_distribution=True
        )
    )
    if not rows5:
        return None
    rows5 = rows5[-60:]
    rows30 = _normalize_spectrum_rows(
        market_router.fetch_spectrum_rows(start, latest_date, 30, include_distribution=False)
    )[-60:]

    latest = rows5[-1]
    prev = rows5[-2] if len(rows5) >= 2 else None
    latest30 = rows30[-1] if rows30 else None
    prev30 = rows30[-2] if len(rows30) >= 2 else None
    delta5 = (
        round((latest["yang"] - prev["yang"]) * 100, 2)
        if prev and latest["yang"] is not None and prev["yang"] is not None
        else None
    )
    delta30 = (
        round((latest30["yang"] - prev30["yang"]) * 100, 2)
        if latest30 and prev30 and latest30["yang"] is not None and prev30["yang"] is not None
        else None
    )
    values = [row["yang"] for row in rows5 if row["yang"] is not None]
    percentile = (
        round(sum(1 for value in values if value <= latest["yang"]) / len(values) * 100, 1)
        if values
        else None
    )
    counts = _distribution_counts(latest.get("distribution"))

    map5 = {row["trade_date"]: row["yang"] for row in rows5}
    map30 = {row["trade_date"]: row["yang"] for row in rows30}
    dates = sorted(set(map5) | set(map30))[-60:]
    series = [
        {"trade_date": day, "yang": map5.get(day), "yang30": map30.get(day)}
        for day in dates
    ]

    return {
        "trade_date": latest["trade_date"],
        "latest": {
            "trade_date": latest["trade_date"],
            "yang_ma5": latest["yang"],
            "yang_ma5_delta_pp": delta5,
            "yang_ma30": latest30["yang"] if latest30 else None,
            "yang_ma30_delta_pp": delta30,
            "percentile_60d": percentile,
            "market_state": _spectrum_state(latest["yang"]),
            "up": counts["up"],
            "down": counts["down"],
            "flat": counts["flat"],
            "limit_up": counts["limit_up"],
            "limit_down": counts["limit_down"],
            "above_ma_count": _int(latest.get("above")),
            "below_ma_count": _int(latest.get("below")),
            "total_stocks": _int(latest.get("total")),
            "distribution": latest.get("distribution") or {},
        },
        "series": series,
    }


def _load_realtime_spectrum(trade_date: Optional[str] = None) -> Optional[Dict[str, Any]]:
    td = str(trade_date or "").replace("-", "")[:8]
    if len(td) != 8:
        session = build_session_snapshot()
        td = str(session.get("trade_date") or "")
    if len(td) != 8:
        return None
    payload = market_router.fetch_spectrum_minute_compact(
        f"{td}0930", f"{td}1600", 5, max_points=48
    )
    latest = payload.get("latest") or {}
    if not latest or not payload.get("data"):
        return None
    data = payload.get("data") or []
    first = next((row for row in data if _num(row.get("yang")) is not None), None)
    latest_yang = _num(latest.get("yang_spectrum"))
    if first is not None and latest_yang is not None:
        latest["delta_pp"] = round((latest_yang - _num(first.get("yang"))) * 100, 2)
    else:
        latest["delta_pp"] = None
    return payload


def _sentiment_level(score: float) -> str:
    if score >= 80:
        return "极度亢奋"
    if score >= 65:
        return "乐观"
    if score >= 50:
        return "中性"
    if score >= 35:
        return "谨慎"
    return "恐慌"


def _load_ladder_data() -> Optional[Dict[str, Any]]:
    payload = build_daily_ladder_payload(None, lite=True)
    if not payload or not payload.get("success"):
        return None
    date = str(payload.get("date") or "")
    data = get_data_db()
    indicators_raw = dict(payload.get("indicators") or {})
    sentiment_score = _num(indicators_raw.get("sentiment_score"))
    if sentiment_score is None:
        sentiment_score = 50.0

    total_limit_down = 0
    try:
        down_doc = data["limit_down_ladder"].find_one(
            {"date": date}, {"_id": 0, "total_count": 1}
        )
        if down_doc and down_doc.get("total_count") is not None:
            total_limit_down = _int(down_doc.get("total_count"))
        else:
            total_limit_down = data["daily_limit_down"].count_documents(
                {"date": date, "status": "limit_down"}
            )
    except Exception as exc:  # noqa: BLE001
        log.warning("mobile ladder limit_down lookup failed: %s", exc)

    hot_sectors: List[Dict[str, Any]] = []
    mainlines: List[str] = []
    try:
        sector_docs = list(
            data["sector_flow"]
            .find(
                {"date": date},
                {"_id": 0, "sector": 1, "is_mainline": 1, "limit_up_count": 1},
            )
            .sort("limit_up_count", -1)
            .limit(20)
        )
        mainlines = [
            str(doc.get("sector") or "").strip()
            for doc in sector_docs
            if doc.get("is_mainline") and str(doc.get("sector") or "").strip()
        ]
        hot_sectors = [
            {
                "sector": str(doc.get("sector") or "").strip(),
                "limit_up_count": _int(doc.get("limit_up_count")),
            }
            for doc in sector_docs[:5]
            if str(doc.get("sector") or "").strip()
        ]
    except Exception as exc:  # noqa: BLE001
        log.warning("mobile ladder sector lookup failed: %s", exc)

    narrative = None
    try:
        narrative_doc = get_analyzer_db()["limit_up_daily_narrative"].find_one(
            {"trade_date": date},
            {"_id": 0, "headline": 1, "sentiment_signal": 1},
        )
        if narrative_doc:
            narrative = {
                "headline": str(narrative_doc.get("headline") or ""),
                "sentiment_signal": str(narrative_doc.get("sentiment_signal") or ""),
            }
    except Exception as exc:  # noqa: BLE001
        log.warning("mobile ladder narrative lookup failed: %s", exc)

    return {
        "date": date,
        "display_date": payload.get("display_date"),
        "is_fallback": bool(payload.get("is_fallback")),
        "tier_counts": payload.get("tier_counts") or {},
        "tiers": payload.get("tiers") or {},
        "broken_count": len(payload.get("broken_limit_ups") or []),
        "indicators": {
            "sentiment_score": int(sentiment_score) if sentiment_score.is_integer() else round(sentiment_score, 1),
            "sentiment_level": _sentiment_level(sentiment_score),
            "total_limit_up": _int(indicators_raw.get("total_limit_up")),
            "total_limit_down": total_limit_down,
            "promotion_rate": _num(indicators_raw.get("promotion_rate_1to2")) or 0.0,
            "high_tier_count": _int(indicators_raw.get("high_tier_count")),
            "max_streak": _int(indicators_raw.get("max_streak")),
        },
        "mainlines": mainlines,
        "hot_sectors": hot_sectors,
        "sector_ranking": (payload.get("sector_ranking") or [])[:8],
        "narrative": narrative,
    }


def _ladder_brief(data: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not data:
        return None
    indicators = data.get("indicators") or {}
    narrative = data.get("narrative") or {}
    return {
        "date": data.get("date"),
        "display_date": data.get("display_date"),
        "is_fallback": bool(data.get("is_fallback")),
        "sentiment_score": indicators.get("sentiment_score"),
        "sentiment_level": indicators.get("sentiment_level"),
        "total_limit_up": indicators.get("total_limit_up"),
        "total_limit_down": indicators.get("total_limit_down"),
        "promotion_rate": indicators.get("promotion_rate"),
        "high_tier_count": indicators.get("high_tier_count"),
        "max_streak": indicators.get("max_streak"),
        "tier_counts": data.get("tier_counts") or {},
        "broken_count": data.get("broken_count") or 0,
        "mainlines": data.get("mainlines") or [],
        "hot_sectors": data.get("hot_sectors") or [],
        "narrative_headline": narrative.get("headline") or "",
        "narrative_signal": narrative.get("sentiment_signal") or "",
    }


def _load_intraday_compact() -> Optional[Dict[str, Any]]:
    payload = market_intraday_router.get_compact_intraday()
    if not payload or not payload.get("success"):
        return None
    if not payload.get("as_of"):
        return None
    return payload


def _load_insights_data(
    trade_date: Optional[str] = None, user_id: str = ""
) -> Optional[Dict[str, Any]]:
    td = str(trade_date or "").replace("-", "")[:8]
    if len(td) != 8:
        td = str(build_session_snapshot().get("trade_date") or "")
    if len(td) != 8:
        td = datetime.now(_SH_TZ).strftime("%Y%m%d")
    overview = insight_engine.get_market_insight_overview(td) or {}
    focus_resp = insight_engine.get_market_insight_focus(
        trade_date=td, limit=3, user_id=user_id or None
    ) or {}
    mapped: List[Dict[str, Any]] = []
    for item in focus_resp.get("data") or []:
        valid = bool(item)
        if not valid:
            continue
        primary = item.get("primary_event") if isinstance(item.get("primary_event"), dict) else {}
        mapped.append(
            {
                "focus_key": item.get("focus_key"),
                "attention_score": _num(item.get("attention_score")),
                "subject_name": item.get("subject_name") or "",
                "event_label": item.get("event_label") or "",
                "category": item.get("category") or "",
                "title": _clip(item.get("title"), 120),
                "summary": _clip(item.get("summary"), 280),
                "why_focus": _clip(item.get("why_focus"), 180),
                "next_action": _clip(item.get("next_action"), 160),
                "snapshot_time": primary.get("snapshot_time"),
                "related_event_count": _int(item.get("related_event_count"), 1),
            }
        )
    snapshot_time = overview.get("latest_event_snapshot_time")
    if not snapshot_time:
        for item in mapped:
            if item.get("snapshot_time"):
                snapshot_time = item["snapshot_time"]
                break
    return {
        "trade_date": td,
        "market_state": overview.get("market_state") or "unknown",
        "snapshot_time": snapshot_time,
        "focus": mapped,
    }


def _load_global_data() -> Optional[Dict[str, Any]]:
    doc = get_analyzer_db()["global_analysis"].find_one(sort=[("_id", -1)])
    if not doc:
        return None
    analysis = doc.get("analysis") if isinstance(doc.get("analysis"), dict) else {}
    summary = market_router._build_global_home_summary(doc)

    market_data = doc.get("market_data") if isinstance(doc.get("market_data"), dict) else {}
    categories = market_data.get("categories") if isinstance(market_data.get("categories"), dict) else {}
    indices: List[Dict[str, Any]] = []
    for symbol in _GLOBAL_INDEX_SYMBOLS:
        raw = None
        for category in ("indices", "hk_asia"):
            bucket = categories.get(category)
            if isinstance(bucket, dict) and isinstance(bucket.get(symbol), dict):
                raw = bucket[symbol]
                if raw:
                    break
        if not raw:
            continue
        name = raw.get("name") or (
            market_router._DASHBOARD_SYMBOL_NAMES.get("indices", {}).get(symbol)
            or market_router._DASHBOARD_SYMBOL_NAMES.get("hk_asia", {}).get(symbol)
            or symbol
        )
        indices.append(
            {
                "symbol": symbol,
                "name": str(name),
                "price": _num(raw.get("price")),
                "change_pct": _num(raw.get("change_pct")),
            }
        )

    macro_fear = None
    try:
        fear_resp = market_events_router.query_macro_fear(history_days=2) or {}
        if fear_resp.get("success") and fear_resp.get("latest"):
            latest_fear = fear_resp.get("latest") or {}
            history = fear_resp.get("history") or []
            current_score = _num(latest_fear.get("fear_score"))
            prev_score = _num(history[-2].get("fear_score")) if len(history) >= 2 else None
            delta = (
                round(current_score - prev_score, 2)
                if current_score is not None and prev_score is not None
                else None
            )
            macro_fear = {
                "date": latest_fear.get("date"),
                "fear_score": current_score,
                "greed_score": _num(latest_fear.get("greed_score")),
                "mood": str(latest_fear.get("mood") or ""),
                "risk_transmission": str(latest_fear.get("risk_transmission") or ""),
                "signal_note": str(
                    latest_fear.get("signal_note")
                    or fear_resp.get("signal_note")
                    or "仅作环境背景，非买卖信号"
                ),
                "delta": delta,
            }
    except Exception as exc:  # noqa: BLE001
        log.warning("mobile macro fear lookup failed: %s", exc)

    def _long(key: str) -> str:
        return str(analysis.get(key) or "").strip()

    return {
        "analyzed_at": doc.get("analyzed_at"),
        "summary_line": summary.get("summary_line") or "",
        "signals": summary.get("signals") or [],
        "tone": summary.get("tone") or "中性",
        "risk_tag": summary.get("risk_tag") or "中性",
        "sentiment_score": _num(analysis.get("sentiment_score")),
        "sentiment_mood": str(analysis.get("sentiment_mood") or summary.get("tone") or ""),
        "international_shock_score": _num(analysis.get("international_shock_score")),
        "domestic_hedge_score": _num(analysis.get("domestic_hedge_score")),
        "net_impact_score": _num(analysis.get("net_impact_score")),
        "logic": _long("logic"),
        "foreign_impact": _long("foreign_impact"),
        "policy_hedge": _long("policy_hedge"),
        "net_impact": _long("net_impact"),
        "risk_factors": [str(item) for item in (analysis.get("risk_factors") or [])[:10]],
        "key_sectors": [str(item) for item in (analysis.get("key_sectors") or [])[:10]],
        "indices": indices,
        "macro_fear": macro_fear,
    }


def _global_brief(data: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not data:
        return None
    return {
        "analyzed_at": data.get("analyzed_at"),
        "summary_line": data.get("summary_line") or "",
        "tone": data.get("tone") or "中性",
        "risk_tag": data.get("risk_tag") or "中性",
        "net_impact_score": data.get("net_impact_score"),
        "indices": data.get("indices") or [],
        "macro_fear": data.get("macro_fear"),
    }


def _load_calendar_data() -> Dict[str, Any]:
    now = datetime.now(_SH_TZ)
    from_s = now.strftime("%Y%m%d")
    to_s = (now + timedelta(days=7)).strftime("%Y%m%d")
    response = market_events_router.query_market_events(
        from_date=from_s,
        to_date=to_s,
        min_importance=3,
        limit=60,
        compact=True,
    )
    events = response.get("events") or []
    return {
        "from": response.get("from") or from_s,
        "to": response.get("to") or to_s,
        "count": len(events),
        "items": events,
    }


def _calendar_brief(data: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not data:
        return None
    items = data.get("items") or []
    high = [item for item in items if _int(item.get("importance")) >= 4]
    chosen = high[:5] if high else items[:5]
    return {
        "from": data.get("from"),
        "to": data.get("to"),
        "count": data.get("count") or 0,
        "items": chosen,
    }


def _load_stats_data(
    days: int = 60, pe_index: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    payload = market_stats_router.build_market_stats_overview(
        days=days, pe_index=pe_index
    )
    pe = payload.get("pe") or {}
    margin = payload.get("margin") or {}
    pe_series = [
        {
            "trade_date": row.get("trade_date"),
            "pe_ttm": _num(row.get("pe_ttm")),
        }
        for row in (pe.get("series") or [])[-30:]
    ]
    margin_series = [
        {
            "trade_date": row.get("trade_date"),
            "rzrqye": _num(row.get("rzrqye")),
        }
        for row in (margin.get("series") or [])[-30:]
    ]
    return {
        "pe": {
            "index_code": pe.get("index_code"),
            "index_name": pe.get("index_name"),
            "available_indices": pe.get("available_indices") or [],
            "latest": pe.get("latest"),
            "series": pe_series,
        },
        "margin": {
            "latest": margin.get("latest"),
            "series": margin_series,
        },
    }


# ---------------------------------------------------------------------------
# Brief assembly
# ---------------------------------------------------------------------------


def _allowed_brief_sections(user: Dict[str, Any]) -> Dict[str, bool]:
    eff = effective_module_keys(user)
    return {
        "pulse": bool(
            {"spectrum", "realtime-spectrum", "limit-up-ladder", "market-intraday"} & eff
        ),
        "global": "global-market-brief" in eff,
        "insights": "market-insights" in eff,
        "ladder": "limit-up-ladder" in eff,
        "calendar": "market-events" in eff,
        "stats": "market-stats" in eff,
        "_spectrum": "spectrum" in eff,
        "_realtime": "realtime-spectrum" in eff,
        "_intraday": "market-intraday" in eff,
        "_ladder": "limit-up-ladder" in eff,
    }


def _pulse_has_data(pulse: Dict[str, Any]) -> bool:
    return any(
        value not in (None, "", [], {})
        for key, value in pulse.items()
        if key not in ("as_of", "date")
    )


def _cache_key(user: Dict[str, Any], allowed: Dict[str, bool]) -> str:
    uid = str(user.get("id") or user.get("username") or "")
    flags = ",".join(key for key in _SECTION_ORDER if allowed.get(key))
    return f"{uid}|{flags}"


def build_market_brief(user: Dict[str, Any]) -> Dict[str, Any]:
    allowed = _allowed_brief_sections(user)
    session = build_session_snapshot()
    now_iso = session["now"]
    errors: Dict[str, str] = {}

    spectrum_data = None
    realtime_data = None
    ladder_data = None
    intraday_data = None

    pulse: Dict[str, Any] = {}
    pulse_errors: List[str] = []
    if allowed["pulse"]:
        if allowed["_spectrum"]:
            spectrum_data, err = _safe_call(_load_spectrum_data, "spectrum")
            if err:
                pulse_errors.append(err)
            if spectrum_data:
                latest = spectrum_data.get("latest") or {}
                pulse.update(
                    {
                        "spectrum_date": spectrum_data.get("trade_date"),
                        "market_state": latest.get("market_state"),
                        "yang_ma5": latest.get("yang_ma5"),
                        "yang_ma5_delta_pp": latest.get("yang_ma5_delta_pp"),
                        "yang_ma30": latest.get("yang_ma30"),
                        "percentile_60d": latest.get("percentile_60d"),
                        "spectrum_series": [
                            {"trade_date": row["trade_date"], "yang": row["yang"]}
                            for row in (spectrum_data.get("series") or [])[-60:]
                        ],
                        "up": latest.get("up"),
                        "down": latest.get("down"),
                        "flat": latest.get("flat"),
                        "limit_up": latest.get("limit_up"),
                        "limit_down": latest.get("limit_down"),
                    }
                )
        if allowed["_ladder"]:
            ladder_data, err = _safe_call(_load_ladder_data, "ladder")
            if err:
                pulse_errors.append(err)
            if ladder_data and allowed["ladder"]:
                pass
            if ladder_data:
                indicators = ladder_data.get("indicators") or {}
                narrative = ladder_data.get("narrative") or {}
                pulse.update(
                    {
                        "ladder_date": ladder_data.get("date"),
                        "sentiment_score": indicators.get("sentiment_score"),
                        "sentiment_level": indicators.get("sentiment_level"),
                        "max_streak": indicators.get("max_streak"),
                        "high_tier_count": indicators.get("high_tier_count"),
                        "promotion_rate": indicators.get("promotion_rate"),
                        "tier_counts": ladder_data.get("tier_counts") or {},
                        "mainlines": ladder_data.get("mainlines") or [],
                        "hot_sectors": ladder_data.get("hot_sectors") or [],
                        "broken_count": ladder_data.get("broken_count"),
                        "narrative_headline": narrative.get("headline") or "",
                    }
                )
                if pulse.get("limit_up") in (None, 0):
                    pulse["limit_up"] = indicators.get("total_limit_up")
                if pulse.get("limit_down") in (None, 0):
                    pulse["limit_down"] = indicators.get("total_limit_down")
        if allowed["_intraday"]:
            intraday_data, err = _safe_call(_load_intraday_compact, "intraday")
            if err:
                pulse_errors.append(err)
            if intraday_data:
                summary = intraday_data.get("summary") or {}
                pulse.update(
                    {
                        "intraday_as_of": intraday_data.get("as_of"),
                        "intraday_score": summary.get("market_score"),
                        "intraday_top3": (summary.get("top") or [])[:3],
                        "intraday_bottom3": (summary.get("bottom") or [])[:3],
                        "weak_to_strong": (summary.get("weak_to_strong") or [])[:5],
                        "strong_to_weak": (summary.get("strong_to_weak") or [])[:5],
                    }
                )
        if allowed["_realtime"]:
            td = (spectrum_data or {}).get("trade_date") or session.get("trade_date")
            realtime_data, err = _safe_call(
                lambda: _load_realtime_spectrum(td), "realtime-spectrum"
            )
            if err:
                pulse_errors.append(err)
            if realtime_data:
                latest_rt = realtime_data.get("latest") or {}
                pulse.update(
                    {
                        "realtime_as_of": latest_rt.get("time"),
                        "realtime_yang_ma5": _num(latest_rt.get("yang_spectrum")),
                        "realtime_delta_pp": latest_rt.get("delta_pp"),
                    }
                )
        if pulse_errors:
            errors["pulse"] = (
                "部分数据暂不可用" if _pulse_has_data(pulse) else pulse_errors[0]
            )
        if not _pulse_has_data(pulse):
            pulse = None
    else:
        pulse = None

    section_global = None
    if allowed["global"]:
        global_data, err = _safe_call(_load_global_data, "global")
        if err:
            errors["global"] = err
        section_global = _global_brief(global_data)

    section_insights = None
    if allowed["insights"]:
        td = (spectrum_data or {}).get("trade_date") or session.get("trade_date")
        uid = str(user.get("id") or "")
        insights_data, err = _safe_call(
            lambda: _load_insights_data(trade_date=td, user_id=uid), "insights"
        )
        if err:
            errors["insights"] = err
        section_insights = insights_data

    section_ladder = None
    if allowed["ladder"]:
        if ladder_data is None and allowed["_ladder"]:
            ladder_data, err = _safe_call(_load_ladder_data, "ladder")
            if err:
                errors["ladder"] = err
        section_ladder = _ladder_brief(ladder_data)

    section_calendar = None
    if allowed["calendar"]:
        calendar_data, err = _safe_call(_load_calendar_data, "calendar")
        if err:
            errors["calendar"] = err
        section_calendar = _calendar_brief(calendar_data)

    section_stats = None
    if allowed["stats"]:
        stats_data, err = _safe_call(_load_stats_data, "stats")
        if err:
            errors["stats"] = err
        section_stats = stats_data

    modules = [key for key in _SECTION_ORDER if allowed.get(key)]
    payload: Dict[str, Any] = {
        "success": True,
        "as_of": now_iso,
        "session": session,
        "modules": modules,
    }
    if allowed["pulse"]:
        payload["pulse"] = pulse
    if allowed["global"]:
        payload["global"] = section_global
    if allowed["insights"]:
        payload["insights"] = section_insights
    if allowed["ladder"]:
        payload["ladder"] = section_ladder
    if allowed["calendar"]:
        payload["calendar"] = section_calendar
    if allowed["stats"]:
        payload["stats"] = section_stats
    if errors:
        payload["errors"] = errors
    return payload


def get_market_brief_cached(user: Dict[str, Any]) -> Dict[str, Any]:
    allowed = _allowed_brief_sections(user)
    key = _cache_key(user, allowed)
    now = time.monotonic()
    hit = _BRIEF_CACHE.get(key)
    if hit and now - hit[0] < BRIEF_CACHE_TTL_SECONDS:
        return copy.deepcopy(hit[1])
    payload = build_market_brief(user)
    _BRIEF_CACHE[key] = (now, payload)
    return copy.deepcopy(payload)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.get("/market-brief", summary="今日速览聚合（按模块权限裁剪）")
def get_market_brief(
    current_user: dict = Depends(get_current_active_user),
) -> Dict[str, Any]:
    return get_market_brief_cached(current_user)


@router.get("/market-emotion", summary="情绪与梯队分段数据")
def get_market_emotion(
    section: str = Query("spectrum", pattern="^(spectrum|intraday|ladder)$"),
    current_user: dict = Depends(get_current_active_user),
) -> Dict[str, Any]:
    effective = effective_module_keys(current_user)
    errors: Dict[str, str] = {}
    response: Dict[str, Any] = {
        "success": True,
        "section": section,
        "session": build_session_snapshot(),
    }

    if section == "spectrum":
        can_daily = "spectrum" in effective
        can_realtime = "realtime-spectrum" in effective
        if not can_daily and not can_realtime:
            require_module(current_user, "spectrum")
        daily_data = None
        if can_daily:
            daily_data, err = _safe_call(_load_spectrum_data, "spectrum")
            if err:
                errors["spectrum"] = err
        realtime = None
        if can_realtime:
            td = (daily_data or {}).get("trade_date") or build_session_snapshot().get(
                "trade_date"
            )
            realtime, err = _safe_call(lambda: _load_realtime_spectrum(td), "realtime")
            if err:
                errors["realtime"] = err
        response["spectrum"] = daily_data
        response["realtime"] = realtime
    elif section == "intraday":
        require_module(current_user, "market-intraday")
        data, err = _safe_call(_load_intraday_compact, "intraday")
        if err:
            errors["intraday"] = err
        response["intraday"] = data
    else:
        require_module(current_user, "limit-up-ladder")
        data, err = _safe_call(_load_ladder_data, "ladder")
        if err:
            errors["ladder"] = err
        response["ladder"] = data

    if errors:
        response["errors"] = errors
    return response


@router.get("/market-macro", summary="宏观与日历分段数据")
def get_market_macro(
    section: str = Query("global", pattern="^(global|calendar|stats)$"),
    pe_index: Optional[str] = Query(None, description="市场统计 PE 指数代码"),
    current_user: dict = Depends(get_current_active_user),
) -> Dict[str, Any]:
    errors: Dict[str, str] = {}
    response: Dict[str, Any] = {
        "success": True,
        "section": section,
        "session": build_session_snapshot(),
    }

    if section == "global":
        require_module(current_user, "global-market-brief")
        data, err = _safe_call(_load_global_data, "global")
        if err:
            errors["global"] = err
        response["global"] = data
    elif section == "calendar":
        require_module(current_user, "market-events")
        data, err = _safe_call(_load_calendar_data, "calendar")
        if err:
            errors["calendar"] = err
        response["calendar"] = data
    else:
        require_module(current_user, "market-stats")
        data, err = _safe_call(
            lambda: _load_stats_data(days=60, pe_index=pe_index), "stats"
        )
        if err:
            errors["stats"] = err
        response["stats"] = data

    if errors:
        response["errors"] = errors
    return response


__all__ = [
    "router",
    "build_market_brief",
    "build_session_snapshot",
    "get_market_brief_cached",
]
