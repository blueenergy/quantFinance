"""Deterministic intraday market-stress alerts pushed to DingTalk.

This is the Phase 1 detector validated by the 2026-12-04 read-only replay:
23 trading days produced 17 deduped L2 messages, with one clear whipsaw
(2026-11-23).  It is intentionally **not** an LLM path — a fast, cheap,
repeatable rule layer that decides *when* to look; attribution is Phase 2.

Inputs (all already collected):
- ``quant_realtime.index_realtime_snapshots``: 2-minute broad-index snapshots
- ``quant_realtime.market_spectrum_realtime_daily``: breadth / yin spectrum
- ``quant_realtime.market_turnover_intraday``: intraday turnover
- ``quant_data.index_prices``: daily history for volatility and percentiles
- ``quant_data.global_market_quotes`` + ``global_market_quote_ticks``: NQ/ES/VIX

Rules (v1, calibrated on 2026-12-04):
- velocity: 30-minute pct change / sigma30, where
  ``sigma30 = 20-day daily vol * sqrt(30/240)``; L1=1.5σ, L2=2.5σ, L3=4.0σ
- level: today's pct vs the full-history left tail; L1=P90, L2=P95, L3=P98.5
- breadth: yin spectrum + down>5% / down>7% / limit-down counts
- multi-index velocity breadth needs breadth confirmation (yin>=75% or
  down>5% >= 400); otherwise it is only L1
- L2 needs two indices at L2, or breadth L2+, or confirmed velocity breadth,
  or L3
- same-level re-alert only before 14:30 and after another >=1pp drop
- a continuous below-L2 run of >=60 minutes starts a new episode
- L1 is logged only; L2/L3 are pushed

State lives in ``finance.market_stress_alert_state`` keyed by trade date, so a
scheduler restart cannot replay the same alert.  A failed DingTalk send does
not advance the state, so the next tick retries.
"""
from __future__ import annotations

import logging
import math
import statistics
from datetime import datetime, time as dtime, timedelta, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from services.ops_notify import send_ops_alert

log = logging.getLogger(__name__)

TITLE_PREFIX = "【市场异动】"
LEVEL_LABELS = {0: "平静", 1: "观察", 2: "警报", 3: "极端"}
LEVEL_ORDER = {0: 0, 1: 1, 2: 2, 3: 3}

CODES = ("000300.SH", "000852.SH", "399006.SZ", "000905.SH", "399303.SZ", "000001.SH")
NAMES = {
    "000300.SH": "沪深300",
    "000852.SH": "中证1000",
    "399006.SZ": "创业板指",
    "000905.SH": "中证500",
    "399303.SZ": "国证2000",
    "000001.SH": "上证指数",
}
SMALL_CODES = {"000852.SH", "399006.SZ", "399303.SZ"}

SESSION_START = dtime(9, 45)
SESSION_END = dtime(15, 0)
LUNCH_START = dtime(11, 30)
LUNCH_END = dtime(13, 0)
MAX_TICK_AGE_MIN = 5

VELOCITY_Z = {1: 1.5, 2: 2.5, 3: 4.0}
LEVEL_QUANTILES = {1: 0.10, 2: 0.05, 3: 0.015}

COOLDOWN_MIN = 45
REALERT_CUTOFF = dtime(14, 30)
REALERT_DROP_PP = 1.0
RESET_BELOW2_MIN = 60
MAX_ALERTS_PER_DAY = 4

EXTERNAL_SYMBOLS = ("NQ=F", "ES=F", "YM=F", "^VIX")

# Daily history is static intraday; keep one entry per code and refresh when
# the trade date rolls over so a long-running scheduler does not grow a cache.
_DAILY_CACHE: Dict[str, Tuple[str, Tuple[Tuple[str, float], ...]]] = {}
_THRESHOLD_CACHE: Dict[str, Tuple[str, Dict[str, float]]] = {}


# --------------------------------------------------------------------------- helpers
def _num(value: Any) -> Optional[float]:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _snapshot_dt(value: Any) -> Optional[datetime]:
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    if len(digits) < 12:
        return None
    try:
        return datetime.strptime(digits[:12], "%Y%m%d%H%M")
    except ValueError:
        return None


def percentile(values: Sequence[float], q: float) -> Optional[float]:
    """Linear-interpolation percentile (same convention as numpy's default)."""
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    idx = (len(ordered) - 1) * q
    lower = int(idx)
    upper = min(lower + 1, len(ordered) - 1)
    if lower == upper:
        return ordered[lower]
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (idx - lower)


def daily_returns(index_prices: Any, code: str, trade_date: str) -> Tuple[Tuple[str, float], ...]:
    """Return ``(trade_date, pct_change)`` pairs, cached per code/trade date."""
    cached = _DAILY_CACHE.get(code)
    if cached and cached[0] == trade_date:
        return cached[1]

    rows = list(index_prices.find(
        {"ts_code": code}, {"_id": 0, "trade_date": 1, "close": 1}
    ).sort("trade_date", 1))
    pairs: List[Tuple[str, float]] = []
    prev: Optional[float] = None
    for row in rows:
        close = _num(row.get("close"))
        if close is None or close <= 0:
            prev = close
            continue
        if prev is not None and prev > 0:
            pairs.append((str(row.get("trade_date")), (close / prev - 1.0) * 100.0))
        prev = close
    _DAILY_CACHE[code] = (trade_date, tuple(pairs))
    return tuple(pairs)


def thresholds_for(index_prices: Any, code: str, trade_date: str) -> Optional[Dict[str, float]]:
    """Historical tail quantiles + 30-minute volatility, as of ``trade_date``."""
    cached = _THRESHOLD_CACHE.get(code)
    if cached and cached[0] == trade_date:
        return cached[1]

    pairs = daily_returns(index_prices, code, trade_date)
    hist = [ret for day, ret in pairs if day < trade_date]
    if len(hist) < 250:
        return None
    recent = hist[-20:]
    sigma30 = statistics.stdev(recent) * math.sqrt(30.0 / 240.0) if len(recent) >= 2 else 0.0
    out = {
        "q10": float(percentile(hist, LEVEL_QUANTILES[1])),
        "q05": float(percentile(hist, LEVEL_QUANTILES[2])),
        "q015": float(percentile(hist, LEVEL_QUANTILES[3])),
        "sigma30": float(sigma30),
        "n": float(len(hist)),
    }
    _THRESHOLD_CACHE[code] = (trade_date, out)
    return out


def vel_level(z: Optional[float]) -> int:
    if z is None:
        return 0
    if z <= -VELOCITY_Z[3]:
        return 3
    if z <= -VELOCITY_Z[2]:
        return 2
    if z <= -VELOCITY_Z[1]:
        return 1
    return 0


def lvl_level(pct: Optional[float], th: Optional[Mapping[str, float]]) -> int:
    if pct is None or not th:
        return 0
    if pct <= th["q015"]:
        return 3
    if pct <= th["q05"]:
        return 2
    if pct <= th["q10"]:
        return 1
    return 0


def breadth_level(yin: Optional[float], down5: Optional[float],
                  down7: Optional[float], limit_down: Optional[float]) -> int:
    if yin is None:
        return 0
    level = 0
    if yin >= 0.80 and (down5 or 0) >= 500:
        level = 1
    if yin >= 0.85 and (down5 or 0) >= 800:
        level = 2
    if yin >= 0.90 and (down5 or 0) >= 1200:
        level = 3
    if (down7 or 0) >= 1000:
        level = max(level, 3)
    if (limit_down or 0) >= 200:
        level = max(level, 3)
    elif (limit_down or 0) >= 50:
        level = max(level, 2)
    return level


def _reason_for(code: str, pct: float, delta: Optional[float], z: Optional[float],
                th: Optional[Mapping[str, float]]) -> str:
    llvl = lvl_level(pct, th)
    vlvl = vel_level(z)
    if llvl > vlvl and th:
        if llvl >= 2:
            return f"当日 ≤ P95（{th['q05']:+.2f}%）"
        return f"当日 ≤ P90（{th['q10']:+.2f}%）"
    if vlvl > llvl:
        if z is not None and delta is not None:
            return f"30分钟 {delta:+.2f}pp（{z:+.1f}σ）"
        if delta is not None:
            return f"30分钟 {delta:+.2f}pp"
    if delta is not None:
        return f"速度+水平（{delta:+.2f}pp / {pct:+.2f}%）"
    return f"当日 {pct:+.2f}%"


def classify(
    *,
    trade_date: str,
    as_of: str,
    quotes_pct: Mapping[str, float],
    base_pct: Mapping[str, float],
    thresholds: Mapping[str, Optional[Mapping[str, float]]],
    breadth: Mapping[str, Any],
    external: Mapping[str, Any],
) -> Dict[str, Any]:
    """Pure classifier used by ``compute_snapshot`` and unit tests."""
    candidates: List[Dict[str, Any]] = []
    vel_drops: List[str] = []

    for code in CODES:
        pct = quotes_pct.get(code)
        if pct is None:
            continue
        base = base_pct.get(code)
        delta = pct - base if base is not None else None
        th = thresholds.get(code)
        z = None
        if delta is not None and th and th.get("sigma30", 0) > 0:
            z = delta / th["sigma30"]
        if delta is not None and delta <= -1.0:
            vel_drops.append(code)
        lvl = max(vel_level(z), lvl_level(pct, th))
        if lvl <= 0:
            continue
        candidates.append({
            "code": code,
            "name": NAMES.get(code, code),
            "pct": pct,
            "delta": delta,
            "z": z,
            "level": lvl,
            "reason": _reason_for(code, pct, delta, z, th),
        })

    yin = _num(breadth.get("yin"))
    down5 = _num(breadth.get("down5"))
    down7 = _num(breadth.get("down7"))
    limit_down = _num(breadth.get("limit_down"))
    blevel = breadth_level(yin, down5, down7, limit_down)

    if len(vel_drops) >= 3 and len([c for c in vel_drops if c in SMALL_CODES]) >= 2:
        confirmed = (yin is not None and yin >= 0.75) or (down5 is not None and down5 >= 400)
        candidates.append({
            "code": "VEL_BREADTH",
            "name": "多指数同步",
            "pct": None,
            "delta": None,
            "z": None,
            "level": 2 if confirmed else 1,
            "reason": f"{len(vel_drops)} 个指数 30 分钟跌幅 ≥1%"
                      + ("，广度确认" if confirmed else "，广度未确认"),
        })

    if blevel > 0:
        candidates.append({
            "code": "BREADTH",
            "name": "市场广度",
            "pct": yin,
            "delta": None,
            "z": None,
            "level": blevel,
            "reason": f"阴谱 {(yin or 0) * 100:.0f}% / 跌超5% {int(down5 or 0)}只",
        })

    # Cross-market: NQ 60-minute move plus A-share small caps already weak.
    nq = external.get("NQ=F") or {}
    vix = external.get("^VIX") or {}
    nq_delta = _num(nq.get("delta_60m"))
    small_pcts = [quotes_pct[c] for c in SMALL_CODES if c in quotes_pct]
    if nq_delta is not None and small_pcts:
        worst_small = min(small_pcts)
        if nq_delta <= -4.0 and (_num(vix.get("price")) or 0.0) >= 25.0:
            candidates.append({
                "code": "EXTERNAL", "name": "外部冲击", "pct": None,
                "delta": None, "z": None, "level": 3,
                "reason": f"NQ 60分钟 {nq_delta:+.2f}%，VIX {vix.get('price')}",
            })
        elif nq_delta <= -1.5 and worst_small <= -1.0:
            candidates.append({
                "code": "EXTERNAL", "name": "外部冲击", "pct": None,
                "delta": None, "z": None, "level": 2,
                "reason": f"NQ 60分钟 {nq_delta:+.2f}%，A股小盘 {worst_small:+.2f}%",
            })

    if not candidates:
        level, key = 0, None
    else:
        level = max(c["level"] for c in candidates)

        def sort_key(c: Dict[str, Any]) -> Tuple[int, int, float]:
            return (
                c["level"],
                1 if c["code"] in SMALL_CODES else 0,
                -(c["pct"] if c["pct"] is not None else 0.0),
            )

        key = max(candidates, key=sort_key)
        if 2 <= level < 3:
            two_indices = len([
                c for c in candidates
                if c["level"] >= 2 and c["code"] not in ("BREADTH", "VEL_BREADTH", "EXTERNAL")
            ]) >= 2
            self_confirming = (
                blevel >= 2
                or any(c["code"] in ("VEL_BREADTH", "EXTERNAL") and c["level"] >= 2 for c in candidates)
            )
            if not (two_indices or self_confirming):
                level = 1

    return {
        "trade_date": trade_date,
        "as_of": as_of,
        "as_of_hm": _snapshot_dt(as_of).strftime("%H:%M") if _snapshot_dt(as_of) else str(as_of),
        "level": level,
        "key": key,
        "candidates": candidates,
        "yin": yin,
        "down5": down5,
        "down7": down7,
        "limit_down": limit_down,
        "limit_up": _num(breadth.get("limit_up")),
        "turnover_yi": _num(breadth.get("turnover_yi")),
        "external": dict(external),
        "stale": False,
    }


# --------------------------------------------------------------------------- data loading
def _load_external(data_db: Any, now: datetime) -> Dict[str, Any]:
    # ``datetime.now()`` in the scheduler is naive local (Asia/Shanghai); the
    # tick history stores aware UTC.  Attach the local zone before converting.
    now_utc = (now if now.tzinfo else now.astimezone()).astimezone(timezone.utc)
    cutoff = now_utc - timedelta(minutes=60)
    out: Dict[str, Any] = {}
    for symbol in EXTERNAL_SYMBOLS:
        latest = data_db["global_market_quotes"].find_one({"symbol": symbol})
        if not latest:
            continue
        updated = latest.get("updated_at")
        if isinstance(updated, datetime) and abs((now - updated).total_seconds()) > 1800:
            # The quote sync runs every 5 minutes; a 30-minute-old value is
            # not evidence for the current cross-market trigger.
            continue
        item = {
            "price": _num(latest.get("price")),
            "change_pct": _num(latest.get("change_pct")),
            "prev_close": _num(latest.get("prev_close")),
            "delta_60m": None,
        }
        base = data_db["global_market_quote_ticks"].find_one(
            {"symbol": symbol, "ts": {"$lte": cutoff}},
            projection={"ts": 1, "change_pct": 1},
            sort=[("ts", -1)],
        )
        if base and item["change_pct"] is not None:
            base_pct = _num(base.get("change_pct"))
            if base_pct is not None:
                item["delta_60m"] = item["change_pct"] - base_pct
        out[symbol] = item
    return out


def compute_snapshot(data_db: Any, realtime_db: Any, *, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Read the latest market state and return a classifier snapshot."""
    now = now or datetime.now()
    trade_date = now.strftime("%Y%m%d")

    cutoff = now.strftime("%Y%m%d%H%M")
    latest = realtime_db["index_realtime_snapshots"].find_one(
        {"trade_date": trade_date, "snapshot_time": {"$lte": cutoff}},
        sort=[("snapshot_time", -1)],
    )
    if not latest:
        return {"stale": True, "reason": "no index snapshot", "trade_date": trade_date}

    latest_dt = _snapshot_dt(latest.get("snapshot_time"))
    if latest_dt is None:
        return {"stale": True, "reason": "bad snapshot_time", "trade_date": trade_date}
    age_sec = (now - latest_dt).total_seconds()
    if age_sec < -60 or age_sec > MAX_TICK_AGE_MIN * 60:
        return {
            "stale": True,
            "reason": f"snapshot age {age_sec / 60:.1f}min",
            "trade_date": trade_date,
            "as_of": str(latest.get("snapshot_time")),
        }

    as_of = str(latest.get("snapshot_time"))
    quote_rows = list(realtime_db["index_realtime_snapshots"].find(
        {"trade_date": trade_date, "snapshot_time": as_of, "ts_code": {"$in": list(CODES)}},
        {"_id": 0, "ts_code": 1, "pct_chg": 1},
    ))
    quotes_pct = {
        str(row["ts_code"]): _num(row.get("pct_chg"))
        for row in quote_rows
        if _num(row.get("pct_chg")) is not None
    }

    target_dt = latest_dt - timedelta(minutes=30)
    target = target_dt.strftime("%Y%m%d%H%M")
    window_start = (target_dt - timedelta(minutes=4)).strftime("%Y%m%d%H%M")
    base_rows = list(realtime_db["index_realtime_snapshots"].find(
        {
            "trade_date": trade_date,
            "snapshot_time": {"$gte": window_start, "$lte": target},
            "ts_code": {"$in": list(CODES)},
        },
        {"_id": 0, "ts_code": 1, "snapshot_time": 1, "pct_chg": 1},
    ).sort("snapshot_time", 1))
    base_pct: Dict[str, float] = {}
    for row in base_rows:  # last row per code is the latest <= target
        pct = _num(row.get("pct_chg"))
        if pct is not None:
            base_pct[str(row["ts_code"])] = pct

    spectrum = realtime_db["market_spectrum_realtime_daily"].find_one(
        {
            "snapshot_trade_date": trade_date,
            "ma_period": 5,
            "granularity": "daily_realtime",
            "snapshot_time": {"$lte": as_of},
        },
        sort=[("snapshot_time", -1)],
    )
    distribution = (spectrum or {}).get("distribution") or {}
    breadth = {
        "yin": (spectrum or {}).get("yin_spectrum"),
        "down5": (_num(distribution.get("lt_m7")) or 0.0) + (_num(distribution.get("m7_5")) or 0.0),
        "down7": _num(distribution.get("lt_m7")),
        "limit_down": _num(distribution.get("limit_down")),
        "limit_up": _num(distribution.get("limit_up")),
    }

    turnover = realtime_db["market_turnover_intraday"].find_one(
        {"trade_date": trade_date, "snapshot_time": {"$lte": as_of}},
        sort=[("snapshot_time", -1)],
    )
    breadth["turnover_yi"] = _num((turnover or {}).get("total"))

    thresholds = {
        code: thresholds_for(data_db["index_prices"], code, trade_date)
        for code in CODES
    }
    external = _load_external(data_db, now)
    snapshot = classify(
        trade_date=trade_date,
        as_of=as_of,
        quotes_pct=quotes_pct,
        base_pct=base_pct,
        thresholds=thresholds,
        breadth=breadth,
        external=external,
    )
    return snapshot


# --------------------------------------------------------------------------- alerting
def _as_dt(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value
    return None


def evaluate_snapshot(
    snapshot: Mapping[str, Any],
    state_coll: Any,
    *,
    now: Optional[datetime] = None,
    sender: Optional[Callable[[str, List[str]], bool]] = None,
) -> Dict[str, Any]:
    """Announce an L2+ snapshot with per-day dedupe / escalation."""
    sender = sender or send_ops_alert
    now = now or datetime.now()
    trade_date = str(snapshot.get("trade_date") or "")
    if not trade_date:
        return {"sent": False, "reason": "no trade_date", "level": 0}
    if snapshot.get("stale"):
        return {"sent": False, "reason": "stale", "level": 0}

    level = int(snapshot.get("level") or 0)
    as_of = str(snapshot.get("as_of") or "")
    state = state_coll.find_one({"_id": trade_date}) or {}
    episode_level = int(state.get("episode_level") or 0)
    last_send = _as_dt(state.get("last_send_at"))
    last_key_pct = _num(state.get("last_key_pct"))
    sent_count = int(state.get("sent_count") or 0)
    below2_since = _as_dt(state.get("below2_since"))
    last_level = int(state.get("last_level") or 0)

    # Below L2: remember the start of the continuous quiet run.  A >=60 min
    # run is what lets a later L2 be treated as a new episode.
    if level <= 1:
        if below2_since is None or last_level >= 2:
            below2_since = now
        state_coll.update_one(
            {"_id": trade_date},
            {"$set": {
                "trade_date": trade_date,
                "last_level": level,
                "below2_since": below2_since,
                "last_as_of": as_of,
                "updated_at": now,
            }},
            upsert=True,
        )
        return {"sent": False, "reason": "below alert level", "level": level}

    if below2_since is not None and (now - below2_since) >= timedelta(minutes=RESET_BELOW2_MIN):
        episode_level = 0
    below2_since = None

    key = snapshot.get("key") or {}
    key_pct = key.get("pct") if key.get("code") in CODES else None

    send = False
    if level > episode_level:
        send = True
    elif last_send is not None and (now - last_send) >= timedelta(minutes=COOLDOWN_MIN):
        if (now.time() < REALERT_CUTOFF and key_pct is not None
                and last_key_pct is not None and key_pct <= last_key_pct - REALERT_DROP_PP):
            send = True

    if send and sent_count >= MAX_ALERTS_PER_DAY and level < 3:
        send = False
    if not send:
        state_coll.update_one(
            {"_id": trade_date},
            {"$set": {
                "trade_date": trade_date,
                "last_level": level,
                "below2_since": below2_since,
                "last_as_of": as_of,
                "updated_at": now,
            }},
            upsert=True,
        )
        return {"sent": False, "reason": "no upgrade", "level": level}

    title, lines = build_alert(snapshot)
    if not sender(title, lines):
        # Do not advance the state: the next tick retries the same alert.
        state_coll.update_one(
            {"_id": trade_date},
            {"$set": {
                "trade_date": trade_date,
                "last_level": level,
                "below2_since": below2_since,
                "last_attempt_at": now,
                "last_as_of": as_of,
                "updated_at": now,
            }},
            upsert=True,
        )
        log.warning("[MarketStressAlert] send failed for %s L%s; will retry", trade_date, level)
        return {"sent": False, "reason": "send failed", "level": level}

    payload = {
        "trade_date": trade_date,
        "episode_level": max(episode_level, level),
        "last_send_at": now,
        "sent_count": sent_count + 1,
        "last_level": level,
        "below2_since": None,
        "last_as_of": as_of,
        "updated_at": now,
    }
    if key_pct is not None:
        payload["last_key_pct"] = key_pct
    state_coll.update_one({"_id": trade_date}, {"$set": payload}, upsert=True)
    log.info("[MarketStressAlert] sent %s L%s %s", trade_date, level, as_of)
    return {"sent": True, "reason": "upgrade", "level": level}


def build_alert(snapshot: Mapping[str, Any]) -> Tuple[str, List[str]]:
    """Return ``(title, lines)`` for a DingTalk markdown message."""
    level = int(snapshot.get("level") or 0)
    label = LEVEL_LABELS.get(level, str(level))
    trade_date = str(snapshot.get("trade_date") or "-")
    as_of = str(snapshot.get("as_of_hm") or "-")
    title = f"{TITLE_PREFIX}L{level} {label} · {trade_date} {as_of}"

    lines: List[str] = [
        f"- 数据截至 **{as_of}**",
        f"- 级别 **L{level} {label}**",
    ]

    key = snapshot.get("key") or {}
    if key:
        if key.get("code") in CODES:
            lines.append(f"- {key.get('name')} {float(key.get('pct')):+.2f}%（{key.get('reason')}）")
        else:
            lines.append(f"- {key.get('reason')}")

    yin = _num(snapshot.get("yin"))
    down5 = _num(snapshot.get("down5"))
    limit_down = _num(snapshot.get("limit_down"))
    if yin is not None:
        lines.append(
            f"- 阴谱 {yin * 100:.0f}% · 跌超5% {int(down5 or 0)}只 · 跌停 {int(limit_down or 0)}只"
        )

    turnover = _num(snapshot.get("turnover_yi"))
    if turnover is not None:
        lines.append(f"- 两市成交额 {turnover / 10000:.2f} 万亿")

    external = snapshot.get("external") or {}
    parts: List[str] = []
    for symbol, short in (("NQ=F", "NQ"), ("ES=F", "ES"), ("^VIX", "VIX")):
        item = external.get(symbol) or {}
        price = _num(item.get("price"))
        change = _num(item.get("change_pct"))
        delta = _num(item.get("delta_60m"))
        if symbol == "^VIX":
            if price is not None:
                parts.append(f"VIX {price:.2f}")
            continue
        if change is None:
            continue
        text = f"{short} {change:+.2f}%"
        if delta is not None:
            text += f"（60分钟 {delta:+.2f}%）"
        parts.append(text)
    if parts:
        lines.append("- 外部 " + " · ".join(parts))

    lines.append("- 仅提示，不构成交易指令。")
    return title, lines
