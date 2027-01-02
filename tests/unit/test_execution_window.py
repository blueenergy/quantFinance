"""Liquidity-aware execution window (2027-01-02)."""
from datetime import datetime, timezone

from services.live_trade_signals import (
    EXECUTION_WINDOW_AUCTION_ONLY,
    EXECUTION_WINDOW_LIQUIDITY_AWARE,
    build_portfolio_plan_live_signal,
    delayed_activate_after,
    plan_execution_window,
    resolve_execution_window,
)


ACCOUNT = {"_id": "acct-1", "account_id": "a1", "broker": "miniQMT"}
# 09:00 Asia/Shanghai — pre-open, so default_activate_after anchors to 09:25 CN (01:25 UTC).
NOW_PRE_OPEN = datetime(2026, 6, 19, 1, 0, tzinfo=timezone.utc)


def _plan(**extra):
    plan = {
        "plan_id": "plan-1",
        "user_id": "user-1",
        "strategy_template_id": "st-1",
        "params_hash": "hash-1",
    }
    plan.update(extra)
    return plan


def _item(delta=100, symbol="600519.SH"):
    return {
        "symbol": symbol,
        "delta_shares": delta,
        "target_shares": abs(delta),
        "estimated_price": 66.71,
        "rank": 1,
    }


def _signal(plan, item, prior_amount_yuan, now=NOW_PRE_OPEN):
    signal = build_portfolio_plan_live_signal(
        plan=plan,
        item=item,
        account=ACCOUNT,
        now=now,
        prior_amount_yuan=prior_amount_yuan,
    )
    assert signal is not None
    return signal


def test_execution_window_default_is_auction_only():
    assert resolve_execution_window(None)["mode"] == EXECUTION_WINDOW_AUCTION_ONLY
    assert plan_execution_window(_plan())["mode"] == EXECUTION_WINDOW_AUCTION_ONLY


def test_execution_window_invalid_values_fall_back_to_defaults():
    resolved = resolve_execution_window(
        {"execution_window": {"mode": "nope", "buy_delay_minutes": "x", "buy_delay_amount_below_yuan": -1}}
    )
    assert resolved["mode"] == EXECUTION_WINDOW_AUCTION_ONLY
    assert resolved["buy_delay_minutes"] == 20
    assert resolved["buy_delay_amount_below_yuan"] == 200_000_000.0


def test_default_leaves_low_liquidity_buy_at_auction():
    signal = _signal(_plan(), _item(), prior_amount_yuan=5e7)
    assert signal.activate_after == datetime(2026, 6, 19, 1, 25)  # 09:25 CN


def test_liquidity_aware_delays_low_liquidity_buy_to_0945():
    plan = _plan(params_snapshot={"execution_window": {"mode": EXECUTION_WINDOW_LIQUIDITY_AWARE}})
    signal = _signal(plan, _item(), prior_amount_yuan=5e7)  # 0.5 亿 < 2 亿
    assert signal.activate_after == datetime(2026, 6, 19, 1, 45)  # 09:45 CN


def test_liquidity_aware_keeps_high_liquidity_buy_at_auction():
    plan = _plan(params_snapshot={"execution_window": {"mode": EXECUTION_WINDOW_LIQUIDITY_AWARE}})
    signal = _signal(plan, _item(), prior_amount_yuan=5e8)  # 5 亿 > 2 亿
    assert signal.activate_after == datetime(2026, 6, 19, 1, 25)


def test_liquidity_aware_missing_liquidity_falls_back_to_auction():
    plan = _plan(params_snapshot={"execution_window": {"mode": EXECUTION_WINDOW_LIQUIDITY_AWARE}})
    signal = _signal(plan, _item(), prior_amount_yuan=None)
    assert signal.activate_after == datetime(2026, 6, 19, 1, 25)


def test_liquidity_aware_never_delays_sell():
    plan = _plan(params_snapshot={"execution_window": {"mode": EXECUTION_WINDOW_LIQUIDITY_AWARE}})
    signal = _signal(plan, _item(delta=-100), prior_amount_yuan=5e7)
    assert signal.action == "sell"
    assert signal.activate_after == datetime(2026, 6, 19, 1, 25)


def test_liquidity_aware_reads_params_override_when_snapshot_absent():
    plan = _plan(params_override={"execution_window": {"mode": EXECUTION_WINDOW_LIQUIDITY_AWARE}})
    signal = _signal(plan, _item(), prior_amount_yuan=5e7)
    assert signal.activate_after == datetime(2026, 6, 19, 1, 45)


def test_liquidity_aware_custom_threshold_and_minutes():
    plan = _plan(
        params_snapshot={
            "execution_window": {
                "mode": EXECUTION_WINDOW_LIQUIDITY_AWARE,
                "buy_delay_amount_below_yuan": 1e8,
                "buy_delay_minutes": 35,
            }
        }
    )
    signal = _signal(plan, _item(), prior_amount_yuan=5e7)  # 0.5 亿 < 1 亿
    assert signal.activate_after == datetime(2026, 6, 19, 2, 0)  # 10:00 CN


def test_delayed_activate_after_ignores_intraday_anchor():
    # 11:00 CN inside a session: default_activate_after returns `now`, not the 09:25 anchor.
    now = datetime(2026, 6, 19, 3, 0, tzinfo=timezone.utc)
    plan = _plan(params_snapshot={"execution_window": {"mode": EXECUTION_WINDOW_LIQUIDITY_AWARE}})
    signal = _signal(plan, _item(), prior_amount_yuan=5e7, now=now)
    assert signal.activate_after == now


def test_delayed_activate_after_noop_on_none_or_zero():
    assert delayed_activate_after(None, minutes=20) is None
    anchor = datetime(2026, 6, 19, 1, 25)
    assert delayed_activate_after(anchor, minutes=0) == anchor


# --- publishing._load_prior_turnover_yuan -----------------------------------

from routers.portfolio_plans import publishing as _publishing  # noqa: E402


class _FakeCal:
    def __init__(self, trade_date="20260618"):
        self.trade_date = trade_date

    def find_one(self, query, projection=None, sort=None):
        return {"trade_date": self.trade_date}


class _FakeVolumePrice:
    def __init__(self, rows):
        self.rows = rows
        self.last_query = None

    def find(self, query, projection=None):
        self.last_query = query
        return [r for r in self.rows if r["symbol"] in query["symbol"]["$in"]]


def test_load_prior_turnover_yuan_converts_thousands_to_yuan():
    vp = _FakeVolumePrice([{"symbol": "600519.SH", "amount": 908747.812}])
    data = {"trade_calendar": _FakeCal("20260618"), "volume_price": vp}

    got = _publishing._load_prior_turnover_yuan(data, ["600519.SH"], "20260619")

    assert got == {"600519.SH": 908747.812 * 1000.0}
    assert vp.last_query["trade_date"] == "20260618"


def test_load_prior_turnover_yuan_missing_inputs_return_empty():
    vp = _FakeVolumePrice([])
    data = {"trade_calendar": _FakeCal(), "volume_price": vp}

    assert _publishing._load_prior_turnover_yuan(data, [], "20260619") == {}
    assert _publishing._load_prior_turnover_yuan(data, ["600519.SH"], None) == {}
    assert _publishing._load_prior_turnover_yuan({}, ["600519.SH"], "20260619") == {}
