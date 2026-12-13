"""Unit tests for the global-market symbol info payload."""

import pytest

from services.global_market_info import (
    build_symbol_info,
    compute_correlations,
    compute_stats,
    fetch_symbol_info,
)


META = {
    "symbol": "^IXIC",
    "name_cn": "纳斯达克综合指数",
    "name_en": "Nasdaq Composite",
    "category": "us_index",
    "category_label": "美股指数",
    "exchange": "NASDAQ",
    "currency": "USD",
    "session": "22:30–05:00",
    "description": "覆盖 NASDAQ 全部上市股票的市值加权指数。",
    "a_share_link": "映射 AI/算力/半导体、成长风格。",
    "direction_note": "",
    "related": ["NQ=F"],
    "value_kind": "price",
    "unit": "点",
    "data_source": "Yahoo Finance",
}

RELATED = [{"symbol": "NQ=F", "name_cn": "纳指100期货"}]


def _daily(newest_close=124.0, days=25, year="2026"):
    """Newest-first daily bars; close falls by 1 for each older bar."""
    out = []
    for i in range(days):
        close = newest_close - i
        out.append({
            "date": f"{year}12{days - i:02d}",
            "open": close,
            "high": close + 10,
            "low": close - 10,
            "close": close,
            "volume": 1,
            "updated_at": f"{year}-12-13T00:00:00",
        })
    return out


def _benchmark(newest_close=1240.0, days=25):
    """Same dates as ``_daily``; each close is 10x, so returns are identical."""
    return [
        {"trade_date": f"202612{days - i:02d}", "close": newest_close - i * 10}
        for i in range(days)
    ]


@pytest.mark.unit
def test_compute_stats_price_basis():
    docs = _daily()
    docs.append({"date": "20251231", "close": 110.0, "high": 111.0, "low": 109.0})
    stats = compute_stats(docs, "price")

    assert stats["last_close"] == 124.0
    assert stats["last_date"] == "20261225"
    assert stats["change_basis"] == "pct"
    assert stats["chg_1d"] == pytest.approx(124 / 123 - 1)
    assert stats["chg_5d"] == pytest.approx(124 / 119 - 1)
    assert stats["chg_20d"] == pytest.approx(124 / 104 - 1)
    assert stats["ytd"] == pytest.approx(124 / 110 - 1)
    assert stats["high_52w"] == 134.0
    assert stats["low_52w"] == 90.0
    assert stats["drawdown_from_high"] == pytest.approx(124 / 134 - 1)
    assert stats["vol_20d_ann"] is not None
    assert stats["bars"] == 26


@pytest.mark.unit
def test_compute_stats_yield_basis_uses_percentage_points():
    docs = [
        {"date": "20261212", "close": 4.20, "high": 4.3, "low": 4.1},
        {"date": "20261211", "close": 4.15, "high": 4.2, "low": 4.0},
    ]
    stats = compute_stats(docs, "yield")

    assert stats["change_basis"] == "pp"
    assert stats["chg_1d"] == pytest.approx(0.05)
    # Volatility of a yield level is not meaningful here.
    assert stats["vol_20d_ann"] is None


@pytest.mark.unit
def test_compute_stats_sorts_and_dedupes():
    docs = [
        {"date": "20261210", "close": 100.0},
        {"date": "20261211", "close": 101.0},
        {"date": "20261211", "close": 101.0},
    ]
    stats = compute_stats(docs, "price")
    assert stats["last_date"] == "20261211"
    assert stats["last_close"] == 101.0
    assert stats["bars"] == 2


@pytest.mark.unit
def test_compute_stats_empty():
    stats = compute_stats([], "price")
    assert stats["last_close"] is None
    assert stats["bars"] == 0


@pytest.mark.unit
def test_compute_correlations_identical_returns():
    result = compute_correlations(
        _daily(),
        {"000001.SH": _benchmark(), "399006.SZ": _benchmark()},
    )
    assert result["window"] == 60
    assert len(result["benchmarks"]) == 2
    for bench in result["benchmarks"]:
        assert bench["samples"] == 24
        assert bench["corr"] == pytest.approx(1.0)


@pytest.mark.unit
def test_compute_correlations_aligns_common_dates():
    # 22 benchmark dates vs 25 symbol dates -> 21 common returns.
    result = compute_correlations(
        _daily(),
        {"000001.SH": _benchmark(days=22), "399006.SZ": _benchmark(days=22)},
    )
    for bench in result["benchmarks"]:
        assert bench["samples"] == 21
        assert bench["corr"] == pytest.approx(1.0)


@pytest.mark.unit
def test_compute_correlations_insufficient_overlap():
    result = compute_correlations(
        _daily(days=10),
        {"000001.SH": _benchmark(days=10), "399006.SZ": _benchmark(days=10)},
    )
    for bench in result["benchmarks"]:
        assert bench["samples"] == 9
        assert bench["corr"] is None


@pytest.mark.unit
def test_build_symbol_info_includes_meta_stats_and_quote():
    payload = build_symbol_info(
        "^IXIC",
        _daily(),
        {
            "price": 124.0,
            "prev_close": 123.0,
            "change_pct": 0.81,
            "timestamp": "2026-12-13T19:20:00",
            "forming": {"date": "20261225"},
        },
        meta=META,
        related=RELATED,
        benchmark_docs={"000001.SH": _benchmark(), "399006.SZ": _benchmark()},
    )

    assert payload["success"] is True
    data = payload["data"]
    assert data["name_cn"] == "纳斯达克综合指数"
    assert data["category_label"] == "美股指数"
    assert data["related"] == RELATED
    assert data["stats"]["last_date"] == "20261225"
    assert data["last_daily_date"] == "20261225"
    assert data["last_daily_updated_at"] == "2026-12-13T00:00:00"
    assert data["quote"]["price"] == 124.0
    assert data["quote"]["forming_trade_date"] == "20261225"
    assert data["correlations"]["window"] == 60
    assert data["correlations"]["benchmarks"][0]["corr"] == pytest.approx(1.0)


class _BrokenDB:
    def __getitem__(self, name):
        raise RuntimeError("collection unavailable")


@pytest.mark.unit
def test_fetch_symbol_info_survives_db_failure():
    payload = fetch_symbol_info("^IXIC", _BrokenDB())
    assert payload["success"] is True
    assert payload["data"]["symbol"] == "^IXIC"
    assert payload["data"]["stats"]["bars"] == 0
    assert payload["data"]["quote"] == {}
    assert payload["data"]["correlations"]["benchmarks"][0]["corr"] is None
