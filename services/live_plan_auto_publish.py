"""Auto-publish approved live rebalance plans for opted-in lineages.

The scheduler job ``live_plan_auto_publish`` runs every five minutes in the
19:35-22:00 window.  For each lineage whose ``portfolio_lineage_controls`` doc
carries ``execution_venue=live`` and ``live_execution_mode=auto_publish`` it:

1. claims the approved rebalance/trailing-stop plan atomically,
2. runs ``publish-live-signals`` with ``dry_run=true`` first,
3. only confirms when the risk report has zero blockers, all-or-nothing,
4. alerts DingTalk on success, blockers, or plans left unpublished at cutoff.

It never force-publishes and never uses ``allow_partial``: a blocked plan stops
and waits for a human, which is the difference between automation and an
unattended order path.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, time, timedelta
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

from services.ops_notify import send_ops_alert

log = logging.getLogger(__name__)

AUTO_PUBLISH_PLAN_TYPES = ("rebalance", "trailing_stop_sell")
AUTO_PUBLISH_ORIGINS = ("strategy", "trailing_stop_monitor")
AUTO_PUBLISH_CLAIM_TTL_SECONDS = 900

WINDOW_START = time(19, 35)
WINDOW_END = time(22, 0)
CUTOFF_ALERT_END = time(22, 10)

BLOCKER_TITLES = {
    "live_trading_disabled": "账户未开启实盘",
    "account_binding_missing": "账户绑定缺失",
    "insufficient_cash": "可用现金不足",
    "insufficient_available_position": "可卖数量不足",
    "insufficient_lineage_position": "血缘持仓不足",
    "missing_price": "缺少可用价格",
    "missing_plan_equity": "计划权益基线缺失",
    "missing_plan_cash": "计划现金基线缺失",
    "max_order_amount_exceeded": "超过单笔金额上限",
    "max_daily_amount_exceeded": "超过单日金额上限",
    "max_position_pct_exceeded": "超过单票仓位上限",
    "account_not_synced": "账户快照未同步",
}


def _now_cn() -> datetime:
    return datetime.now()


def in_publish_window(now: Optional[datetime] = None) -> bool:
    moment = (now or _now_cn()).time()
    return WINDOW_START <= moment < WINDOW_END


def in_cutoff_alert_window(now: Optional[datetime] = None) -> bool:
    moment = (now or _now_cn()).time()
    return WINDOW_END <= moment < CUTOFF_ALERT_END


def _control_key(plan: Mapping[str, Any]) -> Tuple[str, str, Any]:
    return (
        str(plan.get("strategy_template_id") or ""),
        str(plan.get("params_hash") or ""),
        plan.get("user_id"),
    )


def _load_controls(
    trading_collections: Mapping[str, Any],
    plans: Iterable[Mapping[str, Any]],
) -> Dict[Tuple[str, str, Any], Dict[str, Any]]:
    keys = {_control_key(plan) for plan in plans}
    if not keys:
        return {}
    try:
        controls = trading_collections["portfolio_lineage_controls"]
    except (KeyError, TypeError):
        return {}
    rows = list(
        controls.find(
            {
                "strategy_template_id": {"$in": sorted({key[0] for key in keys})},
                "params_hash": {"$in": sorted({key[1] for key in keys})},
            }
        )
    )
    by_key: Dict[Tuple[str, str, Any], Dict[str, Any]] = {}
    for row in rows:
        row_key = (str(row.get("strategy_template_id") or ""), str(row.get("params_hash") or ""), row.get("user_id"))
        if row_key in keys:
            by_key[row_key] = row
    return by_key


def lineage_auto_publish_enabled(control: Optional[Mapping[str, Any]]) -> bool:
    if not control:
        return False
    if bool(control.get("paused")):
        return False
    if str(control.get("execution_venue") or "") != "live":
        return False
    if str(control.get("live_execution_mode") or "") != "auto_publish":
        return False
    return bool(str(control.get("securities_account_id") or "").strip())


def select_auto_publish_plans(
    trading_collections: Mapping[str, Any],
    *,
    base_date: str,
    include_unapproved: bool = False,
) -> List[Dict[str, Any]]:
    """Return plans on auto-publish lineages that still need publishing."""
    statuses = ["needs_review", "approved"] if include_unapproved else ["approved"]
    query = {
        "base_date": base_date,
        "status": {"$in": statuses},
        "plan_type": {"$in": list(AUTO_PUBLISH_PLAN_TYPES)},
        "origin": {"$in": list(AUTO_PUBLISH_ORIGINS)},
        "record_kind": "trade_plan",
        "live_signals_published_at": None,
    }
    plans_coll = trading_collections["portfolio_trade_plans"]
    plans = list(plans_coll.find(query, {"_id": 0}))
    controls = _load_controls(trading_collections, plans)
    selected: List[Dict[str, Any]] = []
    for plan in plans:
        control = controls.get(_control_key(plan))
        if lineage_auto_publish_enabled(control):
            selected.append({**plan, "_auto_publish_control": control})
    return selected


def _claim_plan(plans_coll, plan_id: str, now: datetime) -> bool:
    stale_before = now - timedelta(seconds=AUTO_PUBLISH_CLAIM_TTL_SECONDS)
    result = plans_coll.update_one(
        {
            "plan_id": plan_id,
            "status": "approved",
            "live_signals_published_at": None,
            "$or": [
                {"auto_publish_claimed_at": {"$exists": False}},
                {"auto_publish_claimed_at": {"$lt": stale_before}},
            ],
        },
        {
            "$set": {
                "auto_publish_claimed_at": now,
                "auto_publish_claimed_by": "scheduler",
                "auto_publish_last_attempt_at": now,
            }
        },
    )
    return bool(getattr(result, "modified_count", 0))


def _release_claim(plans_coll, plan_id: str, *, error: Optional[str] = None, now: Optional[datetime] = None) -> None:
    update: Dict[str, Any] = {"$unset": {"auto_publish_claimed_at": "", "auto_publish_claimed_by": ""}}
    if error:
        update["$set"] = {
            "auto_publish_last_error": error[:500],
            "auto_publish_last_error_at": now or _now_cn(),
        }
    plans_coll.update_one({"plan_id": plan_id}, update)


def _mark_noop(plans_coll, plan_id: str, now: datetime) -> None:
    plans_coll.update_one(
        {
            "plan_id": plan_id,
            "live_signals_published_at": None,
        },
        {
            "$set": {"auto_publish_no_signals_at": now},
            "$unset": {"auto_publish_claimed_at": "", "auto_publish_claimed_by": "", "auto_publish_last_error": ""},
        },
    )


def blocked_reasons(data: Mapping[str, Any]) -> List[str]:
    reasons: set[str] = set()
    risk_report = data.get("risk_report") or {}
    for item in risk_report.get("items") or []:
        reasons.update(str(blocker) for blocker in (item.get("blockers") or []))
    reprice_summary = data.get("reprice_summary") or {}
    reasons.update(str(blocker) for blocker in (reprice_summary.get("blockers") or []))
    for item in data.get("skipped_items") or []:
        if item.get("reason"):
            reasons.add(str(item["reason"]))
    return sorted(reasons)


def _describe_blockers(reasons: Iterable[str]) -> List[str]:
    return [BLOCKER_TITLES.get(reason, reason) for reason in reasons]


def _notify_once(
    plans_coll,
    plan: Mapping[str, Any],
    *,
    key: str,
    title: str,
    lines: List[str],
    notify_fn: Callable[[str, List[str]], bool],
) -> bool:
    plan_id = str(plan.get("plan_id") or "")
    stored = plans_coll.find_one({"plan_id": plan_id}, {"auto_publish_alerted_key": 1}) or {}
    if stored.get("auto_publish_alerted_key") == key:
        return False
    notify_fn(title, lines)
    plans_coll.update_one(
        {"plan_id": plan_id},
        {"$set": {"auto_publish_alerted_key": key, "auto_publish_alerted_at": _now_cn()}},
    )
    return True


def _publish_via_api(
    plan_id: str,
    *,
    securities_account_id: str,
    user_id: str,
    dry_run: bool,
) -> Dict[str, Any]:
    """Call the canonical publish endpoint from the scheduler process.

    The endpoint owns repricing and the risk report; duplicating that logic here
    would create a second source of truth.  It is an async handler wrapped with
    ``run_in_threadpool``, so run it on a private event loop exactly like the
    intraday T+0 auto-execute path does.
    """
    from routers.portfolio_plans import PublishLiveSignalsRequest
    from routers.portfolio_plans.publishing import publish_portfolio_plan_live_signals

    request = PublishLiveSignalsRequest(
        securities_account_id=securities_account_id,
        dry_run=dry_run,
        allow_partial=False,
    )
    current_user = {"id": user_id}

    async def _run() -> Dict[str, Any]:
        return await publish_portfolio_plan_live_signals(plan_id, request, current_user)

    try:
        return asyncio.run(_run())
    except RuntimeError:
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(_run())
        finally:
            loop.close()


def _lines_for_plan(plan: Mapping[str, Any], data: Mapping[str, Any]) -> List[str]:
    lines = [
        f"- plan: `{plan.get('plan_id')}`",
        f"- lineage: `{plan.get('params_hash')}` / {plan.get('strategy_name') or plan.get('strategy_template_id')}",
        f"- base_date: {plan.get('base_date')} → execute_date: {plan.get('execute_date')}",
    ]
    risk_report = data.get("risk_report") or {}
    lines.append(
        f"- 信号: inserted={data.get('inserted_count', 0)} existing={data.get('existing_count', 0)} "
        f"publishable={data.get('publishable_count', 0)}"
    )
    if risk_report.get("items"):
        lines.append(f"- 风控标的: {len(risk_report.get('items') or [])}")
    return lines


def run_auto_publish(
    trading_collections: Mapping[str, Any],
    *,
    now: Optional[datetime] = None,
    base_date: Optional[str] = None,
    publish_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    notify_fn: Optional[Callable[[str, List[str]], bool]] = None,
) -> Dict[str, Any]:
    """One scheduler tick. Returns a small audit dict for the job log."""
    moment = now or _now_cn()
    base_date = base_date or moment.strftime("%Y%m%d")
    publish_fn = publish_fn or _publish_via_api
    notify_fn = notify_fn or send_ops_alert
    plans_coll = trading_collections["portfolio_trade_plans"]

    if in_cutoff_alert_window(moment):
        pending = select_auto_publish_plans(
            trading_collections, base_date=base_date, include_unapproved=True
        )
        alerted: List[str] = []
        for plan in pending:
            if _notify_once(
                plans_coll,
                plan,
                key="window_closed",
                title="实盘自动发布窗口已结束，仍有计划未发布",
                lines=[
                    f"- plan: `{plan.get('plan_id')}` status={plan.get('status')}",
                    f"- lineage: `{plan.get('params_hash')}`",
                    "- 已超过 22:00，不再自动发布；请人工检查后按需发布。",
                ],
                notify_fn=notify_fn,
            ):
                alerted.append(str(plan.get("plan_id")))
        return {"phase": "cutoff", "pending": len(pending), "alerted": alerted}

    if not in_publish_window(moment):
        return {"phase": "outside_window"}

    plans = select_auto_publish_plans(trading_collections, base_date=base_date)
    published: List[Dict[str, Any]] = []
    blocked: List[Dict[str, Any]] = []
    noops: List[str] = []
    errors: List[Dict[str, Any]] = []

    for plan in plans:
        plan_id = str(plan.get("plan_id") or "")
        control = plan.get("_auto_publish_control") or {}
        account_id = str(control.get("securities_account_id") or "")
        user_id = str(plan.get("user_id") or "")
        if not plan_id or not account_id:
            continue
        if not _claim_plan(plans_coll, plan_id, moment):
            continue
        try:
            dry = publish_fn(
                plan_id,
                securities_account_id=account_id,
                user_id=user_id,
                dry_run=True,
            ) or {}
            data = dry.get("data") or {}
            reasons = blocked_reasons(data)
            if data.get("blocked") or reasons:
                _release_claim(plans_coll, plan_id, error="blocked:" + ",".join(reasons), now=moment)
                blocked.append({"plan_id": plan_id, "reasons": reasons})
                _notify_once(
                    plans_coll,
                    plan,
                    key="blocked:" + ",".join(reasons),
                    title="实盘自动发布被拦截（未下单）",
                    lines=[
                        f"- plan: `{plan_id}`",
                        f"- lineage: `{plan.get('params_hash')}`",
                        f"- 原因: {', '.join(_describe_blockers(reasons))}",
                        "- 已按 all-or-nothing 停手，未写入 trade_signals；请人工检查。",
                    ],
                    notify_fn=notify_fn,
                )
                continue

            publishable = int(data.get("publishable_count") or 0)
            if publishable <= 0:
                _mark_noop(plans_coll, plan_id, moment)
                noops.append(plan_id)
                continue

            confirm = publish_fn(
                plan_id,
                securities_account_id=account_id,
                user_id=user_id,
                dry_run=False,
            ) or {}
            confirmed = confirm.get("data") or {}
            if confirmed.get("blocked"):
                reasons = blocked_reasons(confirmed) or ["blocked"]
                _release_claim(plans_coll, plan_id, error="confirm_blocked:" + ",".join(reasons), now=moment)
                blocked.append({"plan_id": plan_id, "reasons": reasons})
                _notify_once(
                    plans_coll,
                    plan,
                    key="confirm_blocked:" + ",".join(reasons),
                    title="实盘自动发布确认阶段被拦截（未下单）",
                    lines=[
                        f"- plan: `{plan_id}`",
                        f"- 原因: {', '.join(_describe_blockers(reasons))}",
                        "- dry-run 通过但确认阶段被拦截；请人工检查。",
                    ],
                    notify_fn=notify_fn,
                )
                continue

            plans_coll.update_one(
                {"plan_id": plan_id},
                {"$unset": {"auto_publish_claimed_at": "", "auto_publish_claimed_by": "", "auto_publish_last_error": ""}},
            )
            published.append({"plan_id": plan_id, "inserted": confirmed.get("inserted_count", 0)})
            notify_fn(
                "实盘自动换仓信号已发布",
                _lines_for_plan(plan, confirmed)
                + ["- 后续由 quantTrader 在下一交易时段自动报单。"],
            )
        except Exception as exc:  # noqa: BLE001 - one bad plan must not block the rest
            _release_claim(plans_coll, plan_id, error=f"{type(exc).__name__}: {exc}", now=moment)
            errors.append({"plan_id": plan_id, "error": str(exc)})
            _notify_once(
                plans_coll,
                plan,
                key=f"error:{type(exc).__name__}:{str(exc)[:120]}",
                title="实盘自动发布出错（未下单）",
                lines=[
                    f"- plan: `{plan_id}`",
                    f"- 错误: `{type(exc).__name__}: {str(exc)[:300]}`",
                    "- 下一个 tick 会重试；如持续失败请人工检查。",
                ],
                notify_fn=notify_fn,
            )
            log.warning("live auto publish failed plan=%s: %s", plan_id, exc, exc_info=True)

    return {
        "phase": "publish",
        "candidates": len(plans),
        "published": published,
        "blocked": blocked,
        "noops": noops,
        "errors": errors,
    }
