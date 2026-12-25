"""User-facing event notifications (in-app notification center + Web Push).

Four event sources are covered:

- national-team level upgrades (hooked after the DingTalk send in scheduler)
- watchlist intraday movers (``watchlist_alert_scan``)
- portfolio holding loss thresholds (``portfolio_risk_alert_scan``)
- daily close report (``daily_report_push``)

All producers insert into ``finance.notifications`` first (source of truth) and
then call ``dispatch_push_for_notification`` best-effort. Durable state lives in
small per-event collections so scheduler restarts do not replay alerts.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from services.module_registry import can_access_module
from services.web_push import dispatch_push_for_notification, parse_hhmm

log = logging.getLogger(__name__)

WATCHLIST_ALERT_STATE = "watchlist_alert_state"
PORTFOLIO_RISK_ALERT_STATE = "portfolio_risk_alert_state"
DAILY_REPORT_STATE = "daily_report_push_state"

WATCHLIST_PCT_THRESHOLD = 5.0
WATCHLIST_PCT_STEP = 2.5
WATCHLIST_FRESH_MINUTES = 15
WATCHLIST_SESSION_WINDOWS = ((9 * 60 + 30, 11 * 60 + 30), (13 * 60, 15 * 60))

PORTFOLIO_LOSS_STEP = 10.0
PORTFOLIO_FRESH_MINUTES = 30
PORTFOLIO_SESSION_WINDOWS = ((9 * 60 + 35, 11 * 60 + 30), (13 * 60, 15 * 60))

DAILY_REPORT_DEFAULT_TIME = "17:00"
DAILY_REPORT_WINDOW_MINUTES = 120
DAILY_REPORT_RECENT_LOGIN_DAYS = 30

LEVEL_LABELS = {"low": "低", "medium": "中", "high": "高", "extreme": "极高"}


# ── generic helpers ─────────────────────────────────────────────────────
def _collection(store: Any, name: str) -> Any:
    if store is None:
        return None
    try:
        return store[name]
    except Exception:
        return None


def _user_id(user: Optional[Mapping[str, Any]]) -> str:
    if not user:
        return ""
    raw = user.get("_id")
    if raw is None:
        raw = user.get("id")
    return str(raw or "")


def _to_float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out else None  # reject NaN


def _session_minutes(now: datetime) -> int:
    return now.hour * 60 + now.minute


def _in_windows(now: datetime, windows: Sequence[Tuple[int, int]]) -> bool:
    minute = _session_minutes(now)
    return any(start <= minute <= end for start, end in windows)


def _normalise_symbol(symbol: Any) -> str:
    raw = str(symbol or "").strip().upper()
    if not raw:
        return ""
    if "." in raw:
        return raw
    if len(raw) == 6 and raw.isdigit():
        if raw[0] in "659":
            return f"{raw}.SH"
        if raw[0] in "0123":
            return f"{raw}.SZ"
        if raw[0] in "48":
            return f"{raw}.BJ"
    return raw


def _settings_for(collections: Dict[str, Any], user_id: str) -> Dict[str, Any]:
    coll = collections.get("notification_settings")
    if coll is None:
        return {}
    try:
        return coll.find_one({"user_id": str(user_id)}) or {}
    except Exception:
        return {}


def _load_name_map(data_db: Any, symbols: Sequence[str]) -> Dict[str, str]:
    names: Dict[str, str] = {}
    if not symbols:
        return names
    wanted = sorted({str(s) for s in symbols if s})
    lookups = (
        ("stock_info", "symbol", wanted),
        ("etf_basic", "ts_code", wanted),
        ("etf_basic", "symbol", wanted),
    )
    for coll_name, key_field, values in lookups:
        coll = _collection(data_db, coll_name)
        if coll is None:
            continue
        try:
            for doc in coll.find({key_field: {"$in": values}}, {key_field: 1, "name": 1}):
                key = str(doc.get(key_field) or "")
                name = str(doc.get("name") or "").strip()
                if key and name and key not in names:
                    names[key] = name
        except Exception:
            log.debug("name lookup failed for %s.%s", coll_name, key_field, exc_info=True)
    return names


def active_users_with_modules(
    collections: Dict[str, Any],
    module_keys: Sequence[str],
    *,
    recent_days: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Active users entitled to any of *module_keys* (optional login recency)."""
    coll = collections.get("users")
    if coll is None:
        return []
    query: Dict[str, Any] = {"is_active": True}
    if recent_days:
        query["last_login"] = {"$gte": datetime.utcnow() - timedelta(days=recent_days)}
    try:
        users = list(coll.find(query))
    except Exception:
        users = [u for u in list(coll.find({})) if u.get("is_active")]
    keys = [key for key in module_keys if key]
    out: List[Dict[str, Any]] = []
    for user in users:
        if any(can_access_module(user, key) for key in keys):
            out.append(user)
    return out


def active_users_with_module(
    collections: Dict[str, Any],
    module_key: str,
    *,
    recent_days: Optional[int] = None,
) -> List[Dict[str, Any]]:
    return active_users_with_modules(collections, [module_key], recent_days=recent_days)


def notify_user(
    collections: Dict[str, Any],
    user_id: Any,
    notification_type: str,
    title: str,
    message: str,
    *,
    data: Optional[Dict[str, Any]] = None,
    priority: str = "medium",
    dedupe_key: Optional[str] = None,
    dispatch_push: bool = True,
) -> Any:
    """Insert one notification and best-effort fan it out to Web Push.

    Returns the inserted id (or the existing id when *dedupe_key* matches).
    Returns ``None`` when insertion itself fails so callers can retry.
    """
    if not user_id:
        return None
    notifications = collections.get("notifications")
    if notifications is None:
        return None
    uid = str(user_id)
    if dedupe_key:
        try:
            existing = notifications.find_one(
                {"user_id": uid, "dedupe_key": dedupe_key}, {"_id": 1}
            )
        except Exception:
            existing = None
        if existing:
            return existing.get("_id")

    now = time.time()
    notification: Dict[str, Any] = {
        "user_id": uid,
        "type": notification_type,
        "title": title,
        "message": message,
        "data": data or {},
        "priority": priority,
        "is_read": False,
        "created_at": now,
        "read_at": None,
    }
    if dedupe_key:
        notification["dedupe_key"] = dedupe_key
    try:
        result = notifications.insert_one(notification)
    except Exception:
        log.exception("notify_user: insert failed user_id=%s type=%s", uid, notification_type)
        return None
    inserted_id = getattr(result, "inserted_id", None)
    if dispatch_push:
        try:
            dispatch_push_for_notification(collections, notification, inserted_id)
        except Exception:
            log.exception("notify_user: Web Push dispatch failed user_id=%s", uid)
    return inserted_id if inserted_id is not None else True


# ── national team ───────────────────────────────────────────────────────
def _fmt_amount(value: Any) -> str:
    amount = _to_float(value)
    if amount is None:
        return "-"
    if abs(amount) >= 1e8:
        return f"{amount / 1e8:.1f} 亿"
    if abs(amount) >= 1e4:
        return f"{amount / 1e4:.0f} 万"
    return f"{amount:.0f}"


def build_national_team_notification(
    snapshot: Mapping[str, Any], close: bool = False
) -> Tuple[str, str, str]:
    """Return ``(title, message, level)`` for an in-app/push notification."""
    level = str(snapshot.get("level") or "calm")
    label = {
        "calm": "平静",
        "watch": "观察",
        "suspect": "疑似",
        "high": "高置信",
    }.get(level, level)
    share = snapshot.get("share") or {}
    direction_label = str(share.get("direction_label") or "").strip()
    headline = f"{label}·{direction_label}" if direction_label else label
    header = "收盘确认" if close else "盘中信号"
    title = f"国家队{header} · {headline}"

    trade_date = str(snapshot.get("trade_date") or "-")
    as_of = str(snapshot.get("as_of") or "-")
    if len(as_of) == 4 and as_of.isdigit():
        as_of = f"{as_of[:2]}:{as_of[2:]}"
    parts = [f"{trade_date} {as_of}", f"级别 {label}"]

    breadth = snapshot.get("breadth") or {}
    if breadth:
        parts.append(f"量比≥2 {breadth.get('ratio2', 0)}只/{breadth.get('ratio25', 0)}只")
    pool = snapshot.get("pool") or {}
    ratio = _to_float(pool.get("ratio"))
    if ratio is not None:
        parts.append(f"池成交额 {ratio:.2f}x 基线")
    tail = snapshot.get("tail") or {}
    tail_ratio = _to_float(tail.get("ratio"))
    if tail_ratio is not None:
        parts.append(f"尾盘集中度 {tail_ratio:.2f}x")
    message = " · ".join(parts)
    return title, message, level


def notify_national_team_signal(
    collections: Dict[str, Any],
    snapshot: Mapping[str, Any],
    *,
    close: bool = False,
) -> Dict[str, Any]:
    trade_date = str(snapshot.get("trade_date") or "")
    if not trade_date:
        return {"users": 0, "notified": 0}
    title, message, level = build_national_team_notification(snapshot, close=close)
    priority = "high" if level == "high" else "medium"
    data = {
        "tab": "national-team",
        "trade_date": trade_date,
        "level": level,
        "close": bool(close),
    }
    dedupe_key = f"national_team:{trade_date}:{level}:{'close' if close else 'intraday'}"
    users = active_users_with_module(collections, "national-team")
    notified = 0
    for user in users:
        uid = _user_id(user)
        if not uid:
            continue
        if notify_user(
            collections,
            uid,
            "national_team",
            title,
            message,
            data=data,
            priority=priority,
            dedupe_key=dedupe_key,
        ) is not None:
            notified += 1
    return {"users": len(users), "notified": notified}


# ── watchlist movers ────────────────────────────────────────────────────
def _fresh_realtime_doc(
    doc: Mapping[str, Any], today: str, now: datetime, fresh_minutes: int
) -> bool:
    trade_date = str(doc.get("trade_date") or "")
    if trade_date and trade_date != today:
        return False
    snapshot_time = doc.get("snapshot_time")
    if not snapshot_time:
        return trade_date == today
    digits = "".join(ch for ch in str(snapshot_time) if ch.isdigit())
    if len(digits) < 12:
        return trade_date == today
    try:
        dt = datetime.strptime(digits[:12], "%Y%m%d%H%M")
    except ValueError:
        return False
    return abs((now - dt).total_seconds()) <= fresh_minutes * 60


def _pct_change(doc: Mapping[str, Any]) -> Optional[float]:
    pct = _to_float(doc.get("pct_chg"))
    if pct is not None:
        return pct
    close = _to_float(doc.get("close"))
    pre_close = _to_float(doc.get("pre_close"))
    if close is None or not pre_close:
        return None
    return (close - pre_close) / pre_close * 100.0


def scan_watchlist_movers(
    collections: Dict[str, Any],
    data_db: Any,
    realtime_db: Any,
    state_coll: Any,
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Scan every user's watchlist for intraday ±5% moves and notify owners."""
    now = now or datetime.now()
    if now.weekday() >= 5 or not _in_windows(now, WATCHLIST_SESSION_WINDOWS):
        return {"checked": 0, "users": 0, "notified": 0, "skipped": "outside_session"}
    if state_coll is None:
        return {"checked": 0, "users": 0, "notified": 0, "skipped": "no_state_store"}

    today = now.strftime("%Y%m%d")
    watchlists_coll = collections.get("user_watchlists")
    users_coll = collections.get("users")
    if watchlists_coll is None or users_coll is None:
        return {"checked": 0, "users": 0, "notified": 0, "skipped": "no_collections"}

    users_by_id: Dict[str, Dict[str, Any]] = {}
    for user in users_coll.find({"is_active": True}):
        uid = _user_id(user)
        if uid:
            users_by_id[uid] = user

    user_symbols: Dict[str, List[str]] = {}
    for wl in watchlists_coll.find({}):
        uid = str(wl.get("user_id") or "")
        user = users_by_id.get(uid)
        if not user or not can_access_module(user, "watchlist"):
            continue
        symbols = [str(s).strip() for s in (wl.get("symbols") or []) if str(s).strip()]
        if symbols:
            user_symbols[uid] = symbols
    if not user_symbols:
        return {"checked": 0, "users": 0, "notified": 0}

    resolved = {
        raw: _normalise_symbol(raw)
        for symbols in user_symbols.values()
        for raw in symbols
    }
    all_symbols = sorted({sym for sym in resolved.values() if sym})
    rt_coll = _collection(realtime_db, "volume_price_realtime_latest")
    docs: Dict[str, Dict[str, Any]] = {}
    if rt_coll is not None:
        try:
            for doc in rt_coll.find({"symbol": {"$in": all_symbols}}):
                sym = str(doc.get("symbol") or "")
                if sym:
                    docs[sym] = doc
        except Exception:
            log.exception("watchlist scan: realtime query failed")
    name_map = _load_name_map(data_db, all_symbols)

    checked = notified = 0
    for uid, symbols in user_symbols.items():
        settings = _settings_for(collections, uid)
        if settings.get("signal_notification_enabled") is False:
            continue
        triggered: List[Dict[str, Any]] = []
        state_updates: List[Tuple[str, Dict[str, Any]]] = []
        for raw_symbol in symbols:
            sym = resolved.get(raw_symbol) or _normalise_symbol(raw_symbol)
            doc = docs.get(sym)
            if not doc:
                continue
            checked += 1
            if not _fresh_realtime_doc(doc, today, now, WATCHLIST_FRESH_MINUTES):
                continue
            pct = _pct_change(doc)
            if pct is None:
                continue
            abs_pct = abs(pct)
            if abs_pct < WATCHLIST_PCT_THRESHOLD:
                continue
            direction = "up" if pct > 0 else "down"
            state_id = f"{uid}:{sym}:{today}"
            state = state_coll.find_one({"_id": state_id}) or {}
            last_abs = _to_float(state.get("last_alerted_abs")) or 0.0
            last_dir = str(state.get("last_direction") or "")
            should_alert = (
                not state
                or direction != last_dir
                or abs_pct >= last_abs + WATCHLIST_PCT_STEP - 1e-9
            )
            if not should_alert:
                continue
            name = name_map.get(sym) or str(doc.get("name") or "").strip() or sym
            triggered.append(
                {
                    "symbol": sym,
                    "name": name,
                    "pct": pct,
                    "direction": direction,
                    "abs": abs_pct,
                }
            )
            state_updates.append(
                (
                    state_id,
                    {
                        "last_alerted_abs": abs_pct,
                        "last_direction": direction,
                        "last_pct": pct,
                        "last_alerted_at": now,
                        "updated_at": now,
                    },
                )
            )
        if not triggered:
            continue
        triggered.sort(key=lambda item: item["abs"], reverse=True)
        first = triggered[0]
        if len(triggered) == 1:
            title = f"自选异动 · {first['name']} {first['pct']:+.2f}%"
        else:
            title = f"自选异动 · {len(triggered)} 只"
        parts = [f"{item['name']} {item['pct']:+.2f}%" for item in triggered[:5]]
        if len(triggered) > 5:
            parts.append(f"等 {len(triggered)} 只")
        message = "、".join(parts)
        priority = "high" if first["abs"] >= 7.0 else "medium"
        data = {
            "tab": "watchlist",
            "trade_date": today,
            "symbols": [item["symbol"] for item in triggered],
            "movers": [
                {
                    "symbol": item["symbol"],
                    "name": item["name"],
                    "pct_chg": round(item["pct"], 2),
                }
                for item in triggered[:5]
            ],
        }
        dedupe_key = f"watchlist_mover:{uid}:{today}:" + ",".join(
            f"{item['symbol']}:{item['direction']}:{int(item['abs'] // WATCHLIST_PCT_STEP)}"
            for item in triggered
        )
        inserted = notify_user(
            collections,
            uid,
            "watchlist_mover",
            title,
            message,
            data=data,
            priority=priority,
            dedupe_key=dedupe_key,
        )
        if inserted is not None:
            for state_id, update in state_updates:
                state_coll.update_one({"_id": state_id}, {"$set": update}, upsert=True)
            notified += 1
    return {
        "checked": checked,
        "users": len(user_symbols),
        "notified": notified,
    }


# ── portfolio risk ──────────────────────────────────────────────────────
def _position_epoch(doc: Mapping[str, Any]) -> Optional[float]:
    for key in ("updated_at", "synced_at", "timestamp"):
        value = _to_float(doc.get(key))
        if value is not None and value > 0:
            return value
    return None


def scan_portfolio_risks(
    collections: Dict[str, Any],
    state_coll: Any,
    *,
    data_db: Any = None,
    now: Optional[datetime] = None,
    fresh_minutes: int = PORTFOLIO_FRESH_MINUTES,
) -> Dict[str, Any]:
    """Notify users when a holding's unrealized loss crosses a 10pp bucket."""
    now = now or datetime.now()
    if now.weekday() >= 5 or not _in_windows(now, PORTFOLIO_SESSION_WINDOWS):
        return {"checked": 0, "users": 0, "notified": 0, "skipped": "outside_session"}
    if state_coll is None:
        return {"checked": 0, "users": 0, "notified": 0, "skipped": "no_state_store"}

    positions_coll = collections.get("trader_positions")
    users_coll = collections.get("users")
    if positions_coll is None or users_coll is None:
        return {"checked": 0, "users": 0, "notified": 0, "skipped": "no_collections"}

    users_by_id: Dict[str, Dict[str, Any]] = {}
    for user in users_coll.find({"is_active": True}):
        uid = _user_id(user)
        if uid:
            users_by_id[uid] = user

    today = now.strftime("%Y%m%d")
    now_ts = now.timestamp()
    grouped: Dict[str, Dict[str, Dict[str, Any]]] = {}
    names: Dict[str, str] = {}
    for pos in positions_coll.find({}):
        uid = str(pos.get("user_id") or "")
        user = users_by_id.get(uid)
        if not user or not can_access_module(user, "securities"):
            continue
        epoch = _position_epoch(pos)
        if epoch is not None and now_ts - epoch > fresh_minutes * 60:
            continue
        symbol = str(pos.get("symbol") or "").strip()
        if not symbol:
            continue
        name = str(pos.get("name") or pos.get("stock_name") or "").strip()
        if name:
            names[symbol] = name
        mv = _to_float(pos.get("market_value")) or 0.0
        pnl = _to_float(pos.get("unrealized_pnl"))
        pct = _to_float(pos.get("unrealized_pnl_pct"))
        bucket = grouped.setdefault(uid, {}).setdefault(
            symbol, {"mv": 0.0, "pnl": 0.0, "has_pnl": False, "w_pct": 0.0, "w": 0.0}
        )
        bucket["mv"] += mv
        if pnl is not None:
            bucket["pnl"] += pnl
            bucket["has_pnl"] = True
        if pct is not None and mv > 0:
            bucket["w_pct"] += pct * mv
            bucket["w"] += mv

    if not grouped:
        return {"checked": 0, "users": 0, "notified": 0}
    name_map = _load_name_map(data_db, sorted(names.keys()))

    checked = notified = 0
    for uid, positions in grouped.items():
        settings = _settings_for(collections, uid)
        if settings.get("signal_notification_enabled") is False:
            continue
        triggered: List[Dict[str, Any]] = []
        state_updates: List[Tuple[str, Dict[str, Any]]] = []
        for symbol, agg in positions.items():
            if agg["has_pnl"] and agg["mv"] > 0:
                cost = agg["mv"] - agg["pnl"]
                pct = agg["pnl"] / cost * 100.0 if cost > 0 else None
            elif agg["w"] > 0:
                pct = agg["w_pct"] / agg["w"]
            else:
                pct = None
            if pct is None:
                continue
            checked += 1
            bucket = 0 if pct > -PORTFOLIO_LOSS_STEP else int(abs(pct) // PORTFOLIO_LOSS_STEP) * int(PORTFOLIO_LOSS_STEP)
            state_id = f"{uid}:{symbol}"
            state = state_coll.find_one({"_id": state_id})
            if not state:
                # First sight: baseline silently so deploy does not replay old losses.
                state_coll.update_one(
                    {"_id": state_id},
                    {
                        "$set": {
                            "last_bucket": bucket,
                            "last_pct": pct,
                            "market_value": agg["mv"],
                            "initialized_at": now,
                            "updated_at": now,
                        }
                    },
                    upsert=True,
                )
                continue
            last_bucket = int(state.get("last_bucket") or 0)
            if bucket > last_bucket:
                name = name_map.get(symbol) or names.get(symbol) or symbol
                triggered.append(
                    {
                        "symbol": symbol,
                        "name": name,
                        "pct": pct,
                        "market_value": agg["mv"],
                        "bucket": bucket,
                    }
                )
                state_updates.append(
                    (
                        state_id,
                        {
                            "last_bucket": bucket,
                            "last_pct": pct,
                            "market_value": agg["mv"],
                            "last_alerted_at": now,
                            "updated_at": now,
                        },
                    )
                )
            elif bucket != last_bucket or state.get("last_pct") != pct:
                state_coll.update_one(
                    {"_id": state_id},
                    {
                        "$set": {
                            "last_bucket": bucket,
                            "last_pct": pct,
                            "market_value": agg["mv"],
                            "updated_at": now,
                        }
                    },
                    upsert=True,
                )
        if not triggered:
            continue
        triggered.sort(key=lambda item: item["pct"])
        first = triggered[0]
        if len(triggered) == 1:
            title = f"持仓风险 · {first['name']} {first['pct']:+.1f}%"
        else:
            title = f"持仓风险提醒 · {len(triggered)} 只"
        parts = [
            f"{item['name']} {item['pct']:+.1f}%（市值 {item['market_value'] / 1e4:.1f} 万）"
            for item in triggered[:5]
        ]
        if len(triggered) > 5:
            parts.append(f"等 {len(triggered)} 只")
        message = "、".join(parts)
        priority = "high" if first["pct"] <= -20.0 else "medium"
        data = {
            "tab": "portfolio",
            "trade_date": today,
            "symbols": [item["symbol"] for item in triggered],
            "positions": [
                {
                    "symbol": item["symbol"],
                    "name": item["name"],
                    "unrealized_pnl_pct": round(item["pct"], 2),
                }
                for item in triggered[:5]
            ],
        }
        dedupe_key = f"portfolio_risk:{uid}:{today}:" + ",".join(
            f"{item['symbol']}:{item['bucket']}" for item in triggered
        )
        inserted = notify_user(
            collections,
            uid,
            "portfolio_risk",
            title,
            message,
            data=data,
            priority=priority,
            dedupe_key=dedupe_key,
        )
        if inserted is not None:
            for state_id, update in state_updates:
                state_coll.update_one({"_id": state_id}, {"$set": update}, upsert=True)
            notified += 1
    return {
        "checked": checked,
        "users": len(grouped),
        "notified": notified,
    }


# ── daily report ────────────────────────────────────────────────────────
def build_daily_report(
    data_db: Any,
    analyzer_db: Any,
    *,
    now: Optional[datetime] = None,
) -> Optional[Dict[str, Any]]:
    """Compose today's close report from market analysis + market regime."""
    now = now or datetime.now()
    date_str = now.strftime("%Y-%m-%d")
    ymd = now.strftime("%Y%m%d")

    cache = _collection(analyzer_db, "market_analysis_cache")
    if cache is None:
        return None
    try:
        doc = cache.find_one(
            {"analysis_date": date_str, "time_slot": "1630"},
            sort=[("created_at", -1)],
        )
        if not doc and (now.hour > 16 or (now.hour == 16 and now.minute >= 45)):
            doc = cache.find_one(
                {"analysis_date": date_str}, sort=[("created_at", -1)]
            )
    except Exception:
        log.exception("daily report: market analysis lookup failed")
        return None
    if not doc:
        return None

    result = doc.get("analysis_result") or {}
    summary = str(result.get("summary") or "").strip()
    if not summary:
        home = result.get("home_summary") or {}
        summary = str(home.get("summary_line") or "").strip()
    mood = str(result.get("mood") or "").strip()
    risk = str(result.get("riskLevel") or "").strip()

    parts: List[str] = []
    if mood:
        parts.append(f"情绪 {mood}")
    if risk:
        parts.append(f"风险 {risk}")

    reports = _collection(data_db, "market_regime_reports")
    if reports is not None:
        try:
            regime = reports.find_one({"scan_date": ymd})
        except Exception:
            regime = None
        if regime:
            alert = str(regime.get("composite_alert") or "").strip()
            label = LEVEL_LABELS.get(alert, alert)
            mcl = ((regime.get("signals") or {}).get("mcl") or {}).get("mcl")
            if label:
                mcl_text = f"（MCL {float(mcl):.1f}）" if mcl is not None else ""
                parts.append(f"市场温度 {label}{mcl_text}")

    head = " · ".join(parts)
    message = summary
    if head and message:
        message = f"{head}｜{message}"
    elif head:
        message = head
    if not message:
        return None
    if len(message) > 240:
        message = message[:239] + "…"

    return {
        "title": f"悟空量化日报 · {date_str}",
        "message": message,
        "data": {
            "tab": "market",
            "date": date_str,
            "time_slot": doc.get("time_slot"),
            "source": "dashboard",
        },
        "date": date_str,
    }


def send_daily_reports(
    collections: Dict[str, Any],
    data_db: Any,
    analyzer_db: Any,
    state_coll: Any,
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Send the daily report to active users whose configured time has arrived."""
    now = now or datetime.now()
    if now.weekday() >= 5 or now.hour < 16:
        return {"users": 0, "sent": 0, "skipped": "outside_window"}
    if state_coll is None:
        return {"users": 0, "sent": 0, "skipped": "no_state_store"}

    report = build_daily_report(data_db, analyzer_db, now=now)
    if not report:
        return {"users": 0, "sent": 0, "skipped": "no_report"}

    users = active_users_with_modules(
        collections,
        ["market-analysis", "market-regime"],
        recent_days=DAILY_REPORT_RECENT_LOGIN_DAYS,
    )
    current_minutes = _session_minutes(now)
    sent = 0
    eligible = 0
    for user in users:
        uid = _user_id(user)
        if not uid:
            continue
        settings = _settings_for(collections, uid)
        if settings.get("daily_report_enabled") is False:
            continue
        target = parse_hhmm(settings.get("daily_report_time") or DAILY_REPORT_DEFAULT_TIME)
        if target is None:
            target = parse_hhmm(DAILY_REPORT_DEFAULT_TIME) or 17 * 60
        if current_minutes < target or current_minutes > target + DAILY_REPORT_WINDOW_MINUTES:
            continue
        eligible += 1
        state = state_coll.find_one({"_id": uid}) or {}
        if state.get("last_sent_date") == report["date"]:
            continue
        inserted = notify_user(
            collections,
            uid,
            "daily_report",
            report["title"],
            report["message"],
            data=report["data"],
            priority="medium",
            dedupe_key=f"daily_report:{uid}:{report['date']}",
        )
        if inserted is not None:
            state_coll.update_one(
                {"_id": uid},
                {
                    "$set": {
                        "last_sent_date": report["date"],
                        "sent_at": now,
                        "updated_at": now,
                    }
                },
                upsert=True,
            )
            sent += 1
    return {"users": len(users), "eligible": eligible, "sent": sent}
