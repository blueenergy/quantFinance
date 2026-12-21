"""Tests for the limit_up_reasoning read MCP tool payload."""
import asyncio
from datetime import datetime

import routers.hermes_quant_tools as tools


class _Collection:
    def __init__(self, docs):
        self.docs = list(docs)

    def find_one(self, query=None, sort=None, **kwargs):
        rows = [doc for doc in self.docs if self._matches(doc, query or {})]
        if sort:
            for field, direction in reversed(sort):
                rows.sort(key=lambda row: row.get(field) or "", reverse=direction < 0)
        return rows[0] if rows else None

    @staticmethod
    def _matches(doc, query):
        for key, expected in query.items():
            if doc.get(key) != expected:
                return False
        return True


class _DB:
    def __init__(self, collections):
        self._collections = {name: _Collection(docs) for name, docs in collections.items()}

    def __getitem__(self, name):
        return self._collections[name]


def _call(symbol, date=None):
    return asyncio.run(
        tools.hermes_limit_up_reasoning(symbol=symbol, date=date, _=True)
    )


def test_returns_latest_analysis_with_daily_context(monkeypatch):
    analysis_docs = [
        {
            "symbol": "688023.SH",
            "date": "20261218",
            "name": "安恒信息",
            "industry": "软件开发",
            "stock_status": "limit_up",
            "reasoning": {"tag": "旧归因", "sector_role": "补涨"},
            "news_context": [],
        },
        {
            "symbol": "688023.SH",
            "date": "20261221",
            "name": "安恒信息",
            "industry": "软件开发",
            "stock_status": "limit_up",
            "reasoning": {
                "tag": "OA信创补涨",
                "reason": "跟随板块龙头",
                "sector_role": "补涨",
                "leader_name": "格尔软件",
                "leader_symbol": "603232.SH",
                "leader_basis": "3板最高板",
                "core_name": "用友网络",
                "core_symbol": "600588.SH",
                "core_basis": "软件开发容量票",
                "follow_basis": "1板且封板更晚",
            },
            "news_context": [{"title": "信创催化"}],
            "created_at": datetime(2026, 12, 21, 10, 0, 0),
        },
    ]
    daily_docs = [
        {
            "symbol": "688023.SH",
            "date": "20261221",
            "streak": 1,
            "status": "limit_up",
            "primary_sector": "软件开发",
            "limit_reason": "信创",
            "analysis": {"tag": "OA信创补涨"},
        }
    ]
    monkeypatch.setattr(tools, "get_analyzer_db", lambda: _DB({"limit_up_analysis": analysis_docs}))
    monkeypatch.setattr(tools, "get_data_db", lambda: _DB({"daily_limit_up": daily_docs}))

    payload = _call("688023")
    assert payload["success"] is True
    assert payload["symbol"] == "688023.SH"
    assert payload["date"] == "20261221"
    assert payload["analysis"]["sector_role"] == "补涨"
    assert payload["analysis"]["leader_name"] == "格尔软件"
    assert payload["analysis"]["core_name"] == "用友网络"
    assert payload["analysis"]["follow_basis"] == "1板且封板更晚"
    assert payload["news_context"] == [{"title": "信创催化"}]
    assert payload["daily"]["streak"] == 1
    assert payload["daily"]["limit_reason"] == "信创"
    assert payload["created_at"] == "2026-12-21T10:00:00"


def test_specific_date_and_not_found(monkeypatch):
    analysis_docs = [
        {"symbol": "688023.SH", "date": "20261218", "reasoning": {"tag": "旧归因"}},
    ]
    monkeypatch.setattr(tools, "get_analyzer_db", lambda: _DB({"limit_up_analysis": analysis_docs}))
    monkeypatch.setattr(tools, "get_data_db", lambda: _DB({"daily_limit_up": []}))

    missing = _call("688023.SH", "2026-12-21")
    assert missing["success"] is False
    assert missing["status"] == "not_found"
    assert missing["date"] == "20261221"

    found = _call("688023", "20261218")
    assert found["success"] is True
    assert found["analysis"]["tag"] == "旧归因"
    assert "daily" not in found
