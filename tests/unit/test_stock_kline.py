"""Unit tests for the stock_kline read tool payload."""

import pandas as pd

from routers import hermes_quant_tools as h


class _FakePriceColl:
    def __init__(self, symbol_with_data="600519.SH", latest="20261204"):
        self.symbol_with_data = symbol_with_data
        self.latest = latest

    def find_one(self, query, projection=None, sort=None):
        if query.get("symbol") == self.symbol_with_data:
            return {"trade_date": self.latest}
        return None


class _FakeDataDB(dict):
    pass


class _FakeAdjustedPriceDataAccess:
    degraded = False
    coverage = 1.0

    def __init__(self, db=None):
        self.db = db

    def load_adjusted_ohlc(self, symbol, start_date, end_date, adjust="hfq"):
        dates = pd.bdate_range("2026-08-03", periods=80)
        rows = []
        for i in range(80):
            close = 100.0 + i * 0.5
            rows.append(
                {
                    "open": close - 0.2,
                    "high": close + 1.0,
                    "low": close - 1.0,
                    "close": close,
                    "pre_close": close - 0.5,
                    "volume": 1000 + i * 10,
                    "amount": 1_000_000 + i * 1000,
                }
            )
        df = pd.DataFrame(rows, index=dates)
        df.attrs["adj_degraded"] = self.degraded
        df.attrs["adj_coverage"] = self.coverage
        return df


def _fake_db(latest="20261204", symbol_with_data="600519.SH"):
    return _FakeDataDB(
        {
            "volume_price": _FakePriceColl(symbol_with_data, latest),
            "trade_calendar": object(),
        }
    )


def _patch(monkeypatch, *, latest="20261204", symbol_with_data="600519.SH", degraded=False):
    import stock_data_access.prices as prices

    monkeypatch.setattr(h, "get_data_db", lambda: _fake_db(latest, symbol_with_data))
    monkeypatch.setattr(prices, "AdjustedPriceDataAccess", _FakeAdjustedPriceDataAccess)
    monkeypatch.setattr(h, "latest_sse_open_day", lambda calendar, end: latest)
    _FakeAdjustedPriceDataAccess.degraded = degraded


def test_stock_kline_payload_success(monkeypatch):
    _patch(monkeypatch)
    result = h._stock_kline_payload("600519", days=60)

    assert result["success"] is True
    assert result["resolved_symbol"] == "600519.SH"
    assert result["count"] == 60
    assert len(result["rows"]) == 60
    assert result["rows"][0]["trade_date"] <= result["rows"][-1]["trade_date"]
    summary = result["summary"]
    assert summary["latest_close"] is not None
    assert summary["ma5"] is not None
    assert summary["ma20"] is not None
    assert summary["ma60"] is not None
    assert summary["return_20d_pct"] is not None
    assert summary["return_60d_pct"] is not None
    assert summary["vol_ratio_5_20"] is not None
    assert summary["drawdown_from_range_high_pct"] is not None
    assert result["adjust"] == "qfq"
    assert result["adj_degraded"] is False


def test_stock_kline_no_data(monkeypatch):
    _patch(monkeypatch, symbol_with_data="000001.SZ")
    result = h._stock_kline_payload("600519")
    assert result["success"] is False
    assert "未找到" in result["error"]


def test_stock_kline_invalid_inputs(monkeypatch):
    _patch(monkeypatch)
    assert h._stock_kline_payload("600519", adjust="bad")["success"] is False
    assert h._stock_kline_payload("600519", days=10)["success"] is False
    assert h._stock_kline_payload("600519", end_date="2026-13-99")["success"] is False


def test_stock_kline_historical_flag(monkeypatch):
    _patch(monkeypatch)
    result = h._stock_kline_payload("600519", days=20, end_date="2026-11-01")
    assert result["success"] is True
    assert result["is_historical"] is True
    assert result["count"] == 20


def test_stock_kline_adj_degraded(monkeypatch):
    _patch(monkeypatch, degraded=True)
    result = h._stock_kline_payload("600519")
    assert result["success"] is True
    assert result["adj_degraded"] is True
