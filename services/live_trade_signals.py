"""Helpers for constructing and validating executable live trade signals."""

from __future__ import annotations

import hashlib
import os
from datetime import datetime, time as dt_time, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from pydantic import BaseModel, Field, field_validator, model_validator

from services.execution_policy import (
    protected_limit_price as _protected_limit_price,
    build_price_guard,
    resolve_execution_policy,
)


LIVE_SIGNAL_SOURCE_PORTFOLIO_PLAN = "portfolio_plan"
TERMINAL_SIGNAL_STATUSES = {"filled", "executed", "rejected", "cancelled", "canceled", "partial_cancelled", "failed"}
ACTIVE_SIGNAL_STATUSES = {"pending", "retry_pending", "submitted", "partial_filled", "cancel_requested"}
# Broker-visible remark for T+0 legs. Keep in lockstep with
# quantTrader MiniQMTBroker._order_remark_for_signal (same prefix).
T0_ORDER_REMARK_PREFIX = "t0:"
CN_TZ = ZoneInfo("Asia/Shanghai")
CN_A_MORNING_OPEN = dt_time(9, 25)
CN_A_MORNING_CLOSE = dt_time(11, 30)
CN_A_AFTERNOON_OPEN = dt_time(13, 0)
CN_A_AFTERNOON_CLOSE = dt_time(15, 0)
DEFAULT_SIGNAL_VALID_TTL_SECONDS = 28800  # 8h: effectively entire A-share session (9:30–15:00)


def t0_order_remark(t0_signal_id: Optional[str]) -> str:
    """Return ``t0:{signal_id}`` for broker order_remark, or empty if missing."""
    text = str(t0_signal_id or "").strip()
    return f"{T0_ORDER_REMARK_PREFIX}{text}" if text else ""


def stamp_t0_correlation(signals: Iterable[Dict[str, Any]], t0_signal_id: str) -> str:
    """Stamp ``t0_signal_id`` / ``order_remark`` onto published live signals.

    ``order_id`` stays the API idempotency key (P3-B). The broker remark is the
    T+0 signal id so fills can be joined back without waiting on order_id.
    """
    remark = t0_order_remark(t0_signal_id)
    for signal in signals:
        signal["t0_signal_id"] = t0_signal_id
        signal["order_remark"] = remark
    return remark


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw in (None, ""):
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _to_cn_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(CN_TZ)


def _from_cn_datetime(value: datetime) -> datetime:
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _next_weekday(value) -> Any:
    current = value + timedelta(days=1)
    while current.weekday() >= 5:
        current += timedelta(days=1)
    return current


def _execute_date_open_cn(execute_date: Any) -> Optional[datetime]:
    """Return the 09:25 CN open for a plan ``execute_date`` (YYYYMMDD)."""

    text = str(execute_date or "").strip().replace("-", "")
    if len(text) != 8 or not text.isdigit():
        return None
    try:
        day = datetime.strptime(text, "%Y%m%d").date()
    except ValueError:
        return None
    return datetime.combine(day, CN_A_MORNING_OPEN, tzinfo=CN_TZ)


def default_activate_after(now: datetime, execute_date: Optional[Any] = None) -> datetime:
    """Return the next conservative A-share executable window anchor.

    When ``execute_date`` is supplied and its open is still ahead of ``now``,
    anchor to that open. A plan published ahead of its execute_date (e.g. an
    intraday rebuild for tomorrow's session) must not become executable today
    just because ``now`` falls inside a trading session.
    """

    local_now = _to_cn_datetime(now)
    execute_open = _execute_date_open_cn(execute_date)
    if execute_open is not None and execute_open > local_now:
        return _from_cn_datetime(execute_open)
    local_date = local_now.date()
    local_time = local_now.time()

    if local_now.weekday() >= 5:
        next_date = local_date
        while next_date.weekday() >= 5:
            next_date += timedelta(days=1)
        return _from_cn_datetime(datetime.combine(next_date, CN_A_MORNING_OPEN, tzinfo=CN_TZ))

    if local_time < CN_A_MORNING_OPEN:
        return _from_cn_datetime(datetime.combine(local_date, CN_A_MORNING_OPEN, tzinfo=CN_TZ))
    if CN_A_MORNING_OPEN <= local_time <= CN_A_MORNING_CLOSE:
        return now
    if local_time < CN_A_AFTERNOON_OPEN:
        return _from_cn_datetime(datetime.combine(local_date, CN_A_AFTERNOON_OPEN, tzinfo=CN_TZ))
    if CN_A_AFTERNOON_OPEN <= local_time <= CN_A_AFTERNOON_CLOSE:
        return now

    next_date = _next_weekday(local_date)
    return _from_cn_datetime(datetime.combine(next_date, CN_A_MORNING_OPEN, tzinfo=CN_TZ))


def default_valid_until(now: datetime, activate_after: Optional[datetime] = None) -> datetime:
    mode = (os.getenv("PORTFOLIO_SIGNAL_VALID_UNTIL_MODE") or "from_activate_after").strip().lower()
    ttl = max(1, _env_int("PORTFOLIO_SIGNAL_VALID_TTL_SECONDS", DEFAULT_SIGNAL_VALID_TTL_SECONDS))
    if mode == "from_publish":
        anchor = now
    elif mode == "session_close":
        local_anchor = _to_cn_datetime(activate_after or now)
        return _from_cn_datetime(datetime.combine(local_anchor.date(), CN_A_AFTERNOON_CLOSE, tzinfo=CN_TZ))
    else:
        anchor = activate_after or now
    return anchor + timedelta(seconds=ttl)


# --- Liquidity-aware execution window (2027-01-02) -------------------------
#
# Minute-bar measurement over 2015-2026 (2737 days): for stocks whose daily
# turnover is below ~2亿, the price 20 minutes after the open sits ~5bp BELOW
# the 09:25 auction price on average (t ~ -4..-6); above ~5亿 the drift is
# +12..+18bp (t ~ 11..15).  So a low-liquidity BUY may be delayed from the
# 09:25 auction to 09:45 to buy cheaper.
#
# Default is ``auction_only`` — behaviour unchanged.  A lineage opts in via
# ``params_snapshot.execution_window`` / ``params_override.execution_window``:
#   {"mode": "liquidity_aware",
#    "buy_delay_amount_below_yuan": 200000000,   # 前一日成交额低于此值才延迟
#    "buy_delay_minutes": 20}                    # 09:25 -> 09:45
#
# Only the MORNING-OPEN anchor (09:25 CN) is ever delayed: an intraday
# activate_after (manual rebalance) is left alone.
EXECUTION_WINDOW_AUCTION_ONLY = "auction_only"
EXECUTION_WINDOW_LIQUIDITY_AWARE = "liquidity_aware"
EXECUTION_WINDOW_MODES = (EXECUTION_WINDOW_AUCTION_ONLY, EXECUTION_WINDOW_LIQUIDITY_AWARE)
DEFAULT_BUY_DELAY_AMOUNT_BELOW_YUAN = 200_000_000.0
DEFAULT_BUY_DELAY_MINUTES = 20


def resolve_execution_window(params: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Merge ``params['execution_window']`` over the safe default (auction_only)."""
    raw = (params or {}).get("execution_window")
    raw = raw if isinstance(raw, dict) else {}
    mode = str(raw.get("mode") or EXECUTION_WINDOW_AUCTION_ONLY).strip().lower()
    if mode not in EXECUTION_WINDOW_MODES:
        mode = EXECUTION_WINDOW_AUCTION_ONLY
    threshold = raw.get("buy_delay_amount_below_yuan", DEFAULT_BUY_DELAY_AMOUNT_BELOW_YUAN)
    try:
        threshold = float(threshold)
    except (TypeError, ValueError):
        threshold = DEFAULT_BUY_DELAY_AMOUNT_BELOW_YUAN
    if threshold <= 0:
        threshold = DEFAULT_BUY_DELAY_AMOUNT_BELOW_YUAN
    minutes = raw.get("buy_delay_minutes", DEFAULT_BUY_DELAY_MINUTES)
    try:
        minutes = int(minutes)
    except (TypeError, ValueError):
        minutes = DEFAULT_BUY_DELAY_MINUTES
    if minutes <= 0:
        minutes = DEFAULT_BUY_DELAY_MINUTES
    return {
        "mode": mode,
        "buy_delay_amount_below_yuan": threshold,
        "buy_delay_minutes": minutes,
    }


def plan_execution_window(plan: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Resolve a plan's execution window (snapshot authoritative, override fallback)."""
    snapshot = dict((plan or {}).get("params_snapshot") or {})
    override = dict((plan or {}).get("params_override") or {})
    if "execution_window" not in snapshot and "execution_window" in override:
        snapshot["execution_window"] = override["execution_window"]
    return resolve_execution_window(snapshot)


def delayed_activate_after(activate_after: Optional[datetime], *, minutes: int) -> Optional[datetime]:
    """Shift a 09:25-CN morning-open anchor by ``minutes`` (same trading day)."""
    if activate_after is None or minutes <= 0:
        return activate_after
    local = _to_cn_datetime(activate_after)
    if local.timetz().replace(tzinfo=None) != CN_A_MORNING_OPEN:
        return activate_after
    return _from_cn_datetime(local + timedelta(minutes=minutes))


class LiveTradeSignal(BaseModel):
    """Minimum executable signal contract consumed by quantTrader."""

    order_id: str
    user_id: str
    securities_account_id: str
    account_id: str
    broker: str
    mode: str = Field(default="live")
    is_executable: bool = Field(default=True)
    source: str
    plan_id: str
    strategy_template_id: str
    params_hash: str = Field(default="")
    symbol: str
    name: str = Field(default="")
    action: str
    size: int
    price: Optional[float] = None
    order_type: str = Field(default="limit")
    execution_phase: Optional[str] = None
    execution_priority: int = Field(default=1000)
    plan_item_rank: Optional[int] = None
    reference_price: Optional[float] = None
    reference_price_source: str = Field(default="estimated_price")
    max_slippage_bps: int = Field(default=100)
    fee_model: Dict[str, Any] = Field(default_factory=dict)
    price_floor: Optional[float] = None
    price_ceiling: Optional[float] = None
    effective_limit_price: Optional[float] = None
    activate_after: Optional[datetime] = None
    valid_until: Optional[datetime] = None
    phase_barrier: Optional[Dict[str, Any]] = None
    # Optional intraday take-profit trigger price (absolute).  Set by the
    # publisher for BUY signals when the plan's params_snapshot carries a
    # positive take_profit_pct; the trader arms a conditional sell at this
    # price once the buy fills (see quantTrader execution_tracker).
    take_profit_price: Optional[float] = None
    # Ratio carried alongside the absolute placeholder so the trader can
    # recompute the trigger from the actual fill price (platform original:
    # filled_price * (1 + take_profit_pct)) rather than the pre-open reference.
    take_profit_pct: Optional[float] = None
    status: str = Field(default="pending")
    created_at: datetime

    @field_validator("mode")
    def _mode_must_be_live(cls, value: str) -> str:
        if value != "live":
            raise ValueError("live trade signal mode must be live")
        return value

    @field_validator("action")
    def _normalize_action(cls, value: str) -> str:
        normalized = str(value or "").lower()
        if normalized not in {"buy", "sell"}:
            raise ValueError("action must be buy or sell")
        return normalized

    @field_validator("size")
    def _size_must_be_positive(cls, value: int) -> int:
        if int(value or 0) <= 0:
            raise ValueError("size must be positive")
        return int(value)

    @field_validator("order_type")
    def _order_type_allowed(cls, value: str) -> str:
        normalized = str(value or "limit").lower()
        if normalized not in {"limit", "market"}:
            raise ValueError("order_type must be limit or market")
        return normalized

    @field_validator("execution_phase")
    def _execution_phase_allowed(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        normalized = str(value or "").lower()
        if normalized not in {"sell", "buy"}:
            raise ValueError("execution_phase must be sell or buy")
        return normalized

    @field_validator("max_slippage_bps")
    def _max_slippage_bps_non_negative(cls, value: int) -> int:
        if int(value or 0) < 0:
            raise ValueError("max_slippage_bps must be non-negative")
        return int(value)

    @model_validator(mode="after")
    def _default_execution_phase(self) -> "LiveTradeSignal":
        if self.execution_phase is None:
            self.execution_phase = self.action
        return self

    def to_mongo(self) -> Dict[str, Any]:
        doc = self.model_dump()
        created_at = self.created_at
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        doc["timestamp"] = created_at.timestamp()
        doc["datetime"] = self.created_at
        doc["strategy"] = self.strategy_template_id
        return doc


PHASE_BARRIER_PLAN_SELLS_TERMINAL = "plan_sells_terminal"

# Plan-level execution phase states (derived, see docs/stable_rebalance_execution.md D1).
PLAN_PHASE_APPROVED_PUBLISHED = "approved_published"
PLAN_PHASE_SELLING = "selling"
PLAN_PHASE_SELL_SETTLED = "sell_settled"
PLAN_PHASE_BUYING = "buying"
PLAN_PHASE_DONE = "done"


def build_plan_sells_terminal_barrier(plan_id: str) -> Dict[str, Any]:
    """Barrier carried on buy signals: hold until the plan's sells are terminal.

    Written in Phase 1, enforced by the trader in Phase 2 (see design doc D3).
    """

    return {"type": PHASE_BARRIER_PLAN_SELLS_TERMINAL, "plan_id": str(plan_id)}


def _signal_is_terminal(signal: Dict[str, Any]) -> bool:
    return str(signal.get("status") or "").lower() in TERMINAL_SIGNAL_STATUSES


def sells_barrier_satisfied(signals: Iterable[Dict[str, Any]]) -> bool:
    """Return True when every live sell signal in ``signals`` is terminal.

    Barrier definition (design doc D2): for a plan, the sell barrier is satisfied
    when all ``mode=live`` ``execution_phase=sell`` signals are in a terminal
    status. Cancelled/rejected sells count as terminal (the barrier means "no
    in-flight sells", not "all sells filled"). A plan with no sell signals
    trivially satisfies the barrier.
    """

    for signal in signals:
        if str(signal.get("mode") or "live").lower() != "live":
            continue
        phase = str(signal.get("execution_phase") or signal.get("action") or "").lower()
        if phase != "sell":
            continue
        if not _signal_is_terminal(signal):
            return False
    return True


def derive_execution_phase_state(signals: Iterable[Dict[str, Any]]) -> str:
    """Derive the plan-level execution phase from its live signals.

    This is a computed value (design doc D1); it is never stored as authoritative
    state. ``partial_done`` is intentionally not produced in Phase 1 (D3).
    """

    signals = [s for s in signals if str(s.get("mode") or "live").lower() == "live"]
    if not signals:
        return PLAN_PHASE_APPROVED_PUBLISHED

    sells = [s for s in signals if str(s.get("execution_phase") or s.get("action") or "").lower() == "sell"]
    buys = [s for s in signals if str(s.get("execution_phase") or s.get("action") or "").lower() == "buy"]

    sells_settled = sells_barrier_satisfied(signals)
    if not sells_settled:
        return PLAN_PHASE_SELLING

    if not buys:
        return PLAN_PHASE_DONE

    if all(_signal_is_terminal(s) for s in buys):
        return PLAN_PHASE_DONE

    buys_started = any(str(s.get("status") or "").lower() != "pending" for s in buys)
    if buys_started:
        return PLAN_PHASE_BUYING

    return PLAN_PHASE_SELL_SETTLED


def stable_live_order_id(
    *,
    plan_id: str,
    symbol: str,
    action: str,
    size: int,
    target_shares: Optional[int] = None,
    delta_shares: Optional[int] = None,
) -> str:
    """Build a deterministic idempotency key for plan-published live signals."""

    raw = "|".join(
        [
            str(plan_id),
            str(symbol),
            str(action).lower(),
            str(int(size or 0)),
            str(target_shares if target_shares is not None else ""),
            str(delta_shares if delta_shares is not None else ""),
        ]
    )
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]
    return f"live-plan-{digest}"


def build_portfolio_plan_live_signal(
    *,
    plan: Dict[str, Any],
    item: Dict[str, Any],
    account: Dict[str, Any],
    now: datetime,
    prior_amount_yuan: Optional[float] = None,
) -> Optional[LiveTradeSignal]:
    delta = int(item.get("delta_shares", 0) or 0)
    symbol = str(item.get("symbol") or "").strip()
    if not symbol or delta == 0:
        return None

    action = "buy" if delta > 0 else "sell"
    execution_phase = action
    size = abs(delta)
    price = item.get("estimated_price")
    if price is not None:
        price = float(price)
    rank = item.get("rank")
    plan_item_rank = int(rank) if rank is not None else None
    reference_price_source = str(item.get("price_source") or "estimated_price")
    policy = resolve_execution_policy(account, reference_price_source=reference_price_source)
    reference_price = price if price and price > 0 else None
    guard = build_price_guard(reference_price, action, policy)
    max_slippage_bps = guard.max_slippage_bps
    price_floor = guard.price_floor
    price_ceiling = guard.price_ceiling
    effective_limit_price = guard.effective_limit_price
    execution_priority = int(plan_item_rank if plan_item_rank is not None else 1000)
    if action == "sell":
        execution_priority -= 10000
    activate_after = default_activate_after(now, execute_date=plan.get("execute_date"))
    # Liquidity-aware execution window: low-liquidity BUYs may be delayed from
    # the 09:25 auction to 09:45 (see the constants above).  Off by default.
    execution_window = plan_execution_window(plan)
    if (
        action == "buy"
        and execution_window["mode"] == EXECUTION_WINDOW_LIQUIDITY_AWARE
        and prior_amount_yuan is not None
        and prior_amount_yuan < execution_window["buy_delay_amount_below_yuan"]
    ):
        activate_after = delayed_activate_after(
            activate_after, minutes=execution_window["buy_delay_minutes"]
        ) or activate_after
    # Phase 1: buy signals carry the sell barrier; enforcement lands in Phase 2.
    phase_barrier = (
        build_plan_sells_terminal_barrier(str(plan["plan_id"])) if action == "buy" else None
    )

    order_id = stable_live_order_id(
        plan_id=str(plan["plan_id"]),
        symbol=symbol,
        action=action,
        size=size,
        target_shares=int(item.get("target_shares", 0) or 0),
        delta_shares=delta,
    )
    # Intraday take-profit trigger for BUY signals: absolute price derived
    # from the plan's params_snapshot.take_profit_pct and the reference price.
    # Absent (None) when the plan has no positive take_profit_pct.
    take_profit_price: Optional[float] = None
    take_profit_pct: Optional[float] = None
    if action == "buy" and reference_price is not None:
        try:
            tp_pct = float((plan.get("params_snapshot") or {}).get("take_profit_pct") or 0.0)
        except (TypeError, ValueError):
            tp_pct = 0.0
        if tp_pct > 0:
            take_profit_pct = tp_pct
            take_profit_price = round(reference_price * (1.0 + tp_pct), 2)
    return LiveTradeSignal(
        order_id=order_id,
        user_id=str(plan["user_id"]),
        securities_account_id=str(account["_id"]),
        account_id=str(account.get("account_id") or ""),
        broker=str(account.get("broker") or ""),
        source=LIVE_SIGNAL_SOURCE_PORTFOLIO_PLAN,
        plan_id=str(plan["plan_id"]),
        strategy_template_id=str(plan["strategy_template_id"]),
        params_hash=str(plan.get("params_hash") or ""),
        symbol=symbol,
        name=str(item.get("name") or ""),
        action=action,
        size=size,
        price=price,
        order_type=guard.order_type if reference_price is not None else "market",
        execution_phase=execution_phase,
        execution_priority=execution_priority,
        plan_item_rank=plan_item_rank,
        reference_price=reference_price,
        reference_price_source=reference_price_source,
        max_slippage_bps=max_slippage_bps,
        fee_model=account.get("fee_model") or {},
        price_floor=price_floor,
        price_ceiling=price_ceiling,
        effective_limit_price=effective_limit_price,
        activate_after=activate_after,
        valid_until=default_valid_until(now, activate_after),
        phase_barrier=phase_barrier,
        take_profit_price=take_profit_price,
        take_profit_pct=take_profit_pct,
        created_at=now,
    )


def ensure_live_signal_contract(doc: Dict[str, Any]) -> Dict[str, Any]:
    """Validate and normalize an existing signal-like dict."""

    try:
        return LiveTradeSignal(**doc).to_mongo()
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"invalid live trade signal: {exc}") from exc


def in_flight_sell_qty(
    finance_collections: Dict[str, Any],
    user_id: str,
    symbols: Iterable[str],
    securities_account_id: Optional[str] = None,
) -> int:
    """Shares already committed to the broker by live sell orders still in flight.

    ``trader_positions`` is a periodic snapshot, so its available quantity can
    still include shares an active sell order has claimed. Callers that must not
    double-spend that quantity subtract this.

    Deliberately does not try to tell whether the broker snapshot already froze
    these shares: comparing signal timestamps against ``synced_at`` needs a
    timezone-correct conversion that is easy to get wrong, and erring toward a
    smaller available quantity only makes the caller more conservative.
    """
    candidates = [str(s).strip() for s in symbols if str(s or "").strip()]
    if not candidates:
        return 0
    query: Dict[str, Any] = {
        "user_id": str(user_id),
        "mode": "live",
        "action": "sell",
        "symbol": {"$in": candidates},
        "status": {"$in": sorted(ACTIVE_SIGNAL_STATUSES)},
    }
    if securities_account_id:
        query["securities_account_id"] = str(securities_account_id)
    total = 0
    for row in finance_collections["trade_signals"].find(query, {"_id": 0, "size": 1}):
        try:
            size = int(row.get("size") or 0)
        except (TypeError, ValueError):
            continue
        if size > 0:
            total += size
    return total


def active_signal_query_for_order_ids(user_id: str, order_ids: Iterable[str]) -> Dict[str, Any]:
    return {
        "user_id": str(user_id),
        "order_id": {"$in": list(order_ids)},
        "mode": "live",
        "is_executable": True,
        "status": {"$in": sorted(ACTIVE_SIGNAL_STATUSES)},
    }


def summarize_signal_statuses(signals: List[Dict[str, Any]]) -> Dict[str, int]:
    summary: Dict[str, int] = {}
    for signal in signals:
        status = str(signal.get("status") or "unknown")
        summary[status] = summary.get(status, 0) + 1
    return summary
