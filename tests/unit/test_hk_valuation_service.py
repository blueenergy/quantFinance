"""Unit tests for the HK valuation screen service."""
from __future__ import annotations

from datetime import datetime

import pytest

from services.hk_valuation import latest_payload, latest_trade_date, screen_hk


def _doc(code: str, pe, mv, *, trade_date="20261211", pb=1.0, close=10.0):
    return {
        "trade_date": trade_date,
        "ts_code": f"{code}.HK",
        "name": code,
        "close": close,
        "pct_chg": 0.0,
        "pe": pe,
        "pe_ttm": pe,
        "pe_ttm_source": "ttm" if pe is not None else "missing",
        "pe_ttm_valid": bool(pe is not None and pe > 0),
        "pb": pb,
        "total_mv": mv,
        "circ_mv": mv,
        "total_mv_currency": "HKD",
        "source": "eastmoney_push2_hk",
        "fetched_at": datetime(2026, 12, 11, 10, 0, 0),
    }


class _Cursor:
    def __init__(self, docs):
        self.docs = list(docs)

    def sort(self, spec):
        # Only the fields used by the service; enough for unit tests.
        for field, direction in reversed(spec):
            self.docs.sort(
                key=lambda d: (d.get(field) is not None, d.get(field)),
                reverse=direction < 0,
            )
        return self

    def skip(self, n):
        self.docs = self.docs[n:]
        return self

    def limit(self, n):
        self.docs = self.docs[:n]
        return self

    def __iter__(self):
        return iter(self.docs)


class _Collection:
    def __init__(self, docs):
        self.docs = list(docs)

    def _matches(self, doc, query):
        for key, expected in query.items():
            actual = doc.get(key)
            if isinstance(expected, dict):
                for op, value in expected.items():
                    if op == "$gt":
                        if actual is None or not actual > value:
                            return False
                    elif op == "$gte":
                        if actual is None or not actual >= value:
                            return False
                    elif op == "$lte":
                        if actual is None or not actual <= value:
                            return False
                    elif op == "$ne":
                        if actual == value:
                            return False
                    else:
                        raise AssertionError(f"unsupported op {op}")
            elif actual != expected:
                return False
        return True

    def find_one(self, query=None, projection=None, sort=None):
        docs = [d for d in self.docs if self._matches(d, query or {})]
        if sort:
            for field, direction in reversed(sort):
                docs.sort(
                    key=lambda d: (d.get(field) is not None, d.get(field)),
                    reverse=direction < 0,
                )
        return docs[0] if docs else None

    def count_documents(self, query):
        return sum(1 for d in self.docs if self._matches(d, query))

    def find(self, query=None, projection=None):
        return _Cursor([d for d in self.docs if self._matches(d, query or {})])


def _docs():
    return [
        _doc("00001", 5.0, 10_000_000_000),
        _doc("00002", 10.0, 1_000_000_000),
        _doc("00003", -2.0, 10_000_000_000),
        _doc("00004", None, 10_000_000_000),
        _doc("00005", 8.0, 20_000_000_000),
        _doc("00006", 6.0, 10_000_000_000, trade_date="20261210"),
    ]


def test_latest_trade_date_and_payload_counts():
    coll = _Collection(_docs())

    assert latest_trade_date(coll) == "20261211"
    payload = latest_payload(coll)
    assert payload["trade_date"] == "20261211"
    assert payload["documents"] == 5
    assert payload["pe_positive"] == 3
    assert payload["pe_non_positive"] == 1
    assert payload["pe_missing"] == 1
    assert payload["data_status"]["found"] is True


def test_screen_excludes_loss_and_missing_pe_by_default():
    coll = _Collection(_docs())

    result = screen_hk(coll, min_market_cap=5_000_000_000, limit=10)

    assert result["total"] == 2
    assert [row["ts_code"] for row in result["rows"]] == ["00001.HK", "00005.HK"]
    assert [row["pe_ttm"] for row in result["rows"]] == [5.0, 8.0]


def test_screen_can_filter_pb_and_sort_desc():
    coll = _Collection(_docs())

    result = screen_hk(
        coll,
        pb_max=1.0,
        exclude_loss=False,
        sort="total_mv",
        order="desc",
        limit=3,
    )

    assert result["total"] == 5
    assert result["rows"][0]["ts_code"] == "00005.HK"
    assert result["rows"][0]["total_mv"] == 20_000_000_000


def test_screen_rejects_unknown_sort():
    with pytest.raises(ValueError):
        screen_hk(_Collection(_docs()), sort="not_a_field")


def test_screen_empty_collection_returns_not_found():
    result = screen_hk(None, trade_date="20261211")
    assert result["total"] == 0
    assert result["data_status"]["found"] is False
