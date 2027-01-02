import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from auth import get_current_active_user
from routers import stock_workbench
from services import stock_swing_decision as decision


def _context(**overrides):
    context = {
        "quote": {
            "symbol": "600519.SH",
            "trade_date": "20260515",
            "snapshot_time": "202605151400",
            "close": 20.0,
            "pct_chg": 3.0,
            "volume": 1000.0,
            "amount_yuan": 100000000.0,
        },
        "trend": {
            "ma5": 18.0,
            "ma10": 17.0,
            "ma20": 16.0,
            "ma20_slope": 0.01,
            "ret5": 0.05,
            "ret20": 0.10,
            "atr14": 1.0,
            "dist_ma5": 0.02,
            "dist_ma20": 0.10,
            "high20": 21.0,
            "bar_count": 60,
        },
        "volume": {
            "volume_ratio": 1.5,
            "amount_ratio": 1.3,
            "session_progress": 1.0,
        },
        "sector": {
            "positive_ratio": 0.65,
            "delta_15m": 0.08,
            "relative_positive_ratio": 0.10,
            "stock_count": 20,
        },
        "role": {"role": "leader", "pct_rank": 0.9, "amount_rank": 0.8, "member_count": 20},
        "market": {"yang_spectrum": 0.60, "delta_15m": 0.03, "regime": "strong"},
        "position": {"holding": False},
        "event": {"expectancy": {"direction": "neutral"}},
        "scores": None,
    }
    context.update(overrides)
    return context


@pytest.mark.unit
def test_empty_leader_with_confirmation_and_positive_edge_chases():
    result = decision._decide(
        _context(edge={"n": 500, "metrics": {"1": {"net_rel": 0.002, "n": 500}}})
    )

    assert result["action"] == "chase"
    assert result["action_label"] == "追入"
    assert result["score"] == 100.0
    assert result["plan"]["max_position_pct"] == 20
    assert result["plan"]["stop_loss"] is not None
    assert any("龙头" in reason for reason in result["reasons"])
    assert any("历史同类" in reason for reason in result["reasons"])


@pytest.mark.unit
def test_empty_high_score_without_edge_waits():
    result = decision._decide(_context())

    assert result["action"] == "wait"
    assert any("样本不足" in risk for risk in result["risks"])


@pytest.mark.unit
def test_empty_laggard_with_negative_edge_avoids():
    result = decision._decide(
        _context(
            role={"role": "laggard", "pct_rank": 0.1, "amount_rank": 0.2, "member_count": 20},
            edge={"n": 500, "metrics": {"1": {"net_rel": -0.002, "n": 500}}},
        )
    )

    assert result["action"] == "avoid"
    assert any("历史同类" in risk for risk in result["risks"])


@pytest.mark.unit
def test_holding_with_negative_edge_trims_even_when_trend_holds():
    result = decision._decide(
        _context(
            position={"holding": True, "avg_price": 18.0, "qty": 1000, "pnl_pct": 11.0},
            edge={"n": 500, "metrics": {"1": {"net_rel": -0.002, "n": 500}}},
        )
    )

    assert result["action"] == "trim"
    assert any("历史同类" in risk for risk in result["risks"])


@pytest.mark.unit
def test_empty_overheated_leader_waits_instead_of_chasing():
    context = _context()
    context["quote"]["pct_chg"] = 8.0
    context["trend"]["dist_ma5"] = 0.08

    result = decision._decide(context)

    assert result["action"] == "wait"
    assert result["plan"]["max_position_pct"] == 0
    assert result["watch_conditions"]


@pytest.mark.unit
def test_empty_laggard_with_weak_sector_avoids():
    context = _context(
        sector={
            "positive_ratio": 0.30,
            "delta_15m": -0.08,
            "relative_positive_ratio": -0.05,
            "stock_count": 20,
        },
        role={"role": "laggard", "pct_rank": 0.1, "amount_rank": 0.2, "member_count": 20},
        market={"yang_spectrum": 0.30, "delta_15m": -0.04, "regime": "weak"},
    )

    result = decision._decide(context)

    assert result["action"] == "avoid"
    assert result["risks"]


@pytest.mark.unit
def test_holding_breaks_stop_sells():
    context = _context(
        position={"holding": True, "avg_price": 25.0, "qty": 1000, "pnl_pct": -20.0}
    )

    result = decision._decide(context)

    assert result["action"] == "sell"
    assert result["plan"]["trim_ratio"] == 1.0


@pytest.mark.unit
def test_holding_with_trend_holds():
    context = _context(
        position={"holding": True, "avg_price": 18.0, "qty": 1000, "pnl_pct": 11.0}
    )

    result = decision._decide(context)

    assert result["action"] == "hold"
    assert result["plan"]["trim_ratio"] == 0.0


@pytest.mark.unit
def test_holding_with_sector_risk_trims():
    context = _context(
        position={"holding": True, "avg_price": 18.0, "qty": 1000, "pnl_pct": 11.0},
        event={"expectancy": {"direction": "risk"}},
    )

    result = decision._decide(context)

    assert result["action"] == "trim"
    assert result["plan"]["trim_ratio"] == 0.5


@pytest.mark.unit
def test_trend_and_volume_metrics_from_bars():
    bars = []
    for index in range(30):
        close = 10.0 + index * 0.2
        bars.append(
            {
                "trade_date": f"202605{index + 1:02d}",
                "open": close - 0.1,
                "high": close + 0.2,
                "low": close - 0.2,
                "close": close,
                "volume": 1000 + index * 10,
                "realtime_amount_yuan": 1000000 + index * 1000,
            }
        )
    quote = {
        "close": bars[-1]["close"],
        "volume": bars[-1]["volume"],
        "amount_yuan": bars[-1]["realtime_amount_yuan"],
        "snapshot_time": "202605301500",
    }

    trend = decision._trend_metrics(quote, bars)
    volume = decision._volume_metrics(quote, bars)

    assert trend["ma5"] is not None
    assert trend["ma10"] > trend["ma20"]
    assert trend["ret5"] > 0
    assert volume["session_progress"] == 1.0
    assert volume["volume_ratio"] is not None


@pytest.mark.unit
def test_swing_decision_endpoint_returns_card(monkeypatch):
    captured = {}

    def fake_build(symbol, user_id=None):
        captured["symbol"] = symbol
        captured["user_id"] = user_id
        return {"success": True, "action": "wait", "symbol": symbol}

    monkeypatch.setattr(decision, "build_swing_decision", fake_build)
    app = FastAPI()
    app.include_router(stock_workbench.router, prefix="/api/stock")
    app.dependency_overrides[get_current_active_user] = lambda: {"id": "u1"}
    client = TestClient(app)

    response = client.get("/api/stock/600519/workbench/swing-decision")

    assert response.status_code == 200
    assert response.json()["data"]["action"] == "wait"
    assert captured == {"symbol": "600519", "user_id": "u1"}
