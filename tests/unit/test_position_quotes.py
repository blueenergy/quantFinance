"""Unit tests for the position display-quote resolver."""

import datetime as dt

import pytest

from services.position_quotes import (
    QMT_SOURCE,
    REALTIME_SOURCE,
    SNAPSHOT_SOURCE,
    resolve_position_quotes,
)

TZ = dt.timezone(dt.timedelta(hours=8))


class _Coll:
    def __init__(self, docs=None):
        self.docs = list(docs or [])

    def find(self, query):
        return [doc for doc in self.docs if self._matches(doc, query)]

    def find_one(self, query, sort=None):
        rows = self.find(query)
        if sort:
            key = sort[0][0]
            rows.sort(key=lambda row: str(row.get(key) or ""), reverse=True)
        return rows[0] if rows else None

    def _matches(self, doc, query):
        for key, expected in query.items():
            if isinstance(expected, dict) and "$in" in expected:
                if doc.get(key) not in expected["$in"]:
                    return False
                continue
            if isinstance(expected, dict) and "$lt" in expected:
                if not str(doc.get(key) or "") < str(expected["$lt"]):
                    return False
                continue
            if doc.get(key) != expected:
                return False
        return True


def _data(**kwargs):
    base = {
        "volume_price": _Coll(),
        "volume_price_realtime_latest": _Coll(),
        "minute_bars": _Coll(),
        "etf_daily": _Coll(),
        "hk_volume_price": _Coll(),
        "us_volume_price": _Coll(),
    }
    base.update(kwargs)
    return base


def test_manual_position_uses_today_realtime_quote():
    data = _data(
        volume_price_realtime_latest=_Coll(
            [
                {
                    "symbol": "000951.SZ",
                    "close": 19.07,
                    "pre_close": 18.91,
                    "trade_date": "20261211",
                    "snapshot_time": "202612111129",
                }
            ]
        )
    )
    today = "20261211"
    quotes = resolve_position_quotes(
        data,
        [
            {
                "symbol": "000951.SZ",
                "last_price": 18.79,
                "synced_at": 1794415067.0,
                "source": "manual",
            }
        ],
        today=today,
        now_ts=1796960000.0,
    )
    quote = quotes["000951.SZ"]
    assert quote["source"] == REALTIME_SOURCE
    assert quote["price"] == 19.07
    assert quote["pre_close"] == 18.91
    assert quote["is_stale"] is False


def test_fresh_qmt_snapshot_keeps_last_price():
    data = _data(
        volume_price_realtime_latest=_Coll(
            [{"symbol": "000951.SZ", "close": 19.07, "trade_date": "20261211"}]
        )
    )
    quotes = resolve_position_quotes(
        data,
        [
            {
                "symbol": "000951.SZ",
                "last_price": 18.95,
                "synced_at": 1796960000.0,
                "source": "qmt_bridge",
            }
        ],
        today="20261211",
        now_ts=1796960060.0,
    )
    quote = quotes["000951.SZ"]
    assert quote["source"] == QMT_SOURCE
    assert quote["price"] == 18.95
    assert quote["is_stale"] is False


def test_stale_manual_position_falls_back_to_latest_daily_close():
    data = _data(
        etf_daily=_Coll(
            [{"ts_code": "159766.SZ", "trade_date": "20261210", "close": 0.557}]
        )
    )
    quotes = resolve_position_quotes(
        data,
        [
            {
                "symbol": "159766.SZ",
                "last_price": 0.549,
                "synced_at": 1794415067.0,
                "source": "manual",
            }
        ],
        today="20261211",
        now_ts=1796960000.0,
    )
    quote = quotes["159766.SZ"]
    assert quote["price"] == 0.557
    assert quote["source"] == "etf_daily"
    assert quote["is_stale"] is True
    assert quote["pre_close"] is None


def test_no_market_data_keeps_snapshot_with_stale_flag():
    quotes = resolve_position_quotes(
        _data(),
        [
            {
                "symbol": "02016.HK",
                "last_price": 2.415,
                "synced_at": 1794415067.0,
                "source": "manual",
            }
        ],
        today="20261211",
        now_ts=1796960000.0,
    )
    quote = quotes["02016.HK"]
    assert quote["source"] == SNAPSHOT_SOURCE
    assert quote["price"] == 2.415
    assert quote["is_stale"] is True


def test_previous_close_is_filled_for_fresh_qmt_quote():
    data = _data(
        volume_price=_Coll(
            [
                {"symbol": "000951.SZ", "trade_date": "20261210", "close": 18.91},
                {"symbol": "000951.SZ", "trade_date": "20261211", "close": 19.07},
            ]
        )
    )
    quotes = resolve_position_quotes(
        data,
        [
            {
                "symbol": "000951.SZ",
                "last_price": 19.07,
                "synced_at": 1796960000.0,
                "source": "qmt_bridge",
            }
        ],
        today="20261211",
        now_ts=1796960060.0,
    )
    assert quotes["000951.SZ"]["pre_close"] == 18.91


def test_stale_hk_position_converts_hkd_quote_to_cny(monkeypatch):
    import services.position_quotes as pq

    monkeypatch.setitem(pq._HKD_CNY_CACHE, "rate", None)
    monkeypatch.setitem(pq._HKD_CNY_CACHE, "expires_at", 0.0)
    data = _data(
        hk_volume_price=_Coll(
            [
                {"symbol": "00916.HK", "trade_date": "20261211", "close": 5.16, "pre_close": 5.0},
                {"symbol": "00916.HK", "trade_date": "20261210", "close": 5.0},
            ]
        ),
        global_market_daily=_Coll(
            [
                {"symbol": "USDCNH=X", "date": "20261210", "close": 6.68},
                {"symbol": "USDHKD=X", "date": "20261210", "close": 7.84},
            ]
        ),
    )
    quotes = resolve_position_quotes(
        data,
        [
            {
                "symbol": "00916.HK",
                # QMT row already in CNY: 5.16 HKD x 0.852 = 4.396.
                "last_price": 4.396,
                "synced_at": 1794415067.0,
                "source": "qmt_bridge",
            }
        ],
        today="20261211",
        now_ts=1796960000.0,
    )
    quote = quotes["00916.HK"]
    rate = 6.68 / 7.84
    # The stale snapshot is re-priced from the HKD bar, so it must be scaled
    # back to CNY instead of comparing 5.16 HKD against a CNY cost.
    assert quote["source"] == "hk_daily"
    assert quote["price"] == pytest.approx(5.16 * rate)
    assert quote["pre_close"] == pytest.approx(5.0 * rate)
