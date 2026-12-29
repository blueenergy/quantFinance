"""Tests for live plan auto-publish selection and fail-closed confirmation."""

from datetime import datetime

from services.live_plan_auto_publish import (
    blocked_reasons,
    in_cutoff_alert_window,
    in_publish_window,
    run_auto_publish,
    select_auto_publish_plans,
)


def _collections():
    import mongomock

    client = mongomock.MongoClient()
    trading = client["quant_trading"]
    trading["portfolio_trade_plans"].insert_many(
        [
            {
                "plan_id": "live-auto",
                "base_date": "20261202",
                "status": "approved",
                "plan_type": "rebalance",
                "origin": "strategy",
                "record_kind": "trade_plan",
                "strategy_template_id": "growth_cycle_index_enhanced",
                "params_hash": "hash-live-auto",
                "user_id": "user-1",
                "strategy_name": "live auto",
                "execute_date": "20261203",
            },
            {
                "plan_id": "live-manual",
                "base_date": "20261202",
                "execute_date": "20261203",
                "status": "approved",
                "plan_type": "rebalance",
                "origin": "strategy",
                "record_kind": "trade_plan",
                "strategy_template_id": "growth_cycle_index_enhanced",
                "params_hash": "hash-live-manual",
                "user_id": "user-1",
            },
            {
                "plan_id": "paper-auto",
                "base_date": "20261202",
                "execute_date": "20261203",
                "status": "approved",
                "plan_type": "rebalance",
                "origin": "strategy",
                "record_kind": "trade_plan",
                "strategy_template_id": "growth_cycle_index_enhanced",
                "params_hash": "hash-paper-auto",
                "user_id": "user-1",
            },
            {
                "plan_id": "monitor",
                "base_date": "20261202",
                "execute_date": "20261203",
                "status": "approved",
                "plan_type": "monitor",
                "origin": "strategy",
                "record_kind": "observation",
                "strategy_template_id": "growth_cycle_index_enhanced",
                "params_hash": "hash-live-auto",
                "user_id": "user-1",
            },
            {
                "plan_id": "already-published",
                "base_date": "20261202",
                "execute_date": "20261203",
                "status": "executed_live",
                "plan_type": "rebalance",
                "origin": "strategy",
                "record_kind": "trade_plan",
                "strategy_template_id": "growth_cycle_index_enhanced",
                "params_hash": "hash-live-auto",
                "user_id": "user-1",
                "live_signals_published_at": datetime(2026, 12, 3, 19, 30),
            },
        ]
    )
    trading["portfolio_lineage_controls"].insert_many(
        [
            {
                "strategy_template_id": "growth_cycle_index_enhanced",
                "params_hash": "hash-live-auto",
                "user_id": "user-1",
                "execution_venue": "live",
                "live_execution_mode": "auto_publish",
                "securities_account_id": "acct-1",
                "paused": False,
            },
            {
                "strategy_template_id": "growth_cycle_index_enhanced",
                "params_hash": "hash-live-manual",
                "user_id": "user-1",
                "execution_venue": "live",
                "live_execution_mode": "manual_review",
                "securities_account_id": "acct-1",
                "paused": False,
            },
            {
                "strategy_template_id": "growth_cycle_index_enhanced",
                "params_hash": "hash-paper-auto",
                "user_id": "user-1",
                "execution_venue": "paper",
                "live_execution_mode": "auto_publish",
                "paused": False,
            },
            {
                "strategy_template_id": "growth_cycle_index_enhanced",
                "params_hash": "hash-paused",
                "user_id": "user-1",
                "execution_venue": "live",
                "live_execution_mode": "auto_publish",
                "securities_account_id": "acct-1",
                "paused": True,
            },
        ]
    )
    return trading


def test_window_checks():
    assert in_publish_window(datetime(2026, 12, 3, 8, 30)) is True
    assert in_publish_window(datetime(2026, 12, 3, 9, 10)) is True
    assert in_publish_window(datetime(2026, 12, 3, 8, 25)) is False
    assert in_publish_window(datetime(2026, 12, 3, 9, 15)) is False
    assert in_cutoff_alert_window(datetime(2026, 12, 3, 9, 15)) is True
    assert in_cutoff_alert_window(datetime(2026, 12, 3, 9, 25)) is False


def test_select_only_opted_in_live_rebalance_plans():
    trading = _collections()
    plans = select_auto_publish_plans(trading, execute_date="20261203")

    assert [plan["plan_id"] for plan in plans] == ["live-auto"]
    assert plans[0]["_auto_publish_control"]["securities_account_id"] == "acct-1"


def test_select_matches_execute_date_not_base_date():
    """The pre-open window runs on execute_date (base_date is the scoring day)."""
    trading = _collections()
    trading["portfolio_trade_plans"].insert_one(
        {
            "plan_id": "next-day",
            "base_date": "20261203",
            "execute_date": "20261204",
            "status": "approved",
            "plan_type": "rebalance",
            "origin": "strategy",
            "record_kind": "trade_plan",
            "strategy_template_id": "growth_cycle_index_enhanced",
            "params_hash": "hash-live-auto",
            "user_id": "user-1",
        }
    )

    today = select_auto_publish_plans(trading, execute_date="20261203")
    tomorrow = select_auto_publish_plans(trading, execute_date="20261204")

    assert [plan["plan_id"] for plan in today] == ["live-auto"]
    assert [plan["plan_id"] for plan in tomorrow] == ["next-day"]


def test_blocked_reasons_collects_risk_and_reprice_blockers():
    assert blocked_reasons(
        {
            "risk_report": {"items": [{"blockers": ["insufficient_cash"]}]},
            "reprice_summary": {"blockers": ["missing_price"]},
            "skipped_items": [{"reason": "no_quote"}],
        }
    ) == ["insufficient_cash", "missing_price", "no_quote"]


def test_blocked_plan_is_not_confirmed_and_alerts_once():
    trading = _collections()
    calls = []
    alerts = []

    def fake_publish(plan_id, *, securities_account_id, user_id, dry_run):
        calls.append(dry_run)
        return {
            "data": {
                "blocked": True,
                "publishable_count": 0,
                "risk_report": {"items": [{"blockers": ["insufficient_cash"]}]},
            }
        }

    def fake_notify(title, lines):
        alerts.append(title)
        return True

    first = run_auto_publish(
        trading,
        now=datetime(2026, 12, 3, 8, 40),
        execute_date="20261203",
        publish_fn=fake_publish,
        notify_fn=fake_notify,
    )
    second = run_auto_publish(
        trading,
        now=datetime(2026, 12, 3, 8, 45),
        execute_date="20261203",
        publish_fn=fake_publish,
        notify_fn=fake_notify,
    )

    assert calls == [True, True]  # dry-run both ticks, never confirm
    assert len(alerts) == 1
    assert first["blocked"][0]["reasons"] == ["insufficient_cash"]
    assert second["blocked"][0]["reasons"] == ["insufficient_cash"]
    plan = trading["portfolio_trade_plans"].find_one({"plan_id": "live-auto"})
    assert "auto_publish_claimed_at" not in plan
    assert plan["auto_publish_last_error"].startswith("blocked:insufficient_cash")


def test_clean_plan_is_confirmed_all_or_nothing():
    trading = _collections()
    calls = []
    alerts = []

    def fake_publish(plan_id, *, securities_account_id, user_id, dry_run):
        calls.append(dry_run)
        if dry_run:
            return {"data": {"blocked": False, "publishable_count": 2}}
        return {
            "data": {
                "blocked": False,
                "inserted_count": 2,
                "existing_count": 0,
                "publishable_count": 2,
                "risk_report": {"items": []},
            }
        }

    def fake_notify(title, lines):
        alerts.append(title)
        return True

    result = run_auto_publish(
        trading,
        now=datetime(2026, 12, 3, 8, 40),
        execute_date="20261203",
        publish_fn=fake_publish,
        notify_fn=fake_notify,
    )

    assert calls == [True, False]
    assert result["published"] == [{"plan_id": "live-auto", "inserted": 2}]
    assert alerts == ["实盘自动换仓信号已发布"]
    plan = trading["portfolio_trade_plans"].find_one({"plan_id": "live-auto"})
    assert "auto_publish_claimed_at" not in plan


def test_zero_publishable_is_a_noop_without_confirmation():
    trading = _collections()
    calls = []

    def fake_publish(plan_id, *, securities_account_id, user_id, dry_run):
        calls.append(dry_run)
        return {"data": {"blocked": False, "publishable_count": 0}}

    result = run_auto_publish(
        trading,
        now=datetime(2026, 12, 3, 8, 40),
        execute_date="20261203",
        publish_fn=fake_publish,
        notify_fn=lambda title, lines: True,
    )

    assert calls == [True]
    assert result["noops"] == ["live-auto"]
    plan = trading["portfolio_trade_plans"].find_one({"plan_id": "live-auto"})
    assert plan["auto_publish_no_signals_at"].hour == 8


def test_cutoff_alerts_unpublished_auto_plans():
    trading = _collections()
    trading["portfolio_trade_plans"].update_one(
        {"plan_id": "live-auto"}, {"$set": {"status": "needs_review"}}
    )
    alerts = []

    result = run_auto_publish(
        trading,
        now=datetime(2026, 12, 3, 9, 20),
        execute_date="20261203",
        publish_fn=lambda *args, **kwargs: {},
        notify_fn=lambda title, lines: alerts.append(title) or True,
    )

    assert result["phase"] == "cutoff"
    assert result["pending"] == 1
    assert alerts == ["实盘自动发布窗口已结束，仍有计划未发布"]


def test_outside_window_does_nothing():
    trading = _collections()
    result = run_auto_publish(
        trading,
        now=datetime(2026, 12, 3, 7, 50),
        execute_date="20261203",
        publish_fn=lambda *args, **kwargs: {},
        notify_fn=lambda title, lines: True,
    )
    assert result == {"phase": "outside_window"}


def test_publish_window_is_pre_open_only():
    """Publishing happens right before the open, not the evening before.

    An evening publish leaves signals pending overnight (and over a weekend);
    the trader skips them outside the session and the next day's plan can
    stack on top. The window is 08:30-09:15 on trading days.
    """
    assert in_publish_window(datetime(2026, 12, 3, 8, 30)) is True
    assert in_publish_window(datetime(2026, 12, 3, 9, 14)) is True
    assert in_publish_window(datetime(2026, 12, 3, 19, 40)) is False
    assert in_publish_window(datetime(2026, 12, 3, 22, 0)) is False
