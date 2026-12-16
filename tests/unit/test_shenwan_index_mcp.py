"""Unit tests for the shenwan_index_kline MCP payload helper."""

from datetime import date, timedelta

import pytest

from routers.hermes_quant_tools import read_router
from services.shenwan_index_mcp import IndexLookupError, index_kline_payload

BASE = date(2025, 1, 1)


def _daily_rows(code: str, name: str, n: int = 130, start_close: float = 100.0):
    rows = []
    for i in range(n):
        close = start_close + i
        rows.append(
            {
                "ts_code": code,
                "trade_date": (BASE + timedelta(days=i)).strftime("%Y%m%d"),
                "name": name,
                "close": close,
                "pct_change": 1.0,
                "amount": 1000.0 + i,
                "pe": 12.0,
                "pb": 2.0,
            }
        )
    return rows


class _Cursor(list):
    def sort(self, field, direction=1):
        return _Cursor(sorted(self, key=lambda row: str(row.get(field) or ""), reverse=direction < 0))

    def limit(self, n):
        return _Cursor(self[:n])


class _FakeCollection:
    def __init__(self, docs):
        self.docs = list(docs)

    def find(self, query=None, projection=None):
        rows = []
        for doc in self.docs:
            if not self._matches(doc, query or {}):
                continue
            if projection:
                include = {key for key, value in projection.items() if value}
                if include:
                    doc = {key: doc.get(key) for key in include if key in doc}
            rows.append(dict(doc))
        return _Cursor(rows)

    @staticmethod
    def _matches(doc, query):
        for key, expected in query.items():
            value = doc.get(key)
            if isinstance(expected, dict):
                if "$lte" in expected and not (str(value or "") <= str(expected["$lte"])):
                    return False
                continue
            if value != expected:
                return False
        return True


class _FakeData:
    def __init__(self):
        self.collections = {
            "sw_daily": _FakeCollection(
                _daily_rows("801050.SI", "有色金属")
                + _daily_rows("801080.SI", "电子", start_close=200.0)
            ),
            "sw_weekly": _FakeCollection(_daily_rows("801050.SI", "有色金属", n=30)),
            "sw_monthly": _FakeCollection(_daily_rows("801050.SI", "有色金属", n=25)),
            "sw_index_classify": _FakeCollection(
                [
                    {"src": "SW2021", "index_code": "801050.SI", "industry_name": "有色金属", "level": "L1"},
                    {"src": "SW2021", "index_code": "801055.SI", "industry_name": "工业金属", "level": "L2"},
                    {"src": "SW2021", "index_code": "850552.SI", "industry_name": "铜", "level": "L3"},
                    {"src": "SW2021", "index_code": "801080.SI", "industry_name": "电子", "level": "L1"},
                ]
            ),
        }

    def get(self, name, default=None):
        return self.collections.get(name, default)


def test_kline_returns_series_summary_and_trailing_returns():
    payload = index_kline_payload(_FakeData(), ts_codes="801050.SI", days=60)
    assert payload["success"] is True
    assert payload["tf"] == "1d"
    series = payload["series"]["801050.SI"]
    assert series["name"] == "有色金属"
    assert len(series["dates"]) == 60
    assert len(series["close"]) == 60
    assert series["close"][-1] == 229.0
    assert payload["dates"] == series["dates"]
    assert len(payload["dates"]) == 60
    summary = payload["summary"]["801050.SI"]
    # 130 rows: latest 229, 20 bars ago 209, 120 bars ago 109.
    assert summary["return_20_pct"] == round((229 / 209 - 1) * 100, 2)
    assert summary["return_60_pct"] == round((229 / 169 - 1) * 100, 2)
    assert summary["return_120_pct"] == round((229 / 109 - 1) * 100, 2)
    assert summary["latest_trade_date"] == "20250510"
    assert payload["meta"]["collection"] == "sw_daily"
    assert payload["meta"]["latest_trade_date"] == "20250510"
    assert payload["missing"] == []
    assert payload["notes"]


def test_kline_multiple_codes_and_date_window():
    payload = index_kline_payload(
        _FakeData(), ts_codes="801050.SI, 801080.SI", days=10, end="20250120"
    )
    assert set(payload["series"]) == {"801050.SI", "801080.SI"}
    assert len(payload["series"]["801050.SI"]["dates"]) == 10
    assert payload["summary"]["801050.SI"]["latest_trade_date"] == "20250120"
    assert payload["summary"]["801080.SI"]["latest_close"] == 219.0
    # 20d return is None because end truncates rows to 20 (< 21) — 20 rows available.
    assert payload["summary"]["801050.SI"]["return_20_pct"] is None


def test_kline_resolves_industry_names_and_reports_missing():
    payload = index_kline_payload(
        _FakeData(), names="有色金属", ts_codes="999999.SI", days=20
    )
    assert "801050.SI" in payload["series"]
    assert payload["missing"] == ["999999.SI"]
    assert payload["meta"]["missing_codes"] == ["999999.SI"]
    assert payload["meta"]["named_lookup"] == [
        {"requested": "有色金属", "ts_code": "801050.SI", "name": "有色金属", "level": "L1"}
    ]


def test_kline_weekly_and_monthly_use_precomputed_collections():
    weekly = index_kline_payload(_FakeData(), ts_codes="801050.SI", days=10, tf="1w")
    assert weekly["meta"]["collection"] == "sw_weekly"
    assert len(weekly["series"]["801050.SI"]["dates"]) == 10
    monthly = index_kline_payload(_FakeData(), ts_codes="801050.SI", days=10, tf="m")
    assert monthly["meta"]["collection"] == "sw_monthly"
    assert monthly["meta"]["return_bars_unit"] == "月"


def test_kline_validation_and_ambiguous_names():
    data = _FakeData()
    with pytest.raises(IndexLookupError):
        index_kline_payload(data)
    with pytest.raises(IndexLookupError):
        index_kline_payload(data, names="金属")
    with pytest.raises(IndexLookupError):
        index_kline_payload(data, names="不存在行业")
    with pytest.raises(IndexLookupError):
        index_kline_payload(data, ts_codes="801050.SI", tf="2d")
    with pytest.raises(IndexLookupError):
        index_kline_payload(data, ts_codes="801050.SI", days=3)
    with pytest.raises(IndexLookupError):
        index_kline_payload(data, ts_codes="801050.SI", start="20250110", end="20250101")


def test_shenwan_index_kline_route_registered():
    routes = {route.path: route for route in read_router.routes}
    route = routes["/hermes-tools/shenwan/index-kline"]
    assert route.operation_id == "shenwan_index_kline"
