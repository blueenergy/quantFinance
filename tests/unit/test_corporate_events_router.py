"""Unit tests for corporate announcement events + macro fear index queries."""

from __future__ import annotations

import re
from datetime import datetime

import pytest

from routers import market_events as me


class _FakeCursor:
    def __init__(self, rows):
        self._rows = rows

    def sort(self, *args, **kwargs):
        return self

    def limit(self, _n):
        return self

    def __iter__(self):
        return iter(self._rows)


class _FakeCollection:
    def __init__(self, docs):
        self.docs = docs

    @staticmethod
    def _clause_match(doc, clause):
        for key, cond in clause.items():
            if isinstance(cond, dict) and "$regex" in cond:
                if not re.search(cond["$regex"], str(doc.get(key) or ""), re.I):
                    return False
            elif doc.get(key) != cond:
                return False
        return True

    def find(self, query=None, projection=None):
        query = query or {}
        rows = []
        for doc in self.docs:
            if "$or" in query and not any(self._clause_match(doc, c) for c in query["$or"]):
                continue
            ann = doc.get("ann_date")
            rng = query.get("ann_date") or {}
            if rng.get("$gte") and ann < rng["$gte"]:
                continue
            if rng.get("$lte") and ann > rng["$lte"]:
                continue
            if doc.get("importance", 0) < query.get("importance", {}).get("$gte", 0):
                continue
            et = query.get("event_type")
            if isinstance(et, dict):
                if "$ne" in et and doc.get("event_type") == et["$ne"]:
                    continue
                if "$in" in et and doc.get("event_type") not in et["$in"]:
                    continue
            if "ts_code" in query and doc.get("ts_code") != query["ts_code"]:
                continue
            if "symbol" in query and doc.get("symbol") != query["symbol"]:
                continue
            rows.append(doc)
        return _FakeCursor(rows)

    def find_one(self, query=None, sort=None):
        rows = list(self.find(query or {}))
        if sort:
            for field, direction in reversed(sort):
                rows.sort(key=lambda r: r.get(field) or "", reverse=direction < 0)
        return rows[0] if rows else None


def _corp_doc(_id, ann_date, importance, event_type, ts_code="600114.SH", symbol="600114"):
    return {
        "_id": _id,
        "announcement_id": _id,
        "ann_date": ann_date,
        "importance": importance,
        "event_type": event_type,
        "ts_code": ts_code,
        "symbol": symbol,
        "name": "东睦股份",
        "title": f"{event_type} title",
        "url": "https://example.com",
        "direction": "利好" if event_type != "decrease" else "利空",
        "updated_at": datetime(2026, 12, 3, 9, 0, 0),
    }


def test_query_corporate_events_excludes_other_by_default(monkeypatch):
    docs = [
        _corp_doc("a", "20261203", 4, "restructuring"),
        _corp_doc("b", "20261203", 1, "other"),
        _corp_doc("c", "20261202", 3, "buyback"),
    ]
    fake = _FakeCollection(docs)
    monkeypatch.setattr(me, "get_data_db", lambda: {"corporate_announcements": fake})

    resp = me.query_corporate_events(from_date="20261202", to_date="20261203", min_importance=2)
    assert resp["count"] == 2
    assert {e["event_type"] for e in resp["events"]} == {"restructuring", "buyback"}


def test_query_corporate_events_filters_type_and_symbol(monkeypatch):
    docs = [
        _corp_doc("a", "20261203", 4, "restructuring", ts_code="600114.SH", symbol="600114"),
        _corp_doc("c", "20261202", 3, "buyback", ts_code="600031.SH", symbol="600031"),
    ]
    fake = _FakeCollection(docs)
    monkeypatch.setattr(me, "get_data_db", lambda: {"corporate_announcements": fake})

    resp = me.query_corporate_events(from_date="20261202", to_date="20261203", event_type="buyback")
    assert resp["count"] == 1
    assert resp["events"][0]["symbol"] == "600031"

    resp = me.query_corporate_events(from_date="20261202", to_date="20261203", symbol="600114")
    assert resp["count"] == 1
    assert resp["events"][0]["event_type"] == "restructuring"


def test_query_corporate_events_serializes_naive_datetime(monkeypatch):
    fake = _FakeCollection([_corp_doc("a", "20261203", 4, "restructuring")])
    monkeypatch.setattr(me, "get_data_db", lambda: {"corporate_announcements": fake})
    resp = me.query_corporate_events(from_date="20261203", to_date="20261203")
    out = resp["events"][0]
    assert out["id"] == "a"
    assert out["updated_at"] == "2026-12-03T09:00:00+00:00"
    assert "_id" not in out


def test_query_macro_fear_returns_latest_and_history(monkeypatch):
    docs = [
        {"_id": "20261203", "date": "20261203", "fear_score": 61.35, "greed_score": 38.65,
         "mood": "恐惧", "components": {}, "risk_transmission": "无明显共振",
         "signal_note": "仅作环境背景"},
        {"_id": "20261202", "date": "20261202", "fear_score": 60.25, "greed_score": 39.75,
         "mood": "恐惧", "components": {}, "risk_transmission": "无明显共振"},
    ]
    fake = _FakeCollection(docs)
    monkeypatch.setattr(me, "get_data_db", lambda: {"macro_fear_index_daily": fake})

    resp = me.query_macro_fear(history_days=2)
    assert resp["success"] is True
    assert resp["latest"]["date"] == "20261203"
    assert [h["date"] for h in resp["history"]] == ["20261202", "20261203"]
    assert resp["signal_note"] == "仅作环境背景"


def test_query_macro_fear_empty(monkeypatch):
    fake = _FakeCollection([])
    monkeypatch.setattr(me, "get_data_db", lambda: {"macro_fear_index_daily": fake})
    resp = me.query_macro_fear()
    assert resp["success"] is False


def test_query_corporate_events_q_matches_name_and_code(monkeypatch):
    docs = [
        _corp_doc("a", "20261205", 3, "buyback", ts_code="600499.SH", symbol="600499"),
        _corp_doc("b", "20261205", 4, "restructuring", ts_code="300477.SZ", symbol="300477"),
    ]
    docs[0]["name"] = "科达制造"
    docs[1]["name"] = "ST合纵"
    fake = _FakeCollection(docs)
    monkeypatch.setattr(me, "get_data_db", lambda: {"corporate_announcements": fake})

    by_name = me.query_corporate_events(from_date="20261205", to_date="20261205", q="科达")
    assert by_name["count"] == 1
    assert by_name["events"][0]["symbol"] == "600499"

    by_code = me.query_corporate_events(from_date="20261205", to_date="20261205", q="300477")
    assert by_code["count"] == 1
    assert by_code["events"][0]["symbol"] == "300477"

    missing = me.query_corporate_events(from_date="20261205", to_date="20261205", q="不存在")
    assert missing["count"] == 0
