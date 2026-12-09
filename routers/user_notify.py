"""Per-user notification bindings (Feishu / email).

The binding is the source of truth for outbound notifications: the host-side
DSH watcher resolves ``username -> recipient`` here and never falls back to
the owner's account. App credentials stay in deployment config; this
collection only stores the non-secret recipient binding.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from auth import get_current_active_user, get_current_admin_user
from db import get_db_collections

user_router = APIRouter()
admin_router = APIRouter()

BEIJING_TZ = timezone(timedelta(hours=8))
SUPPORTED_CHANNELS = {"feishu", "email"}

# app_key -> non-secret metadata. Never put app_secret in the database.
NOTIFY_APPS = {
    "feishu": {
        "advisor": {
            "name": "量化助手",
            "app_id": "cli_aa672f2ca4615d00",
        }
    },
    "email": {
        "smtp": {
            "name": "邮件",
            "app_id": "",
        }
    },
}


def _load_app_registry() -> dict:
    """Allow deployment overrides without touching code.

    FEISHU_NOTIFY_APP_IDS='{"advisor":"cli_xxx"}'
    """
    registry = {channel: {key: dict(value) for key, value in apps.items()} for channel, apps in NOTIFY_APPS.items()}
    raw = os.getenv("FEISHU_NOTIFY_APP_IDS", "").strip()
    if not raw:
        return registry
    try:
        overrides = json.loads(raw)
    except Exception:
        return registry
    for key, app_id in overrides.items():
        if not isinstance(app_id, str) or not app_id.strip():
            continue
        registry.setdefault("feishu", {}).setdefault(key, {"name": key})["app_id"] = app_id.strip()
    return registry


APP_REGISTRY = _load_app_registry()
bindings_collection = get_db_collections()["user_notify_bindings"]

_OPEN_ID_RE = re.compile(r"^ou_[A-Za-z0-9_-]{8,80}$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_METHODS = {"manual", "dm", "email"}


class NotifyBindingUpsert(BaseModel):
    app_key: Optional[str] = None
    external_id: str
    union_id: Optional[str] = None
    method: Optional[str] = "manual"


def _object_id(value: str) -> ObjectId:
    try:
        return ObjectId(str(value))
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid user id") from None


def _app_meta(channel: str, app_key: str) -> dict:
    apps = APP_REGISTRY.get(channel, {})
    if app_key not in apps:
        raise HTTPException(status_code=400, detail=f"Unknown {channel} app: {app_key}")
    return apps[app_key]


def _mask_open_id(external_id: str) -> str:
    if len(external_id) <= 12:
        return external_id[:4] + "…"
    return external_id[:8] + "…" + external_id[-4:]


def _mask_email(external_id: str) -> str:
    local, _, domain = external_id.partition("@")
    if not domain:
        return external_id[:2] + "***"
    return f"{local[:2]}***@{domain}"


def _mask_external_id(channel: str, external_id: str) -> str:
    if channel == "email":
        return _mask_email(external_id)
    return _mask_open_id(external_id)


def _iso(value):
    if not isinstance(value, datetime):
        return value
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(BEIJING_TZ).isoformat()


def _serialize(doc: dict, mask: bool) -> dict:
    external_id = doc.get("external_id") or ""
    app = APP_REGISTRY.get(doc.get("channel"), {}).get(doc.get("app_key"), {})
    return {
        "channel": doc.get("channel"),
        "app_key": doc.get("app_key"),
        "app_name": app.get("name", doc.get("app_key")),
        "external_id": _mask_external_id(doc.get("channel"), external_id) if mask else external_id,
        "union_id": doc.get("union_id"),
        "status": doc.get("status", "active"),
        "method": doc.get("method"),
        "bound_at": _iso(doc.get("bound_at")),
        "updated_at": _iso(doc.get("updated_at")),
    }


@user_router.get("/notify-bindings")
def list_my_notify_bindings(current_user: dict = Depends(get_current_active_user)):
    """Current user's bindings; the open_id is masked."""
    user_id = _object_id(current_user.get("id"))
    docs = list(bindings_collection.find({"user_id": user_id}).sort("channel", 1))
    return {"success": True, "bindings": [_serialize(doc, mask=True) for doc in docs]}


@user_router.delete("/notify-bindings/{channel}/{app_key}")
def revoke_my_notify_binding(
    channel: str,
    app_key: str,
    current_user: dict = Depends(get_current_active_user),
):
    """Unbind one of the current user's own notification channels."""
    if channel not in SUPPORTED_CHANNELS:
        raise HTTPException(status_code=400, detail="Unsupported channel")
    _app_meta(channel, app_key)
    user_id = _object_id(current_user.get("id"))
    now = datetime.utcnow()
    result = bindings_collection.update_one(
        {"user_id": user_id, "channel": channel, "app_key": app_key},
        {
            "$set": {
                "status": "revoked",
                "updated_at": now,
                "revoked_at": now,
                "revoked_by": f"user:{current_user.get('username')}",
            }
        },
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Binding not found")
    return {"success": True, "message": "已解绑"}


@admin_router.get("/notify-apps")
def admin_list_notify_apps(admin_user: dict = Depends(get_current_admin_user)):
    """List the configured sending apps (no secrets)."""
    apps = {
        channel: [{"app_key": key, **value} for key, value in sorted(channel_apps.items())]
        for channel, channel_apps in APP_REGISTRY.items()
    }
    return {"success": True, "apps": apps}


@admin_router.get("/users/{user_id}/notify-bindings")
def admin_list_user_bindings(
    user_id: str,
    admin_user: dict = Depends(get_current_admin_user),
):
    """Admin view: full open_id for onboarding and troubleshooting."""
    oid = _object_id(user_id)
    docs = list(bindings_collection.find({"user_id": oid}).sort("channel", 1))
    return {"success": True, "bindings": [_serialize(doc, mask=False) for doc in docs]}


@admin_router.put("/users/{user_id}/notify-bindings/{channel}")
def admin_upsert_user_binding(
    user_id: str,
    channel: str,
    request: NotifyBindingUpsert,
    admin_user: dict = Depends(get_current_admin_user),
):
    """Admin onboarding: bind a verified open_id or email to a quant user."""
    if channel not in SUPPORTED_CHANNELS:
        raise HTTPException(status_code=400, detail="Unsupported channel")
    app_key = (request.app_key or ("advisor" if channel == "feishu" else "smtp")).strip()
    _app_meta(channel, app_key)
    external_id = (request.external_id or "").strip()
    if channel == "feishu":
        if not _OPEN_ID_RE.fullmatch(external_id):
            raise HTTPException(status_code=400, detail="external_id must be a Feishu open_id (ou_...)")
    elif channel == "email":
        external_id = external_id.lower()
        if not _EMAIL_RE.fullmatch(external_id):
            raise HTTPException(status_code=400, detail="external_id must be an email address")
    method = (request.method or "manual").strip().lower()
    if method not in _METHODS:
        raise HTTPException(status_code=400, detail="method must be manual, dm or email")

    oid = _object_id(user_id)
    user = get_db_collections()["users"].find_one({"_id": oid}, {"username": 1})
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    now = datetime.utcnow()
    bindings_collection.update_one(
        {"user_id": oid, "channel": channel, "app_key": app_key},
        {
            "$set": {
                "username": user.get("username"),
                "external_id": external_id,
                "union_id": (request.union_id or None),
                "status": "active",
                "method": method,
                "bound_at": now,
                "bound_by": f"admin:{admin_user.get('username')}",
                "updated_at": now,
                "revoked_at": None,
                "revoked_by": None,
            },
            "$setOnInsert": {
                "user_id": oid,
                "channel": channel,
                "app_key": app_key,
                "created_at": now,
            },
        },
        upsert=True,
    )
    doc = bindings_collection.find_one({"user_id": oid, "channel": channel, "app_key": app_key})
    return {"success": True, "binding": _serialize(doc, mask=False)}


@admin_router.delete("/users/{user_id}/notify-bindings/{channel}/{app_key}")
def admin_revoke_user_binding(
    user_id: str,
    channel: str,
    app_key: str,
    admin_user: dict = Depends(get_current_admin_user),
):
    """Admin revoke; the binding row stays for audit."""
    if channel not in SUPPORTED_CHANNELS:
        raise HTTPException(status_code=400, detail="Unsupported channel")
    _app_meta(channel, app_key)
    oid = _object_id(user_id)
    now = datetime.utcnow()
    result = bindings_collection.update_one(
        {"user_id": oid, "channel": channel, "app_key": app_key},
        {
            "$set": {
                "status": "revoked",
                "updated_at": now,
                "revoked_at": now,
                "revoked_by": f"admin:{admin_user.get('username')}",
            }
        },
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Binding not found")
    return {"success": True, "message": "已撤销"}
