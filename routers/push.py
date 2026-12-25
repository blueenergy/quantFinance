"""Web Push subscription endpoints for the mobile PWA."""

from __future__ import annotations

import time
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from auth import get_current_active_user
from db import get_db_collections
from services.web_push import (
    get_vapid_config,
    send_test_push,
)

router = APIRouter()

_INDEX_READY = False


class PushKeys(BaseModel):
    p256dh: str = Field(min_length=16)
    auth: str = Field(min_length=8)


class PushSubscriptionIn(BaseModel):
    endpoint: str = Field(min_length=12)
    keys: PushKeys
    user_agent: Optional[str] = None


class PushUnsubscribeIn(BaseModel):
    endpoint: str = Field(min_length=12)


def _collections() -> Dict[str, Any]:
    collections = get_db_collections()
    if "push_subscriptions" not in collections:
        raise HTTPException(status_code=500, detail="推送订阅集合未配置")
    return collections


def _ensure_indexes(subs_coll: Any) -> None:
    global _INDEX_READY
    if _INDEX_READY or not hasattr(subs_coll, "create_index"):
        return
    try:
        subs_coll.create_index("endpoint", unique=True)
        subs_coll.create_index([("user_id", 1)])
        _INDEX_READY = True
    except Exception:
        # Index setup is an optimisation; subscription writes still upsert.
        pass


def _validate_endpoint(endpoint: str) -> str:
    value = str(endpoint or "").strip()
    if not (value.startswith("https://") or value.startswith("http://localhost") or value.startswith("http://127.0.0.1")):
        raise HTTPException(status_code=400, detail="无效的推送订阅地址")
    return value


@router.get("/push/config", summary="获取 Web Push 配置")
def get_push_config(current_user: dict = Depends(get_current_active_user)):
    cfg = get_vapid_config()
    subscription_count = 0
    try:
        collections = get_db_collections()
        subs_coll = collections.get("push_subscriptions")
        if subs_coll is not None:
            subscription_count = int(subs_coll.count_documents({"user_id": str(current_user["id"])}))
    except Exception:
        subscription_count = 0
    return {
        "success": True,
        "data": {
            "available": bool(cfg),
            "public_key": cfg["public_key"] if cfg else None,
            "subscription_count": subscription_count,
        },
    }


@router.post("/push/subscriptions", summary="注册 Web Push 订阅")
def register_push_subscription(
    payload: PushSubscriptionIn,
    request: Request,
    current_user: dict = Depends(get_current_active_user),
):
    endpoint = _validate_endpoint(payload.endpoint)
    p256dh = str(payload.keys.p256dh or "").strip()
    auth = str(payload.keys.auth or "").strip()
    if not p256dh or not auth:
        raise HTTPException(status_code=400, detail="订阅密钥不完整")

    collections = _collections()
    subs_coll = collections["push_subscriptions"]
    _ensure_indexes(subs_coll)

    uid = str(current_user["id"])
    now = time.time()
    user_agent = (payload.user_agent or request.headers.get("user-agent") or "")[:300]
    try:
        subs_coll.update_one(
            {"endpoint": endpoint},
            {
                "$set": {
                    "user_id": uid,
                    "keys": {"p256dh": p256dh, "auth": auth},
                    "user_agent": user_agent,
                    "updated_at": now,
                },
                "$setOnInsert": {"created_at": now, "failure_count": 0},
            },
            upsert=True,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"保存推送订阅失败: {exc}")
    return {"success": True, "data": {"endpoint": endpoint}}


@router.post("/push/unsubscribe", summary="取消 Web Push 订阅")
def unregister_push_subscription(
    payload: PushUnsubscribeIn,
    current_user: dict = Depends(get_current_active_user),
):
    endpoint = str(payload.endpoint or "").strip()
    if not endpoint:
        raise HTTPException(status_code=400, detail="缺少订阅地址")
    collections = _collections()
    uid = str(current_user["id"])
    try:
        result = collections["push_subscriptions"].delete_one({"endpoint": endpoint, "user_id": uid})
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"取消推送订阅失败: {exc}")
    return {"success": True, "data": {"removed": int(getattr(result, "deleted_count", 0) or 0)}}


@router.post("/push/test", summary="发送测试推送")
def send_push_test(current_user: dict = Depends(get_current_active_user)):
    if not get_vapid_config():
        raise HTTPException(status_code=503, detail="服务端未配置 VAPID 密钥，无法发送推送")
    collections = _collections()
    uid = str(current_user["id"])
    result = send_test_push(collections, uid)
    sent = int(result.get("sent", 0) or 0)
    failed = int(result.get("failed", 0) or 0)
    if sent == 0 and failed == 0:
        raise HTTPException(status_code=400, detail="当前账号尚未订阅推送，请先开启推送通知")
    if sent == 0:
        raise HTTPException(status_code=502, detail="测试推送发送失败，订阅可能已失效，请重新开启推送")
    return {
        "success": True,
        "data": {
            "sent": sent,
            "failed": failed,
            "gone": int(result.get("gone", 0) or 0),
        },
    }
