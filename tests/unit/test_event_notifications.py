"""Unit tests for services.event_notifications and scheduler wiring."""

from datetime import datetime

import mongomock
import pytest
from bson import ObjectId

from services import event_notifications as en


@pytest.fixture
def pushes(monkeypatch):
    calls = []

    def fake_dispatch(collections, notification, notification_id=None):
        calls.append((notification, notification_id))
        return {"sent": 0, "failed": 0, "gone": 0, "skipped": "test"}

    monkeypatch.setattr(en, "dispatch_push_for_notification", fake_dispatch)
    return calls


def _db():
    db = mongomock.MongoClient()["finance_test"]
    return {
        "users": db["users"],
        "user_watchlists": db["user_watchlists"],
        "notifications": db["notifications"],
        "notification_settings": db["notification_settings"],
        "push_subscriptions": db["push_subscriptions"],
        "trader_positions": db["trader_positions"],
    }


def _user(coll, username, *, entitlements=None, is_active=True, last_login=None):
    doc = {
        "username": username,
        "is_active": is_active,
        "is_admin": False,
        "entitlements": entitlements or [],
    }
    if last_login is not None:
        doc["last_login"] = last_login
    result = coll.insert_one(doc)
    doc["_id"] = result.inserted_id
    return doc


def _user_matches(doc, query):
    for key, value in query.items():
        actual = doc.get(key)
        if isinstance(value, dict) and "$in" in value:
            if actual not in value["$in"]:
                return False
        elif actual != value:
            return False
    return True


# ── generic ─────────────────────────────────────────────────────────────
def test_notify_user_inserts_pushes_and_dedupes(pushes):
    collections = _db()
    uid = "u1"
    first = en.notify_user(
        collections,
        uid,
        "system_alert",
        "标题",
        "内容",
        data={"tab": "me"},
        priority="high",
        dedupe_key="k1",
    )
    second = en.notify_user(
        collections,
        uid,
        "system_alert",
        "标题2",
        "内容2",
        dedupe_key="k1",
    )

    assert first is not None
    assert second == first
    assert collections["notifications"].count_documents({}) == 1
    doc = collections["notifications"].find_one({})
    assert doc["user_id"] == uid
    assert doc["type"] == "system_alert"
    assert doc["priority"] == "high"
    assert len(pushes) == 1
    assert pushes[0][1] == first


# ── national team ───────────────────────────────────────────────────────
def _snapshot(level="suspect", as_of="1030", trade_date="20261225"):
    return {
        "trade_date": trade_date,
        "as_of": as_of,
        "level": level,
        "breadth": {"ratio2": 3, "ratio25": 2},
        "pool": {"ratio": 1.4},
        "tail": {"ratio": 1.8},
        "share": {"direction_label": "净申购"},
    }


def test_national_team_notifies_only_entitled_active_users(pushes):
    collections = _db()
    _user(collections["users"], "entitled", entitlements=["national-team"])
    _user(collections["users"], "plain")
    _user(
        collections["users"],
        "inactive",
        entitlements=["national-team"],
        is_active=False,
    )

    result = en.notify_national_team_signal(collections, _snapshot(), close=False)

    assert result == {"users": 1, "notified": 1}
    docs = list(collections["notifications"].find({}))
    assert len(docs) == 1
    doc = docs[0]
    assert doc["type"] == "national_team"
    assert doc["data"]["tab"] == "national-team"
    assert "净申购" in doc["title"]
    assert "1.40x" in doc["message"]
    assert len(pushes) == 1

    # Replaying the same upgrade is deduped.
    again = en.notify_national_team_signal(collections, _snapshot(as_of="1035"))
    assert again["notified"] == 1
    assert collections["notifications"].count_documents({}) == 1


def test_national_team_close_alert_has_high_priority_at_high_level():
    title, message, level = en.build_national_team_notification(
        _snapshot(level="high", as_of="1500"), close=True
    )
    assert "收盘确认" in title
    assert "高置信" in title
    assert level == "high"
    assert "15:00" in message


# ── watchlist movers ────────────────────────────────────────────────────
def _watchlist_env():
    collections = _db()
    user = _user(collections["users"], "owner")
    collections["user_watchlists"].insert_one(
        {"user_id": str(user["_id"]), "symbols": ["600114", "000725.SZ"]}
    )
    realtime = mongomock.MongoClient()["realtime_test"]
    data = mongomock.MongoClient()["data_test"]
    data["stock_info"].insert_one({"symbol": "600114.SH", "name": "上海机电"})
    data["stock_info"].insert_one({"symbol": "000725.SZ", "name": "京东方A"})
    state = mongomock.MongoClient()["finance_test"]["watchlist_alert_state"]
    return collections, data, realtime, state, str(user["_id"])


def test_watchlist_scan_alerts_on_five_percent_escalates_and_dedupes(pushes):
    collections, data, realtime, state, uid = _watchlist_env()
    now = datetime(2026, 12, 25, 10, 0)
    realtime["volume_price_realtime_latest"].insert_one(
        {
            "symbol": "600114.SH",
            "trade_date": "20261225",
            "snapshot_time": "202612251000",
            "pct_chg": 5.2,
        }
    )
    realtime["volume_price_realtime_latest"].insert_one(
        {
            "symbol": "000725.SZ",
            "trade_date": "20261225",
            "snapshot_time": "202612251000",
            "pct_chg": 1.0,
        }
    )

    first = en.scan_watchlist_movers(collections, data, realtime, state, now=now)
    assert first["notified"] == 1
    docs = list(collections["notifications"].find({}))
    assert len(docs) == 1
    doc = docs[0]
    assert doc["user_id"] == uid
    assert doc["type"] == "watchlist_mover"
    assert "上海机电 +5.20%" in doc["title"]
    assert doc["data"]["tab"] == "watchlist"

    # Same move on the next tick is not repeated.
    second = en.scan_watchlist_movers(collections, data, realtime, state, now=now)
    assert second["notified"] == 0
    assert collections["notifications"].count_documents({}) == 1

    # Escalation by 2.5pp alerts again.
    realtime["volume_price_realtime_latest"].update_one(
        {"symbol": "600114.SH"}, {"$set": {"pct_chg": 7.8}}
    )
    third = en.scan_watchlist_movers(collections, data, realtime, state, now=now)
    assert third["notified"] == 1
    assert collections["notifications"].count_documents({}) == 2


def test_watchlist_scan_skips_stale_docs_and_disabled_settings(pushes):
    collections, data, realtime, state, uid = _watchlist_env()
    now = datetime(2026, 12, 25, 10, 0)
    realtime["volume_price_realtime_latest"].insert_one(
        {
            "symbol": "600114.SH",
            "trade_date": "20261225",
            "snapshot_time": "202612250930",
            "pct_chg": 6.0,
        }
    )
    result = en.scan_watchlist_movers(collections, data, realtime, state, now=now)
    assert result["notified"] == 0

    realtime["volume_price_realtime_latest"].update_one(
        {"symbol": "600114.SH"}, {"$set": {"snapshot_time": "202612251000"}}
    )
    collections["notification_settings"].insert_one(
        {"user_id": uid, "signal_notification_enabled": False}
    )
    result = en.scan_watchlist_movers(collections, data, realtime, state, now=now)
    assert result["notified"] == 0


def test_watchlist_scan_skips_outside_session(pushes):
    collections, data, realtime, state, _ = _watchlist_env()
    result = en.scan_watchlist_movers(
        collections, data, realtime, state, now=datetime(2026, 12, 25, 12, 0)
    )
    assert result["skipped"] == "outside_session"


# ── portfolio risk ──────────────────────────────────────────────────────
def _portfolio_env():
    collections = _db()
    user = _user(collections["users"], "owner", entitlements=["securities"])
    state = mongomock.MongoClient()["finance_test"]["portfolio_risk_alert_state"]
    return collections, state, str(user["_id"])


def _position(uid, symbol, pct, mv=100000.0, ts=0.0):
    return {
        "user_id": uid,
        "symbol": symbol,
        "market_value": mv,
        "unrealized_pnl": round(mv * pct / 100.0, 2),
        "unrealized_pnl_pct": pct,
        "updated_at": ts,
    }


def test_portfolio_risk_baselines_then_alerts_on_bucket_crossing(pushes):
    collections, state, uid = _portfolio_env()
    now = datetime(2026, 12, 25, 10, 5)
    ts = now.timestamp()
    collections["trader_positions"].insert_one(_position(uid, "600048.SH", -8.0, ts=ts))

    # First sight is silent baseline.
    first = en.scan_portfolio_risks(collections, state, now=now)
    assert first["notified"] == 0
    assert collections["notifications"].count_documents({}) == 0

    # Crossing -10% alerts once.
    collections["trader_positions"].update_one(
        {"symbol": "600048.SH"},
        {"$set": {"unrealized_pnl_pct": -12.0, "unrealized_pnl": -13636.36}},
    )
    second = en.scan_portfolio_risks(collections, state, now=now)
    assert second["notified"] == 1
    doc = collections["notifications"].find_one({})
    assert doc["type"] == "portfolio_risk"
    assert "600048.SH" in doc["title"]
    assert "-12.0%" in doc["title"]
    assert doc["data"]["tab"] == "portfolio"
    assert len(pushes) == 1

    # Same bucket is deduped.
    third = en.scan_portfolio_risks(collections, state, now=now)
    assert third["notified"] == 0

    # Crossing -20% alerts again, now high priority.
    collections["trader_positions"].update_one(
        {"symbol": "600048.SH"},
        {"$set": {"unrealized_pnl_pct": -21.0, "unrealized_pnl": -26582.28}},
    )
    fourth = en.scan_portfolio_risks(collections, state, now=now)
    assert fourth["notified"] == 1
    docs = list(collections["notifications"].find({}).sort("created_at", 1))
    assert docs[-1]["priority"] == "high"


def test_portfolio_risk_skips_unentitled_stale_and_outside_session(pushes):
    collections, state, uid = _portfolio_env()
    now = datetime(2026, 12, 25, 10, 5)
    collections["trader_positions"].insert_one(
        _position(uid, "600048.SH", -8.0, ts=now.timestamp() - 3600)
    )
    assert en.scan_portfolio_risks(collections, state, now=now)["notified"] == 0

    # Fresh position, but user loses securities entitlement.
    collections["trader_positions"].update_one(
        {"symbol": "600048.SH"}, {"$set": {"updated_at": now.timestamp()}}
    )
    collections["users"].update_one(
        {"_id": ObjectId(uid)}, {"$set": {"entitlements": []}}
    )
    assert en.scan_portfolio_risks(collections, state, now=now)["notified"] == 0

    # Outside trading session.
    assert (
        en.scan_portfolio_risks(collections, state, now=datetime(2026, 12, 25, 12, 0))[
            "skipped"
        ]
        == "outside_session"
    )


# ── daily report ────────────────────────────────────────────────────────
def _daily_env():
    collections = _db()
    now_utc = datetime.utcnow()
    owner = _user(collections["users"], "owner", last_login=now_utc)
    disabled = _user(collections["users"], "disabled", last_login=now_utc)
    later = _user(collections["users"], "later", last_login=now_utc)
    old = _user(
        collections["users"],
        "old",
        last_login=datetime(2026, 1, 1),
    )
    collections["notification_settings"].insert_one(
        {"user_id": str(disabled["_id"]), "daily_report_enabled": False}
    )
    collections["notification_settings"].insert_one(
        {"user_id": str(later["_id"]), "daily_report_time": "18:00"}
    )
    analyzer = mongomock.MongoClient()["analyzer_test"]
    analyzer["market_analysis_cache"].insert_one(
        {
            "analysis_date": "2026-12-25",
            "time_slot": "1630",
            "created_at": datetime(2026, 12, 25, 16, 30),
            "analysis_result": {
                "summary": "市场呈现结构性调整，金融与红利抗跌。",
                "mood": "谨慎观望",
                "riskLevel": "medium",
            },
        }
    )
    data = mongomock.MongoClient()["data_test"]
    data["market_regime_reports"].insert_one(
        {
            "scan_date": "20261225",
            "composite_alert": "low",
            "signals": {"mcl": {"mcl": -40.0}},
        }
    )
    state = mongomock.MongoClient()["finance_test"]["daily_report_push_state"]
    return collections, data, analyzer, state, owner, disabled, later, old


def test_daily_report_respects_schedule_enabled_and_recency(pushes):
    collections, data, analyzer, state, owner, disabled, later, old = _daily_env()
    now = datetime(2026, 12, 25, 17, 0)

    result = en.send_daily_reports(collections, data, analyzer, state, now=now)

    assert result["sent"] == 1
    docs = list(collections["notifications"].find({}))
    assert len(docs) == 1
    doc = docs[0]
    assert doc["user_id"] == str(owner["_id"])
    assert doc["type"] == "daily_report"
    assert doc["data"]["tab"] == "market"
    assert "谨慎观望" in doc["message"]
    assert "市场温度 低" in doc["message"]
    assert "结构性调整" in doc["message"]
    assert len(pushes) == 1

    # Second tick the same day is deduped by state.
    again = en.send_daily_reports(collections, data, analyzer, state, now=now)
    assert again["sent"] == 0
    assert collections["notifications"].count_documents({}) == 1


def test_daily_report_catches_up_within_window_and_skips_when_missing():
    collections, data, analyzer, state, owner, *_ = _daily_env()
    now = datetime(2026, 12, 25, 17, 0)

    # Missing close report before 16:45 -> skip.
    analyzer["market_analysis_cache"].delete_many({})
    result = en.send_daily_reports(collections, data, analyzer, state, now=now)
    assert result["skipped"] == "no_report"

    analyzer["market_analysis_cache"].insert_one(
        {
            "analysis_date": "2026-12-25",
            "time_slot": "1630",
            "created_at": datetime(2026, 12, 25, 16, 30),
            "analysis_result": {"summary": "收盘复盘", "mood": "中性", "riskLevel": "low"},
        }
    )
    # 20:05 is more than 2h after both the default 17:00 slot and the later
    # user's 18:00 slot.
    assert en.send_daily_reports(
        collections, data, analyzer, state, now=datetime(2026, 12, 25, 20, 5)
    )["sent"] == 0
    # 18:30 catches up both users (17:00 window 17-19, 18:00 window 18-20).
    assert en.send_daily_reports(
        collections, data, analyzer, state, now=datetime(2026, 12, 25, 18, 30)
    )["sent"] == 2


# ── scheduler wiring ────────────────────────────────────────────────────
def test_scheduler_registers_event_notification_jobs():
    import scheduler

    for job_id in (
        "watchlist_mover_alert",
        "portfolio_risk_alert",
        "daily_report_push",
    ):
        assert job_id in scheduler.TASK_MAP
        assert job_id in scheduler.DEFAULT_SCHEDULES
        assert scheduler.DEFAULT_SCHEDULES[job_id]["is_active"] is True
