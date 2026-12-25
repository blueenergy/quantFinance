"""
Market events calendar API — read scheduled macro/corporate events from quant_data.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
import re
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from zoneinfo import ZoneInfo

from auth import get_current_active_user, get_current_user
from db import db, get_data_db
from services.analysis_tasks import build_task_doc
from services.module_registry import require_module

router = APIRouter(prefix="/market", tags=["market-events"])

_SH_TZ = ZoneInfo("Asia/Shanghai")

# Mirrors quant_data_engine.market_events.normalizer — the API does not depend
# on the engine package, so the two rules are kept in sync by hand.
_PLACEHOLDER_RE = re.compile(r"[（(]\s*(?:预计|拟于|拟定|拟于|暂定|待定|初步|预计于)[^）)]*[）)]")
_SYNTHETIC_TIMES = {"00:00", "12:02"}


def _is_placeholder(title: Any) -> bool:
    return bool(_PLACEHOLDER_RE.search(str(title or "")))


def _has_synthetic_time(value: Any) -> bool:
    if not isinstance(value, datetime):
        return False
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(_SH_TZ).strftime("%H:%M") in _SYNTHETIC_TIMES


class EnqueueBriefsRequest(BaseModel):
    min_importance: int = Field(4, ge=1, le=4)
    limit: int = Field(20, ge=1, le=100)


def _dt_to_utc_iso(value: Any) -> Any:
    """Serialize datetimes as UTC ISO-8601 with offset (naive Mongo dates are UTC)."""
    if not hasattr(value, "isoformat"):
        return value
    if isinstance(value, datetime) and value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def _serialize_event(doc: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(doc)
    out["id"] = str(doc.get("_id", ""))
    out.pop("_id", None)
    out["event_time"] = _dt_to_utc_iso(doc.get("event_time"))
    for src in out.get("sources") or []:
        if isinstance(src, dict) and "seen_at" in src:
            src["seen_at"] = _dt_to_utc_iso(src.get("seen_at"))
    for field in ("fetched_at", "updated_at"):
        if field in out:
            out[field] = _dt_to_utc_iso(out.get(field))
    brief = out.get("llm_brief")
    if isinstance(brief, dict) and "updated_at" in brief:
        brief["updated_at"] = _dt_to_utc_iso(brief.get("updated_at"))
    brief_post = out.get("llm_brief_post")
    if isinstance(brief_post, dict) and "updated_at" in brief_post:
        brief_post["updated_at"] = _dt_to_utc_iso(brief_post.get("updated_at"))
    for variant in out.get("variants") or []:
        if isinstance(variant, dict) and "event_time" in variant:
            variant["event_time"] = _dt_to_utc_iso(variant.get("event_time"))
    # Derived live rather than read from the document: rows written before the
    # flags existed have no is_placeholder / time_is_default field, and the
    # dashboard needs the answer for every row it renders.
    out["is_placeholder"] = bool(doc.get("is_placeholder")) or _is_placeholder(doc.get("title"))
    out["time_is_default"] = bool(doc.get("time_is_default")) or _has_synthetic_time(
        doc.get("event_time")
    )
    return out


_COMPACT_EVENT_PROJECTION = {
    "_id": 1,
    "title": 1,
    "importance": 1,
    "region": 1,
    "category": 1,
    "event_time": 1,
    "status": 1,
    "metric_code": 1,
    "metrics": 1,
    "symbol": 1,
    "llm_brief": 1,
    "llm_brief_post": 1,
}


def _event_brief_text(doc: Dict[str, Any]) -> Optional[str]:
    for key in ("llm_brief", "llm_brief_post"):
        raw = doc.get(key)
        text = ""
        if isinstance(raw, str):
            text = raw.strip()
        elif isinstance(raw, dict):
            text = str(
                raw.get("summary")
                or raw.get("text")
                or raw.get("brief")
                or raw.get("content")
                or ""
            ).strip()
        if text:
            return text[:180] if len(text) > 180 else text
    return None


def _compact_event(doc: Dict[str, Any]) -> Dict[str, Any]:
    out = _serialize_event(doc)
    item = {
        "id": out.get("id"),
        "title": out.get("title"),
        "importance": out.get("importance"),
        "region": out.get("region"),
        "category": out.get("category"),
        "event_time": out.get("event_time"),
        "status": out.get("status"),
        "metric_code": out.get("metric_code"),
        "metrics": out.get("metrics") or {},
        "symbol": out.get("symbol"),
        "is_placeholder": out.get("is_placeholder"),
        "time_is_default": out.get("time_is_default"),
    }
    brief = _event_brief_text(doc)
    if brief:
        item["brief"] = brief
    return item


def _default_from_to() -> tuple[str, str]:
    now = datetime.now(_SH_TZ)
    start = now.strftime("%Y%m%d")
    end = (now + timedelta(days=14)).strftime("%Y%m%d")
    return start, end


def _parse_yyyymmdd(value: str, end_of_day: bool = False) -> datetime:
    s = "".join(c for c in str(value) if c.isdigit())[:8]
    dt = datetime.strptime(s, "%Y%m%d").replace(tzinfo=_SH_TZ)
    if end_of_day:
        dt = dt.replace(hour=23, minute=59, second=59)
    return dt.astimezone(timezone.utc)


@router.get("/events")
async def list_market_events(
    from_date: Optional[str] = Query(None, alias="from"),
    to_date: Optional[str] = Query(None, alias="to"),
    region: Optional[str] = Query(None),
    min_importance: int = Query(3, ge=1, le=4),
    category: Optional[str] = Query(None),
    symbol: Optional[str] = Query(None),
    include_cancelled: bool = Query(False),
    limit: int = Query(500, ge=1, le=2000),
    compact: bool = Query(False, description="精简模式：仅保留展示字段"),
    current_user: dict = Depends(get_current_active_user),
) -> Dict[str, Any]:
    require_module(current_user, "market-events")
    return query_market_events(
        from_date=from_date,
        to_date=to_date,
        region=region,
        min_importance=min_importance,
        category=category,
        symbol=symbol,
        include_cancelled=include_cancelled,
        limit=limit,
        compact=compact,
    )


def query_market_events(
    *,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    region: Optional[str] = None,
    min_importance: int = 3,
    category: Optional[str] = None,
    symbol: Optional[str] = None,
    include_cancelled: bool = False,
    limit: int = 500,
    compact: bool = False,
) -> Dict[str, Any]:
    default_from, default_to = _default_from_to()
    from_s = from_date or default_from
    to_s = to_date or default_to

    query: Dict[str, Any] = {
        "event_time": {
            "$gte": _parse_yyyymmdd(from_s),
            "$lte": _parse_yyyymmdd(to_s, end_of_day=True),
        },
        "importance": {"$gte": min_importance},
    }
    if not include_cancelled:
        # Retired rows (orphan sweep / manual curation) would otherwise keep
        # occupying a ★4 slot in the calendar.
        query["status"] = {"$ne": "cancelled"}
    if region:
        query["region"] = region.upper()
    if category:
        query["category"] = category
    if symbol:
        query["symbol"] = symbol.upper()

    col = get_data_db()["market_events"]
    if compact:
        cursor = col.find(query, _COMPACT_EVENT_PROJECTION).sort("event_time", 1).limit(limit)
        events = [_compact_event(doc) for doc in cursor]
    else:
        cursor = col.find(query).sort("event_time", 1).limit(limit)
        events = [_serialize_event(doc) for doc in cursor]
    return {
        "from": from_s,
        "to": to_s,
        "count": len(events),
        "events": events,
    }


def _outcome_sample(doc: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "identity_key": doc.get("identity_key"),
        "title": doc.get("title"),
        "event_time": _dt_to_utc_iso(doc.get("event_time")),
        "category": doc.get("category"),
        "importance": doc.get("importance"),
        "metric_code": doc.get("metric_code"),
        "outcome_match_status": doc.get("outcome_match_status"),
        "outcome_attempt_count": doc.get("outcome_attempt_count"),
        "outcome_titles": [
            item.get("title")
            for item in (doc.get("outcome_news") or [])[:3]
            if isinstance(item, dict) and item.get("title")
        ],
    }


def query_market_event_outcome_audit(
    *,
    days: int = 1,
    event_window_days: int = 3,
    sample_limit: int = 5,
) -> Dict[str, Any]:
    """Read-only coverage audit for event outcome news."""
    now = datetime.now(timezone.utc)
    news_cutoff = now - timedelta(days=days)
    event_cutoff = now - timedelta(days=event_window_days)
    data_db = get_data_db()

    news_col = data_db["news_articles"]
    news_total = news_col.count_documents({})
    news_recent = news_col.count_documents({"published_at": {"$gte": news_cutoff}})
    sources = sorted(news_col.distinct("source"), key=lambda source: str(source or ""))
    by_source = {
        (source or "(empty)"): {
            "total": news_col.count_documents({"source": source}),
            "recent": news_col.count_documents(
                {"source": source, "published_at": {"$gte": news_cutoff}}
            ),
        }
        for source in sources
    }
    oldest = news_col.find_one({}, sort=[("published_at", 1)])
    newest = news_col.find_one({}, sort=[("published_at", -1)])

    events = list(
        data_db["market_events"]
        .find({"event_time": {"$gte": event_cutoff}})
        .sort("event_time", 1)
        .limit(2000)
    )
    by_status = Counter(event.get("status") or "unknown" for event in events)
    by_category = Counter(event.get("category") or "unknown" for event in events)
    by_importance = Counter(str(event.get("importance") or "unknown") for event in events)
    by_outcome_status = Counter(
        event.get("outcome_match_status") or "untouched" for event in events
    )
    past_events = [
        event for event in events if (event.get("status") or "") == "happened"
    ]
    no_match_samples = [
        _outcome_sample(event)
        for event in reversed(past_events)
        if event.get("outcome_match_status") == "no_match"
    ][:sample_limit]
    matched_samples = [
        _outcome_sample(event)
        for event in reversed(past_events)
        if event.get("outcome_news")
    ][:sample_limit]

    return {
        "generated_at": _dt_to_utc_iso(now),
        "window": {
            "news_days": days,
            "event_days": event_window_days,
            "news_cutoff": _dt_to_utc_iso(news_cutoff),
            "event_cutoff": _dt_to_utc_iso(event_cutoff),
        },
        "news_articles": {
            "total": news_total,
            "recent": news_recent,
            "oldest_published_at": _dt_to_utc_iso((oldest or {}).get("published_at")),
            "newest_published_at": _dt_to_utc_iso((newest or {}).get("published_at")),
            "by_source": by_source,
        },
        "market_events": {
            "total": len(events),
            "by_status": dict(by_status),
            "by_category": dict(by_category),
            "by_importance": dict(by_importance),
            "by_outcome_status": dict(by_outcome_status),
            "no_match_samples": no_match_samples,
            "matched_samples": matched_samples,
        },
    }


@router.get("/events/outcome-audit")
async def market_event_outcome_audit(
    days: int = Query(1, ge=1, le=30),
    event_window_days: int = Query(3, ge=1, le=14),
    sample_limit: int = Query(5, ge=1, le=20),
) -> Dict[str, Any]:
    return query_market_event_outcome_audit(
        days=days,
        event_window_days=event_window_days,
        sample_limit=sample_limit,
    )


@router.get("/events/status")
async def market_events_status(
    current_user: dict = Depends(get_current_active_user),
) -> Dict[str, Any]:
    require_module(current_user, "market-events")
    latest = db["job_status"].find_one(
        {"job_type": "market_events"},
        sort=[("updated_at", -1)],
    )
    col = get_data_db()["market_events"]
    upcoming = col.count_documents(
        {
            "event_time": {"$gte": datetime.now(timezone.utc)},
            "importance": {"$gte": 3},
        }
    )
    newest = col.find_one({}, sort=[("updated_at", -1)])
    return {
        "job_status": {
            "status": (latest or {}).get("status"),
            "updated_at": (latest or {}).get("updated_at"),
            "records_changed": (latest or {}).get("records_changed"),
            "error": (latest or {}).get("error"),
        },
        "upcoming_high_importance": upcoming,
        "latest_event_update": (newest or {}).get("updated_at"),
    }


@router.post("/events/enqueue-briefs")
async def enqueue_market_event_briefs(
    body: EnqueueBriefsRequest,
    current_user: dict = Depends(get_current_user),
) -> Dict[str, Any]:
    """Enqueue a batch LLM brief job for high-importance upcoming events."""
    analysis_tasks = db["analysis_tasks"]
    task_doc = build_task_doc(
        current_user=current_user,
        task_type="market_events_brief",
        priority=10,
        params={
            "min_importance": body.min_importance,
            "limit": body.limit,
        },
        source="market_events_calendar",
    )
    task_doc["idempotency_key"] = f"market_events_brief:{datetime.now(timezone.utc).strftime('%Y%m%d')}"
    existing = analysis_tasks.find_one(
        {"idempotency_key": task_doc["idempotency_key"], "status": {"$in": ["pending", "processing"]}}
    )
    if existing:
        return {"task_id": str(existing["_id"]), "status": existing.get("status"), "reused": True}
    result = analysis_tasks.insert_one(task_doc)
    return {"task_id": str(result.inserted_id), "status": "pending", "reused": False}


# ---------------------------------------------------------------------------
# Corporate announcement events (quant_data.corporate_announcements)
# ---------------------------------------------------------------------------


def _serialize_corporate(doc: Dict[str, Any]) -> Dict[str, Any]:
    out = {k: v for k, v in doc.items() if k != "_id"}
    out["id"] = str(doc.get("_id", ""))
    for field in ("fetched_at", "updated_at", "alerted_at"):
        if field in out:
            out[field] = _dt_to_utc_iso(out.get(field))
    return out


def _attach_pdf_evidence(docs: List[Dict[str, Any]]) -> None:
    """Attach CNINFO PDF/detail links to Eastmoney event rows.

    Read-time lookup only: ``corporate_announcements`` stays the event layer,
    ``announcements`` stays the official raw layer.  Match on
    ``(ts_code, ann_date, title_norm)`` first, then ``(ts_code, title_norm)``.
    """
    codes = {d.get("ts_code") for d in docs if d.get("ts_code")}
    dates = {d.get("ann_date") for d in docs if d.get("ann_date")}
    if not codes or not dates:
        return
    try:
        raw_docs = list(
            get_data_db()["announcements"].find(
                {"ts_code": {"$in": list(codes)}, "ann_date": {"$in": list(dates)}},
                {"_id": 0, "ts_code": 1, "ann_date": 1, "title_norm": 1,
                 "url": 1, "detail_url": 1},
            )
        )
    except Exception:
        return

    exact: Dict[tuple, Dict[str, Any]] = {}
    loose: Dict[tuple, Dict[str, Any]] = {}
    for row in raw_docs:
        title_norm = str(row.get("title_norm") or "")
        if not title_norm:
            continue
        exact[(row.get("ts_code"), row.get("ann_date"), title_norm)] = row
        loose.setdefault((row.get("ts_code"), title_norm), row)

    for doc in docs:
        if doc.get("pdf_url"):
            continue
        title_norm = str(doc.get("title_norm") or "")
        if not title_norm:
            continue
        hit = exact.get((doc.get("ts_code"), doc.get("ann_date"), title_norm))
        if not hit:
            hit = loose.get((doc.get("ts_code"), title_norm))
        if hit:
            doc["pdf_url"] = str(hit.get("url") or "")
            doc["pdf_detail_url"] = str(hit.get("detail_url") or "")
            doc["pdf_source"] = "cninfo"


def query_corporate_events(
    *,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    event_type: Optional[str] = None,
    min_importance: int = 2,
    symbol: Optional[str] = None,
    q: Optional[str] = None,
    include_other: bool = False,
    limit: int = 500,
) -> Dict[str, Any]:
    now_sh = datetime.now(_SH_TZ)
    default_to = now_sh.strftime("%Y%m%d")
    default_from = (now_sh - timedelta(days=7)).strftime("%Y%m%d")
    from_s = "".join(c for c in str(from_date or default_from) if c.isdigit())[:8]
    to_s = "".join(c for c in str(to_date or default_to) if c.isdigit())[:8]

    query: Dict[str, Any] = {
        "ann_date": {"$gte": from_s, "$lte": to_s},
        "importance": {"$gte": min_importance},
    }
    if event_type:
        types = [t.strip() for t in str(event_type).split(",") if t.strip()]
        if types:
            query["event_type"] = {"$in": types}
    elif not include_other:
        query["event_type"] = {"$ne": "other"}
    if symbol:
        sym = str(symbol).strip().upper()
        if "." in sym:
            query["ts_code"] = sym
        else:
            query["symbol"] = "".join(c for c in sym if c.isdigit()).zfill(6)[-6:]
    if q:
        term = str(q).strip()
        if term:
            digits = "".join(ch for ch in term if ch.isdigit())
            clauses: List[Dict[str, Any]] = []
            if len(digits) == 6 and digits == term:
                clauses.append({"symbol": digits})
                clauses.append({"ts_code": {"$regex": f"^{digits}"}})
            else:
                pattern = re.escape(term)
                clauses.append({"name": {"$regex": pattern, "$options": "i"}})
                clauses.append({"title": {"$regex": pattern, "$options": "i"}})
            query["$or"] = clauses

    col = get_data_db()["corporate_announcements"]
    cursor = (
        col.find(query)
        .sort([("ann_date", -1), ("importance", -1), ("_id", -1)])
        .limit(limit)
    )
    docs = list(cursor)
    _attach_pdf_evidence(docs)
    events = [_serialize_corporate(doc) for doc in docs]
    return {
        "from": from_s,
        "to": to_s,
        "count": len(events),
        "events": events,
    }


@router.get("/corporate-events")
async def list_corporate_events(
    from_date: Optional[str] = Query(None, alias="from"),
    to_date: Optional[str] = Query(None, alias="to"),
    event_type: Optional[str] = Query(None, description="逗号分隔，如 restructuring,buyback"),
    min_importance: int = Query(2, ge=1, le=4),
    symbol: Optional[str] = Query(None),
    q: Optional[str] = Query(None, description="代码或名称/标题关键词"),
    include_other: bool = Query(False),
    limit: int = Query(500, ge=1, le=2000),
) -> Dict[str, Any]:
    return query_corporate_events(
        from_date=from_date,
        to_date=to_date,
        event_type=event_type,
        min_importance=min_importance,
        symbol=symbol,
        q=q,
        include_other=include_other,
        limit=limit,
    )


# ---------------------------------------------------------------------------
# Macro fear/greed composite (quant_data.macro_fear_index_daily)
# ---------------------------------------------------------------------------


@router.get("/macro-fear")
async def get_macro_fear(
    history_days: int = Query(60, ge=1, le=252),
    current_user: dict = Depends(get_current_active_user),
) -> Dict[str, Any]:
    require_module(current_user, "global-market-brief")
    return query_macro_fear(history_days=history_days)


def query_macro_fear(*, history_days: int = 60) -> Dict[str, Any]:
    col = get_data_db()["macro_fear_index_daily"]
    latest = col.find_one(sort=[("date", -1)])
    if not latest:
        return {
            "success": False,
            "error": "暂无宏观恐慌指数数据（data engine 尚未运行 run_macro_fear_index）",
        }
    history = list(
        col.find(
            {},
            {"_id": 0, "date": 1, "fear_score": 1, "greed_score": 1, "mood": 1},
        )
        .sort("date", -1)
        .limit(history_days)
    )
    history.reverse()
    return {
        "success": True,
        "latest": _serialize_corporate(latest),
        "history": history,
        "signal_note": latest.get("signal_note") or "仅作环境背景，非买卖信号",
    }

