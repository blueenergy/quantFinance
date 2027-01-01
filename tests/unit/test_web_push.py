"""Web Push config, subscription endpoints, delivery and preference gates."""

from datetime import datetime

import mongomock
import pytest
from bson import ObjectId
from fastapi import FastAPI
from fastapi.testclient import TestClient

from auth import get_current_active_user
from routers import notification, push
from services import web_push

USER_ID = "user-1"
VAPID_ENV = {
    "VAPID_PUBLIC_KEY": "BExamplePublicKey",
    "VAPID_PRIVATE_KEY": "ExamplePrivateKey",
    "VAPID_SUBJECT": "mailto:test@example.com",
}


@pytest.fixture
def fake_collections():
    client = mongomock.MongoClient()
    db = client["finance_test"]
    return {
        "notifications": db["notifications"],
        "notification_settings": db["notification_settings"],
        "push_subscriptions": db["push_subscriptions"],
    }


def _subscribe(collections, endpoint="https://push.example.com/a", uid=USER_ID):
    doc = {
        "user_id": uid,
        "endpoint": endpoint,
        "keys": {"p256dh": "p" * 32, "auth": "a" * 16},
        "created_at": 1.0,
        "updated_at": 1.0,
    }
    result = collections["push_subscriptions"].insert_one(doc)
    doc["_id"] = result.inserted_id
    return doc


def _enable_push(collections, **extra):
    settings = {"user_id": USER_ID, "web_push_enabled": True, **extra}
    collections["notification_settings"].update_one(
        {"user_id": USER_ID}, {"$set": settings}, upsert=True
    )


def _client(monkeypatch, collections, user=None):
    monkeypatch.setattr(push, "get_db_collections", lambda: collections)
    monkeypatch.setattr(notification, "get_db_collections", lambda: collections)
    app = FastAPI()
    app.include_router(push.router, prefix="/api")
    app.include_router(notification.router, prefix="/api")
    app.dependency_overrides[get_current_active_user] = lambda: user or {
        "id": USER_ID,
        "username": "tester",
        "email": "t@example.com",
    }
    return TestClient(app)


@pytest.fixture(autouse=True)
def _clear_vapid(monkeypatch):
    for key in ("VAPID_PUBLIC_KEY", "VAPID_PRIVATE_KEY", "VAPID_SUBJECT"):
        monkeypatch.delenv(key, raising=False)


# ── pure helpers ────────────────────────────────────────────────────────


def test_build_payload_maps_type_to_tab_and_truncates():
    payload = web_push.build_push_payload(
        {
            "type": "signal_generated",
            "title": "新信号",
            "message": "x" * 500,
            "data": {},
        },
        notification_id="abc",
    )
    assert payload["title"] == "新信号"
    assert payload["url"] == "/m/?tab=watchlist"
    assert payload["notification_id"] == "abc"
    assert len(payload["body"]) == web_push.MAX_BODY_CHARS


def test_build_payload_includes_unread_count_for_badge():
    payload = web_push.build_push_payload(
        {"type": "system_alert", "title": "t", "message": "m"},
        unread_count=7,
    )
    assert payload["unread"] == 7
    assert "unread" not in web_push.build_push_payload({"type": "system_alert"})
    assert web_push.build_push_payload({"type": "x"}, unread_count=-3)["unread"] == 0


def test_dispatch_sends_current_unread_count(monkeypatch, fake_collections):
    for key, value in VAPID_ENV.items():
        monkeypatch.setenv(key, value)
    _enable_push(fake_collections)
    _subscribe(fake_collections)
    fake_collections["notifications"].insert_many(
        [
            {"user_id": USER_ID, "is_read": False, "type": "signal_generated"},
            {"user_id": USER_ID, "is_read": False, "type": "signal_generated"},
            {"user_id": USER_ID, "is_read": True, "type": "signal_generated"},
            {"user_id": "other", "is_read": False, "type": "signal_generated"},
        ]
    )
    calls = []
    monkeypatch.setattr(web_push, "_call_webpush", lambda **kwargs: calls.append(kwargs))

    web_push.dispatch_push_for_notification(
        fake_collections,
        {"user_id": USER_ID, "type": "signal_generated", "title": "t", "message": "m"},
        notification_id="nid",
    )

    assert '"unread": 2' in calls[0]["data"]


def test_event_notification_types_map_to_categories_and_tabs():
    assert web_push.category_for_type("national_team") == "signal"
    assert web_push.category_for_type("watchlist_mover") == "signal"
    assert web_push.category_for_type("portfolio_risk") == "signal"
    assert web_push.build_push_payload({"type": "national_team"})["url"] == "/m/?tab=national-team"
    assert web_push.build_push_payload({"type": "watchlist_mover"})["url"] == "/m/?tab=watchlist"
    assert web_push.build_push_payload({"type": "portfolio_risk"})["url"] == "/m/?tab=portfolio"
    assert web_push.category_for_type("market_stress") == "signal"
    assert web_push.category_for_type("market_event") == "signal"
    assert web_push.build_push_payload({"type": "market_stress"})["url"] == "/m/?tab=market"
    assert web_push.build_push_payload({"type": "market_event"})["url"] == "/m/?tab=market"


def test_build_payload_unknown_type_opens_notification_center():
    payload = web_push.build_push_payload({"type": "system_alert", "title": "告警", "message": "m"})
    assert payload["url"] == "/m/?tab=me&view=notifications"
    explicit = web_push.build_push_payload(
        {"type": "system_alert", "title": "t", "message": "m", "data": {"tab": "portfolio"}}
    )
    assert explicit["url"] == "/m/?tab=portfolio"
    bad_url = web_push.build_push_payload(
        {"type": "x", "data": {"url": "https://evil.example/"}}
    )
    assert bad_url["url"].startswith("/m/")


def test_quiet_hours_handles_overnight_and_daytime():
    settings = {
        "push_quiet_enabled": True,
        "push_quiet_start": "23:00",
        "push_quiet_end": "07:00",
    }
    assert web_push.within_quiet_hours(settings, datetime(2026, 12, 25, 23, 30)) is True
    assert web_push.within_quiet_hours(settings, datetime(2026, 12, 25, 2, 0)) is True
    assert web_push.within_quiet_hours(settings, datetime(2026, 12, 25, 12, 0)) is False
    day = {
        "push_quiet_enabled": True,
        "push_quiet_start": "12:00",
        "push_quiet_end": "14:00",
    }
    assert web_push.within_quiet_hours(day, datetime(2026, 12, 25, 13, 0)) is True
    assert web_push.within_quiet_hours(day, datetime(2026, 12, 25, 14, 0)) is False
    assert web_push.within_quiet_hours({**day, "push_quiet_enabled": False}) is False


def test_should_send_push_master_category_and_high_priority():
    assert web_push.should_send_push({}, {"type": "signal_generated"}) is False
    enabled = {"web_push_enabled": True}
    assert web_push.should_send_push(enabled, {"type": "signal_generated"}) is True
    assert (
        web_push.should_send_push(
            {**enabled, "push_signal_enabled": False}, {"type": "signal_generated"}
        )
        is False
    )
    quiet = {
        **enabled,
        "push_quiet_enabled": True,
        "push_quiet_start": "23:00",
        "push_quiet_end": "07:00",
    }
    midnight = datetime(2026, 12, 25, 2, 0)
    assert web_push.should_send_push(quiet, {"type": "system_alert"}, midnight) is False
    assert (
        web_push.should_send_push(
            quiet, {"type": "system_alert", "priority": "high"}, midnight
        )
        is True
    )


def test_parse_hhmm_rejects_bad_values():
    assert web_push.parse_hhmm("23:05") == 23 * 60 + 5
    assert web_push.parse_hhmm("24:00") is None
    assert web_push.parse_hhmm("7") is None
    assert web_push.parse_hhmm("") is None


# ── delivery ────────────────────────────────────────────────────────────


def test_dispatch_sends_to_all_subscriptions(monkeypatch, fake_collections):
    for key, value in VAPID_ENV.items():
        monkeypatch.setenv(key, value)
    _enable_push(fake_collections)
    _subscribe(fake_collections, "https://push.example.com/a")
    _subscribe(fake_collections, "https://push.example.com/b")

    calls = []

    def fake_call(**kwargs):
        calls.append(kwargs)
        return {"status": 201}

    monkeypatch.setattr(web_push, "_call_webpush", fake_call)

    result = web_push.dispatch_push_for_notification(
        fake_collections,
        {
            "user_id": USER_ID,
            "type": "signal_generated",
            "title": "新信号",
            "message": "买入 510300",
            "priority": "medium",
            "data": {},
        },
        notification_id="nid-1",
    )

    assert result == {"sent": 2, "failed": 0, "gone": 0, "skipped": None}
    assert len(calls) == 2
    assert calls[0]["vapid_private_key"] == VAPID_ENV["VAPID_PRIVATE_KEY"]
    assert calls[0]["vapid_claims"] == {"sub": VAPID_ENV["VAPID_SUBJECT"]}
    assert '"title": "新信号"' in calls[0]["data"]
    assert '"notification_id": "nid-1"' in calls[0]["data"]
    refreshed = list(fake_collections["push_subscriptions"].find({"user_id": USER_ID}))
    assert all(sub["failure_count"] == 0 and sub["last_success_at"] for sub in refreshed)


def test_dispatch_respects_master_switch(monkeypatch, fake_collections):
    for key, value in VAPID_ENV.items():
        monkeypatch.setenv(key, value)
    _subscribe(fake_collections)
    called = []
    monkeypatch.setattr(web_push, "_call_webpush", lambda **kwargs: called.append(kwargs))

    result = web_push.dispatch_push_for_notification(
        fake_collections,
        {"user_id": USER_ID, "type": "signal_generated", "title": "t", "message": "m"},
    )

    assert result["skipped"] == "disabled"
    assert called == []


def test_dispatch_respects_type_toggle_and_quiet_hours(monkeypatch, fake_collections):
    for key, value in VAPID_ENV.items():
        monkeypatch.setenv(key, value)
    _enable_push(fake_collections, push_signal_enabled=False)
    _subscribe(fake_collections)
    monkeypatch.setattr(web_push, "datetime", _FixedDateTimeModule)
    called = []
    monkeypatch.setattr(web_push, "_call_webpush", lambda **kwargs: called.append(kwargs))

    result = web_push.dispatch_push_for_notification(
        fake_collections,
        {"user_id": USER_ID, "type": "signal_generated", "title": "t", "message": "m"},
    )
    assert result["skipped"] == "type_disabled"

    _enable_push(
        fake_collections,
        push_signal_enabled=True,
        push_quiet_enabled=True,
        push_quiet_start="11:00",
        push_quiet_end="13:00",
    )
    result = web_push.dispatch_push_for_notification(
        fake_collections,
        {"user_id": USER_ID, "type": "signal_generated", "title": "t", "message": "m"},
    )
    assert result["skipped"] == "quiet_hours"
    assert called == []

    result = web_push.dispatch_push_for_notification(
        fake_collections,
        {
            "user_id": USER_ID,
            "type": "signal_generated",
            "title": "高优先级",
            "message": "m",
            "priority": "high",
        },
    )
    assert result["sent"] == 1
    assert len(called) == 1


class _FixedDateTimeModule:
    @staticmethod
    def now(tz=None):
        return datetime(2026, 12, 25, 12, 0, tzinfo=tz or web_push.BEIJING_TZ)


def test_gone_subscription_is_removed(monkeypatch, fake_collections):
    for key, value in VAPID_ENV.items():
        monkeypatch.setenv(key, value)
    _enable_push(fake_collections)
    _subscribe(fake_collections, "https://push.example.com/gone")

    class _Resp:
        status_code = 410

    class _Gone(Exception):
        response = _Resp()

    def fake_call(**kwargs):
        raise _Gone("gone")

    monkeypatch.setattr(web_push, "_call_webpush", fake_call)
    result = web_push.dispatch_push_for_notification(
        fake_collections,
        {"user_id": USER_ID, "type": "system_alert", "title": "t", "message": "m"},
    )

    assert result["failed"] == 1
    assert result["gone"] == 1
    assert fake_collections["push_subscriptions"].count_documents({}) == 0


# ── router ──────────────────────────────────────────────────────────────


def test_push_config_reports_unconfigured(monkeypatch, fake_collections):
    client = _client(monkeypatch, fake_collections)
    res = client.get("/api/push/config")
    assert res.status_code == 200
    assert res.json()["data"] == {
        "available": False,
        "public_key": None,
        "subscription_count": 0,
    }

    monkeypatch.setenv("VAPID_PUBLIC_KEY", "pub")
    monkeypatch.setenv("VAPID_PRIVATE_KEY", "priv")
    res = client.get("/api/push/config")
    assert res.json()["data"]["available"] is True
    assert res.json()["data"]["public_key"] == "pub"


def test_subscribe_upsert_and_unsubscribe(monkeypatch, fake_collections):
    client = _client(monkeypatch, fake_collections)
    payload = {
        "endpoint": "https://push.example.com/device-1",
        "keys": {"p256dh": "p" * 32, "auth": "a" * 16},
    }
    res = client.post("/api/push/subscriptions", json=payload)
    assert res.status_code == 200
    assert fake_collections["push_subscriptions"].count_documents({}) == 1

    # Same endpoint again updates keys/user instead of duplicating.
    payload["keys"]["p256dh"] = "q" * 32
    res = client.post("/api/push/subscriptions", json=payload)
    assert res.status_code == 200
    stored = list(fake_collections["push_subscriptions"].find({}))
    assert len(stored) == 1
    assert stored[0]["keys"]["p256dh"] == "q" * 32
    assert stored[0]["user_agent"] == "testclient"

    res = client.post(
        "/api/push/unsubscribe", json={"endpoint": "https://push.example.com/device-1"}
    )
    assert res.status_code == 200
    assert res.json()["data"]["removed"] == 1
    assert fake_collections["push_subscriptions"].count_documents({}) == 0


def test_subscribe_rejects_non_https_endpoint(monkeypatch, fake_collections):
    client = _client(monkeypatch, fake_collections)
    res = client.post(
        "/api/push/subscriptions",
        json={
            "endpoint": "http://example.com/device-1",
            "keys": {"p256dh": "p" * 32, "auth": "a" * 16},
        },
    )
    assert res.status_code == 400


def test_push_test_endpoint(monkeypatch, fake_collections):
    for key, value in VAPID_ENV.items():
        monkeypatch.setenv(key, value)
    client = _client(monkeypatch, fake_collections)

    res = client.post("/api/push/test")
    assert res.status_code == 400
    assert "尚未订阅" in res.json()["detail"]

    _subscribe(fake_collections)
    monkeypatch.setattr(web_push, "_call_webpush", lambda **kwargs: {"status": 201})
    res = client.post("/api/push/test")
    assert res.status_code == 200
    assert res.json()["data"]["sent"] == 1


def test_notification_settings_include_push_fields_and_validate_quiet(
    monkeypatch, fake_collections
):
    client = _client(monkeypatch, fake_collections)
    res = client.get("/api/notifications/settings")
    data = res.json()["data"]
    assert data["web_push_enabled"] is False
    assert data["push_signal_enabled"] is True
    assert data["push_quiet_start"] == "23:00"

    res = client.put(
        "/api/notifications/settings",
        json={
            "web_push_enabled": True,
            "push_signal_enabled": False,
            "push_quiet_enabled": True,
            "push_quiet_start": "22:30",
            "push_quiet_end": "06:30",
            "unknown_field": "ignored",
        },
    )
    assert res.status_code == 200
    res = client.get("/api/notifications/settings")
    data = res.json()["data"]
    assert data["web_push_enabled"] is True
    assert data["push_signal_enabled"] is False
    assert data["push_quiet_start"] == "22:30"
    assert "unknown_field" not in data

    res = client.put("/api/notifications/settings", json={"push_quiet_start": "25:00"})
    assert res.status_code == 400


def test_create_notification_dispatches_push(monkeypatch, fake_collections):
    for key, value in VAPID_ENV.items():
        monkeypatch.setenv(key, value)
    _enable_push(fake_collections)
    _subscribe(fake_collections)
    calls = []
    monkeypatch.setattr(web_push, "_call_webpush", lambda **kwargs: calls.append(kwargs))
    client = _client(monkeypatch, fake_collections)

    res = client.post(
        "/api/notifications/create",
        json={
            "type": "signal_generated",
            "title": "新信号",
            "message": "买入 510300",
            "priority": "medium",
        },
    )
    assert res.status_code == 200
    assert fake_collections["notifications"].count_documents({}) == 1
    assert len(calls) == 1
    assert '"title": "新信号"' in calls[0]["data"]
    assert '"url": "/m/?tab=watchlist"' in calls[0]["data"]


def test_notification_read_and_delete_accept_object_id_strings(
    monkeypatch, fake_collections
):
    client = _client(monkeypatch, fake_collections)
    inserted = fake_collections["notifications"].insert_one(
        {
            "user_id": USER_ID,
            "type": "system_alert",
            "title": "t",
            "message": "m",
            "is_read": False,
            "created_at": 1.0,
        }
    )
    nid = str(inserted.inserted_id)
    res = client.post(f"/api/notifications/{nid}/read")
    assert res.status_code == 200
    assert fake_collections["notifications"].find_one({"_id": inserted.inserted_id})["is_read"] is True

    res = client.delete(f"/api/notifications/{nid}")
    assert res.status_code == 200
    assert fake_collections["notifications"].count_documents({}) == 0

    res = client.post("/api/notifications/not-an-id/read")
    assert res.status_code == 404
