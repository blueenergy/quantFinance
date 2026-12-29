"""Alert when an auto-scheduled plan generation task fails without recovering.

The nightly enqueue creates one ``generate_portfolio_plan`` task per subscribed
lineage. When a task ends ``failed`` and the same (lineage, base_date) has no
completed task or plan, nobody notices until someone opens the dashboard --
exactly what happened on 2026-12-28/29 (967400d3b7e4 and 0667f7f6f989 failed
every run with a lineage-hash mismatch).

This watchdog runs shortly after the generation worker has had its chance and
pushes one DingTalk message per (lineage, base_date). It only reads Mongo.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional

from services.ops_notify import send_ops_alert

log = logging.getLogger(__name__)

# Give the worker this long after the base date before alerting, so a retry
# (or a scorer that is still finishing) does not page anyone.
DEFAULT_GRACE_HOURS = 3


def _as_datetime(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value
    if isinstance(value, (int, float)):
        return datetime.utcfromtimestamp(float(value))
    return None


def find_failed_generation(
    collections: Mapping[str, Any],
    *,
    now: Optional[datetime] = None,
    grace_hours: int = DEFAULT_GRACE_HOURS,
    lookback_days: int = 3,
) -> List[Dict[str, Any]]:
    """Failed auto tasks with no completed task and no plan for the same combo/day."""
    now = now or datetime.utcnow()
    tasks = collections["portfolio_plan_generation_tasks"]
    plans = collections["portfolio_trade_plans"]
    # look back a few days so a failure on the previous evening still counts
    cutoff = now - timedelta(days=lookback_days)
    failed = list(
        tasks.find(
            {
                "source": "auto_scheduler",
                "status": "failed",
                "created_at": {"$gte": cutoff},
            },
            {"_id": 0},
        )
    )
    out: List[Dict[str, Any]] = []
    for task in failed:
        combo = {
            "strategy_template_id": task.get("strategy_template_id"),
            "params_hash": task.get("params_hash"),
            "user_id": task.get("user_id"),
            "base_date": task.get("base_date"),
        }
        completed = tasks.find_one({**combo, "status": "completed"})
        if completed:
            continue
        has_plan = plans.find_one(
            {
                "strategy_template_id": combo["strategy_template_id"],
                "params_hash": combo["params_hash"],
                "user_id": combo["user_id"],
                "base_date": combo["base_date"],
                "origin": "strategy",
            },
            {"_id": 0, "plan_id": 1},
        )
        if has_plan:
            continue
        created = _as_datetime(task.get("completed_at") or task.get("created_at"))
        if created and (now - created).total_seconds() < grace_hours * 3600:
            continue
        out.append({**combo, "task_id": task.get("task_id"), "error": str(task.get("error_message") or "")[:300]})
    return out


def run_generation_watchdog(
    trading_collections: Mapping[str, Any],
    *,
    now: Optional[datetime] = None,
    notify_fn: Optional[Callable[[str, List[str]], bool]] = None,
) -> Dict[str, Any]:
    notify_fn = notify_fn or send_ops_alert
    failures = find_failed_generation(trading_collections, now=now)
    if not failures:
        return {"alerted": 0, "failures": []}
    lines = []
    for item in failures:
        lines.append(
            f"- `{item['params_hash']}` base_date={item['base_date']} task={item.get('task_id')}"
        )
        lines.append(f"  错误: {item['error']}")
    try:
        notify_fn("组合计划自动生成失败", lines)
    except Exception:  # noqa: BLE001
        log.warning("generation watchdog notify failed", exc_info=True)
    return {"alerted": len(failures), "failures": failures}
