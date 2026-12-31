from routers import portfolio_plans
from routers.portfolio_plans import (
    DEFAULT_LIVE_RISK_GATE,
    VOL_LIVE_BLOCK_ANNUAL,
    VOL_LIVE_BLOCK_ATR_PCT,
    _resolve_live_risk_gate,
    _ret_20d_from_window,
    _volatility_buy_blockers,
)


def test_volatility_buy_blockers_extreme_vol():
    blockers = _volatility_buy_blockers({"vol_20d_annual": VOL_LIVE_BLOCK_ANNUAL + 0.05})
    assert "extreme_volatility" in blockers


def test_volatility_buy_blockers_extreme_atr():
    blockers = _volatility_buy_blockers({"atr_pct_20d": VOL_LIVE_BLOCK_ATR_PCT + 0.01})
    assert "extreme_atr_volatility" in blockers


def test_volatility_buy_blockers_abnormal_range():
    blockers = _volatility_buy_blockers({"abnormal_range_flag": True})
    assert "abnormal_intraday_range" in blockers


def test_volatility_buy_blockers_none_when_normal():
    blockers = _volatility_buy_blockers(
        {"vol_20d_annual": 0.35, "atr_pct_20d": 0.05, "abnormal_range_flag": False}
    )
    assert blockers == []


def test_resolve_live_risk_gate_defaults_when_absent():
    gate = _resolve_live_risk_gate(None)
    assert gate["vol_20d_annual_max"] == VOL_LIVE_BLOCK_ANNUAL
    assert gate["atr_pct_20d_max"] == VOL_LIVE_BLOCK_ATR_PCT
    assert gate["abnormal_intraday_range"] is True
    # Direction caps default to the neutral cap, so behavior is unchanged.
    assert gate["vol_after_drawdown_max"] == VOL_LIVE_BLOCK_ANNUAL
    assert gate["vol_after_rally_max"] == VOL_LIVE_BLOCK_ANNUAL
    assert gate["trend_split_pct"] == {"drawdown": -10.0, "rally": 10.0}
    assert _resolve_live_risk_gate({}) == gate


def test_resolve_live_risk_gate_merges_known_keys_only():
    gate = _resolve_live_risk_gate(
        {"live_risk_gate": {"vol_20d_annual_max": 1.5, "unknown_key": 9}}
    )
    assert gate["vol_20d_annual_max"] == 1.5
    # A bare neutral cap applies to both directions.
    assert gate["vol_after_drawdown_max"] == 1.5
    assert gate["vol_after_rally_max"] == 1.5
    assert gate["atr_pct_20d_max"] == VOL_LIVE_BLOCK_ATR_PCT
    assert gate["abnormal_intraday_range"] is True
    assert "unknown_key" not in gate


def test_live_risk_gate_relaxes_vol_cap_for_one_strategy():
    gate = _resolve_live_risk_gate({"live_risk_gate": {"vol_20d_annual_max": 1.5}})
    # 1.32 used to be blocked by the global 1.0 cap (the 12/7 raw5 episode).
    assert "extreme_volatility" not in _volatility_buy_blockers(
        {"vol_20d_annual": 1.32}, gate
    )
    assert "extreme_volatility" in _volatility_buy_blockers(
        {"vol_20d_annual": 1.6}, gate
    )


def test_live_risk_gate_can_disable_vol_cap_but_keeps_execution_guards():
    gate = _resolve_live_risk_gate({"live_risk_gate": {"vol_20d_annual_max": None}})
    assert _volatility_buy_blockers({"vol_20d_annual": 2.5}, gate) == []
    # ATR and the single-day abnormal-range guard are still execution-feasibility
    # checks; they are not disabled by clearing only the vol cap.
    assert "extreme_atr_volatility" in _volatility_buy_blockers(
        {"atr_pct_20d": 0.2}, gate
    )
    assert "abnormal_intraday_range" in _volatility_buy_blockers(
        {"abnormal_range_flag": True}, gate
    )


def test_live_risk_gate_three_tier_by_direction():
    gate = _resolve_live_risk_gate(
        {
            "live_risk_gate": {
                "vol_20d_annual_max": 1.0,
                "vol_after_drawdown_max": 1.5,
                "vol_after_rally_max": 0.6,
                "trend_split_pct": {"drawdown": -10, "rally": 10},
            }
        }
    )
    # Deep drop (-25%): the relaxed 1.5 cap lets 1.2 through, blocks 1.6.
    assert "extreme_volatility" not in _volatility_buy_blockers(
        {"vol_20d_annual": 1.2, "ret_20d": -0.25}, gate
    )
    assert "extreme_volatility" in _volatility_buy_blockers(
        {"vol_20d_annual": 1.6, "ret_20d": -0.25}, gate
    )
    # Big rally (+15%): the 0.6 cap blocks even mid-vol chase names.
    assert "extreme_volatility" in _volatility_buy_blockers(
        {"vol_20d_annual": 0.8, "ret_20d": 0.15}, gate
    )
    assert "extreme_volatility" not in _volatility_buy_blockers(
        {"vol_20d_annual": 0.5, "ret_20d": 0.15}, gate
    )
    # Neutral: the 1.0 cap.
    assert "extreme_volatility" in _volatility_buy_blockers(
        {"vol_20d_annual": 1.2, "ret_20d": 0.0}, gate
    )
    # No prior-return context falls back to the neutral cap.
    assert "extreme_volatility" in _volatility_buy_blockers(
        {"vol_20d_annual": 1.2}, gate
    )


def test_live_risk_gate_direction_cap_boundaries():
    gate = _resolve_live_risk_gate(
        {
            "live_risk_gate": {
                "vol_after_drawdown_max": 1.5,
                "vol_after_rally_max": 0.6,
            }
        }
    )
    # Exactly -10% counts as drawdown; exactly +10% counts as rally.
    assert "extreme_volatility" not in _volatility_buy_blockers(
        {"vol_20d_annual": 1.2, "ret_20d": -0.10}, gate
    )
    assert "extreme_volatility" in _volatility_buy_blockers(
        {"vol_20d_annual": 1.2, "ret_20d": 0.10}, gate
    )


def test_live_risk_gate_can_disable_a_direction_cap():
    gate = _resolve_live_risk_gate(
        {"live_risk_gate": {"vol_after_drawdown_max": None, "vol_after_rally_max": 0.6}}
    )
    assert _volatility_buy_blockers(
        {"vol_20d_annual": 2.5, "ret_20d": -0.30}, gate
    ) == []
    assert "extreme_volatility" in _volatility_buy_blockers(
        {"vol_20d_annual": 1.2, "ret_20d": 0.30}, gate
    )


def test_ret_20d_from_window_uses_21_closes():
    rows = [{"close": 10.0 * (1.0 + 0.01 * i)} for i in range(21)]
    expected = rows[-1]["close"] / rows[-21]["close"] - 1.0
    assert _ret_20d_from_window(rows) == expected
    assert _ret_20d_from_window(rows[:20]) is None


def test_partition_publishable_live_signals_forwards_plan_to_risk_report(monkeypatch):
    captured = {}

    def fake_build(**kwargs):
        captured.update(kwargs)
        return {"items": [], "blocked_count": 0}

    monkeypatch.setattr(portfolio_plans, "_build_live_publish_risk_report", fake_build)
    from routers.portfolio_plans.publishing import _partition_publishable_live_signals

    _partition_publishable_live_signals(
        finance_collections={},
        data_collections={},
        account={},
        signals=[],
        user_id="u",
        plan={"plan_id": "p", "params_snapshot": {"live_risk_gate": {"vol_20d_annual_max": 1.5}}},
    )
    assert captured["plan"]["plan_id"] == "p"


def test_plan_live_risk_gate_prefers_snapshot_and_falls_back_to_override():
    from routers.portfolio_plans.publishing import _plan_live_risk_gate

    snapshot_gate = _plan_live_risk_gate(
        {"params_snapshot": {"live_risk_gate": {"vol_20d_annual_max": 1.5}}}
    )
    assert snapshot_gate["vol_20d_annual_max"] == 1.5

    fallback_gate = _plan_live_risk_gate(
        {
            "params_snapshot": {},
            "params_override": {"live_risk_gate": {"vol_20d_annual_max": None}},
        }
    )
    assert fallback_gate["vol_20d_annual_max"] is None

    default_gate = _plan_live_risk_gate({})
    assert default_gate["vol_20d_annual_max"] == VOL_LIVE_BLOCK_ANNUAL


def test_ret_20d_from_window_uses_adjusted_factors_across_split():
    rows = [{"trade_date": f"d{i:02d}", "close": 20.0} for i in range(20)]
    rows.append({"trade_date": "d20", "close": 10.0})
    adj = {f"d{i:02d}": 1.0 for i in range(20)}
    adj["d20"] = 2.0
    # Raw reads as a -50% deep drop; adjusted is flat (2-for-1 split).
    assert _ret_20d_from_window(rows) == -0.5
    assert _ret_20d_from_window(rows, adj) == 0.0


def test_ret_20d_from_window_returns_none_when_factor_missing():
    rows = [{"trade_date": f"d{i:02d}", "close": 20.0} for i in range(21)]
    assert _ret_20d_from_window(rows, {"d19": 1.0, "d20": 1.0}) is None


def test_resolve_live_risk_gate_ignores_invalid_values():
    gate = _resolve_live_risk_gate(
        {
            "live_risk_gate": {
                "vol_20d_annual_max": "not-a-number",
                "atr_pct_20d_max": 0,
                "abnormal_intraday_range": "nope",
                "trend_split_pct": {"drawdown": "x", "rally": None},
            }
        }
    )
    assert gate["vol_20d_annual_max"] == VOL_LIVE_BLOCK_ANNUAL
    assert gate["atr_pct_20d_max"] == VOL_LIVE_BLOCK_ATR_PCT
    assert gate["abnormal_intraday_range"] is True
    assert gate["trend_split_pct"] == {"drawdown": -10.0, "rally": 10.0}


def test_resolve_live_risk_gate_none_disables_every_vol_cap():
    gate = _resolve_live_risk_gate({"live_risk_gate": {"vol_20d_annual_max": None}})
    assert gate["vol_20d_annual_max"] is None
    assert gate["vol_after_drawdown_max"] is None
    assert gate["vol_after_rally_max"] is None


def test_resolve_live_risk_gate_ignores_non_dict_gate():
    gate = _resolve_live_risk_gate({"live_risk_gate": "not-a-dict"})
    assert gate["vol_20d_annual_max"] == VOL_LIVE_BLOCK_ANNUAL
    assert gate["vol_after_drawdown_max"] == VOL_LIVE_BLOCK_ANNUAL


def test_resolve_live_risk_gate_rejects_non_finite_or_inverted_split():
    non_finite = _resolve_live_risk_gate(
        {"live_risk_gate": {"trend_split_pct": {"drawdown": "inf", "rally": "nan"}}}
    )
    assert non_finite["trend_split_pct"] == {"drawdown": -10.0, "rally": 10.0}

    inverted = _resolve_live_risk_gate(
        {"live_risk_gate": {"trend_split_pct": {"drawdown": 10, "rally": -10}}}
    )
    assert inverted["trend_split_pct"] == {"drawdown": -10.0, "rally": 10.0}

    custom = _resolve_live_risk_gate(
        {"live_risk_gate": {"trend_split_pct": {"drawdown": -15, "rally": 20}}}
    )
    assert custom["trend_split_pct"] == {"drawdown": -15.0, "rally": 20.0}


def test_non_finite_drawdown_threshold_does_not_relax_the_gate():
    gate = _resolve_live_risk_gate(
        {
            "live_risk_gate": {
                "vol_after_drawdown_max": 1.5,
                "trend_split_pct": {"drawdown": "inf", "rally": 10},
            }
        }
    )
    # With the default split, a flat 20-day return is neutral -> 1.0 cap, so
    # 1.2 stays blocked. An accepted inf would move it into the 1.5 drawdown cap.
    assert "extreme_volatility" in _volatility_buy_blockers(
        {"vol_20d_annual": 1.2, "ret_20d": 0.0}, gate
    )
