import asyncio

import pytest

from routers import chip_monitor
from routers.hermes_quant_tools import hermes_chip_monitor_latest


class _Cursor(list):
    def sort(self, field, direction=-1):
        rows = sorted(
            self, key=lambda row: str(row.get(field) or ""), reverse=direction < 0
        )
        return _Cursor(rows)

    def limit(self, n):
        return _Cursor(list(self)[:n])


class _Collection:
    def __init__(self, docs=None):
        self.docs = list(docs or [])

    def find(self, query=None, projection=None):
        rows = [dict(doc) for doc in self.docs if _matches(doc, query or {})]
        if projection:
            include = {key for key, value in projection.items() if value}
            if include:
                rows = [
                    {key: row.get(key) for key in include if key in row}
                    for row in rows
                ]
        return _Cursor(rows)

    def distinct(self, key, query=None):
        return sorted(
            {
                doc.get(key)
                for doc in self.docs
                if _matches(doc, query or {}) and doc.get(key) is not None
            }
        )


def _matches(doc, query):
    for key, expected in query.items():
        if key == "$or":
            if not any(_matches(doc, clause) for clause in expected):
                return False
            continue
        value = doc.get(key)
        if isinstance(expected, dict):
            if "$in" in expected and value not in expected["$in"]:
                return False
            continue
        if value != expected:
            return False
    return True


def _perf_data():
    return {
        "cyq_chips": _Collection([]),
        "cyq_perf": _Collection(
            [
                {
                    "symbol": "002837.SZ",
                    "ts_code": "002837.SZ",
                    "trade_date": "20261217",
                    "winner_rate": 20.0,
                    "cost_5pct": 33.0,
                    "cost_95pct": 56.0,
                    "weight_avg": 39.0,
                },
                {
                    "symbol": "002837.SZ",
                    "ts_code": "002837.SZ",
                    "trade_date": "20261218",
                    "winner_rate": 15.29,
                    "cost_5pct": 32.0,
                    "cost_95pct": 55.2,
                    "weight_avg": 37.97,
                },
            ]
        ),
        "volume_price": _Collection(
            [
                {"symbol": "002837.SZ", "trade_date": "20261217", "close": 41.0},
                {"symbol": "002837.SZ", "trade_date": "20261218", "close": 40.5},
            ]
        ),
    }


def _chips_data():
    return {
        "cyq_chips": _Collection(
            [
                {
                    "symbol": "000002.SZ",
                    "ts_code": "000002.SZ",
                    "trade_date": "20261218",
                    "chips": [
                        {"price": 30.0, "percent": 0.4},
                        {"price": 35.0, "percent": 0.6},
                    ],
                }
            ]
        ),
        "cyq_perf": _Collection(
            [
                {
                    "symbol": "000002.SZ",
                    "ts_code": "000002.SZ",
                    "trade_date": "20261218",
                    "winner_rate": 55.0,
                    "cost_5pct": 32.0,
                    "cost_95pct": 55.2,
                    "weight_avg": 37.97,
                }
            ]
        ),
        "volume_price": _Collection(
            [{"symbol": "000002.SZ", "trade_date": "20261218", "close": 32.0}]
        ),
    }


def test_load_symbol_series_falls_back_to_cyq_perf():
    loaded = chip_monitor.load_symbol_series(["002837.SZ", "002837"], 20, _perf_data())

    assert loaded["symbol"] == "002837.SZ"
    assert loaded["source"] == "cyq_perf"
    series = loaded["series"]
    assert [item["date"] for item in series] == ["20261217", "20261218"]
    latest = series[-1]
    assert latest["winner"] == pytest.approx(15.29)
    assert latest["close"] == pytest.approx(40.5)
    assert latest["wavg"] == pytest.approx(37.97)
    assert latest["cost_5pct"] == pytest.approx(32.0)
    assert latest["cost_95pct"] == pytest.approx(55.2)
    assert latest["concentration_perf"] == pytest.approx((55.2 - 32.0) / 37.97)
    assert latest["dispersion"] is None
    assert latest["peak_dev"] is None
    assert latest["s_chip"] is None


def test_load_symbol_series_prefers_cyq_chips_when_available():
    loaded = chip_monitor.load_symbol_series(["000002.SZ"], 20, _chips_data())

    assert loaded["source"] == "cyq_chips"
    latest = loaded["series"][-1]
    assert latest["wavg"] == pytest.approx(33.0)
    assert latest["winner"] == pytest.approx(55.0)
    assert latest["winner_chips"] == pytest.approx(40.0)
    assert latest["dispersion"] is not None
    assert latest["peak_dev"] == pytest.approx(35.0 / 32.0 - 1.0)
    assert latest["s_chip"] is not None


def test_load_symbol_series_returns_none_without_any_chip_data():
    data = {
        "cyq_chips": _Collection([]),
        "cyq_perf": _Collection([]),
        "volume_price": _Collection([]),
    }

    assert chip_monitor.load_symbol_series(["600000.SH"], 20, data) is None


def test_hermes_chip_monitor_symbols_falls_back_for_non_universe_symbol(monkeypatch):
    monkeypatch.setattr(chip_monitor, "get_data_db", lambda: _perf_data())
    monkeypatch.setattr(
        chip_monitor,
        "get_db_collections",
        lambda: {
            "stock_info": _Collection(
                [
                    {
                        "symbol": "002837.SZ",
                        "name": "英维克",
                        "industry": "制冷空调设备",
                    }
                ]
            )
        },
    )

    result = asyncio.run(
        hermes_chip_monitor_latest(
            symbols="002837",
            history=20,
            include_history=True,
            _=False,
        )
    )

    assert result["count"] == 1
    assert result["date"] == "20261218"
    assert result["missing"] == []
    row = result["rows"][0]
    assert row["symbol"] == "002837.SZ"
    assert row["name"] == "英维克"
    assert row["source"] == "cyq_perf"
    assert row["winner"] == pytest.approx(15.29)
    assert row["concentration_perf"] == pytest.approx((55.2 - 32.0) / 37.97, rel=1e-3)
    assert row["dispersion"] is None
    assert row["peak_dev"] is None
    assert row["s_chip"] is None
    assert len(result["history"]["002837.SZ"]) == 2


def test_hermes_chip_monitor_symbols_reports_missing(monkeypatch):
    empty = {
        "cyq_chips": _Collection([]),
        "cyq_perf": _Collection([]),
        "volume_price": _Collection([]),
    }
    monkeypatch.setattr(chip_monitor, "get_data_db", lambda: empty)
    monkeypatch.setattr(
        chip_monitor,
        "get_db_collections",
        lambda: {"stock_info": _Collection([])},
    )

    result = asyncio.run(
        hermes_chip_monitor_latest(
            symbols="600000.SH",
            history=20,
            include_history=False,
            _=False,
        )
    )

    assert result["count"] == 0
    assert result["rows"] == []
    assert result["date"] is None
    assert result["missing"] == ["600000.SH"]


def test_hermes_chip_monitor_default_keeps_watchlist_universe(monkeypatch):
    data = _chips_data()
    monkeypatch.setattr(chip_monitor, "get_data_db", lambda: data)
    monkeypatch.setattr(
        chip_monitor,
        "get_db_collections",
        lambda: {
            "user_watchlists": _Collection([{"symbols": ["000002.SZ"]}]),
            "trader_positions": _Collection([]),
            "stock_info": _Collection(
                [{"symbol": "000002.SZ", "name": "万科A", "industry": "房地产"}]
            ),
        },
    )

    result = asyncio.run(
        hermes_chip_monitor_latest(
            symbols=None,
            history=20,
            include_history=True,
            _=False,
        )
    )

    assert result["count"] == 1
    assert result["rows"][0]["symbol"] == "000002.SZ"
    assert result["rows"][0]["source"] == "cyq_chips"
    assert set(result["history"]) == {"000002.SZ"}
