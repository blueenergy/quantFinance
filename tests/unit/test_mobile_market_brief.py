"""Mobile market briefing endpoints: module filtering, partial failures, compact DTOs."""
from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from auth import get_current_active_user
from routers import market as market_router
from routers import market_events as me
from routers import market_insights as mi_insights
from routers import market_intraday as intraday_router
from routers import market_stats as market_stats_router
from routers import mobile
from services import ladder_daily as ladder_service


SH = ZoneInfo("Asia/Shanghai")


@pytest.fixture(autouse=True)
def _clear_brief_cache():
    mobile._BRIEF_CACHE.clear()
    yield
    mobile._BRIEF_CACHE.clear()


def _spectrum_sample():
    return {
        "trade_date": "20261225",
        "latest": {
            "trade_date": "20261225",
            "yang_ma5": 0.1341,
            "yang_ma5_delta_pp": -2.1,
            "yang_ma30": 0.2704,
            "yang_ma30_delta_pp": -0.5,
            "percentile_60d": 12.3,
            "market_state": "退潮/弱势",
            "up": 735,
            "down": 4788,
            "flat": 61,
            "limit_up": 24,
            "limit_down": 66,
            "above_ma_count": 749,
            "below_ma_count": 4835,
            "total_stocks": 5584,
            "distribution": {"limit_up": 24, "flat": 61, "limit_down": 66},
        },
        "series": [
            {"trade_date": "20261224", "yang": 0.155, "yang30": 0.275},
            {"trade_date": "20261225", "yang": 0.1341, "yang30": 0.2704},
        ],
    }


def _ladder_sample():
    return {
        "date": "20261225",
        "display_date": "2026-12-25",
        "is_fallback": True,
        "tier_counts": {"4+": 4, "3": 1, "2": 3, "1": 16},
        "tiers": {"4+": [{"symbol": "000001.SZ", "name": "平安银行"}]},
        "broken_count": 13,
        "indicators": {
            "sentiment_score": 60,
            "sentiment_level": "中性",
            "total_limit_up": 24,
            "total_limit_down": 66,
            "promotion_rate": 0.0345,
            "high_tier_count": 5,
            "max_streak": 4,
        },
        "mainlines": ["软件开发"],
        "hot_sectors": [{"sector": "汽车零部", "limit_up_count": 1}],
        "sector_ranking": [{"sector": "汽车零部", "count": 1}],
        "narrative": {"headline": "封板腰斩", "sentiment_signal": "偏弱"},
    }


def _global_sample():
    return {
        "analyzed_at": "2026-12-25T08:30:03.327946",
        "summary_line": "中性偏乐观 | 净影响分 +58.0",
        "signals": ["VIX回落"],
        "tone": "中性偏乐观",
        "risk_tag": "中性偏谨慎",
        "sentiment_score": 58.0,
        "sentiment_mood": "中性偏乐观",
        "international_shock_score": 57.0,
        "domestic_hedge_score": 38.0,
        "net_impact_score": 58.0,
        "logic": "逻辑",
        "foreign_impact": "外部",
        "policy_hedge": "政策",
        "net_impact": "净影响",
        "risk_factors": ["风险一"],
        "key_sectors": ["银行"],
        "indices": [{"symbol": "^IXIC", "name": "Nasdaq", "price": 100.0, "change_pct": 1.2}],
        "macro_fear": {
            "date": "20261224",
            "fear_score": 28.01,
            "greed_score": 71.99,
            "mood": "贪婪",
            "risk_transmission": "无明显共振",
            "signal_note": "仅作环境背景",
            "delta": 1.5,
        },
    }


def _calendar_sample():
    return {
        "from": "20261226",
        "to": "20270102",
        "count": 2,
        "items": [
            {"id": "e1", "title": "高重要性", "importance": 5, "event_time": "2026-12-28T01:30:00+00:00"},
            {"id": "e2", "title": "次重要性", "importance": 4, "event_time": "2026-12-29T01:30:00+00:00"},
        ],
    }


def _stats_sample():
    return {
        "pe": {
            "index_code": "ALLA.WI",
            "index_name": "全A（自算）",
            "available_indices": [{"ts_code": "ALLA.WI", "name": "全A（自算）", "points": 30}],
            "latest": {"trade_date": "20261225", "pe_ttm": 15.41},
            "series": [{"trade_date": "20261225", "pe_ttm": 15.41}],
        },
        "margin": {
            "latest": {"trade_date": "20261224", "rzrqye": 2.214e12, "delta_30d": -8.91e10},
            "series": [{"trade_date": "20261224", "rzrqye": 2.214e12}],
        },
    }


def _insights_sample():
    return {
        "trade_date": "20261225",
        "market_state": "退潮/弱势",
        "snapshot_time": "202612251500",
        "focus": [
            {
                "focus_key": "sector:801780",
                "attention_score": 97.7,
                "subject_name": "城商行Ⅱ",
                "event_label": "板块异动",
                "category": "资金",
                "title": "城商行走强",
                "summary": "摘要",
                "why_focus": "原因",
                "next_action": "下一步",
                "related_event_count": 3,
            }
        ],
    }


def _intraday_sample():
    return {
        "success": True,
        "date": "20261225",
        "as_of": "202612251500",
        "times": ["202612250930", "202612251500"],
        "sectors": [],
        "indices": [{"code": "000001.SH", "name": "上证指数", "latest": 80.0, "latest_pct_chg": 0.2}],
        "breadth": {"times": ["202612250930", "202612251500"], "yang5": [0.2, 0.1], "yang30": [0.3, 0.2]},
        "summary": {
            "latest_time": "202612251500",
            "market_score": 51.6,
            "up": 745,
            "down": 4787,
            "flat": 52,
            "top": [{"code": "a", "name": "银行", "score": 100.0}, {"code": "b", "name": "非银", "score": 96.1}, {"code": "c", "name": "交运", "score": 94.2}],
            "bottom": [{"code": "x", "name": "传媒", "score": 7.7}, {"code": "y", "name": "电子", "score": 8.4}, {"code": "z", "name": "综合", "score": 11.6}],
            "weak_to_strong": [],
            "strong_to_weak": [],
        },
        "compact": True,
    }


def _realtime_sample():
    return {
        "data": [
            {"time": "202612250930", "yang": 0.2, "above": 1000, "below": 4000, "total": 5000},
            {"time": "202612251504", "yang": 0.134, "above": 750, "below": 4834, "total": 5584},
        ],
        "latest": {
            "time": "202612251504",
            "yang_spectrum": 0.1343,
            "yang_spectrum_delta_pp": None,
            "above_ma_count": 750,
            "below_ma_count": 4834,
            "total_stocks": 5584,
            "distribution": {"limit_up": 24},
            "delta_pp": -6.57,
        },
        "count": 2,
    }


def _client(user):
    app = FastAPI()
    app.include_router(mobile.router, prefix="/api")
    app.dependency_overrides[get_current_active_user] = lambda: user
    return TestClient(app)


def _patch_loaders(monkeypatch, calls=None, **overrides):
    calls = calls if calls is not None else {}
    defaults = {
        "_load_spectrum_data": _spectrum_sample,
        "_load_realtime_spectrum": lambda trade_date=None: _realtime_sample(),
        "_load_ladder_data": _ladder_sample,
        "_load_intraday_compact": _intraday_sample,
        "_load_global_data": _global_sample,
        "_load_calendar_data": _calendar_sample,
        "_load_stats_data": lambda days=60, pe_index=None: _stats_sample(),
        "_load_insights_data": lambda trade_date=None, user_id="": _insights_sample(),
    }
    defaults.update(overrides)

    def wrap(name, fn):
        def _wrapped(*args, **kwargs):
            calls[name] = calls.get(name, 0) + 1
            return fn(*args, **kwargs)
        return _wrapped

    for name, fn in defaults.items():
        monkeypatch.setattr(mobile, name, wrap(name, fn))


@pytest.mark.unit
def test_default_user_brief_only_includes_default_modules(monkeypatch):
    monkeypatch.setattr(mobile, "_calendar_collection", lambda: None)
    protected = {
        "_load_realtime_spectrum": lambda trade_date=None: pytest.fail("realtime loader called"),
        "_load_intraday_compact": lambda: pytest.fail("intraday loader called"),
        "_load_stats_data": lambda days=60, pe_index=None: pytest.fail("stats loader called"),
        "_load_insights_data": lambda trade_date=None, user_id="": pytest.fail("insights loader called"),
    }
    calls = {}
    _patch_loaders(monkeypatch, calls=calls, **protected)
    res = _client({"id": "u1", "is_active": True}).get("/api/mobile/market-brief")
    assert res.status_code == 200
    body = res.json()
    assert body["success"] is True
    assert body["modules"] == ["pulse", "global", "ladder", "calendar"]
    assert "insights" not in body and "stats" not in body
    assert body["pulse"]["market_state"] == "退潮/弱势"
    assert body["pulse"]["limit_up"] == 24
    assert body["pulse"]["limit_down"] == 66
    assert body["pulse"]["sentiment_score"] == 60
    assert body["pulse"]["max_streak"] == 4
    assert body["pulse"]["promotion_rate"] == 0.0345
    assert "intraday_score" not in body["pulse"]
    assert body["global"]["net_impact_score"] == 58.0
    assert body["global"]["macro_fear"]["fear_score"] == 28.01
    assert body["ladder"]["narrative_headline"] == "封板腰斩"
    assert len(body["calendar"]["items"]) == 2
    assert body["session"]["trade_date"]
    assert calls.get("_load_spectrum_data") == 1
    assert calls.get("_load_ladder_data") == 1
    assert calls.get("_load_global_data") == 1


@pytest.mark.unit
def test_full_entitlements_brief_returns_all_sections(monkeypatch):
    monkeypatch.setattr(mobile, "_calendar_collection", lambda: None)
    calls = {}
    _patch_loaders(monkeypatch, calls=calls)
    user = {
        "id": "u1",
        "is_active": True,
        "entitlements": [
            "market-insights",
            "market-stats",
            "market-intraday",
            "realtime-spectrum",
        ],
    }
    res = _client(user).get("/api/mobile/market-brief")
    assert res.status_code == 200
    body = res.json()
    assert body["modules"] == ["pulse", "global", "insights", "ladder", "calendar", "stats"]
    assert body["pulse"]["intraday_score"] == 51.6
    assert len(body["pulse"]["intraday_top3"]) == 3
    assert body["pulse"]["realtime_yang_ma5"] == pytest.approx(0.1343)
    assert body["insights"]["focus"][0]["attention_score"] == 97.7
    assert body["stats"]["margin"]["latest"]["rzrqye"] == pytest.approx(2.214e12)
    assert "errors" not in body
    assert calls["_load_intraday_compact"] == 1
    assert calls["_load_insights_data"] == 1
    assert calls["_load_stats_data"] == 1


@pytest.mark.unit
def test_brief_isolates_partial_loader_failures(monkeypatch):
    monkeypatch.setattr(mobile, "_calendar_collection", lambda: None)

    def broken():
        raise RuntimeError("db timeout")

    _patch_loaders(monkeypatch, _load_spectrum_data=broken, _load_global_data=broken)
    res = _client({"id": "u1", "is_active": True}).get("/api/mobile/market-brief")
    assert res.status_code == 200
    body = res.json()
    assert "pulse" in body
    assert body["pulse"]["sentiment_score"] == 60
    assert "market_state" not in body["pulse"]
    assert body["errors"]["pulse"] == "部分数据暂不可用"
    assert body["global"] is None
    assert body["errors"]["global"]
    assert body["ladder"] is not None
    assert body["calendar"] is not None


@pytest.mark.unit
def test_brief_cache_returns_isolated_copy(monkeypatch):
    monkeypatch.setattr(mobile, "_calendar_collection", lambda: None)
    calls = {}
    _patch_loaders(monkeypatch, calls=calls)
    client = _client({"id": "u1", "is_active": True})
    first = client.get("/api/mobile/market-brief").json()
    first["pulse"]["market_state"] = "mutated"
    second = client.get("/api/mobile/market-brief").json()
    assert second["pulse"]["market_state"] == "退潮/弱势"
    assert calls["_load_spectrum_data"] == 1


@pytest.mark.unit
def test_emotion_spectrum_respects_realtime_entitlement(monkeypatch):
    monkeypatch.setattr(mobile, "_calendar_collection", lambda: None)
    calls = {}
    _patch_loaders(monkeypatch, calls=calls)
    res = _client({"id": "u1", "is_active": True}).get(
        "/api/mobile/market-emotion", params={"section": "spectrum"}
    )
    assert res.status_code == 200
    body = res.json()
    assert body["spectrum"]["latest"]["yang_ma5"] == pytest.approx(0.1341)
    assert body["realtime"] is None
    assert "_load_realtime_spectrum" not in calls

    res_rt = _client(
        {"id": "u1", "is_active": True, "entitlements": ["realtime-spectrum"]}
    ).get("/api/mobile/market-emotion", params={"section": "spectrum"})
    body_rt = res_rt.json()
    assert body_rt["realtime"]["latest"]["time"] == "202612251504"
    assert calls["_load_realtime_spectrum"] == 1


@pytest.mark.unit
def test_emotion_and_macro_sections_enforce_module_gates(monkeypatch):
    monkeypatch.setattr(mobile, "_calendar_collection", lambda: None)
    _patch_loaders(monkeypatch)
    client = _client({"id": "u1", "is_active": True})
    for path, params, module_key in (
        ("/api/mobile/market-emotion", {"section": "intraday"}, "market-intraday"),
        ("/api/mobile/market-macro", {"section": "stats"}, "market-stats"),
    ):
        res = client.get(path, params=params)
        assert res.status_code == 403
        assert module_key in res.json()["detail"]
    # default modules remain reachable
    assert client.get("/api/mobile/market-macro", params={"section": "calendar"}).status_code == 200


@pytest.mark.unit
def test_existing_market_endpoints_require_module_entitlements():
    app = FastAPI()
    app.include_router(market_stats_router.router, prefix="/api")
    app.include_router(mi_insights.router, prefix="/api")
    app.include_router(intraday_router.router, prefix="/api/market-trend")
    app.include_router(market_router.router, prefix="/api")
    app.dependency_overrides[get_current_active_user] = lambda: {"id": "u1", "is_active": True}
    client = TestClient(app)

    assert client.get("/api/market-stats/overview").status_code == 403
    assert client.get("/api/market-insights/overview").status_code == 403
    assert client.get("/api/market-trend/intraday").status_code == 403
    res = client.get(
        "/api/market-spectrum-minute",
        params={"start_time": "202612250930", "end_time": "202612251500"},
    )
    assert res.status_code == 403
    assert "未开通" in res.json()["detail"]


@pytest.mark.unit
def test_session_snapshot_weekend_and_live_window(monkeypatch):
    monkeypatch.setattr(mobile, "_calendar_collection", lambda: None)
    weekend = mobile.build_session_snapshot(datetime(2026, 12, 26, 10, 0, tzinfo=SH))
    assert weekend["phase"] == "non_trading_day"
    assert weekend["is_live"] is False
    assert weekend["trade_date"] == "20261225"
    assert weekend["next_trade_date"] == "20261228"

    auction = mobile.build_session_snapshot(datetime(2026, 12, 28, 9, 20, tzinfo=SH))
    assert auction["phase"] == "auction"
    assert auction["is_live"] is True
    assert auction["trade_date"] == "20261228"

    closed = mobile.build_session_snapshot(datetime(2026, 12, 28, 16, 0, tzinfo=SH))
    assert closed["phase"] == "closed"
    assert closed["is_live"] is False


@pytest.mark.unit
def test_intraday_compact_payload_and_date_filter(monkeypatch):
    from tests.unit.test_market_intraday_router import (
        FakeCollection,
        _breadth_docs,
        _index_docs,
        _sector_docs,
    )

    monkeypatch.setattr(intraday_router, "_SECTOR_STRENGTH", FakeCollection(_sector_docs()))
    monkeypatch.setattr(intraday_router, "_MARKET_SPECTRUM", FakeCollection(_breadth_docs()))
    monkeypatch.setattr(intraday_router, "_INDEX_SNAPSHOTS", FakeCollection(_index_docs()))
    monkeypatch.setattr(intraday_router, "_CACHE", {})
    monkeypatch.setattr(intraday_router, "_DATES_CACHE", {})

    payload = intraday_router.get_compact_intraday("20261104")
    assert payload["compact"] is True
    assert payload["sectors"] == []
    assert payload["available_dates"] == []
    assert payload["as_of"] == "202611041002"
    assert len(payload["summary"]["top"]) <= 3
    assert len(payload["summary"]["bottom"]) <= 3
    assert set(payload["indices"][0]) == {"code", "name", "latest", "latest_pct_chg"}
    assert len(payload["breadth"]["times"]) <= 40
    assert len(payload["times"]) == len(payload["breadth"]["times"])
    assert payload["breadth"]["times"][-1] == "202611041002"

    # _pick_existing_dates skips dates absent from the collection.
    date_col = FakeCollection(
        [{"_id": "x", "trade_date": "20261104", "level": "L1"}]
    )
    monkeypatch.setattr(intraday_router, "_SECTOR_STRENGTH", date_col)
    picked = intraday_router._pick_existing_dates("L1", ["20261104", "20261103"])
    assert picked == ["20261104"]


@pytest.mark.unit
def test_spectrum_minute_compact_sampling_shape(monkeypatch):
    rows = []
    for i in range(60):
        hh, mm = divmod(570 + i, 60)
        rows.append(
            {
                "trade_date": f"20261225{hh:02d}{mm:02d}",
                "yang_spectrum": 0.1 + i * 0.001,
                "above_ma_count": 700 + i,
                "below_ma_count": 4800 - i,
                "total_stocks": 5584,
                "distribution": {"limit_up": 20 + i},
                "yin_spectrum": 0.9 - i * 0.001,
                "ma_period": 5,
                "granularity": "daily_realtime",
            }
        )
    monkeypatch.setattr(market_router, "fetch_spectrum_minute_rows", lambda *a, **k: rows)
    payload = market_router.fetch_spectrum_minute_compact(
        "202612250930", "202612251500", 5, max_points=10
    )
    assert payload["count"] == 60
    assert len(payload["data"]) <= 10
    assert set(payload["data"][0]) == {"time", "yang", "above", "below", "total"}
    assert payload["data"][-1]["time"] == "202612251029"
    assert payload["latest"]["time"] == "202612251029"
    assert payload["latest"]["distribution"]["limit_up"] == 79
    assert payload["latest"]["yang_spectrum"] == pytest.approx(0.159)


@pytest.mark.unit
def test_compact_event_strips_long_fields_and_clips_brief():
    doc = {
        "_id": "evt-1",
        "title": "美国 CPI",
        "importance": 5,
        "region": "us",
        "category": "macro_data",
        "event_time": datetime(2026, 12, 28, 1, 30),
        "status": "scheduled",
        "metric_code": "US_CPI",
        "metrics": {"forecast": "3.0", "previous": "3.1"},
        "symbol": None,
        "sources": [{"name": "bls", "url": "https://example.com"}],
        "related_news": [{"title": "long long news"}],
        "llm_brief": {"summary": "很长的简评" * 80, "extra": "ignored"},
        "llm_brief_post": {"text": "事后"},
    }
    out = me._compact_event(doc)
    assert "sources" not in out and "related_news" not in out
    assert "llm_brief" not in out and "llm_brief_post" not in out
    assert len(out["brief"]) <= 180
    assert out["brief"].startswith("很长的简评")
    assert out["event_time"].endswith("+00:00")
    assert out["metrics"] == {"forecast": "3.0", "previous": "3.1"}


@pytest.mark.unit
def test_ladder_lite_omits_per_stock_ai_analysis(monkeypatch):
    class _Cursor(list):
        def sort(self, key, direction=1):
            return _Cursor(sorted(self, key=lambda d: d.get(key) or "", reverse=direction == -1))

    class _Daily:
        def __init__(self, docs):
            self.docs = docs

        def find(self, query, projection=None):
            if query.get("status") == "broken":
                return _Cursor(d for d in self.docs if d.get("status") == "broken")
            return _Cursor(
                {k: v for k, v in d.items() if not projection or projection.get(k)}
                for d in self.docs
                if d.get("status") != "broken"
            )

    class _Ladder:
        def __init__(self, doc):
            self.doc = doc

        def find_one(self, query, sort=None):
            return self.doc if query.get("date") == self.doc.get("date") else None

    stocks = [
        {
            "symbol": "000001.SZ",
            "name": "甲",
            "streak": 4,
            "status": "limit_up",
            "primary_sector": "银行",
            "seal_amount": 1e8,
            "limit_up_time": "09:35",
            "open_count": 2,
            "analysis": "a" * 5000,
            "sectors": [{"name": "银行", "score": 1}],
            "turnover_ratio": 0.1,
        },
        {
            "symbol": "000002.SZ",
            "name": "乙",
            "streak": 1,
            "status": "broken",
            "primary_sector": "软件",
            "limit_up_time": "10:00",
            "updated_at": datetime(2026, 12, 25, 11, 0),
            "limit_reason": "炸板",
            "analysis": "b" * 5000,
            "sectors": [{"name": "软件", "score": 1}],
        },
    ]
    ladder = {
        "date": "20261225",
        "tiers": {},
        "indicators": {"sentiment_score": 60},
        "sector_ranking": [],
    }
    monkeypatch.setattr(
        ladder_service,
        "get_data_db",
        lambda: {"limit_up_ladder": _Ladder(ladder), "daily_limit_up": _Daily(stocks)},
    )
    lite = ladder_service.build_daily_ladder_payload("20261225", lite=True)
    lit_stock = lite["tiers"]["4+"][0]
    assert set(lit_stock) == {
        "symbol",
        "name",
        "streak",
        "sector",
        "seal_amount",
        "limit_up_time",
        "open_count",
    }
    assert "analysis" not in lite["broken_limit_ups"][0]
    assert "sectors" not in lite["broken_limit_ups"][0]
    assert lite["tier_counts"]["4+"] == 1

    full = ladder_service.build_daily_ladder_payload("20261225", lite=False)
    assert full["tiers"]["4+"][0]["analysis"] == "a" * 5000
    assert full["broken_limit_ups"][0]["analysis"] == "b" * 5000
