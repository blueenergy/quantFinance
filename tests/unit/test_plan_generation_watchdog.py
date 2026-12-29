"""Tests for the plan generation failure watchdog."""

from datetime import datetime, timedelta

import mongomock

from services.plan_generation_watchdog import (
    find_failed_generation,
    run_generation_watchdog,
)

NOW = datetime(2026, 12, 29, 12, 0)
COMBO = {
    "strategy_template_id": "growth_cycle_index_enhanced",
    "params_hash": "967400d3b7e4",
    "user_id": "user-1",
    "base_date": "20261228",
}


def _collections(tasks, plans=()):
    client = mongomock.MongoClient()
    trading = client["quant_trading"]
    if tasks:
        trading["portfolio_plan_generation_tasks"].insert_many(list(tasks))
    if plans:
        trading["portfolio_trade_plans"].insert_many(list(plans))
    return trading


def _failed(hours_ago=5, **overrides):
    doc = {
        **COMBO,
        "task_id": "t-failed",
        "source": "auto_scheduler",
        "status": "failed",
        "error_message": "refusing to generate: resolved params_hash de15727738f7",
        "created_at": NOW - timedelta(hours=hours_ago),
    }
    doc.update(overrides)
    return doc


def test_failed_task_without_plan_is_reported():
    trading = _collections([_failed()])
    failures = find_failed_generation(trading, now=NOW)
    assert len(failures) == 1
    assert failures[0]["params_hash"] == "967400d3b7e4"
    assert "de15727738f7" in failures[0]["error"]


def test_recovered_combo_is_silent():
    trading = _collections(
        [
            _failed(),
            {**COMBO, "task_id": "t-ok", "source": "auto_scheduler", "status": "completed", "created_at": NOW - timedelta(hours=4)},
        ]
    )
    assert find_failed_generation(trading, now=NOW) == []


def test_plan_present_is_silent():
    trading = _collections(
        [_failed()],
        [
            {
                **COMBO,
                "plan_id": "p1",
                "origin": "strategy",
                "status": "generated",
            }
        ],
    )
    assert find_failed_generation(trading, now=NOW) == []


def test_grace_period_suppresses_fresh_failures():
    trading = _collections([_failed(hours_ago=1)])
    assert find_failed_generation(trading, now=NOW) == []


def test_manual_and_old_failures_are_ignored():
    trading = _collections(
        [
            _failed(source="manual"),
            _failed(task_id="t-old", created_at=NOW - timedelta(days=10)),
        ]
    )
    assert find_failed_generation(trading, now=NOW) == []


def test_run_generation_watchdog_alerts_once_per_failure():
    trading = _collections([_failed()])
    alerts = []
    result = run_generation_watchdog(
        trading,
        now=NOW,
        notify_fn=lambda title, lines: alerts.append((title, lines)) or True,
    )
    assert result["alerted"] == 1
    assert alerts and alerts[0][0] == "组合计划自动生成失败"
