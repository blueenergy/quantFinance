"""Web Push (VAPID) delivery for user notifications.

The in-app ``notifications`` collection stays the source of truth; Web Push is
an extra best-effort channel that mirrors a newly-created notification to the
user's subscribed devices. If VAPID keys are not configured, or a push fails,
the in-app notification is unaffected.

Environment:
    VAPID_PUBLIC_KEY   base64url uncompressed P-256 public key
    VAPID_PRIVATE_KEY  base64url raw P-256 private key
    VAPID_SUBJECT      mailto:... contact for the VAPID JWT
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional

logger = logging.getLogger(__name__)

BEIJING_TZ = timezone(timedelta(hours=8))

# Per-user push preferences stored alongside the existing notification settings.
PUSH_DEFAULTS: Dict[str, Any] = {
    "web_push_enabled": False,
    "push_signal_enabled": True,
    "push_system_enabled": True,
    "push_report_enabled": True,
    "push_other_enabled": True,
    "push_quiet_enabled": False,
    "push_quiet_start": "23:00",
    "push_quiet_end": "07:00",
}
PUSH_SETTING_FIELDS = set(PUSH_DEFAULTS)

# notification.type -> setting category
TYPE_CATEGORY = {
    "signal_generated": "signal",
    "trade_signal": "signal",
    "trade_execution": "signal",
    "national_team": "signal",
    "watchlist_mover": "signal",
    "portfolio_risk": "signal",
    "market_stress": "signal",
    "market_event": "signal",
    "worker_timeout": "system",
    "system_alert": "system",
    "user_registration": "system",
    "article_feedback": "system",
    "daily_report": "report",
    "theme_lag_validation": "report",
    "assistant_brief": "report",
}

# notification.type -> mobile tab opened by tapping the push notification.
TYPE_TAB = {
    "signal_generated": "watchlist",
    "trade_signal": "watchlist",
    "trade_execution": "portfolio",
    "watchlist_mover": "watchlist",
    "portfolio_risk": "portfolio",
    "market_stress": "market",
    "market_event": "market",
    "daily_report": "market",
    "theme_lag_validation": "market",
    "assistant_brief": "market",
    "national_team": "national-team",
}
VALID_TABS = {"market", "national-team", "watchlist", "portfolio", "assistant", "me"}

MAX_BODY_CHARS = 240


def get_vapid_config() -> Optional[Dict[str, str]]:
    """Return VAPID config, or None when push is not configured."""
    public_key = os.getenv("VAPID_PUBLIC_KEY", "").strip()
    private_key = os.getenv("VAPID_PRIVATE_KEY", "").strip()
    if not public_key or not private_key:
        return None
    subject = os.getenv("VAPID_SUBJECT", "").strip() or "mailto:admin@example.com"
    return {"public_key": public_key, "private_key": private_key, "subject": subject}


def is_push_configured() -> bool:
    return get_vapid_config() is not None


def category_for_type(notification_type: Any) -> str:
    return TYPE_CATEGORY.get(str(notification_type or ""), "other")


def _valid_tab(value: Any) -> Optional[str]:
    text = str(value or "").strip()
    return text if text in VALID_TABS else None


def build_push_payload(
    notification: Dict[str, Any],
    notification_id: Optional[str] = None,
    unread_count: Optional[int] = None,
) -> Dict[str, Any]:
    """Build the JSON payload consumed by the mobile service worker."""
    ntype = str(notification.get("type") or "")
    data = notification.get("data") if isinstance(notification.get("data"), dict) else {}
    tab = _valid_tab(data.get("tab")) or _valid_tab(TYPE_TAB.get(ntype))
    if tab and tab != "me":
        url = f"/m/?tab={tab}"
    else:
        url = "/m/?tab=me&view=notifications"
    if isinstance(data.get("url"), str) and data["url"].startswith("/m/"):
        url = data["url"]

    title = str(notification.get("title") or "悟空量化").strip() or "悟空量化"
    body = str(notification.get("message") or "").strip()
    if len(body) > MAX_BODY_CHARS:
        body = body[: MAX_BODY_CHARS - 1] + "…"
    payload: Dict[str, Any] = {
        "title": title,
        "body": body,
        "url": url,
        "type": ntype,
        "priority": str(notification.get("priority") or "medium"),
    }
    if notification_id:
        payload["notification_id"] = str(notification_id)
    if unread_count is not None:
        try:
            payload["unread"] = max(0, int(unread_count))
        except (TypeError, ValueError):
            pass
    return payload


def parse_hhmm(value: Any) -> Optional[int]:
    """Parse ``HH:MM`` into minutes since midnight; None when invalid."""
    text = str(value or "").strip()
    if not text or ":" not in text:
        return None
    parts = text.split(":")
    if len(parts) != 2:
        return None
    try:
        hour = int(parts[0])
        minute = int(parts[1])
    except (TypeError, ValueError):
        return None
    if hour < 0 or hour > 23 or minute < 0 or minute > 59:
        return None
    return hour * 60 + minute


def within_quiet_hours(settings: Dict[str, Any], now: Optional[datetime] = None) -> bool:
    if not settings.get("push_quiet_enabled"):
        return False
    start = parse_hhmm(settings.get("push_quiet_start"))
    end = parse_hhmm(settings.get("push_quiet_end"))
    if start is None or end is None or start == end:
        return False
    current = now or datetime.now(BEIJING_TZ)
    if current.tzinfo is None:
        current = current.replace(tzinfo=BEIJING_TZ)
    else:
        current = current.astimezone(BEIJING_TZ)
    minutes = current.hour * 60 + current.minute
    if start < end:
        return start <= minutes < end
    # Overnight window, e.g. 23:00 -> 07:00.
    return minutes >= start or minutes < end


def merged_settings(settings: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    merged = dict(PUSH_DEFAULTS)
    if settings:
        merged.update({k: v for k, v in settings.items() if k in PUSH_SETTING_FIELDS})
    return merged


def type_push_enabled(notification_type: Any, settings: Dict[str, Any]) -> bool:
    category = category_for_type(notification_type)
    return bool(merged_settings(settings).get(f"push_{category}_enabled", True))


def should_send_push(
    settings: Optional[Dict[str, Any]],
    notification: Dict[str, Any],
    now: Optional[datetime] = None,
) -> bool:
    merged = merged_settings(settings)
    if not merged.get("web_push_enabled", False):
        return False
    if not type_push_enabled(notification.get("type"), merged):
        return False
    # High-priority alerts bypass the quiet window.
    if str(notification.get("priority") or "").lower() != "high" and within_quiet_hours(merged, now):
        return False
    return True


def _call_webpush(
    subscription_info: Dict[str, Any],
    data: str,
    vapid_private_key: str,
    vapid_claims: Dict[str, str],
    timeout: int = 10,
    ttl: int = 86400,
):
    """Thin wrapper around pywebpush.webpush so tests can monkeypatch it."""
    from pywebpush import webpush

    return webpush(
        subscription_info=subscription_info,
        data=data,
        vapid_private_key=vapid_private_key,
        vapid_claims=vapid_claims,
        timeout=timeout,
        ttl=ttl,
    )


def _response_status(exc: Exception) -> Optional[int]:
    response = getattr(exc, "response", None)
    return getattr(response, "status_code", None)


def send_web_push(
    collections: Dict[str, Any],
    subscription: Dict[str, Any],
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    """Send one Web Push message and update the subscription health fields."""
    cfg = get_vapid_config()
    if not cfg:
        return {"ok": False, "status": None, "gone": False, "error": "not_configured"}

    endpoint = subscription.get("endpoint") or ""
    keys = subscription.get("keys") or {}
    sub_info = {
        "endpoint": endpoint,
        "keys": {"p256dh": keys.get("p256dh", ""), "auth": keys.get("auth", "")},
    }
    now = time.time()
    subs_coll = collections.get("push_subscriptions")
    try:
        _call_webpush(
            subscription_info=sub_info,
            data=json.dumps(payload, ensure_ascii=False),
            vapid_private_key=cfg["private_key"],
            vapid_claims={"sub": cfg["subject"]},
            timeout=10,
            ttl=86400,
        )
    except Exception as exc:  # WebPushException or network error
        status = _response_status(exc)
        gone = status in (404, 410)
        if subs_coll is not None:
            try:
                if gone and subscription.get("_id") is not None:
                    subs_coll.delete_one({"_id": subscription["_id"]})
                elif subscription.get("_id") is not None:
                    subs_coll.update_one(
                        {"_id": subscription["_id"]},
                        {
                            "$set": {
                                "last_failure_at": now,
                                "last_error": str(exc)[:300],
                            },
                            "$inc": {"failure_count": 1},
                        },
                    )
            except Exception:
                logger.exception("web_push: failed to update subscription health")
        if not gone:
            logger.warning("web_push: send failed status=%s endpoint=%s: %s", status, endpoint[:80], exc)
        return {"ok": False, "status": status, "gone": gone, "error": str(exc)[:300]}

    if subs_coll is not None and subscription.get("_id") is not None:
        try:
            subs_coll.update_one(
                {"_id": subscription["_id"]},
                {
                    "$set": {
                        "last_success_at": now,
                        "last_error": None,
                        "failure_count": 0,
                    }
                },
            )
        except Exception:
            logger.exception("web_push: failed to record delivery success")
    return {"ok": True, "status": 201, "gone": False, "error": None}


def _unread_count(collections: Dict[str, Any], uid: str) -> Optional[int]:
    """Unread notifications for the user, used for the PWA icon badge."""
    notifications_coll = collections.get("notifications")
    if notifications_coll is None:
        return None
    try:
        return int(notifications_coll.count_documents({"user_id": uid, "is_read": False}))
    except Exception:
        logger.exception("web_push: failed to count unread notifications")
        return None


def send_push_to_user(
    collections: Dict[str, Any],
    user_id: Any,
    notification: Dict[str, Any],
    *,
    notification_id: Optional[str] = None,
    ignore_settings: bool = False,
) -> Dict[str, Any]:
    """Deliver a notification to every subscribed device of one user."""
    if not is_push_configured():
        return {"sent": 0, "failed": 0, "gone": 0, "skipped": "not_configured"}

    uid = str(user_id)
    if not ignore_settings:
        settings_coll = collections.get("notification_settings")
        settings = None
        if settings_coll is not None:
            settings = settings_coll.find_one({"user_id": uid})
        if not should_send_push(settings, notification):
            if not merged_settings(settings).get("web_push_enabled", False):
                return {"sent": 0, "failed": 0, "gone": 0, "skipped": "disabled"}
            if not type_push_enabled(notification.get("type"), settings or {}):
                return {"sent": 0, "failed": 0, "gone": 0, "skipped": "type_disabled"}
            return {"sent": 0, "failed": 0, "gone": 0, "skipped": "quiet_hours"}

    subs_coll = collections.get("push_subscriptions")
    if subs_coll is None:
        return {"sent": 0, "failed": 0, "gone": 0, "skipped": "no_store"}

    subscriptions: List[Dict[str, Any]] = list(subs_coll.find({"user_id": uid}))
    payload = build_push_payload(
        notification,
        notification_id,
        unread_count=_unread_count(collections, uid),
    )
    sent = failed = gone = 0
    for sub in subscriptions:
        result = send_web_push(collections, sub, payload)
        if result["ok"]:
            sent += 1
        else:
            failed += 1
            if result.get("gone"):
                gone += 1
    return {"sent": sent, "failed": failed, "gone": gone, "skipped": None}


def dispatch_push_for_notification(
    collections: Dict[str, Any],
    notification: Dict[str, Any],
    notification_id: Optional[Any] = None,
) -> Dict[str, Any]:
    """Best-effort push fan-out for one newly inserted notification."""
    if not is_push_configured():
        return {"sent": 0, "failed": 0, "gone": 0, "skipped": "not_configured"}
    try:
        return send_push_to_user(
            collections,
            notification.get("user_id"),
            notification,
            notification_id=str(notification_id) if notification_id is not None else None,
        )
    except Exception:
        logger.exception("web_push: dispatch failed for user_id=%s", notification.get("user_id"))
        return {"sent": 0, "failed": 0, "gone": 0, "skipped": "error"}


def send_test_push(collections: Dict[str, Any], user_id: Any) -> Dict[str, Any]:
    """Send a test notification regardless of switches/quiet hours."""
    notification = {
        "type": "system_alert",
        "title": "测试通知",
        "message": "悟空量化移动端推送已连接，之后可在此收到交易与系统提醒。",
        "priority": "high",
        "data": {"url": "/m/?tab=me&view=notifications"},
    }
    return send_push_to_user(collections, user_id, notification, ignore_settings=True)
