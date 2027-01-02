"""Forward-return expectancy for Fire Eye (火眼金睛) events.

The post-market review validates whether the breadth mechanism persisted; this
module measures what a trader actually cares about: if the event were acted on
at the next open, what was the subsequent relative return, and how reliable has
that been historically.

Pipeline:
1. ``build_event_returns`` turns deduplicated event episodes into forward
   returns (next trading-day open -> 1/3/5-day close) relative to the
   cross-sectional mean of same-level Shenwan indices.
2. ``rebuild_expectancy`` aggregates those returns by ``event_type`` and
   ``event_type x level`` and stores a shrunk 1-day expectancy score plus a
   direction label (opportunity / risk / neutral).
3. ``get_expectancy_context`` / ``expectancy_for_event`` are used by the focus
   ranking.
"""
from __future__ import annotations

import math
import statistics
import time
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from pymongo import ASCENDING

from db import get_data_db, get_db_collections

EXPECTANCY_HORIZONS: Tuple[int, ...] = (1, 3, 5)
EXPECTANCY_PRIMARY_HORIZON = 1
EXPECTANCY_SHRINK_K = 50.0
EXPECTANCY_MIN_SAMPLES = 30
EXPECTANCY_OPPORTUNITY_THRESHOLD = 0.001
EXPECTANCY_RISK_THRESHOLD = -0.0005
EXPECTANCY_RISK_3D_MEAN = -0.003
EXPECTANCY_RISK_3D_T = -2.0

RETURNS_COLLECTION = "market_insight_event_returns"
EXPECTANCY_COLLECTION = "market_insight_expectancy"


def _compact_date(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    text = str(value).strip().replace("-", "")
    if len(text) != 8 or not text.isdigit():
        raise ValueError(f"invalid date: {value!r}")
    return text


def _load_sw_data(start_date: str) -> Tuple[List[str], Dict[str, Dict[str, Tuple[float, float]]], Dict[str, str]]:
    data_db = get_data_db()
    sw_daily = data_db.get("sw_daily")
    sw_classify = data_db.get("sw_index_classify")
    if sw_daily is None:
        return [], {}, {}
    bars: Dict[str, Dict[str, Tuple[float, float]]] = defaultdict(dict)
    dates = set()
    cursor = sw_daily.find(
        {"trade_date": {"$gte": start_date}},
        {"_id": 0, "ts_code": 1, "trade_date": 1, "open": 1, "close": 1},
    )
    for row in cursor:
        code = str(row.get("ts_code") or "")
        trade_date = str(row.get("trade_date") or "")
        open_price = row.get("open")
        close_price = row.get("close")
        if not code or not trade_date or open_price is None or close_price is None:
            continue
        bars[code][trade_date] = (float(open_price), float(close_price))
        dates.add(trade_date)
    level_by_code: Dict[str, str] = {}
    if sw_classify is not None:
        for row in sw_classify.find({}, {"_id": 0, "index_code": 1, "level": 1}):
            code = str(row.get("index_code") or "")
            level = str(row.get("level") or "")
            if code and level:
                level_by_code[code] = level
    return sorted(dates), bars, level_by_code


def _build_benchmarks(
    calendar: Sequence[str],
    bars: Dict[str, Dict[str, Tuple[float, float]]],
    level_by_code: Dict[str, str],
    horizons: Sequence[int],
) -> Dict[Tuple[str, str, int], float]:
    """Mean forward return of all same-level SW indices, keyed by (level, entry_date, horizon)."""
    sums: Dict[Tuple[str, str, int], List[float]] = defaultdict(lambda: [0.0, 0.0])
    for code, by_date in bars.items():
        level = level_by_code.get(code)
        if level not in ("L2", "L3"):
            continue
        for index, entry_date in enumerate(calendar):
            entry_bar = by_date.get(entry_date)
            if not entry_bar or not entry_bar[0]:
                continue
            entry_open = entry_bar[0]
            for horizon in horizons:
                exit_index = index + horizon - 1
                if exit_index >= len(calendar):
                    continue
                exit_bar = by_date.get(calendar[exit_index])
                if not exit_bar or exit_bar[1] is None:
                    continue
                bucket = sums[(level, entry_date, horizon)]
                bucket[0] += exit_bar[1] / entry_open - 1.0
                bucket[1] += 1.0
    return {
        key: total / count
        for key, (total, count) in sums.items()
        if count > 0
    }


def _load_event_episodes(start_date: str, end_date: str) -> List[Dict[str, Any]]:
    events = get_db_collections()["market_insight_events"]
    rows = list(
        events.find(
            {
                "trade_date": {"$gte": start_date, "$lte": end_date},
                "subject_type": "sector",
                "level": {"$in": ["L2", "L3"]},
            },
            {
                "_id": 0,
                "trade_date": 1,
                "snapshot_time": 1,
                "event_type": 1,
                "level": 1,
                "subject_code": 1,
                "subject_name": 1,
                "severity": 1,
                "confidence": 1,
            },
        )
    )
    rows.sort(
        key=lambda row: (
            str(row.get("trade_date") or ""),
            str(row.get("snapshot_time") or ""),
            -(float(row.get("confidence") or 0.0)),
        )
    )
    episodes: List[Dict[str, Any]] = []
    seen = set()
    for row in rows:
        key = (
            str(row.get("trade_date") or ""),
            str(row.get("event_type") or ""),
            str(row.get("subject_code") or ""),
        )
        if key in seen:
            continue
        seen.add(key)
        episodes.append(row)
    return episodes


def _compute_return_docs(
    episodes: Sequence[Dict[str, Any]],
    calendar: Sequence[str],
    bars: Dict[str, Dict[str, Tuple[float, float]]],
    benchmarks: Dict[Tuple[str, str, int], float],
    horizons: Sequence[int],
) -> List[Dict[str, Any]]:
    date_index = {date: index for index, date in enumerate(calendar)}
    now = time.time()
    docs: List[Dict[str, Any]] = []
    for event in episodes:
        trade_date = str(event.get("trade_date") or "")
        level = str(event.get("level") or "")
        code = str(event.get("subject_code") or "")
        index = date_index.get(trade_date)
        if index is None or index + 1 >= len(calendar):
            continue
        entry_date = calendar[index + 1]
        code_bars = bars.get(code)
        if not code_bars:
            continue
        entry_bar = code_bars.get(entry_date)
        if not entry_bar or not entry_bar[0]:
            continue
        entry_open = entry_bar[0]
        doc: Dict[str, Any] = {
            "trade_date": trade_date,
            "snapshot_time": event.get("snapshot_time"),
            "event_type": event.get("event_type"),
            "level": level,
            "subject_code": code,
            "subject_name": event.get("subject_name"),
            "severity": event.get("severity"),
            "confidence": event.get("confidence"),
            "entry_date": entry_date,
            "entry_open": entry_open,
            "computed_at": now,
        }
        for horizon in horizons:
            exit_index = index + horizon
            exit_date = calendar[exit_index] if exit_index < len(calendar) else None
            ret = None
            benchmark = None
            rel_ret = None
            if exit_date and exit_date in code_bars:
                exit_close = code_bars[exit_date][1]
                if exit_close is not None:
                    ret = exit_close / entry_open - 1.0
                    benchmark = benchmarks.get((level, entry_date, horizon))
                    if benchmark is not None:
                        rel_ret = ret - benchmark
            doc[f"exit_date_{horizon}d"] = exit_date
            doc[f"ret_{horizon}d"] = ret
            doc[f"benchmark_{horizon}d"] = benchmark
            doc[f"rel_ret_{horizon}d"] = rel_ret
        docs.append(doc)
    return docs


def build_event_returns(
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    *,
    apply: bool = True,
    horizons: Sequence[int] = EXPECTANCY_HORIZONS,
) -> Dict[str, Any]:
    events_coll = get_db_collections()["market_insight_events"]
    if not start_date:
        first = events_coll.find_one({}, {"trade_date": 1}, sort=[("trade_date", ASCENDING)])
        start_date = (first or {}).get("trade_date")
    if not end_date:
        last = events_coll.find_one({}, {"trade_date": 1}, sort=[("trade_date", -1)])
        end_date = (last or {}).get("trade_date")
    start_date = _compact_date(start_date)
    end_date = _compact_date(end_date)
    if not start_date or not end_date:
        return {"success": True, "episodes": 0, "computed": 0, "written": 0}

    episodes = _load_event_episodes(start_date, end_date)
    calendar, bars, level_by_code = _load_sw_data(start_date)
    benchmarks = _build_benchmarks(calendar, bars, level_by_code, horizons)
    docs = _compute_return_docs(episodes, calendar, bars, benchmarks, horizons)

    written = 0
    if apply:
        coll = get_db_collections()[RETURNS_COLLECTION]
        # Bulk upsert when the real driver is available; tests use a simple fake.
        if hasattr(coll, "bulk_write"):
            from pymongo import UpdateOne

            operations = [
                UpdateOne(
                    {
                        "trade_date": doc["trade_date"],
                        "event_type": doc["event_type"],
                        "subject_code": doc["subject_code"],
                    },
                    {"$set": doc},
                    upsert=True,
                )
                for doc in docs
            ]
            if operations:
                coll.bulk_write(operations, ordered=False)
        else:
            for doc in docs:
                coll.update_one(
                    {
                        "trade_date": doc["trade_date"],
                        "event_type": doc["event_type"],
                        "subject_code": doc["subject_code"],
                    },
                    {"$set": doc},
                    upsert=True,
                )
        written = len(docs)
        coll.create_index(
            [("trade_date", ASCENDING), ("event_type", ASCENDING)],
            name="returns_date_type_idx",
        )
        coll.create_index(
            [("trade_date", ASCENDING), ("event_type", ASCENDING), ("subject_code", ASCENDING)],
            unique=True,
            name="returns_episode_unique",
        )
    return {
        "success": True,
        "start_date": start_date,
        "end_date": end_date,
        "episodes": len(episodes),
        "computed": len(docs),
        "written": written,
        "docs": docs,
        "calendar_size": len(calendar),
    }


def _stats(values: Sequence[float]) -> Optional[Dict[str, Any]]:
    n = len(values)
    if n == 0:
        return None
    mean = sum(values) / n
    stdev = statistics.pstdev(values) if n > 1 else 0.0
    t_stat = mean / (stdev / math.sqrt(n)) if n > 1 and stdev > 0 else None
    median = statistics.median(values)
    hit_rate = sum(1 for value in values if value > 0) / n
    return {
        "n": n,
        "mean": round(mean, 6),
        "median": round(median, 6),
        "stdev": round(stdev, 6),
        "hit_rate": round(hit_rate, 4),
        "t_stat": round(t_stat, 3) if t_stat is not None else None,
    }


def _direction(score: Optional[float], metrics: Dict[str, Optional[Dict[str, Any]]]) -> str:
    if score is None:
        return "unknown"
    if score >= EXPECTANCY_OPPORTUNITY_THRESHOLD:
        return "opportunity"
    if score <= EXPECTANCY_RISK_THRESHOLD:
        return "risk"
    m3 = metrics.get("3") or {}
    if (
        m3.get("mean") is not None
        and m3.get("mean") <= EXPECTANCY_RISK_3D_MEAN
        and m3.get("t_stat") is not None
        and m3.get("t_stat") <= EXPECTANCY_RISK_3D_T
    ):
        return "risk"
    return "neutral"


def _aggregate_expectancy(
    returns_docs: Iterable[Dict[str, Any]],
    *,
    apply: bool = True,
    horizons: Sequence[int] = EXPECTANCY_HORIZONS,
) -> List[Dict[str, Any]]:
    buckets: Dict[str, Dict[str, Any]] = {}

    def add_bucket(dimension: str, key: str, event_type: str, level: Optional[str], doc: Dict[str, Any]) -> None:
        dimension_key = f"{dimension}:{key}"
        bucket = buckets.get(dimension_key)
        if bucket is None:
            bucket = {
                "dimension": dimension,
                "dimension_key": dimension_key,
                "event_type": event_type,
                "level": level,
                "values": {str(horizon): [] for horizon in horizons},
            }
            buckets[dimension_key] = bucket
        for horizon in horizons:
            value = doc.get(f"rel_ret_{horizon}d")
            if value is not None:
                bucket["values"][str(horizon)].append(float(value))

    for doc in returns_docs:
        event_type = str(doc.get("event_type") or "")
        level = str(doc.get("level") or "")
        if not event_type:
            continue
        add_bucket("event_type", event_type, event_type, None, doc)
        if level:
            add_bucket("event_type_level", f"{event_type}|{level}", event_type, level, doc)

    now = time.time()
    results: List[Dict[str, Any]] = []
    for bucket in buckets.values():
        metrics: Dict[str, Optional[Dict[str, Any]]] = {
            str(horizon): _stats(bucket["values"][str(horizon)]) for horizon in horizons
        }
        primary = metrics.get(str(EXPECTANCY_PRIMARY_HORIZON)) or {}
        n1 = int(primary.get("n") or 0)
        mean1 = primary.get("mean")
        score = None
        if mean1 is not None and n1 > 0:
            score = round(float(mean1) * n1 / (n1 + EXPECTANCY_SHRINK_K), 6)
        direction = _direction(score, metrics)
        max_n = max((item.get("n") or 0 for item in metrics.values() if item), default=0)
        results.append(
            {
                "dimension": bucket["dimension"],
                "dimension_key": bucket["dimension_key"],
                "event_type": bucket["event_type"],
                "level": bucket["level"],
                "n": n1 if n1 > 0 else max_n,
                "score": score,
                "direction": direction,
                "horizon": EXPECTANCY_PRIMARY_HORIZON,
                "metrics": metrics,
                "updated_at": now,
            }
        )
    results.sort(key=lambda item: (item.get("score") if item.get("score") is not None else -1e9, item.get("n") or 0), reverse=True)
    if apply:
        coll = get_db_collections()[EXPECTANCY_COLLECTION]
        for doc in results:
            coll.update_one({"dimension_key": doc["dimension_key"]}, {"$set": doc}, upsert=True)
        coll.create_index(
            [("dimension_key", ASCENDING)],
            unique=True,
            name="dimension_key_unique",
        )
        coll.create_index(
            [("dimension", ASCENDING), ("score", -1)],
            name="dimension_score_idx",
        )
    return results


def rebuild_expectancy(*, apply: bool = True) -> List[Dict[str, Any]]:
    returns_coll = get_db_collections().get(RETURNS_COLLECTION)
    if returns_coll is None:
        return []
    docs = list(returns_coll.find({}))
    return _aggregate_expectancy(docs, apply=apply)


def build_market_insight_expectancy(
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    *,
    apply: bool = True,
) -> Dict[str, Any]:
    returns_result = build_event_returns(start_date=start_date, end_date=end_date, apply=apply)
    if apply:
        expectancy = rebuild_expectancy(apply=True)
    else:
        expectancy = _aggregate_expectancy(returns_result.get("docs") or [], apply=False)
    return {
        "success": True,
        "dry_run": not apply,
        "start_date": returns_result.get("start_date"),
        "end_date": returns_result.get("end_date"),
        "episodes": returns_result.get("episodes", 0),
        "computed": returns_result.get("computed", 0),
        "returns_written": returns_result.get("written", 0),
        "expectancy_count": len(expectancy),
        "expectancy": expectancy,
    }


def get_expectancy_context(collection: Any = None) -> Dict[str, Dict[str, Any]]:
    coll = collection if collection is not None else get_db_collections().get(EXPECTANCY_COLLECTION)
    if coll is None:
        return {}
    context: Dict[str, Dict[str, Any]] = {}
    for doc in coll.find({}):
        dimension_key = str(doc.get("dimension_key") or "")
        if dimension_key:
            context[dimension_key] = doc
    return context


def expectancy_for_event(
    event: Dict[str, Any],
    context: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Optional[Dict[str, Any]]:
    if not context:
        return None
    event_type = str(event.get("event_type") or "")
    level = str(event.get("level") or "")
    candidates: List[Dict[str, Any]] = []
    if event_type and level:
        doc = context.get(f"event_type_level:{event_type}|{level}")
        if doc and int(doc.get("n") or 0) >= EXPECTANCY_MIN_SAMPLES:
            candidates.append(doc)
    if event_type:
        doc = context.get(f"event_type:{event_type}")
        if doc and int(doc.get("n") or 0) >= EXPECTANCY_MIN_SAMPLES:
            candidates.append(doc)
    if not candidates:
        return None
    doc = candidates[0]
    return {
        "dimension": doc.get("dimension"),
        "key": doc.get("dimension_key"),
        "n": doc.get("n"),
        "score": doc.get("score"),
        "direction": doc.get("direction"),
        "horizon": doc.get("horizon", EXPECTANCY_PRIMARY_HORIZON),
        "metrics": doc.get("metrics") or {},
    }
